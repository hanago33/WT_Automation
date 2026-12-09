# encoding: utf-8
"""气象数据导入（模式 B）：C# 服务算矩阵 + 数据层写入 LocalDB。

职责
----
把「新建气象数据」从 GUI 流程中拆出来，做成可编排、可 dry-run、可回滚的 CLI：

  原始文件（tim / TI / TISD） + 元参数（名称/高度/经纬度/海拔/访问级别）
      -> MUP Climatology C# 服务（外部进程，免 GUI）
      -> 三块矩阵字节（风频 / 湍流 / 湍流标准差）
      -> 8 表子树写入（Climatologies / Heights / Stabilities / Freq / Turb / TISD / TimeSeries / Files）

2026-11-08 扩展（G1+G2+G4，取证见 99_synthesis/2026-11-08-tim-convert-multiheight-zcode.md）
  · --mast-txt：Windographer *-tim.txt 自动经 mup_tim_convert 转成内部 .tim 再落库（临时目录 finally 清理）。
  · --height 可重复：多高度每层一套 Heights/Stabilities/Freq/Turb/TISD/TimeSeries/Files；
    C# 宿主 PS_SCRIPT_MULTI 按高度循环，一次 ImportTimeSeriesAsync 塞 N 层。单高度旧路径冻结不动。
  · Files.DisplayName 改为金样口径 <TimeSeries Id>.tim；CreatedFromTimeSeries 按来源（TI/TISD 文件导入=0）。

红线
----
  · 默认 dry-run：只算、只产出 plan.json / *.bin / *.sql，不写库、不写 Vault。
  · 写库必须 --apply，且 --db 必须显式；默认拒绝 MUPLocalDb（含大小写变体），除非 --danger-write-prod。
  · 写文件必须显式 --vault-root（沙盒/副本 vault）：缺省不回退生产 Vault，副本库也不得配对生产 Vault。
  · 不启动 MUP、不触 HASP/GUI；C# 宿主为独立子进程（APPBASE 重定向是进程级副作用）。
  · 单事务 + 写前快照 + 回滚脚本 + 写后校验；同名对象默认拒绝（fail-closed）。

已知环境差异（2026-11-04 用户实测复核）
--------------------------------------
  · TI/TISD -> 矩阵：本机与内网均通过（C1831 17451 B，400x3 与 GUI 金样零差异）。
  · 风频 FillStatisticsFromTimeSeries：内网正常；本机报"内存不足"（本机环境限制，不是算法缺陷）。
    因此风频失败默认只告警（warn），--require-freq 才 fail-closed。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import shutil
import subprocess
import sys
import tempfile
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable, Optional

from mup_freq_offline import FreqOfflineError, compute_frequency, serialize_offline_frequency
import mup_assets
import mup_file_journal
import mup_sql
import mup_text_decode as mtd
import mup_vault_write as mvw
from mup_tim_convert import (
    ConvertError,
    DATASENS_WIND_SPEED,
    DATASENS_WIND_DIRECTION,
    parse_tim,
)

__all__ = [
    "ImportIssue",
    "ImportResult",
    "MastSpec",
    "SourceFiles",
    "MatrixBlobs",
    "WritePlan",
    "HeightPlan",
    "MultiWritePlan",
    "build_plan",
    "build_plan_multi",
    "compute_matrices",
    "compute_matrices_multi",
    "extract_wind_series",
    "heights_from_config_xml",
    "resolve_mup_dir",
    "run",
    "main",
]

SQLCMD_DEFAULT = mup_sql.DEFAULT_SQLCMD


def resolve_mup_dir(value: Optional[str] = None) -> tuple[str, str]:
    """解析 C# 宿主加载程序集的 MUP 安装目录，返回 ``(目录, 来源)``。

    顺序：显式值（--mup-dir / 编排器转发）→ mup_assets 的唯一探测口径
    （MUP_INSTALL_DIR 环境变量 → 项目设置 GM_EXE → 注册表 → C:/H:/D:/E:
    盘符候选）。显式值只判存在性、不做改写，也不静默换成探测结果：给错了
    应当报错让用户看见。来源取值 ``explicit`` 或 mup_assets 的探测来源；
    都找不到时返回 ``("", "")``，调用方 fail-closed。
    """
    if value and str(value).strip():
        return str(value).strip(), "explicit"
    return mup_assets.detect_install_dir()


def _mup_dir_problem(requested: str, resolved: str) -> str:
    """C# 宿主找不到安装目录时的 fail-closed 说明（点名两条修复路径）。"""
    if resolved or requested:
        detail = "指定的 MUP 安装目录不存在: %s" % (resolved or requested)
    else:
        detail = "自动探测未找到 MUP 安装目录"
    return ("TI/TISD 矩阵计算需要 MUP 安装目录（C# 宿主加载其中的 "
            "MTD.Climatology.Services 程序集）。%s；请用 --mup-dir 指定"
            "（目录含 MUPSmartClient.exe），或设置环境变量 MUP_INSTALL_DIR / "
            "总控台项目设置的 MUP 安装目录" % detail)


def is_prod_db(db: str) -> bool:
    """生产库判定：去空白 + 大小写归一化（委托 mup_sql）。"""
    return mup_sql.is_prod_db(db)


ACCESS_LEVELS = {"public": 0, "group": 1, "private": 2}
DISC_CLIMATOLOGY = "MTDClimatologyMast"
DISC_HEIGHT = "MTDClimatologyHeight"
DISC_TIMESERIES_FILE = "MTDFileTimeSeriesData"

# --- 错误代数（tagged result，不做静默降级）--------------------------------
class ImportCode:
    OK = "ok"
    # 重跑容错：目标已存在且按 --on-existing skip 沿用时返回；仍属成功（exit_code 0），
    # 但调用方据此知道本次没有写库，可跳过对应的复核动作。
    SKIPPED = "skipped"
    INPUT = "input_invalid"
    COMPUTE = "compute_failed"
    FREQ_UNAVAILABLE = "freq_unavailable"
    DB_GUARD = "db_guard"
    DB_WRITE = "db_write_failed"
    VERIFY = "verify_failed"
    CONFLICT = "name_exists"
    UNSUPPORTED = "unsupported"
    # 「缺前置条件」不是「同名已存在」：缺地形/缺绘图/缺点位/缺气象时，上层编排要做的是
    # 先去补前置，而不是换个名字重试。两者共用一个 code 会把这两种分支并成一个（P4）。
    PRECONDITION = "precondition_missing"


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
        return {
            "ok": self.ok,
            "code": self.code,
            "message": self.message,
            "data": self.data,
            "issues": [i.to_dict() for i in self.issues],
        }

    def exit_code(self) -> int:
        if self.ok:
            return 0
        return {
            ImportCode.INPUT: 2,
            ImportCode.COMPUTE: 3,
            ImportCode.FREQ_UNAVAILABLE: 3,
            ImportCode.DB_GUARD: 4,
            ImportCode.DB_WRITE: 4,
            ImportCode.VERIFY: 5,
            ImportCode.CONFLICT: 6,
            ImportCode.UNSUPPORTED: 2,
            ImportCode.PRECONDITION: 7,
        }.get(self.code, 1)


# --- 输入模型 ---------------------------------------------------------------
@dataclass
class MastSpec:
    name: str
    latitude: float
    longitude: float
    elevation: float
    height: float
    # G2 多高度：height 是主高度（兼容旧调用方），extra_heights 是其余各层；
    # ``heights`` 属性 = 去重后的完整层位表（保持输入顺序）。
    extra_heights: list[float] = field(default_factory=list)
    access_level: int = 2
    owner_id: Optional[str] = None
    owner_login: Optional[str] = None
    description: str = ""

    @property
    def heights(self) -> list[float]:
        out: list[float] = []
        for value in [self.height, *self.extra_heights]:
            hv = float(value)
            if hv not in out:
                out.append(hv)
        return out

    def validate(self) -> list[ImportIssue]:
        issues: list[ImportIssue] = []
        if not str(self.name or "").strip():
            issues.append(ImportIssue(ImportCode.INPUT, "名称不能为空"))
        if not (-90.0 <= float(self.latitude) <= 90.0):
            issues.append(ImportIssue(ImportCode.INPUT, "纬度超出 [-90,90]"))
        if not (-180.0 <= float(self.longitude) <= 180.0):
            issues.append(ImportIssue(ImportCode.INPUT, "经度超出 [-180,180]"))
        if not self.heights:
            issues.append(ImportIssue(ImportCode.INPUT, "至少需要一个测量高度"))
        for idx, h in enumerate(self.heights):
            if float(h) <= 0:
                issues.append(ImportIssue(ImportCode.INPUT, "高度必须为正数（第 %d 层: %g）" % (idx + 1, h)))
        if int(self.access_level) not in (0, 1, 2):
            issues.append(ImportIssue(ImportCode.INPUT, "访问级别只能是 0/1/2"))
        return issues


@dataclass
class SourceFiles:
    tim: Optional[Path] = None
    ti: Optional[Path] = None
    tisd: Optional[Path] = None

    def validate(self) -> list[ImportIssue]:
        issues: list[ImportIssue] = []
        if not self.ti and not self.tisd and not self.tim:
            issues.append(ImportIssue(ImportCode.INPUT, "至少提供 tim / TI / TISD 之一"))
        for label, p in (("tim", self.tim), ("TI", self.ti), ("TISD", self.tisd)):
            if p is not None and not Path(p).is_file():
                issues.append(ImportIssue(ImportCode.INPUT, f"{label} 文件不存在: {p}"))
        return issues


@dataclass
class MatrixBlobs:
    freq: Optional[bytes] = None
    percentages: Optional[bytes] = None
    turb: Optional[bytes] = None
    tisd: Optional[bytes] = None
    tim_count: int = 0
    warnings: list[str] = field(default_factory=list)

    def to_meta(self) -> dict:
        return {
            "freq_len": len(self.freq or b""),
            "percentages_len": len(self.percentages or b""),
            "turb_len": len(self.turb or b""),
            "tisd_len": len(self.tisd or b""),
            "tim_count": self.tim_count,
            "warnings": list(self.warnings),
        }


# --- 工具 -------------------------------------------------------------------
def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest().upper()


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest().upper()


def _md5_bytes(data: bytes) -> bytes:
    return hashlib.md5(data).digest()


def _sqlcmd() -> str:
    return mup_sql.sqlcmd_path()


def _sql_literal(value: Optional[str]) -> str:
    if value is None:
        return "NULL"
    return "N'" + str(value).replace("'", "''") + "'"


def _sql_text(value: Optional[str]) -> str:
    """用户可输中文的文本字面量（代码页无关），全体接口公共实现（2026-11-06 批次B
    自 site/project/synthesis/element 四份本地实现原样上收，各模块改为薄委托）。

    语义：None → NULL 关键字；纯 ASCII → `_sql_literal`（N'...' 形状不变，ASCII
    计划形状因此零变化）；非 ASCII → `CONVERT(nvarchar(max), 0x<UTF-16LE hex>)`。

    为什么必须绕开 N'...' 直写（site/synthesis 两处实测复盘，2026-11-05/06）：
    `_run_sql` 把脚本按 UTF-8 字节喂 sqlcmd stdin，sqlcmd 在这个通道上按**控制台
    代码页**（中文 Windows = CP936/GBK）解释批次文本——`-f 65001` 只保住输出侧。
    于是 `N'复现站甲'` 落库成 6 个乱码字（实测 DATALENGTH 12/LEN 6/UNICODE 28598，
    真值应为 8/4/22797）；更糟的是查重复读用的还是同一条被改写批次，两头错得一致，
    等值比较照样返回 1，旧版写后校验因此对坏行报「校验通过」。某些字（如
    `ExcelP0样例站`）的 GBK 重解释会把收尾的 `'` 吞成双字节字的尾字节，直接
    `Unclosed quotation mark` 报错，整步失败；按名解析侧同理，`WHERE Name=N'中文'`
    的比较字面量在进程侧就被改写，永远对不上库内 hex 写对的真名（批次B执行级
    复现：terrain 退出码 7「站点不存在：ExcelP0样例站」）。hex 形式是纯 ASCII，
    与代码页无关；读回侧 -f 65001 正常解码，不受影响。

    判定原则（五面收口同一条）：值直接来自用户/Excel 的文本列（名称/描述/标题/
    标签/路径/国别等）一律走这里（写侧落库 + 读侧按名解析 WHERE 同口径）；
    GUID / Discriminator / 常量名是 ASCII，维持 `_sql_literal`（计划形状不变）。
    写后 verify 对文本列的判等用 `_sql_text_eq`（库内 0/1），避免读通道二次改写。
    """
    if value is None:
        return "NULL"
    text = str(value)
    if all(ord(ch) < 128 for ch in text):
        return _sql_literal(text)
    return "CONVERT(nvarchar(max), 0x%s)" % text.encode("utf-16-le").hex().upper()


def _sql_text_eq(column: str, value: Optional[str]) -> str:
    """写后校验用的 0/1 比较列：`column` 与 `_sql_text(value)` 在**库内**判等
    （site 面 _sql_text_eq 原样上收）。只回 0/1（纯 ASCII），所以不经过 sqlcmd 的
    文本输出通道——那条通道在 CP936 下会把乱码值再翻一次，读回来看着像对的。
    NULL 走双向 IS NULL。
    """
    lit = _sql_text(value)
    return (f"CASE WHEN {column} = {lit} "
            f"OR ({column} IS NULL AND {lit} IS NULL) THEN 1 ELSE 0 END")


def _sql_name_or_id(name_column: str, id_column: str, selector: Optional[str],
                    id_first: bool = False) -> str:
    """「按名或按 Id」选择器的 WHERE 片段（批次B）：
    `{name_column}={_sql_text(...)}[ OR {id_column}={_sql_literal(...)}]`。

    Name 分支永远走 `_sql_text`（用户可输中文）。Id 分支**只对纯 ASCII 选择器保留**
    ——此时与旧实现 `OR Id=N'...'` 逐字节一致（GUID/ASCII 计划形状零变化）；非 ASCII
    文本对 GUID 列的比较本来就不可能命中，而 `N'中文'` 在 GBK stdin 通道会被改写甚至
    吞掉收尾引号（实测 Msg 105 `Unclosed quotation mark`），把整条批次炸掉——所以
    非 ASCII 选择器直接不带 Id 分支，批次里不再出现任何非 ASCII 字节。

    `id_first=True` 供**旧形状是 `Id=... OR Name=...`** 的调用面（synthesis）逐字节
    保留顺序：ASCII 选择器产出 `{id_column}=N'...' OR {name_column}=N'...'`，与改造前
    完全一致；非 ASCII 仍只留 Name 的 hex 分支。
    """
    text = str(selector or "")
    where = f"{name_column}={_sql_text(text)}"
    if all(ord(ch) < 128 for ch in text):
        id_clause = f"{id_column}={_sql_literal(text)}"
        where = f"{id_clause} OR {where}" if id_first else f"{where} OR {id_clause}"
    return where


def _sql_datetime(value: datetime) -> str:
    return "CONVERT(datetime2, '" + value.strftime("%Y-%m-%dT%H:%M:%S.%f0") + "', 126)"


def _sql_hex(data: bytes) -> str:
    return "0x" + data.hex().upper()


# --- 读通道（P1-A 的归属边界）-----------------------------------------------
# sqlcmd 的 -W（去掉列尾空格）与 -y（变长列显示宽）**互斥**；不带 -y 时变长数据按默认
# 256 个显示字符裁剪。库里的 nvarchar 列一律是「变长」，所以一条 108 个字符的值在 hex
# 通道里表现为 432→256 个 hex 字符：值被静默砍掉一半，解码后只剩 6 段（真值 10 段），
# 而且返回码仍是 0。默认通道只适合读定宽/短值；读变长值必须走 var_column_width() +
# read_sized_rows()，并用 hex_length_reason() 在解码前断言完整性。
VAR_READ_MIN_WIDTH = 512
VAR_READ_MAX_WIDTH = 8000


def var_column_width(db: str, probe_sql: str, timeout: int = 120) -> int:
    """问出「这批变长列最大有多少字节」，换算成 read_sized_rows 的 -y 宽度。

    probe_sql 必须只返回一个整数，例如
    `SELECT ISNULL(MAX(DATALENGTH(Value)),0) FROM dbo.Parameters WHERE ...`。
    hex 通道每字节占 2 个显示字符，所以宽度 = 2*字节 + 余量。宽度只影响填充开销，
    不影响正确性 —— 正确性由 hex_length_reason() 的断言保证：万一还有别的原因导致
    裁剪，断言会 fail-closed 而不是静默少读。

    sqlcmd 的 -y 有硬上限 8000 个显示字符（实测 `-y 16008` 直接拒绝启动），所以单个
    变长列超过 3996 字节时这条通道读不完整：这里主动抛错，调用方必须 fail-closed，
    需要更长值时改走 .NET SqlClient 通道，而不是让 sqlcmd 静默裁剪。
    """
    rows = _query_rows(db, probe_sql, timeout=timeout)
    if not rows or not rows[0] or not str(rows[0][0]).strip():
        raise RuntimeError("变长列宽度探测没有返回整数: " + probe_sql)
    try:
        nbytes = int(str(rows[0][0]).strip())
    except ValueError as exc:
        raise RuntimeError("变长列宽度探测结果不是整数: %r" % rows[0][0]) from exc
    if nbytes < 0:
        raise RuntimeError("变长列宽度探测返回负数: %d" % nbytes)
    needed = 2 * nbytes + 8
    if needed > VAR_READ_MAX_WIDTH:
        raise RuntimeError(
            "变长列最大 %d 字节，hex 通道需要 %d 个显示字符，超过 sqlcmd -y 上限 %d；"
            "这条通道读不完整，必须改走 .NET SqlClient 取字节（不要按裁剪值继续）"
            % (nbytes, needed, VAR_READ_MAX_WIDTH))
    return max(VAR_READ_MIN_WIDTH, needed)


def _run_sql(db: str, sql: str, timeout: int = 120,
             var_width: Optional[int] = None,
             read_only: bool = False) -> tuple[bool, str, str]:
    """执行 SQL（委托 mup_sql.run_sql，唯一执行 owner；P1-8）。

    var_width 非空 ⇒ sqlcmd 后端用 -y <width> 且不带 -W（读变长列，见上面注释）；
    dotnet 后端无显示宽裁剪，run_sql 会忽略该参数。
    read_only=True 表示只读探针/查询：连接级瞬时失败可安全重试（见 run_sql）。
    """
    try:
        return mup_sql.run_sql(db, sql, timeout=timeout, var_width=var_width,
                               read_only=read_only)
    except RuntimeError as exc:
        # 配置类错误保持既有契约：返回 (False, "", 原因)，不抛异常。
        return False, "", str(exc)


def _decode_console(data: bytes) -> str:
    """保留本模块的私有别名：解码 owner 已上收到 mup_sql.decode_console。"""
    return mup_sql.decode_console(data)


def _parse_query_rows(out: str) -> list[list[str]]:
    """按 sqlcmd 管道输出口径解析文本行：去空行、按 `|` 切分并去除首尾空白。"""
    rows: list[list[str]] = []
    for line in (out or "").splitlines():
        if line.strip():
            rows.append([p.strip() for p in line.split("|")])
    return rows


def _query_rows(db: str, sql: str, timeout: int = 120,
                var_width: Optional[int] = None) -> list[list[str]]:
    ok, out, err = _run_sql(db, "SET NOCOUNT ON;\n" + sql, timeout=timeout,
                            var_width=var_width, read_only=True)
    if not ok:
        raise RuntimeError(err or out or "sqlcmd failed")
    return _parse_query_rows(out)


def _query_rows_many(
    db: str,
    statements: list[str],
    timeout: int = 120,
    var_width: Optional[int] = None,
) -> list[list[list[str]]]:
    """一次子进程执行多条只读 SQL 并逐条解析为行列表；失败沿用 `_query_rows` 口径抛 RuntimeError。"""
    stmts = [str(s) for s in statements]
    if not stmts:
        return []
    ok, outs, err = mup_sql.run_sql_many(db, stmts, timeout=timeout, var_width=var_width)
    if not ok:
        detail = err or next((o for o in reversed(outs) if str(o or "").strip()), "") or "sqlcmd failed"
        raise RuntimeError(detail)
    return [_parse_query_rows(o) for o in outs]


def read_sized_rows(db: str, sql: str, var_width: int, timeout: int = 600) -> list[list[str]]:
    """定宽读变长列：宽度来自 var_column_width()，此通道不带 -W（与 -y 互斥）。"""
    return _query_rows(db, sql, timeout=timeout, var_width=var_width)


def hex_length_reason(hex_token: str, data_length_token: str,
                      null_length: int = -1) -> Optional[str]:
    """解码前的完整性断言：`len(hex) 必须 == 2 * DATALENGTH(col)`。

    返回 None 表示这一行完整可读；否则返回可操作的失败原因，调用方必须据此
    fail-closed（不要退回「按已读到的部分继续」，那正是 P1-A 的失效模式）。
    NULL 走 null_length 哨兵（调用方把 DATALENGTH 写成
    `CASE WHEN col IS NULL THEN -1 ELSE DATALENGTH(col) END`），必须在断言之前
    由调用方自己判 NULL 哨兵，这里不猜。
    """
    raw = (hex_token or "").strip()
    try:
        nbytes = int(str(data_length_token).strip())
    except (TypeError, ValueError):
        return "DATALENGTH 列不是整数: %r" % data_length_token
    if nbytes == null_length:
        return None
    if nbytes < 0:
        return "DATALENGTH 是负数 %d（既不是 NULL 哨兵也不是合法长度）" % nbytes
    expected = 2 * nbytes
    if len(raw) % 2:
        return "hex 长度是奇数 %d，不可能是完整字节序列" % len(raw)
    if len(raw) != expected:
        return ("hex 长度 %d ≠ 2×DATALENGTH=%d：值被读取通道裁剪或列发生错位，"
                "拒绝按残缺值继续" % (len(raw), expected))
    return None


def _prod_vault_root() -> Optional[Path]:
    # 生产 Vault 根（只读解析）：**只**用于「副本库不得配对生产 vault」比对。
    # 口径归 mup_paths.production_vault_root() 独有：它按「有项目产物」识别生产 vault
    # 并排除当前在用 vault，而不是按 mtime 取最新——换库首次登录会新建一个空 local_*，
    # 比生产 vault 还新，按 mtime 必然选错，守卫就形同虚设（fail-open）。
    # 返回 None 只表示「认不出」，**不等于**「没有生产 vault」：三态判定统一走
    # copy_vault_guard() → mup_paths.copy_vault_verdict()，认不出即 fail-closed。
    try:
        import mup_paths
        base = mup_paths.production_vault_root()
        return Path(base) if base else None
    except Exception:
        return None


def copy_vault_guard(db: str, vault_root, prod_vault_root=None) -> Optional[ImportResult]:
    """「副本库不得配对生产 vault」守卫（weather/terrain 写者与 export 通道共用）。

    返回 None 表示放行；返回 ImportResult 表示必须拒。
    与旧写法的关键差别：**认不出生产参照也拒**（fail-closed）。旧写法
    `if prod_vault_root and <相等>` 把「认不出」当成「没有生产 vault」，客户端正指着
    生产 vault 时守卫直接失效，.tim/.tif 就落进生产 vault——而 rollback.sql 只删库行、
    不清理文件，孤儿文件只能人工找。
    """
    if is_prod_db(db):
        return None  # 生产库有自己的 --danger-write-prod 门禁，与本守卫无关
    import mup_paths
    verdict, detail = mup_paths.copy_vault_verdict(vault_root, prod_vault_root)
    if verdict == mup_paths.VERDICT_IS_PROD:
        return ImportResult(
            False, ImportCode.DB_GUARD,
            f"副本库 {db} 需配对副本 vault：--vault-root 不得指向生产 vault（{detail}）；"
            "文件只允许复制到副本/沙盒 vault")
    if verdict == mup_paths.VERDICT_UNKNOWN:
        return ImportResult(
            False, ImportCode.DB_GUARD,
            f"副本库 {db} 无法确认 --vault-root（{vault_root}）不是生产 vault"
            f"（客户端数据根 {detail}）；文件只允许复制到副本/沙盒 vault。"
            "请显式声明生产 vault：环境变量 MUP_PROD_VAULT_ROOT=<生产 vault 根>")
    return None


def _data_vault_root() -> Optional[Path]:
    # 真实数据所在的 Vault 根（只读）：用于 --tim-from 按名反查源 .tim。
    # 与 _prod_vault_root 分开：读源要「有文件的那个」，守卫参照要「生产那个」。
    try:
        import mup_paths
        base = mup_paths.data_vault_root()
        return Path(base) if base else None
    except Exception:
        return None


def _resolve_vault_root(explicit: Optional[str]):
    """解析「写入用」vault（本地目录或 ``ftp://`` URI）：缺省一律报错。

    返回 ``mup_vault_write`` 后端：本地目录 → ``LocalVault``；``ftp://`` →
    ``FtpVaultBackend``（拍平后上传到 FTP 扁平根）。红线不变：缺省不回退生产
    Vault——副本库写入把测试 .tim 落进生产 Vault 时，rollback.sql 只删库行、
    不清理文件。P0-4：连接配置声明 vault 为 FTP 时，本地空壳路径由
    ``mvw.build`` 拒绝。
    """
    if not explicit:
        raise RuntimeError(
            "必须显式 --vault-root（沙盒/副本 vault 或 ftp:// URI）；缺省不回退生产 Vault")
    try:
        return mvw.build(explicit, require_dir=True)
    except mvw.VaultConfigError as exc:
        raise RuntimeError(str(exc)) from exc


# --- 通道提取与离线风频 ---------------------------------------------------
def extract_wind_series(
    records: list[tuple[int, list[tuple[int, str]]]]
) -> tuple[list[float], list[float]]:
    """从 parse_tim 解析得到的记录中按 DataSens 提取风速(44)与风向(92)序列。

    若任一记录缺失 44 或 92 通道、或对应字段为空/非数值，则 fail-closed
    报错（指明记录序号与缺失通道/空值详情）。
    """
    if not records:
        raise ValueError("时序文件为空，无记录")

    speeds: list[float] = []
    directions: list[float] = []

    for idx, (ticks, pairs) in enumerate(records):
        sens_map: dict[int, str] = {}
        for sens, val in pairs:
            # 复审 F2：同一记录内重复的风速/风向通道会让“取末值”静默改变结果，
            # 属无法判定取值，必须 fail-closed。其它通道本函数不解释，维持末值语义。
            if sens in sens_map and sens in (DATASENS_WIND_SPEED, DATASENS_WIND_DIRECTION):
                raise ValueError(
                    f"记录 #{idx} 通道 DataSens={sens} 重复出现，无法确定风速/风向取值"
                )
            sens_map[sens] = val

        missing: list[int] = []
        if DATASENS_WIND_SPEED not in sens_map:
            missing.append(DATASENS_WIND_SPEED)
        if DATASENS_WIND_DIRECTION not in sens_map:
            missing.append(DATASENS_WIND_DIRECTION)

        if missing:
            channels_str = "/".join(str(c) for c in missing)
            raise ValueError(f"记录 #{idx} 缺失通道: DataSens={channels_str}")

        spd_raw = sens_map[DATASENS_WIND_SPEED].strip()
        dir_raw = sens_map[DATASENS_WIND_DIRECTION].strip()

        if not spd_raw:
            raise ValueError(f"记录 #{idx} 通道 {DATASENS_WIND_SPEED} (风速) 包含空值")
        if not dir_raw:
            raise ValueError(f"记录 #{idx} 通道 {DATASENS_WIND_DIRECTION} (风向) 包含空值")

        try:
            s = float(spd_raw)
        except ValueError as exc:
            raise ValueError(f"记录 #{idx} 通道 {DATASENS_WIND_SPEED} 风速值非法: {spd_raw!r}") from exc

        try:
            d = float(dir_raw)
        except ValueError as exc:
            raise ValueError(f"记录 #{idx} 通道 {DATASENS_WIND_DIRECTION} 风向值非法: {dir_raw!r}") from exc

        if not math.isfinite(s):
            raise ValueError(f"记录 #{idx} 通道 {DATASENS_WIND_SPEED} 风速为 NaN/Inf: {spd_raw!r}")
        if not math.isfinite(d):
            raise ValueError(f"记录 #{idx} 通道 {DATASENS_WIND_DIRECTION} 风向为 NaN/Inf: {dir_raw!r}")

        speeds.append(s)
        directions.append(d)

    return speeds, directions


# --- C# 宿主 ----------------------------------------------------------------
PS_SCRIPT = r'''$ErrorActionPreference = 'Continue'
$mup = $env:MUP_DIR
$work = $env:WORK_DIR
$out = $env:OUT_DIR
New-Item -ItemType Directory -Force -Path $out | Out-Null
[AppDomain]::CurrentDomain.SetData('APPBASE', ($work.TrimEnd([char]92) + [char]92))
Get-ChildItem $mup -Filter *.dll |
  Where-Object { $_.Name -match '^(MTD|MUP|MBA|DAS|Meteodyn|HPC|EntityFramework)' } |
  ForEach-Object { try { [void][Reflection.Assembly]::LoadFrom($_.FullName) } catch {} }

$lines = New-Object System.Collections.Generic.List[string]
function Emit($k, $v) { $lines.Add([string]$k + "=" + [string]$v) }
function DumpBin($path, $tsv) {
  try {
    $bf = New-Object System.Runtime.Serialization.Formatters.Binary.BinaryFormatter
    $fs = [IO.File]::OpenRead($path); $ds = $bf.Deserialize($fs); $fs.Close()
    $t = $ds.Tables[0]
    $sb = New-Object System.Text.StringBuilder
    foreach ($r in $t.Rows) { [void]$sb.AppendLine($r[0].ToString() + [char]9 + $r[1].ToString() + [char]9 + $r[2].ToString()) }
    [IO.File]::WriteAllText($tsv, $sb.ToString(), [Text.Encoding]::UTF8)
    Emit ($tsv + "_ROWS") $t.Rows.Count
  } catch { Emit ($tsv + "_ERROR") $_.Exception.Message }
}

try {
  $rd = New-Object 'MTD.Climatology.Services.Importer.MTDClimatologyReadFileService'
  $imp = New-Object 'MTD.Climatology.Services.Importer.MTDClimatologyImporterService'
  $mast = New-Object 'MTD.Climatology.Model.MTDClimatologyMast'($env:MAST_NAME, [double]$env:ELEV)
  $height = [double]$env:HEIGHT
  $h = New-Object 'MTD.Climatology.Model.MTDClimatologyHeight'($height)
  [void]$mast.Heights.Add($h)

  if ($env:IN_TI) {
    try {
      $c = $rd.ReadTurbulenceTableFileAsync($env:IN_TI).GetAwaiter().GetResult()
      $m = $imp.GetType().GetMethod('ImportTurbulenceIntensityTableAsync')
      [void]$m.Invoke($imp.PSObject.BaseObject, [object[]]@($mast.PSObject.BaseObject, $c.PSObject.BaseObject, $height)).GetAwaiter().GetResult()
      $p = Join-Path $out 'turb.bin'
      [IO.File]::WriteAllBytes($p, $mast.Heights[0].Turbulence.PersistedTurbulenceMatrix)
      Emit 'TURB_STATUS' 'OK'; Emit 'TURB_LEN' (Get-Item $p).Length
      DumpBin $p (Join-Path $out 'turb_rows.tsv')
    } catch { Emit 'TURB_STATUS' 'FAIL'; Emit 'TURB_ERROR' $_.Exception.Message }
  }

  if ($env:IN_TISD) {
    try {
      $c2 = $rd.ReadStandardDeviationOfTurbulenceTableFileAsync($env:IN_TISD).GetAwaiter().GetResult()
      $m2 = $imp.GetType().GetMethod('ImportTurbulenceStandardDeviationTableAsync')
      [void]$m2.Invoke($imp.PSObject.BaseObject, [object[]]@($mast.PSObject.BaseObject, $height, $c2.PSObject.BaseObject)).GetAwaiter().GetResult()
      $p2 = Join-Path $out 'tisd.bin'
      [IO.File]::WriteAllBytes($p2, $mast.Heights[0].TurbulenceStandardDeviation.PersistedTurbulenceStandardDeviationMatrix)
      Emit 'TISD_STATUS' 'OK'; Emit 'TISD_LEN' (Get-Item $p2).Length
      DumpBin $p2 (Join-Path $out 'tisd_rows.tsv')
    } catch { Emit 'TISD_STATUS' 'FAIL'; Emit 'TISD_ERROR' $_.Exception.Message }
  }

  Emit 'STATUS' 'OK'
} catch { Emit 'STATUS' 'FAIL'; Emit 'ERROR' $_.Exception.Message }
[IO.File]::WriteAllLines((Join-Path $out 'result.txt'), $lines, [Text.Encoding]::UTF8)
'''


# 多高度版宿主（G2+G3）：一次进程里建 N 层塔，逐高度导 TI/TISD 并落矩阵字节。
# 风频已在 Python 侧离线算好并落 freq_i.bin / pct_i.bin，宿主不加载时序。
PS_SCRIPT_MULTI = r'''$ErrorActionPreference = 'Continue'
$mup = $env:MUP_DIR
$work = $env:WORK_DIR
$out = $env:OUT_DIR
New-Item -ItemType Directory -Force -Path $out | Out-Null
[AppDomain]::CurrentDomain.SetData('APPBASE', ($work.TrimEnd([char]92) + [char]92))
Get-ChildItem $mup -Filter *.dll |
  Where-Object { $_.Name -match '^(MTD|MUP|MBA|DAS|Meteodyn|HPC|EntityFramework)' } |
  ForEach-Object { try { [void][Reflection.Assembly]::LoadFrom($_.FullName) } catch {} }

$lines = New-Object System.Collections.Generic.List[string]
function Emit($k, $v) { $lines.Add([string]$k + "=" + [string]$v) }
function DumpBin($path, $tsv) {
  try {
    $bf = New-Object System.Runtime.Serialization.Formatters.Binary.BinaryFormatter
    $fs = [IO.File]::OpenRead($path); $ds = $bf.Deserialize($fs); $fs.Close()
    $t = $ds.Tables[0]
    $sb = New-Object System.Text.StringBuilder
    foreach ($r in $t.Rows) { [void]$sb.AppendLine($r[0].ToString() + [char]9 + $r[1].ToString() + [char]9 + $r[2].ToString()) }
    [IO.File]::WriteAllText($tsv, $sb.ToString(), [Text.Encoding]::UTF8)
    Emit ($tsv + "_ROWS") $t.Rows.Count
  } catch { Emit ($tsv + "_ERROR") $_.Exception.Message }
}

try {
  $rd = New-Object 'MTD.Climatology.Services.Importer.MTDClimatologyReadFileService'
  $imp = New-Object 'MTD.Climatology.Services.Importer.MTDClimatologyImporterService'
  $mast = New-Object 'MTD.Climatology.Model.MTDClimatologyMast'($env:MAST_NAME, [double]$env:ELEV)
  $hs = $env:MAST_HEIGHTS -split ';'
  for ($i = 0; $i -lt $hs.Count; $i++) {
    $h = New-Object 'MTD.Climatology.Model.MTDClimatologyHeight'([double]$hs[$i])
    [void]$mast.Heights.Add($h)
  }

  # --- TI / TISD：逐高度导入统计表并落矩阵字节
  for ($i = 0; $i -lt $hs.Count; $i++) {
    $H = $mast.Heights | Where-Object { $_.Meter -eq [double]$hs[$i] } | Select-Object -First 1
    $ti = [Environment]::GetEnvironmentVariable(('IN_TI_' + $i))
    if ($ti) {
      try {
        $c = $rd.ReadTurbulenceTableFileAsync($ti).GetAwaiter().GetResult()
        $m = $imp.GetType().GetMethod('ImportTurbulenceIntensityTableAsync')
        [void]$m.Invoke($imp.PSObject.BaseObject, [object[]]@($mast.PSObject.BaseObject, $c.PSObject.BaseObject, [double]$hs[$i])).GetAwaiter().GetResult()
        $p = Join-Path $out ('turb_' + $i + '.bin')
        [IO.File]::WriteAllBytes($p, $H.Turbulence.PersistedTurbulenceMatrix)
        Emit ('TURB_STATUS_' + $i) 'OK'; Emit ('TURB_LEN_' + $i) (Get-Item $p).Length
        DumpBin $p (Join-Path $out ('turb_' + $i + '_rows.tsv'))
      } catch { Emit ('TURB_STATUS_' + $i) 'FAIL'; Emit ('TURB_ERROR_' + $i) $_.Exception.Message }
    }
    $tisd = [Environment]::GetEnvironmentVariable(('IN_TISD_' + $i))
    if ($tisd) {
      try {
        $c2 = $rd.ReadStandardDeviationOfTurbulenceTableFileAsync($tisd).GetAwaiter().GetResult()
        $m2 = $imp.GetType().GetMethod('ImportTurbulenceStandardDeviationTableAsync')
        [void]$m2.Invoke($imp.PSObject.BaseObject, [object[]]@($mast.PSObject.BaseObject, [double]$hs[$i], $c2.PSObject.BaseObject)).GetAwaiter().GetResult()
        $p2 = Join-Path $out ('tisd_' + $i + '.bin')
        [IO.File]::WriteAllBytes($p2, $H.TurbulenceStandardDeviation.PersistedTurbulenceStandardDeviationMatrix)
        Emit ('TISD_STATUS_' + $i) 'OK'; Emit ('TISD_LEN_' + $i) (Get-Item $p2).Length
        DumpBin $p2 (Join-Path $out ('tisd_' + $i + '_rows.tsv'))
      } catch { Emit ('TISD_STATUS_' + $i) 'FAIL'; Emit ('TISD_ERROR_' + $i) $_.Exception.Message }
    }
  }
  Emit 'STATUS' 'OK'
} catch { Emit 'STATUS' 'FAIL'; Emit 'ERROR' $_.Exception.Message }
[IO.File]::WriteAllLines((Join-Path $out 'result.txt'), $lines, [Text.Encoding]::UTF8)
'''


def _parse_kv(path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    if not path.is_file():
        return out
    try:
        text = mtd.read_text_auto(path)[0]
    except mtd.TextDecodeError:
        return out
    for line in text.splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip()
    return out


def compute_matrices(spec: MastSpec, files: SourceFiles, work_dir: Path,
                     mup_dir: Optional[str] = None, timeout: int = 600) -> ImportResult:
    """产出三块矩阵字节（风频走 Python 离线计算 + 序列化，TI/TISD 走 C# 宿主）。单高度旧路径。"""
    issues = spec.validate() + files.validate()
    if issues:
        return ImportResult(False, ImportCode.INPUT, "输入不合法", issues=issues)

    # C# 宿主加载 MUP 的 Climatology 程序集：目录必须先定下来（找不到即 fail-closed，
    # 不把空路径传给 PowerShell —— 那会报「找不到程序集」这种二级现象）。
    has_csharp_work = bool(files.ti or files.tisd)
    resolved_mup_dir, mup_dir_source = ("", "")
    if has_csharp_work:
        resolved_mup_dir, mup_dir_source = resolve_mup_dir(mup_dir)
        if not resolved_mup_dir or not os.path.isdir(resolved_mup_dir):
            return ImportResult(False, ImportCode.COMPUTE,
                                _mup_dir_problem(mup_dir or "", resolved_mup_dir),
                                data={"mup_dir": resolved_mup_dir,
                                      "mup_dir_source": mup_dir_source})

    work_dir.mkdir(parents=True, exist_ok=True)
    out_dir = work_dir / "artifacts"
    out_dir.mkdir(parents=True, exist_ok=True)

    blobs = MatrixBlobs()
    kv: dict[str, str] = {}

    # 1. 离线风频计算与序列化（Python 侧）
    if files.tim:
        try:
            raw_tim = Path(files.tim).read_bytes()
            records = parse_tim(raw_tim)
            blobs.tim_count = len(records)
            kv["TIM_COUNT"] = str(len(records))

            speeds, directions = extract_wind_series(records)
            res = compute_frequency(speeds, directions)
            # IL 复核 2026-11-08：> speed_max_bin(60) 的样本正常入自然箱，但其输出行
            # 保留原始计数（MUP quirk，IL 已证实）；告警标记输出将含 raw-count 行。
            if res.over_bin_count:
                blobs.warnings.append(
                    "freq: %d 个样本风速超过 %g m/s 输出上限，其行以原始计数输出（MUP IL 已证实；>上限金样未覆盖）"
                    % (res.over_bin_count, res.speed_max_bin)
                )
            freq_p, pct_p = serialize_offline_frequency(res, out_dir, locale_lcid=30724)

            dest_freq = out_dir / "freq.bin"
            dest_pct = out_dir / "pct.bin"
            if freq_p.resolve() != dest_freq.resolve():
                dest_freq.write_bytes(freq_p.read_bytes())
            if pct_p.resolve() != dest_pct.resolve():
                dest_pct.write_bytes(pct_p.read_bytes())

            blobs.freq = dest_freq.read_bytes()
            blobs.percentages = dest_pct.read_bytes()
            kv["FREQ_STATUS"] = "OK"
            kv["FREQ_LEN"] = str(len(blobs.freq))
            kv["PCT_LEN"] = str(len(blobs.percentages))
        except (ConvertError, FreqOfflineError, ValueError, OSError, RuntimeError) as exc:
            kv["FREQ_STATUS"] = "FAIL"
            kv["FREQ_ERROR"] = str(exc)
            blobs.warnings.append("freq: " + str(exc))
    else:
        blobs.tim_count = 0
        blobs.warnings.append("freq: unavailable")

    # 2. C# 宿主（仅处理 TI / TISD）
    if has_csharp_work:
        ps1 = work_dir / "mup_weather_compute.ps1"
        ps1.write_text(PS_SCRIPT, encoding="utf-8")

        env = os.environ.copy()
        env.update({
            "MUP_DIR": resolved_mup_dir,
            "WORK_DIR": str(work_dir),
            "OUT_DIR": str(out_dir),
            "MAST_NAME": spec.name,
            "ELEV": str(spec.elevation),
            "HEIGHT": str(spec.height),
            "IN_TI": str(files.ti or ""),
            "IN_TISD": str(files.tisd or ""),
        })
        command = ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(ps1)]
        try:
            proc = subprocess.run(
                command, capture_output=True, timeout=timeout, env=env,
                # GUI（pythonw）下不弹控制台窗口，否则全链每一步都会闪黑框
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except (OSError, subprocess.TimeoutExpired) as exc:
            return ImportResult(False, ImportCode.COMPUTE, f"C# 宿主执行失败: {exc}")

        host_kv = _parse_kv(out_dir / "result.txt")
        if host_kv.get("STATUS") != "OK":
            return ImportResult(
                False, ImportCode.COMPUTE,
                host_kv.get("ERROR") or "C# 宿主未返回 STATUS=OK",
                data={"returncode": proc.returncode, "stdout": proc.stdout.decode("utf-8", "replace")[-2000:]},
            )

        for k, v in host_kv.items():
            if k not in kv:
                kv[k] = v
        kv["STATUS"] = "OK"

        for key, name in (("turb.bin", "turb"), ("tisd.bin", "tisd")):
            p = out_dir / key
            if p.is_file() and p.stat().st_size > 0:
                setattr(blobs, name, p.read_bytes())
        if host_kv.get("TURB_STATUS") == "FAIL":
            blobs.warnings.append("turb: " + (host_kv.get("TURB_ERROR") or "failed"))
        if host_kv.get("TISD_STATUS") == "FAIL":
            blobs.warnings.append("tisd: " + (host_kv.get("TISD_ERROR") or "failed"))
    else:
        kv["STATUS"] = "OK"

    # 3. 产物与 result.txt 固化
    res_lines = [f"{k}={v}" for k, v in sorted(kv.items())]
    (out_dir / "result.txt").write_text("\n".join(res_lines) + "\n", encoding="utf-8")

    data = blobs.to_meta()
    data["artifacts"] = str(out_dir)
    data["kv"] = {k: v for k, v in kv.items() if k.endswith("_STATUS") or k == "TIM_COUNT"}
    if has_csharp_work:
        # 留审计面：本次 C# 宿主实际用的安装目录及来源（内网 C:/生产 H: 换机排查用）
        data["mup_dir"] = resolved_mup_dir
        data["mup_dir_source"] = mup_dir_source
    return ImportResult(True, ImportCode.OK, "矩阵计算完成", data=data)


def compute_matrices_multi(spec: MastSpec, files_by_height: dict[float, SourceFiles],
                           work_dir: Path, mup_dir: Optional[str] = None,
                           timeout: int = 600) -> ImportResult:
    """多高度宿主：离线风频逐高度计算与序列化，TI/TISD 走 C# 宿主（G2+G3）。"""
    heights = list(files_by_height.keys())
    issues = spec.validate()
    for h in heights:
        issues += files_by_height[h].validate()
    if issues:
        return ImportResult(False, ImportCode.INPUT, "输入不合法", issues=issues)

    # 同 compute_matrices：C# 宿主目录先定，找不到即 fail-closed。
    has_csharp_work = any(bool(f.ti or f.tisd) for f in files_by_height.values())
    resolved_mup_dir, mup_dir_source = ("", "")
    if has_csharp_work:
        resolved_mup_dir, mup_dir_source = resolve_mup_dir(mup_dir)
        if not resolved_mup_dir or not os.path.isdir(resolved_mup_dir):
            return ImportResult(False, ImportCode.COMPUTE,
                                _mup_dir_problem(mup_dir or "", resolved_mup_dir),
                                data={"mup_dir": resolved_mup_dir,
                                      "mup_dir_source": mup_dir_source})

    work_dir.mkdir(parents=True, exist_ok=True)
    out_dir = work_dir / "artifacts"
    out_dir.mkdir(parents=True, exist_ok=True)

    blobs_by_height: dict[float, MatrixBlobs] = {}
    blobs_meta: dict[float, dict] = {}
    warnings: list[str] = []
    kv: dict[str, str] = {}

    # 1. 离线风频逐高度计算与序列化
    for i, h in enumerate(heights):
        files = files_by_height[h]
        blobs = MatrixBlobs()
        if files.tim:
            try:
                raw_tim = Path(files.tim).read_bytes()
                records = parse_tim(raw_tim)
                blobs.tim_count = len(records)
                kv["TIM_COUNT_%d" % i] = str(len(records))

                speeds, directions = extract_wind_series(records)
                res = compute_frequency(speeds, directions)
                if res.over_bin_count:
                    cap_msg = (
                        "freq@%g: %d 个样本风速超过 %g m/s 输出上限，其行以原始计数输出（MUP IL 已证实；>上限金样未覆盖）"
                        % (h, res.over_bin_count, res.speed_max_bin)
                    )
                    blobs.warnings.append(cap_msg)
                    warnings.append(cap_msg)

                ser_tmp_dir = work_dir / ("_freq_ser_%d" % i)
                ser_tmp_dir.mkdir(parents=True, exist_ok=True)
                dest_freq = out_dir / ("freq_%d.bin" % i)
                dest_pct = out_dir / ("pct_%d.bin" % i)
                try:
                    f_tmp, p_tmp = serialize_offline_frequency(res, ser_tmp_dir, locale_lcid=30724)
                    dest_freq.write_bytes(f_tmp.read_bytes())
                    dest_pct.write_bytes(p_tmp.read_bytes())
                finally:
                    shutil.rmtree(ser_tmp_dir, ignore_errors=True)

                blobs.freq = dest_freq.read_bytes()
                blobs.percentages = dest_pct.read_bytes()
                kv["FREQ_STATUS_%d" % i] = "OK"
                kv["FREQ_LEN_%d" % i] = str(len(blobs.freq))
                kv["PCT_LEN_%d" % i] = str(len(blobs.percentages))
            except (ConvertError, FreqOfflineError, ValueError, OSError, RuntimeError) as exc:
                err_msg = str(exc)
                kv["FREQ_STATUS_%d" % i] = "FAIL"
                kv["FREQ_ERROR_%d" % i] = err_msg
                blobs.warnings.append("freq@%g: %s" % (h, err_msg))
                warnings.append("freq@%g: %s" % (h, err_msg))
        else:
            blobs.tim_count = 0
            blobs.warnings.append("freq@%g: unavailable" % h)
            warnings.append("freq@%g: unavailable" % h)

        blobs_by_height[h] = blobs

    # 2. C# 宿主（仅处理 TI / TISD）
    if has_csharp_work:
        ps1 = work_dir / "mup_weather_compute_multi.ps1"
        ps1.write_text(PS_SCRIPT_MULTI, encoding="utf-8")

        env = os.environ.copy()
        env.update({
            "MUP_DIR": resolved_mup_dir,
            "WORK_DIR": str(work_dir),
            "OUT_DIR": str(out_dir),
            "MAST_NAME": spec.name,
            "ELEV": str(spec.elevation),
            "MAST_HEIGHTS": ";".join("%g" % h for h in heights),
        })
        for i, h in enumerate(heights):
            files = files_by_height[h]
            env["IN_TI_%d" % i] = str(files.ti or "")
            env["IN_TISD_%d" % i] = str(files.tisd or "")

        command = ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(ps1)]
        try:
            proc = subprocess.run(
                command, capture_output=True, timeout=timeout, env=env,
                # GUI（pythonw）下不弹控制台窗口，否则全链每一步都会闪黑框
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except (OSError, subprocess.TimeoutExpired) as exc:
            return ImportResult(False, ImportCode.COMPUTE, f"C# 宿主执行失败: {exc}")

        host_kv = _parse_kv(out_dir / "result.txt")
        if host_kv.get("STATUS") != "OK":
            return ImportResult(
                False, ImportCode.COMPUTE,
                host_kv.get("ERROR") or "C# 宿主未返回 STATUS=OK",
                data={"returncode": proc.returncode, "stdout": proc.stdout.decode("utf-8", "replace")[-2000:]},
            )

        for k, v in host_kv.items():
            if k not in kv:
                kv[k] = v
        kv["STATUS"] = "OK"

        for i, h in enumerate(heights):
            blobs = blobs_by_height[h]
            for key, name in (("turb_%d.bin" % i, "turb"), ("tisd_%d.bin" % i, "tisd")):
                p = out_dir / key
                if p.is_file() and p.stat().st_size > 0:
                    setattr(blobs, name, p.read_bytes())
            if host_kv.get("TURB_STATUS_%d" % i) == "FAIL":
                msg = host_kv.get("TURB_ERROR_%d" % i) or "failed"
                blobs.warnings.append("turb@%g: %s" % (h, msg))
                warnings.append("turb@%g: %s" % (h, msg))
            if host_kv.get("TISD_STATUS_%d" % i) == "FAIL":
                msg = host_kv.get("TISD_ERROR_%d" % i) or "failed"
                blobs.warnings.append("tisd@%g: %s" % (h, msg))
                warnings.append("tisd@%g: %s" % (h, msg))
    else:
        kv["STATUS"] = "OK"

    # 3. 产物与 result.txt 固化
    res_lines = [f"{k}={v}" for k, v in sorted(kv.items())]
    (out_dir / "result.txt").write_text("\n".join(res_lines) + "\n", encoding="utf-8")

    for h in heights:
        blobs_meta[h] = blobs_by_height[h].to_meta()

    data = {"blobs_by_height": blobs_meta, "blob_objects": blobs_by_height, "heights": heights}
    data["artifacts"] = str(out_dir)
    data["kv"] = {k: v for k, v in kv.items()
                  if "_STATUS" in k or k.startswith("TIM_COUNT")}
    data["warnings"] = warnings
    if has_csharp_work:
        data["mup_dir"] = resolved_mup_dir
        data["mup_dir_source"] = mup_dir_source
    return ImportResult(True, ImportCode.OK, "矩阵计算完成（%d 个高度）" % len(heights), data=data)


# --- 计划与写入 -------------------------------------------------------------
@dataclass
class WritePlan:
    spec: MastSpec
    climatology_id: str
    height_id: str
    stability_id: str
    freq_id: str
    turb_id: str
    tisd_id: str
    ts_id: str
    file_id: str
    blobs: MatrixBlobs
    tim_path: Optional[Path]
    tim_bytes: Optional[bytes]
    owner_id: str
    period_begin: datetime
    period_end: datetime
    sql: str = ""
    rollback_sql: str = ""
    vault_rel_path: str = ""

    def to_dict(self) -> dict:
        return {
            "climatology_id": self.climatology_id,
            "height_id": self.height_id,
            "stability_id": self.stability_id,
            "freq_id": self.freq_id,
            "turb_id": self.turb_id,
            "tisd_id": self.tisd_id,
            "ts_id": self.ts_id,
            "file_id": self.file_id,
            "owner_id": self.owner_id,
            "vault_rel_path": self.vault_rel_path,
            "matrices": self.blobs.to_meta(),
        }


def _parse_tim_span(tim_path: Path) -> tuple[datetime, datetime]:
    """从 MUP 内部 .tim 解析首末时间（ticks -> datetime）。

    用 mup_tim_convert.parse_tim 的权威解析（BinaryWriter 7-bit 长度前缀）：
    旧的正则 ``[^0-9]*(\\d+);`` 在「长度前缀字节恰好落在 '0'..'9'」（记录长
    49..57 字符，多通道时完全可能）时会把前缀数字并进 ticks，得到 1.x 倍的错值。
    """
    import mup_tim_convert
    try:
        records = mup_tim_convert.parse_tim(Path(tim_path).read_bytes())
    except mup_tim_convert.ConvertError as exc:
        raise ValueError("tim 解析失败: %s" % exc.message) from exc
    if not records:
        raise ValueError("tim 中没有可解析的时间戳")
    from datetime import timedelta
    epoch = datetime(1, 1, 1)
    first = epoch + timedelta(microseconds=records[0][0] // 10)
    last = epoch + timedelta(microseconds=records[-1][0] // 10)
    return first, last


OWNER_LOGIN_ENV = "MUP_OWNER_LOGIN"


def _pick_owner(db: str, explicit: Optional[str],
                login: Optional[str] = None) -> tuple[Optional[str], str]:
    """确定 OwnerId/CreatorId：显式 Id > 登录名（参数或 ``MUP_OWNER_LOGIN``）> 唯一账号。

    旧行为是 ``TOP 1 MUPUserObject ORDER BY Id``——多账号库里会落成最早那个账号，
    操作员登录 MUP 后看不到自己产出的工程（内网 2026-11-27 实测：Owner 不是
    20251080）。有多个账号又没给登录名时不再猜：fail-closed 并列出账号名。
    """
    if explicit:
        return str(explicit), ""
    login = str(login if login is not None
                else os.environ.get(OWNER_LOGIN_ENV) or "").strip()
    try:
        if login:
            rows = _query_rows(
                db, "SELECT TOP 1 Id FROM dbo.Identities "
                    "WHERE Discriminator='MUPUserObject' "
                    f"AND Login={_sql_literal(login)};")
            if rows and rows[0]:
                return rows[0][0], ""
            return None, ("库内没有 Login={!r} 的 MUP 账号（来源：--owner-login / "
                          "{} / 连接配置）".format(login, OWNER_LOGIN_ENV))
        rows = _query_rows(
            db, "SELECT Id, Login FROM dbo.Identities "
                "WHERE Discriminator='MUPUserObject' ORDER BY Id;")
    except Exception as exc:  # noqa: BLE001 —— 读库失败按「判不了」返回原因
        return None, str(exc)
    if not rows:
        return None, "no MUPUserObject in Identities"
    if len(rows) == 1 and rows[0]:
        return rows[0][0], ""
    names = "、".join(str(row[1]) for row in rows[:8]
                      if len(row) > 1 and row[1]) or "?"
    return None, ("库内有 {} 个 MUP 账号（{}…），无法自动确定 OwnerId；请用 "
                  "--owner-login 指定登录名，或设环境变量 {}".format(
                      len(rows), names, OWNER_LOGIN_ENV))


def owner_login_for(db: str, owner_id: Optional[str]) -> str:
    """只读：OwnerId → 登录名（预检展示/归属比对用）；查不到返回空串，不抛异常。

    归属是「谁能在 GUI 里看见私有对象」的唯一判据；预检必须能把既有对象的归属
    摊给操作员看，不能只报一个 GUID。
    """
    text = str(owner_id or "").strip()
    if not text:
        return ""
    try:
        rows = _query_rows(
            db, "SELECT TOP 1 Login FROM dbo.Identities "
                f"WHERE Discriminator='MUPUserObject' AND Id={_sql_literal(text)};")
    except Exception:  # noqa: BLE001 —— 归属展示是只读参考，读不到只返回空
        return ""
    return str(rows[0][0]).strip() if rows and rows[0] else ""


def probe_existing_target(db: str, name: str) -> dict:
    """只读：同名气象对象的存在性/归属/高度层是否齐全（链级 skip 的唯一判据）。

    气象写者没有「删除重建」路径：replace 对气象只能按 skip（沿用+接管归属）处理，
    `replace_ok` 恒为 False，由调用方明确告知操作员。
    """
    out: dict = {"kind": "weather", "name": str(name or ""), "checked": False,
                 "exists": False, "duplicate": False, "id": "",
                 "owner_id": "", "owner_login": "", "access_level": -1,
                 "height_count": 0, "skip_ok": False, "replace_ok": False,
                 "reason": ""}
    try:
        rows = _query_rows(
            db, "SELECT TOP 2 c.Id, ISNULL(c.OwnerId,''), ISNULL(c.AccessLevel,-1), "
            "(SELECT COUNT(*) FROM dbo.ClimatologyHeights h "
            " WHERE h.Climatology_Id=c.Id) "
            f"FROM dbo.Climatologies c WHERE c.Name={_sql_text(out['name'])} ORDER BY c.Id;")
    except Exception as exc:  # noqa: BLE001 —— 读不到由调用方 fail-closed
        out["reason"] = "读取同名气象对象失败: {}".format(exc)
        return out
    out["checked"] = True
    if not rows:
        return out
    out["exists"] = True
    if len(rows) > 1:
        out["duplicate"] = True
        out["reason"] = "同名气象对象不唯一（至少 2 行），无法确定沿用哪一条"
        return out
    r = rows[0]
    if len(r) < 4:
        out["exists"] = False
        out["checked"] = False
        out["reason"] = "同名气象对象查询列形状不符（期望 4 列，得到 {}）".format(len(r))
        return out
    out.update({"id": r[0], "owner_id": r[1],
                "owner_login": owner_login_for(db, r[1]),
                "access_level": int(r[2] or -1),
                "height_count": int(r[3] or 0)})
    if out["height_count"] <= 0:
        out["reason"] = "既有气象对象没有 ClimatologyHeights 层，不能直接沿用"
        return out
    out["skip_ok"] = True
    return out


def build_plan(spec: MastSpec, files: SourceFiles, blobs: MatrixBlobs, db: str,
               owner_id: Optional[str] = None,
               login: Optional[str] = None) -> ImportResult:
    issues = spec.validate()
    if issues:
        return ImportResult(False, ImportCode.INPUT, "输入不合法", issues=issues)
    if not blobs.turb and not blobs.tisd and not blobs.freq:
        return ImportResult(False, ImportCode.COMPUTE, "没有任何矩阵可写")

    try:
        exists = _query_rows(db, f"SELECT TOP 1 Id FROM dbo.Climatologies WHERE Name={_sql_text(spec.name)};")
    except Exception as exc:
        return ImportResult(False, ImportCode.DB_GUARD, f"无法读取目标库: {exc}")
    if exists:
        return ImportResult(False, ImportCode.CONFLICT, f"同名气象对象已存在: {spec.name}")

    resolved_owner, owner_err = _pick_owner(db, owner_id or spec.owner_id, login=login or spec.owner_login)
    if not resolved_owner:
        return ImportResult(False, ImportCode.DB_GUARD, "无法确定 OwnerId: " + (owner_err or "unknown"))

    if files.tim:
        try:
            begin, end = _parse_tim_span(Path(files.tim))
        except Exception as exc:
            return ImportResult(False, ImportCode.INPUT, f"tim 时间解析失败: {exc}")
        tim_bytes = Path(files.tim).read_bytes()
    else:
        begin = datetime(1900, 1, 1)
        end = datetime(1900, 1, 1)
        tim_bytes = None

    cid = str(uuid.uuid4())
    hid = str(uuid.uuid4())
    sid = str(uuid.uuid4())
    fid = str(uuid.uuid4())
    tid = str(uuid.uuid4())
    tsd = str(uuid.uuid4())
    tsid = str(uuid.uuid4())
    fileid = str(uuid.uuid4())
    rel = f"DATAFILES\\TIMESERIES\\{tsid}.tim" if tim_bytes is not None else ""

    stmts: list[str] = []
    stmts.append(
        "INSERT INTO dbo.Climatologies (Id,Name,Summary_Description,Summary_Latitude,Summary_Longitude,"
        "Summary_MeasurementPeriodBeginning,Summary_MeasurementPeriodEnd,GroundElevation,Discriminator,"
        "CreationDate,ModificationDate,CreatorId,OwnerId,AccessLevel) VALUES ("
        # 内层用单引号：双引号 f-string 里再套双引号是 PEP 701（Python 3.12+）才允许的，
        # 而启动器固定跑 py -3.11（见「启动WT自动化总控台.bat」的 HEADLESS_ARGS=-3.11），
        # 3.11 会报 "f-string: unmatched '('" 并让整个模块 import 失败。
        f"{_sql_literal(cid)},{_sql_text(spec.name)},{_sql_text(spec.description or '')},"
        f"{float(spec.latitude)},{float(spec.longitude)},{_sql_datetime(begin)},{_sql_datetime(end)},"
        f"{float(spec.elevation)},{_sql_literal(DISC_CLIMATOLOGY)},SYSDATETIME(),SYSDATETIME(),"
        f"{_sql_literal(resolved_owner)},{_sql_literal(resolved_owner)},{int(spec.access_level)});"
    )
    stmts.append(
        "INSERT INTO dbo.ClimatologyHeights (Id,Meter,UseCorrectedTimeSeries,Climatology_Id,Discriminator) VALUES ("
        f"{_sql_literal(hid)},{float(spec.height)},0,{_sql_literal(cid)},{_sql_literal(DISC_HEIGHT)});"
    )
    if blobs.freq:
        stmts.append(
            "INSERT INTO dbo.ClimatologyStabilities (Id,Stability,FrequencyPercentage,ClimatologyHeight_Id) VALUES ("
            f"{_sql_literal(sid)},-1,100.0,{_sql_literal(hid)});"
        )
        stmts.append(
            "INSERT INTO dbo.ClimatologyFrequenciesContainers (Id,WindSpeedFactor,DirectionOffset,"
            "PersistedTabFileHeader,PersistedOccurrencyMatrix,ClimatologyStability_Id,"
            "PersistedPercentagesOfWindFrequencyPerDirection) VALUES ("
            f"{_sql_literal(fid)},1.0,0.0,NULL,{_sql_hex(blobs.freq)},{_sql_literal(sid)},"
            f"{_sql_hex(blobs.percentages or b'')});"
        )
    if blobs.turb:
        stmts.append(
            "INSERT INTO dbo.ClimatologyTurbulences (Id,CreatedFromTimeSeries,PersistedTurbulenceMatrix,"
            "PersistedTurbulenceVector,ClimatologyHeight_Id) VALUES ("
            f"{_sql_literal(tid)},0,{_sql_hex(blobs.turb)},NULL,{_sql_literal(hid)});"
        )
    if blobs.tisd:
        stmts.append(
            "INSERT INTO dbo.ClimatologyTurbulenceStandardDeviations (Id,CreatedFromTimeSeries,"
            "PersistedTurbulenceStandardDeviationMatrix,ClimatologyHeight_Id) VALUES ("
            f"{_sql_literal(tsd)},0,{_sql_hex(blobs.tisd)},{_sql_literal(hid)});"
        )
    if tim_bytes is not None:
        stmts.append(
            "INSERT INTO dbo.ClimatologyTimeSeries (Id,ClimatologyHeight_CorrectedTimeSeries_Id,"
            f"ClimatologyHeight_TimeSeries_Id) VALUES ({_sql_literal(tsid)},NULL,{_sql_literal(hid)});"
        )
        # DisplayName 对齐金样口径：GUI 落库的时序文件 DisplayName 与 Path 同名，
        # 都是 <TimeSeries Id>.tim（生产金样 C1831/testMESO 实测，2026-11-05 报告 §2.2）；
        # 旧实现写原始文件名，属 G4 修正。
        stmts.append(
            "INSERT INTO dbo.Files (Id,Path,RemoteStatus,Hash,Size,OfflineTimeStampStr,TimeStampStr,"
            "WktProjection,IsFromPostCFD,Discriminator,CustomLocation_Id,ParentFile_Id,DisplayName,"
            "ClimatologyTimeSeries_Id) VALUES ("
            f"{_sql_literal(fileid)},{_sql_literal(rel)},0,{_sql_hex(_md5_bytes(tim_bytes))},"
            f"{len(tim_bytes)},NULL,NULL,NULL,NULL,{_sql_literal(DISC_TIMESERIES_FILE)},NULL,NULL,"
            f"{_sql_text(f'{tsid}.tim')},{_sql_literal(tsid)});"
        )

    sql = "SET NOCOUNT ON; SET XACT_ABORT ON; BEGIN TRANSACTION;\n" + "\n".join(stmts) + "\nCOMMIT;\n"
    rollback = (
        "SET NOCOUNT ON; SET XACT_ABORT ON; BEGIN TRANSACTION;\n"
        f"DELETE FROM dbo.Files WHERE Id={_sql_literal(fileid)};\n"
        f"DELETE FROM dbo.ClimatologyTimeSeries WHERE Id={_sql_literal(tsid)};\n"
        f"DELETE FROM dbo.ClimatologyTurbulenceStandardDeviations WHERE Id={_sql_literal(tsd)};\n"
        f"DELETE FROM dbo.ClimatologyTurbulences WHERE Id={_sql_literal(tid)};\n"
        f"DELETE FROM dbo.ClimatologyFrequenciesContainers WHERE Id={_sql_literal(fid)};\n"
        f"DELETE FROM dbo.ClimatologyStabilities WHERE Id={_sql_literal(sid)};\n"
        f"DELETE FROM dbo.ClimatologyHeights WHERE Id={_sql_literal(hid)};\n"
        f"DELETE FROM dbo.Climatologies WHERE Id={_sql_literal(cid)};\nCOMMIT;\n"
    )

    plan = WritePlan(spec, cid, hid, sid, fid, tid, tsd, tsid, fileid, blobs,
                     Path(files.tim) if files.tim else None, tim_bytes, resolved_owner,
                     begin, end, sql, rollback, rel)
    return ImportResult(True, ImportCode.OK, "写入计划已生成",
                        data={"plan": plan.to_dict(), "plan_obj": plan})


# --- 多高度计划（G2）---------------------------------------------------------
@dataclass
class HeightPlan:
    """一个高度层的子树计划：Heights 1 行 + 该层 Stabilities/Freq/Turb/TISD/TimeSeries/Files。"""
    height: float
    height_id: str
    stability_id: str
    freq_id: str
    turb_id: str
    tisd_id: str
    ts_id: str
    file_id: str
    blobs: MatrixBlobs
    tim_path: Optional[Path]
    tim_bytes: Optional[bytes]
    vault_rel_path: str
    period_begin: datetime
    period_end: datetime

    def to_dict(self) -> dict:
        return {
            "height": self.height,
            "height_id": self.height_id,
            "stability_id": self.stability_id,
            "freq_id": self.freq_id,
            "turb_id": self.turb_id,
            "tisd_id": self.tisd_id,
            "ts_id": self.ts_id,
            "file_id": self.file_id,
            "vault_rel_path": self.vault_rel_path,
            "matrices": self.blobs.to_meta(),
        }


@dataclass
class MultiWritePlan:
    spec: MastSpec
    climatology_id: str
    owner_id: str
    height_plans: list[HeightPlan]
    period_begin: datetime
    period_end: datetime
    sql: str = ""
    rollback_sql: str = ""

    def to_dict(self) -> dict:
        return {
            "climatology_id": self.climatology_id,
            "owner_id": self.owner_id,
            "heights": [hp.to_dict() for hp in self.height_plans],
            # CLI 兼容键：多高度没有单一 vault_rel_path，给首层的
            "vault_rel_path": self.height_plans[0].vault_rel_path if self.height_plans else "",
        }


def build_plan_multi(spec: MastSpec, files_by_height: dict[float, SourceFiles],
                     blobs_by_height: dict[float, MatrixBlobs], db: str,
                     owner_id: Optional[str] = None,
                     login: Optional[str] = None) -> ImportResult:
    """多高度写入计划：1 行 Climatologies + 每高度一整套子树（G2）。

    单层形状与 build_plan 逐字节一致（相同列序与字面量），便于对账；区别只有
    Heights/子树按层重复、period 取各层 .tim 首末的并集、Files.DisplayName 用
    金样口径 ``<TimeSeries Id>.tim``。CreatedFromTimeSeries 恒 0：本写者的
    Turb/TISD 矩阵只来自 TI/TISD 统计文件导入（从时序统计的场景在 GUI 走
    「从时间序列计算」并落 1，金样 testMESO 实测；写者没有那条来源）。
    """
    issues = spec.validate()
    if issues:
        return ImportResult(False, ImportCode.INPUT, "输入不合法", issues=issues)
    if not any(b.turb or b.tisd or b.freq for b in blobs_by_height.values()) and \
            not any(f.tim for f in files_by_height.values()):
        return ImportResult(False, ImportCode.COMPUTE, "没有任何矩阵或时序可写")
    for h in spec.heights:
        if h not in blobs_by_height or h not in files_by_height:
            return ImportResult(False, ImportCode.INPUT,
                                "高度 %g 缺少矩阵或输入文件（fail-closed，不静默丢层）" % h)

    try:
        exists = _query_rows(db, f"SELECT TOP 1 Id FROM dbo.Climatologies WHERE Name={_sql_text(spec.name)};")
    except Exception as exc:
        return ImportResult(False, ImportCode.DB_GUARD, f"无法读取目标库: {exc}")
    if exists:
        return ImportResult(False, ImportCode.CONFLICT, f"同名气象对象已存在: {spec.name}")

    resolved_owner, owner_err = _pick_owner(db, owner_id or spec.owner_id, login=login or spec.owner_login)
    if not resolved_owner:
        return ImportResult(False, ImportCode.DB_GUARD, "无法确定 OwnerId: " + (owner_err or "unknown"))

    cid = str(uuid.uuid4())
    begin = end = None
    height_plans: list[HeightPlan] = []
    for h in spec.heights:
        files = files_by_height[h]
        blobs = blobs_by_height[h]
        hid, sid, fid, tid, tsd, tsid, fileid = (str(uuid.uuid4()) for _ in range(7))
        if files.tim:
            try:
                h_begin, h_end = _parse_tim_span(Path(files.tim))
            except Exception as exc:
                return ImportResult(False, ImportCode.INPUT,
                                    f"高度 %g 的 tim 时间解析失败: {exc}" % h)
            tim_bytes = Path(files.tim).read_bytes()
        else:
            h_begin = h_end = datetime(1900, 1, 1)
            tim_bytes = None
        if tim_bytes is not None:
            # 只有带时序的层参与 period 并集（1900 只是「无数据」哨兵，不是真实期间）
            begin = h_begin if begin is None else min(begin, h_begin)
            end = h_end if end is None else max(end, h_end)
        rel = f"DATAFILES\\TIMESERIES\\{tsid}.tim" if tim_bytes is not None else ""
        height_plans.append(HeightPlan(h, hid, sid, fid, tid, tsd, tsid, fileid,
                                       blobs, Path(files.tim) if files.tim else None,
                                       tim_bytes, rel, h_begin, h_end))

    stmts: list[str] = []
    stmts.append(
        "INSERT INTO dbo.Climatologies (Id,Name,Summary_Description,Summary_Latitude,Summary_Longitude,"
        "Summary_MeasurementPeriodBeginning,Summary_MeasurementPeriodEnd,GroundElevation,Discriminator,"
        "CreationDate,ModificationDate,CreatorId,OwnerId,AccessLevel) VALUES ("
        # 内层用单引号：双引号 f-string 里再套双引号是 PEP 701（Python 3.12+）才允许的，
        # 而启动器固定跑 py -3.11（见「启动WT自动化总控台.bat」的 HEADLESS_ARGS=-3.11），
        # 3.11 会报 "f-string: unmatched '('" 并让整个模块 import 失败。
        f"{_sql_literal(cid)},{_sql_text(spec.name)},{_sql_text(spec.description or '')},"
        f"{float(spec.latitude)},{float(spec.longitude)},{_sql_datetime(begin or datetime(1900, 1, 1))},"
        f"{_sql_datetime(end or datetime(1900, 1, 1))},"
        f"{float(spec.elevation)},{_sql_literal(DISC_CLIMATOLOGY)},SYSDATETIME(),SYSDATETIME(),"
        f"{_sql_literal(resolved_owner)},{_sql_literal(resolved_owner)},{int(spec.access_level)});"
    )
    for hp in height_plans:
        stmts.append(
            "INSERT INTO dbo.ClimatologyHeights (Id,Meter,UseCorrectedTimeSeries,Climatology_Id,Discriminator) VALUES ("
            f"{_sql_literal(hp.height_id)},{float(hp.height)},0,{_sql_literal(cid)},{_sql_literal(DISC_HEIGHT)});"
        )
    for hp in height_plans:
        stmts.extend(_height_subtree_statements(cid, hp))
    sql = "SET NOCOUNT ON; SET XACT_ABORT ON; BEGIN TRANSACTION;\n" + "\n".join(stmts) + "\nCOMMIT;\n"

    rollbacks: list[str] = []
    for hp in reversed(height_plans):
        lines: list[str] = []
        if hp.tim_bytes is not None:
            lines.append(f"DELETE FROM dbo.Files WHERE Id={_sql_literal(hp.file_id)};")
            lines.append(f"DELETE FROM dbo.ClimatologyTimeSeries WHERE Id={_sql_literal(hp.ts_id)};")
        if hp.blobs.tisd:
            lines.append(f"DELETE FROM dbo.ClimatologyTurbulenceStandardDeviations WHERE Id={_sql_literal(hp.tisd_id)};")
        if hp.blobs.turb:
            lines.append(f"DELETE FROM dbo.ClimatologyTurbulences WHERE Id={_sql_literal(hp.turb_id)};")
        if hp.blobs.freq:
            lines.append(f"DELETE FROM dbo.ClimatologyFrequenciesContainers WHERE Id={_sql_literal(hp.freq_id)};")
            lines.append(f"DELETE FROM dbo.ClimatologyStabilities WHERE Id={_sql_literal(hp.stability_id)};")
        lines.append(f"DELETE FROM dbo.ClimatologyHeights WHERE Id={_sql_literal(hp.height_id)};")
        rollbacks.append("\n".join(lines))
    rollback = ("SET NOCOUNT ON; SET XACT_ABORT ON; BEGIN TRANSACTION;\n"
                + "\n".join(rollbacks)
                + f"\nDELETE FROM dbo.Climatologies WHERE Id={_sql_literal(cid)};\nCOMMIT;\n")

    plan = MultiWritePlan(spec, cid, resolved_owner, height_plans, begin, end, sql, rollback)
    return ImportResult(True, ImportCode.OK, "多高度写入计划已生成",
                        data={"plan": plan.to_dict(), "plan_obj": plan})


def _height_subtree_statements(cid: str, hp: HeightPlan) -> list[str]:
    """一个高度层的统计/时序/文件 INSERT（列序与 build_plan 逐字节一致）。"""
    blobs = hp.blobs
    lit = _sql_literal
    stmts: list[str] = []
    if blobs.freq:
        stmts.append(
            "INSERT INTO dbo.ClimatologyStabilities (Id,Stability,FrequencyPercentage,ClimatologyHeight_Id) VALUES ("
            f"{lit(hp.stability_id)},-1,100.0,{lit(hp.height_id)});"
        )
        stmts.append(
            "INSERT INTO dbo.ClimatologyFrequenciesContainers (Id,WindSpeedFactor,DirectionOffset,"
            "PersistedTabFileHeader,PersistedOccurrencyMatrix,ClimatologyStability_Id,"
            "PersistedPercentagesOfWindFrequencyPerDirection) VALUES ("
            f"{lit(hp.freq_id)},1.0,0.0,NULL,{_sql_hex(blobs.freq)},{lit(hp.stability_id)},"
            f"{_sql_hex(blobs.percentages or b'')});"
        )
    if blobs.turb:
        # CreatedFromTimeSeries=0：矩阵来自 TI 统计文件导入（来源依据见 build_plan_multi 头注）
        stmts.append(
            "INSERT INTO dbo.ClimatologyTurbulences (Id,CreatedFromTimeSeries,PersistedTurbulenceMatrix,"
            "PersistedTurbulenceVector,ClimatologyHeight_Id) VALUES ("
            f"{lit(hp.turb_id)},0,{_sql_hex(blobs.turb)},NULL,{lit(hp.height_id)});"
        )
    if blobs.tisd:
        stmts.append(
            "INSERT INTO dbo.ClimatologyTurbulenceStandardDeviations (Id,CreatedFromTimeSeries,"
            "PersistedTurbulenceStandardDeviationMatrix,ClimatologyHeight_Id) VALUES ("
            f"{lit(hp.tisd_id)},0,{_sql_hex(blobs.tisd)},{lit(hp.height_id)});"
        )
    if hp.tim_bytes is not None:
        stmts.append(
            "INSERT INTO dbo.ClimatologyTimeSeries (Id,ClimatologyHeight_CorrectedTimeSeries_Id,"
            f"ClimatologyHeight_TimeSeries_Id) VALUES ({lit(hp.ts_id)},NULL,{lit(hp.height_id)});"
        )
        stmts.append(
            "INSERT INTO dbo.Files (Id,Path,RemoteStatus,Hash,Size,OfflineTimeStampStr,TimeStampStr,"
            "WktProjection,IsFromPostCFD,Discriminator,CustomLocation_Id,ParentFile_Id,DisplayName,"
            "ClimatologyTimeSeries_Id) VALUES ("
            f"{lit(hp.file_id)},{lit(hp.vault_rel_path)},0,{_sql_hex(_md5_bytes(hp.tim_bytes))},"
            f"{len(hp.tim_bytes)},NULL,NULL,NULL,NULL,{_sql_literal(DISC_TIMESERIES_FILE)},NULL,NULL,"
            f"{_sql_text(f'{hp.ts_id}.tim')},{lit(hp.ts_id)});"
        )
    return stmts


def _as_vault_backend(vault):
    """把 Path/str/已建后端统一成写后端（只读校验用；不要求本地目录存在）。"""
    if vault is None:
        return None
    if isinstance(vault, (mvw.LocalVault, mvw.FtpVaultBackend)):
        return vault
    return mvw.build(vault, require_dir=False)


def _verify(db: str, plan: WritePlan, vault_root: Optional[Path] = None) -> ImportResult:
    # 写后校验：不只验计数，还要验「子表行真的插进去了」与 vault 物理文件（存在/大小/MD5）。
    lit = _sql_literal
    has_ts = plan.tim_bytes is not None
    want_counts = [
        (1, "climatology", f"SELECT COUNT(*) FROM dbo.Climatologies WHERE Id={lit(plan.climatology_id)}"),
        (1, "height", f"SELECT COUNT(*) FROM dbo.ClimatologyHeights WHERE Id={lit(plan.height_id)}"),
        (1 if plan.blobs.turb else 0, "turbulence",
         f"SELECT COUNT(*) FROM dbo.ClimatologyTurbulences WHERE Id={lit(plan.turb_id)}"),
        (1 if plan.blobs.tisd else 0, "turbulence_std",
         f"SELECT COUNT(*) FROM dbo.ClimatologyTurbulenceStandardDeviations WHERE Id={lit(plan.tisd_id)}"),
        (1 if plan.blobs.freq else 0, "stability",
         f"SELECT COUNT(*) FROM dbo.ClimatologyStabilities WHERE Id={lit(plan.stability_id)}"),
        (1 if plan.blobs.freq else 0, "freq_container",
         f"SELECT COUNT(*) FROM dbo.ClimatologyFrequenciesContainers WHERE Id={lit(plan.freq_id)}"),
        (1 if has_ts else 0, "timeseries",
         f"SELECT COUNT(*) FROM dbo.ClimatologyTimeSeries WHERE Id={lit(plan.ts_id)}"),
        (1 if has_ts else 0, "files",
         f"SELECT COUNT(*) FROM dbo.Files WHERE Id={lit(plan.file_id)} AND ClimatologyTimeSeries_Id={lit(plan.ts_id)}"),
    ]
    selects = ",".join("(" + sql + ")" for _, _, sql in want_counts)
    selects += (
        ",ISNULL((SELECT DATALENGTH(PersistedTurbulenceMatrix) FROM dbo.ClimatologyTurbulences"
        f" WHERE Id={lit(plan.turb_id)}),0)"
        ",ISNULL((SELECT DATALENGTH(PersistedTurbulenceStandardDeviationMatrix)"
        f" FROM dbo.ClimatologyTurbulenceStandardDeviations WHERE Id={lit(plan.tisd_id)}),0)"
        ",ISNULL((SELECT DATALENGTH(PersistedOccurrencyMatrix) FROM dbo.ClimatologyFrequenciesContainers"
        f" WHERE Id={lit(plan.freq_id)}),0)"
    )
    try:
        rows = _query_rows(db, "SELECT " + selects + ";")
    except Exception as exc:
        return ImportResult(False, ImportCode.VERIFY, f"写后校验查询失败: {exc}")
    if not rows:
        return ImportResult(False, ImportCode.VERIFY, "写后校验无返回")
    try:
        vals = [int(v) for v in rows[0]]
    except ValueError:
        return ImportResult(False, ImportCode.VERIFY, f"写后校验返回值非数值: {rows[0]}")
    names = [name for _, name, _ in want_counts]
    got_map = dict(zip(names, vals[:len(names)]))
    want_map = {name: want for want, name, _ in want_counts}
    got_lens = vals[len(names):]
    want_lens = [len(plan.blobs.turb or b""), len(plan.blobs.tisd or b""), len(plan.blobs.freq or b"")]

    bad = [k for k in names if got_map[k] != want_map[k]]
    if bad:
        return ImportResult(
            False, ImportCode.VERIFY,
            "写后校验行数不一致: " + ", ".join(f"{k} got={got_map[k]} want={want_map[k]}" for k in bad),
            data={"counts": got_map, "expected": want_map},
        )
    if got_lens != want_lens:
        return ImportResult(False, ImportCode.VERIFY,
                            f"矩阵长度不一致: got={got_lens} want={want_lens}",
                            data={"counts": got_map})

    vault_note: dict[str, Any] = {"checked": False}
    if plan.tim_bytes is not None and vault_root is not None:
        vault_note = {"checked": True, "kind": getattr(vault_root, "kind", None),
                      "rel": plan.vault_rel_path}
        try:
            backend = _as_vault_backend(vault_root)
            note = backend.verify(
                plan.vault_rel_path, expect_size=len(plan.tim_bytes),
                expect_md5=_md5_bytes(plan.tim_bytes),
                deep=mvw.verify_bytes_enabled())
        except mvw.VaultError as exc:
            return ImportResult(False, ImportCode.VERIFY,
                                f"vault 文件校验失败: {exc}",
                                data={"counts": got_map, "vault": vault_note})
        vault_note.update(note)

    # 兼容旧调用方：counts 仍按 [climatology, height, turb_len, tisd_len, freq_len] 返回
    legacy = [got_map["climatology"], got_map["height"], got_lens[0], got_lens[1], got_lens[2]]
    return ImportResult(True, ImportCode.OK, "写后校验通过",
                        data={"counts": legacy, "count_map": got_map, "vault": vault_note})


def _verify_multi(db: str, plan: MultiWritePlan,
                  vault_root: Optional[Path] = None) -> ImportResult:
    """多高度写后校验：Climatologies 1 行，每高度 1 行 Heights + 各子表 + vault 物理文件对账。"""
    lit = _sql_literal
    want_counts = [(1, "climatology",
                    f"SELECT COUNT(*) FROM dbo.Climatologies WHERE Id={lit(plan.climatology_id)}")]
    for hp in plan.height_plans:
        tag = "h%g" % hp.height
        has_ts = hp.tim_bytes is not None
        want_counts += [
            (1, tag + ".height", f"SELECT COUNT(*) FROM dbo.ClimatologyHeights WHERE Id={lit(hp.height_id)}"),
            (1 if hp.blobs.turb else 0, tag + ".turbulence",
             f"SELECT COUNT(*) FROM dbo.ClimatologyTurbulences WHERE Id={lit(hp.turb_id)}"),
            (1 if hp.blobs.tisd else 0, tag + ".turbulence_std",
             f"SELECT COUNT(*) FROM dbo.ClimatologyTurbulenceStandardDeviations WHERE Id={lit(hp.tisd_id)}"),
            (1 if hp.blobs.freq else 0, tag + ".stability",
             f"SELECT COUNT(*) FROM dbo.ClimatologyStabilities WHERE Id={lit(hp.stability_id)}"),
            (1 if hp.blobs.freq else 0, tag + ".freq_container",
             f"SELECT COUNT(*) FROM dbo.ClimatologyFrequenciesContainers WHERE Id={lit(hp.freq_id)}"),
            (1 if has_ts else 0, tag + ".timeseries",
             f"SELECT COUNT(*) FROM dbo.ClimatologyTimeSeries WHERE Id={lit(hp.ts_id)}"),
            (1 if has_ts else 0, tag + ".files",
             f"SELECT COUNT(*) FROM dbo.Files WHERE Id={lit(hp.file_id)} "
             f"AND ClimatologyTimeSeries_Id={lit(hp.ts_id)}"),
        ]
    selects = ",".join("(" + sql + ")" for _, _, sql in want_counts)
    for hp in plan.height_plans:
        tag = "h%g" % hp.height
        selects += (
            f",ISNULL((SELECT DATALENGTH(PersistedTurbulenceMatrix) FROM dbo.ClimatologyTurbulences"
            f" WHERE Id={lit(hp.turb_id)}),0)"
            f",ISNULL((SELECT DATALENGTH(PersistedTurbulenceStandardDeviationMatrix)"
            f" FROM dbo.ClimatologyTurbulenceStandardDeviations WHERE Id={lit(hp.tisd_id)}),0)"
            f",ISNULL((SELECT DATALENGTH(PersistedOccurrencyMatrix) FROM dbo.ClimatologyFrequenciesContainers"
            f" WHERE Id={lit(hp.freq_id)}),0)"
        )
    try:
        rows = _query_rows(db, "SELECT " + selects + ";")
    except Exception as exc:
        return ImportResult(False, ImportCode.VERIFY, f"写后校验查询失败: {exc}")
    if not rows:
        return ImportResult(False, ImportCode.VERIFY, "写后校验无返回")
    try:
        vals = [int(v) for v in rows[0]]
    except ValueError:
        return ImportResult(False, ImportCode.VERIFY, f"写后校验返回值非数值: {rows[0]}")
    names = [name for _, name, _ in want_counts]
    got_map = dict(zip(names, vals[:len(names)]))
    want_map = {name: want for want, name, _ in want_counts}
    bad = [k for k in names if got_map[k] != want_map[k]]
    if bad:
        return ImportResult(
            False, ImportCode.VERIFY,
            "写后校验行数不一致: " + ", ".join(f"{k} got={got_map[k]} want={want_map[k]}" for k in bad),
            data={"counts": got_map, "expected": want_map},
        )
    lens = vals[len(names):]
    for hp_i, hp in enumerate(plan.height_plans):
        want_lens = [len(hp.blobs.turb or b""), len(hp.blobs.tisd or b""), len(hp.blobs.freq or b"")]
        got_lens = lens[hp_i * 3:(hp_i + 1) * 3]
        if got_lens != want_lens:
            return ImportResult(False, ImportCode.VERIFY,
                                "高度 %g 矩阵长度不一致: got=%s want=%s"
                                % (hp.height, got_lens, want_lens),
                                data={"counts": got_map})

    vault_notes = []
    for hp in plan.height_plans:
        if hp.tim_bytes is None or vault_root is None:
            continue
        note = {"checked": True, "height": hp.height,
                "kind": getattr(vault_root, "kind", None),
                "rel": hp.vault_rel_path}
        vault_notes.append(note)
        try:
            backend = _as_vault_backend(vault_root)
            detail = backend.verify(
                hp.vault_rel_path, expect_size=len(hp.tim_bytes),
                expect_md5=_md5_bytes(hp.tim_bytes),
                deep=mvw.verify_bytes_enabled())
        except mvw.VaultError as exc:
            return ImportResult(False, ImportCode.VERIFY,
                                "vault 文件校验失败（高度 %g）: %s" % (hp.height, exc),
                                data={"counts": got_map, "vault": vault_notes})
        note.update(detail)
    return ImportResult(True, ImportCode.OK, "多高度写后校验通过",
                        data={"counts": got_map, "vault": vault_notes})


def _journal_path_text(file_journal) -> Optional[str]:
    """结果 payload 里的 journal 路径（没启用 journal 时 None，不编造路径）。"""
    journal = mup_file_journal.as_journal(file_journal) if file_journal is not None else None
    return str(journal.path) if journal is not None else None


def _finalize_journal(file_journal) -> Optional[dict]:
    """成功路径：把 journal 标记 completed（保留审计面，之后不再参与撤销）。

    只在 **CLI 自己派生了 journal** 时调用（见 main）：编排器显式传进来的 journal
    由编排器统一收口——写者抢着标 completed，后续步骤失败时编排器的级联回滚就撤不掉
    前面写好的文件了（那正是 P0-3 要消灭的孤儿）。
    """
    if file_journal is None:
        return None
    journal = mup_file_journal.as_journal(file_journal)
    if journal is None:
        return None
    try:
        journal.mark_completed()
    except (mup_file_journal.FileJournalError, OSError) as exc:
        return {"ok": False, "error": "文件 journal 标记完成失败: %s" % exc,
                "journal": str(journal.path)}
    return {"ok": True, "journal": str(journal.path), "completed": True}


def apply_plan(db: str, plan: WritePlan | MultiWritePlan, vault_root=None,
               allow_prod: bool = False, prod_vault_root: Optional[Path] = None,
               file_journal=None, vault_backend=None) -> ImportResult:
    # 门禁：生产库默认拒绝（大小写归一化，防 muplocaldb 旁路）；副本库必须后缀白名单。
    if is_prod_db(db):
        if not allow_prod:
            return ImportResult(False, ImportCode.DB_GUARD,
                                f"拒绝写生产库 {db}；请用副本库，或显式 --danger-write-prod")
    elif not apply_ok(db):
        return ImportResult(False, ImportCode.DB_GUARD, f"目标库不在允许列表: {db}")

    # 收集要落 Vault 的物理文件（单高度 0/1 个；多高度每层 0/1 个）
    vault_items: list[tuple[str, bytes]] = []
    if isinstance(plan, MultiWritePlan):
        vault_items = [(hp.vault_rel_path, hp.tim_bytes) for hp in plan.height_plans
                       if hp.tim_bytes is not None]
    elif plan.tim_bytes is not None:
        vault_items = [(plan.vault_rel_path, plan.tim_bytes)]

    backend = vault_backend
    own_backend = False
    journal = None
    written: list[str] = []
    if vault_items:
        if backend is None:
            if vault_root is None:
                return ImportResult(
                    False, ImportCode.DB_GUARD,
                    "缺少 vault 根：文件只允许写入显式指定的 vault（本地目录或 ftp:// URI）")
            try:
                backend = mvw.build(vault_root, require_dir=True)
            except mvw.VaultConfigError as exc:
                return ImportResult(False, ImportCode.DB_GUARD, str(exc))
            own_backend = True
        if backend.kind == mvw.KIND_LOCAL:
            # 「副本库不得配对生产 vault」只对本地目录有意义；FTP 是内网唯一 vault，
            # 由生产库门禁与显式授权管（内网 P0 路线 C）。
            if prod_vault_root is None:
                prod_vault_root = _prod_vault_root()
            refused = copy_vault_guard(db, backend.root, prod_vault_root)
            if refused is not None:
                if own_backend:
                    backend.close()
                return refused
        try:
            journal = mup_file_journal.as_journal(file_journal)
        except mup_file_journal.FileJournalError as exc:
            if own_backend:
                backend.close()
            return ImportResult(False, ImportCode.DB_GUARD, f"文件 journal 不可用: {exc}")
    try:
        if vault_items:
            try:
                for rel, payload in vault_items:
                    # P0-3：写盘之前先落 journal（新建/覆盖 + 目标字节 sha256）。校验失败或
                    # 写库失败后 .tim 会成孤儿，被下一次运行当既有产物或冲突。
                    # 备份目录策略归 mup_vault_write（本地=vault 根内；FTP=journal 同目录）。
                    mvw.journaled_write(backend, rel, payload, journal=journal,
                                        owner="weather")
                    written.append(rel)
            except (mvw.VaultError, mup_file_journal.FileJournalError, OSError) as exc:
                cleanup = _rollback_written(written, journal, backend)
                return ImportResult(False, ImportCode.DB_WRITE, f"Vault 写入失败: {exc}",
                                    data={"file_journal": cleanup,
                                          **_file_journal_scope()})
        ok, out, err = _run_sql(db, plan.sql)
        if not ok:
            cleanup = _rollback_written(written, journal if vault_items else None,
                                        backend)
            return ImportResult(False, ImportCode.DB_WRITE, f"写库失败: {err or out}",
                                data={"file_journal": cleanup,
                                      **_file_journal_scope()})
        verify_vault = backend if vault_items else vault_root
        if isinstance(plan, MultiWritePlan):
            verified = _verify_multi(db, plan, verify_vault)
        else:
            verified = _verify(db, plan, verify_vault)
        if not verified.ok:
            # P0-1：写后校验失败。SQL 已提交，先撤库再撤文件；两者结果都必须进 payload。
            db_rollback = _rollback_db(db, plan.rollback_sql)
            cleanup = _rollback_written(written, journal if vault_items else None,
                                        backend)
            data = dict(verified.data or {})
            data["db_rollback"] = db_rollback
            data["file_journal"] = cleanup
            data.update(_file_journal_scope())
            # 兼容 Excel 既有读取：auto_rollback 仍表示 DB 回滚结果。
            data["auto_rollback"] = db_rollback
            failures = []
            if not db_rollback["ok"]:
                failures.append("DB 回滚失败: %s" % (
                    db_rollback.get("stderr") or db_rollback.get("stdout")
                    or db_rollback.get("skipped") or "未知错误"))
            if not cleanup.get("ok"):
                failures.append("文件回滚未完成: %s" % (
                    cleanup.get("error") or cleanup.get("conflicts")
                    or cleanup.get("failed") or "未知错误"))
            message = verified.message
            if failures:
                message = "%s；%s" % (message, "；".join(failures))
            return ImportResult(False, verified.code, message, data=data,
                                issues=verified.issues)
        # 成功路径也要如实说明 journal 的记录面：预览用 freq/pct 中间产物不在其中。
        verified.data = dict(verified.data or {})
        verified.data.update(_file_journal_scope())
        return verified
    finally:
        if own_backend and backend is not None:
            backend.close()


def _file_journal_scope() -> dict:
    """P2-12：journal 只记录 vault 正式 .tim；风频/百分比中间产物如实列为未记录。

    这些 ``out_dir/freq*.bin`` / ``pct*.bin`` 是 run() 早期为构造矩阵落的本机暂存，
    读完即进 blobs，不写 vault，也不该让下一次运行把它们当既有产物；因此不纳入
    journal 的撤销面，但结果里必须说清楚，避免「给了 journal 就以为全部写盘都可撤」。
    """
    return {
        "file_journal_scope": {
            "journaled": ["vault 正式 .tim（写盘前 record_write，失败按 journal 撤销）"],
            "unjournaled_writes": [
                "out_dir/freq*.bin、out_dir/pct*.bin：风频/百分比计算中间产物，"
                "仅本机暂存并读回；不写 vault，不随本次 journal 撤销",
            ],
        },
        "unjournaled_writes": [
            "out_dir/freq*.bin、out_dir/pct*.bin（风频/百分比计算中间产物）",
        ],
    }


def _rollback_db(db: str, rollback_sql: str) -> dict:
    """执行写后失败的回滚 SQL；空 SQL 明确 skipped，不伪装成功。"""
    if not str(rollback_sql or "").strip():
        return {"executed": False, "ok": False, "stdout": "", "stderr": "",
                "skipped": "无 rollback_sql"}
    try:
        ok, out, err = _run_sql(db, rollback_sql)
    except Exception as exc:  # noqa: BLE001 - 回滚失败必须变成结果
        return {"executed": True, "ok": False, "stdout": "", "stderr": str(exc),
                "skipped": ""}
    return {"executed": True, "ok": bool(ok), "stdout": out or "",
            "stderr": err or "", "skipped": ""}


def _rollback_written(written, journal, backend=None) -> dict:
    """撤销本次已写的 vault 文件。有 journal 时走 journal（digest 校验 + 冲突保留）。

    ``written`` 是相对路径（本地/FTP 一致）；没有 journal 时按后端删除，后端也缺
    时按旧行为当本地路径删（兼容旧调用）。
    """
    if journal is not None:
        try:
            return journal.rollback()
        except (mup_file_journal.FileJournalError, OSError) as exc:
            return {"ok": False, "error": "文件 journal 回滚失败: %s" % exc}
    removed, failed = [], []
    for stale in written:
        try:
            if backend is not None:
                backend.delete(stale)
                removed.append(backend.uri_for(stale))
            else:
                path = Path(str(stale))
                path.unlink(missing_ok=True)
                removed.append(str(path))
        except (OSError, mvw.VaultError) as exc:
            failed.append({"path": str(stale), "detail": str(exc)})
    return {"ok": not failed, "removed": removed, "failed": failed}


# --- 自检：矩阵 TSV 与源文件逐格比对 ---------------------------------------
def _read_tsv(path: Path) -> list[tuple[str, str, str]]:
    rows = []
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        parts = line.split("\t")
        if len(parts) == 3:
            rows.append((parts[0], parts[1], parts[2]))
    return rows


def _parse_stat_table(path: Path) -> list[tuple[str, str, str]]:
    """解析 TI/TISD 文本：每行 'bin v0..v15'，返回 (风速, 方位, 数值) 行。

    首行仓数、表头、说明等不足 17 列或含非数值的行一律跳过——**不能**只靠
    「跳过第一行」，否则带表头的导出会把首行真实数据吞掉、把表头当成期望值。
    源表是用户导出的文本，编码不一定是 UTF-8（中文 Windows 下常为 GBK）；
    统一走 mup_text_decode 识别，不静默替换字节（错值会混进自检）。
    """
    try:
        text = mtd.read_text_auto(path)[0]
    except (OSError, mtd.TextDecodeError):
        return []
    rows = []
    for line in (ln.strip() for ln in text.splitlines()):
        if not line:
            continue
        parts = line.replace(",", " ").split()
        if len(parts) < 17:
            continue
        speed, values = parts[0], parts[1:17]
        try:
            float(speed)
            for value in values:
                float(value)
        except ValueError:
            continue  # 列数够但不是数据行（表头/单位说明）
        for k, val in enumerate(values):
            rows.append((speed, f"{k * 22.5:g}", val))
    return rows


# 自检按数值比较，不按文本：源表 "0.4500"/"4.6E-1" 与宿主 ToString 的
# "0.45"/"0.46" 是同一个数；float32 持久化的末位噪声也不算差异。
_STAT_VALUE_ATOL = 1e-9
_STAT_VALUE_RTOL = 1e-6


def _stat_rows_by_key(rows: list[tuple[str, str, str]]):
    """[(风速,方位,数值)] → {(风速,方位): 数值}；含非数值返回 None。"""
    table = {}
    for row in rows:
        if len(row) != 3:
            return None
        try:
            speed = round(float(str(row[0]).strip()), 6)
            direction = round(float(str(row[1]).strip()) % 360.0, 6)
            value = float(str(row[2]).strip())
        except (TypeError, ValueError):
            return None
        table[(speed, direction)] = value
    return table


def _stat_value_close(a: float, b: float) -> bool:
    return abs(a - b) <= max(_STAT_VALUE_ATOL, _STAT_VALUE_RTOL * max(abs(a), abs(b)))


def _compare_stat_rows(got: list[tuple[str, str, str]],
                       want: list[tuple[str, str, str]]) -> tuple[bool, dict]:
    """逐格比较矩阵行与源统计表；返回 (match, detail)。

    以 (风速, 方位) 为键、数值带容差比较：宿主行序、文本格式都不影响判定；
    缺组/多组/数值差异都写进 detail（含首个差异），供回执与链条目直接定位。
    非数值或重复键时退回文本逐格比较（字典会吞掉重复键，不能用于判定）。
    """
    got_by_key = _stat_rows_by_key(got)
    want_by_key = _stat_rows_by_key(want)
    detail = {"rows": len(got), "expected": len(want)}
    if (got_by_key is None or want_by_key is None
            or len(got_by_key) != len(got) or len(want_by_key) != len(want)):
        if got == want:
            return True, detail
        first = next((i for i, (a, b) in enumerate(zip(got, want)) if a != b), None)
        detail.update({"match": False, "first_diff": first,
                       "reason": "存在非数值或重复的风速/方位行，按文本逐格比较不一致"})
        return False, detail

    missing = sorted(k for k in want_by_key if k not in got_by_key)
    extra = sorted(k for k in got_by_key if k not in want_by_key)
    diffs = [(key, got_by_key[key], want_by_key[key])
             for key in sorted(set(got_by_key) & set(want_by_key))
             if not _stat_value_close(got_by_key[key], want_by_key[key])]
    if not missing and not extra and not diffs:
        return True, detail

    if missing:
        detail["missing_count"] = len(missing)
        detail["missing_pairs"] = [{"speed": s, "direction": d} for s, d in missing[:5]]
    if extra:
        detail["extra_count"] = len(extra)
        detail["extra_pairs"] = [{"speed": s, "direction": d} for s, d in extra[:5]]
    if diffs:
        key, got_v, want_v = diffs[0]
        detail["value_diffs"] = len(diffs)
        detail["first_value_diff"] = {"speed": key[0], "direction": key[1],
                                      "got": got_v, "want": want_v}
    detail["match"] = False
    return False, detail


def _self_check_label(check: dict) -> str:
    label = {"turb": "TI 矩阵", "tisd": "TISD 矩阵"}.get(
        check.get("matrix"), str(check.get("matrix") or "矩阵"))
    if check.get("height") is not None:
        label += " @%g m" % check["height"]
    return label


def _self_check_message(checks) -> str:
    """把自检 checks 压成一句可读原因（链/界面只显示 message）。

    以前只有「矩阵自检未通过」，内网拿到后无法判断是格式差异、行序不同、
    缺组还是宿主没产出比对行；这里把首个差异直接点名。
    """
    issues = []
    for check in checks or []:
        if check.get("match"):
            continue
        label = _self_check_label(check)
        if check.get("error") == "rows_tsv_missing":
            issues.append("%s：C# 宿主未产出比对行（TSV 缺失）" % label)
        elif check.get("missing_count") or check.get("extra_count"):
            pair = (check.get("missing_pairs") or check.get("extra_pairs") or [{}])[0]
            where = ""
            if pair:
                where = "（首组 speed=%g dir=%g）" % (
                    pair.get("speed", 0), pair.get("direction", 0))
            issues.append("%s：风速/方位组合不一致，缺 %s 组、多 %s 组%s" % (
                label, check.get("missing_count", 0), check.get("extra_count", 0), where))
        elif check.get("value_diffs"):
            diff = check.get("first_value_diff") or {}
            issues.append("%s：%s 格数值不一致（首个 speed=%g dir=%g：得到 %s，源表 %s）" % (
                label, check["value_diffs"], diff.get("speed", 0),
                diff.get("direction", 0), diff.get("got"), diff.get("want")))
        elif check.get("reason"):
            issues.append("%s：%s" % (label, check["reason"]))
        else:
            issues.append("%s：行数 %s，源表 %s" % (
                label, check.get("rows"), check.get("expected")))
    return "；".join(issues[:3])


def self_check(artifacts: Path, files: SourceFiles) -> ImportResult:
    checks = []
    for name, src in (("turb", files.ti), ("tisd", files.tisd)):
        if not src:
            continue
        tsv = artifacts / f"{name}_rows.tsv"
        if not tsv.is_file():
            checks.append({"matrix": name, "match": False, "error": "rows_tsv_missing"})
            continue
        got = _read_tsv(tsv)
        want = _parse_stat_table(Path(src))
        match, detail = _compare_stat_rows(got, want)
        checks.append({"matrix": name, "match": match, **detail})
    ok = all(c.get("match") for c in checks)
    return ImportResult(ok, ImportCode.OK if ok else ImportCode.VERIFY,
                        "矩阵自检通过" if ok else "矩阵自检不一致", data={"checks": checks})


# --- 编排 -------------------------------------------------------------------
def self_check_multi(artifacts: Path, heights: list[float],
                     files_by_height: dict[float, SourceFiles]) -> ImportResult:
    """多高度矩阵自检：每层 TSV 与源 TI/TISD 表逐格比对（i 后缀与宿主 env 序一致）。"""
    checks = []
    for i, h in enumerate(heights):
        files = files_by_height[h]
        for name, src in (("turb", files.ti), ("tisd", files.tisd)):
            if not src:
                continue
            tsv = artifacts / ("%s_%d_rows.tsv" % (name, i))
            if not tsv.is_file():
                checks.append({"height": h, "matrix": name, "match": False,
                               "error": "rows_tsv_missing"})
                continue
            got = _read_tsv(tsv)
            want = _parse_stat_table(Path(src))
            match, detail = _compare_stat_rows(got, want)
            checks.append({"height": h, "matrix": name, "match": match, **detail})
    ok = all(c.get("match") for c in checks)
    return ImportResult(ok, ImportCode.OK if ok else ImportCode.VERIFY,
                        "矩阵自检通过" if ok else "矩阵自检不一致", data={"checks": checks})


def heights_from_config_xml(config_xml) -> list[float]:
    """从按塔配置 XML 读默认高度：激活列的 Height 去重升序，退回 DefaultHeight。"""
    import mup_tim_convert
    settings = mup_tim_convert.parse_config_xml(Path(config_xml))
    column_heights = sorted({float(h) for (_, sens, h) in settings.columns
                             if sens not in (0, 107) and h is not None})
    if column_heights:
        return column_heights
    if settings.default_height:
        return [float(settings.default_height)]
    return []


def _run_multi(spec: MastSpec, files: SourceFiles, db: str, apply: bool,
               allow_prod: bool, out_dir: Optional[Path], vault_root: Optional[Path],
               mup_dir: Optional[str], require_freq: bool, mast_txt: Optional[str],
               config_xml: Optional[str], missing: str,
               ti_height: Optional[float], tisd_height: Optional[float],
               heights: list[float], encoding: Optional[str] = None,
               date_format: Optional[str] = None,
               file_journal=None) -> ImportResult:
    """多高度编排（G1+G2）：--mast-txt 先转换到临时目录，再走 C# 宿主与 8 表落库。"""
    import mup_tim_convert
    tmp_root: Optional[Path] = None
    try:
        conversion_report: Optional[dict] = None
        files_by_height: dict[float, SourceFiles] = {float(h): SourceFiles() for h in heights}
        if mast_txt is not None:
            tmp_root = Path(tempfile.mkdtemp(prefix="mup_tim_convert_"))
            try:
                conv = mup_tim_convert.convert(mast_txt, None, config_xml=config_xml,
                                               out_dir=tmp_root, missing=missing,
                                               encoding=encoding, date_format=date_format)
            except mup_tim_convert.ConvertError as exc:
                return ImportResult(False, ImportCode.INPUT, "mast-txt 转换失败: " + exc.message,
                                    data={"detail": exc.detail})
            conversion_report = {
                "input": conv["input"], "records_total": conv["records_total"],
                "heights": conv["heights"], "provenance": conv["provenance"],
                "encoding": conv.get("encoding"),
                "warnings": conv["warnings"], "missing": conv["missing"],
                # 无 XML 时按名称/单位识别为非风通道、忽略进时序的列（审计面）
                "ignored_columns": conv.get("ignored_columns") or [],
                "outputs": [{"height": o["height"], "records": o["records"],
                             "sha256": o["sha256"]} for o in conv["outputs"]],
            }
            groups = {float(o["height"]): Path(o["path"]) for o in conv["outputs"]}
            if config_xml is not None:
                # XML 高度是权威口径：写者层位表必须与转换组严格一致
                if set(groups) != set(map(float, heights)):
                    return ImportResult(
                        False, ImportCode.INPUT,
                        "配置 XML 高度组 %s 与 --height %s 不一致（fail-closed）"
                        % (sorted(groups), sorted(map(float, heights))))
                pairs = [(float(h), float(h)) for h in heights]
            else:
                # 无 XML：组高度来自表头记号（INFERRED），与 --height 按升序一一对应
                if len(groups) != len(heights):
                    return ImportResult(
                        False, ImportCode.INPUT,
                        "自动识别出 %d 个高度组（%s），与 --height（%s）数量不一致"
                        % (len(groups), sorted(groups), sorted(map(float, heights))))
                pairs = list(zip(sorted(map(float, heights)), sorted(groups)))
                conversion_report["warnings"].append(
                    "无 XML：高度组按表头记号 %s 与 --height %s 升序对位（INFERRED）"
                    % (sorted(groups), sorted(map(float, heights))))
            for h, group_key in pairs:
                files_by_height[h].tim = groups[group_key]
        if mast_txt is None and len(heights) > 1:
            conversion_report = {"input": None, "records_total": 0, "heights": list(heights),
                                 "provenance": {}, "warnings": [], "missing": {"policy": missing},
                                 "outputs": []}

        # TI/TISD 挂到指定层（缺省第一层；GUI 的「导入统计数据」也是逐高度选择）
        ti_h = float(ti_height) if ti_height is not None else float(heights[0])
        tisd_h = float(tisd_height) if tisd_height is not None else float(heights[0])
        if ti_h not in files_by_height or tisd_h not in files_by_height:
            return ImportResult(False, ImportCode.INPUT,
                                "--ti-height/--tisd-height 必须是 --height 之一（got %g/%g，现有 %s）"
                                % (ti_h, tisd_h, heights))
        files_by_height[ti_h].ti = files.ti
        files_by_height[tisd_h].tisd = files.tisd
        empty = [h for h, f in files_by_height.items() if not (f.tim or f.ti or f.tisd)]
        if empty:
            return ImportResult(False, ImportCode.INPUT,
                                "高度 %s 没有任何数据来源（tim/TI/TISD 都为空，fail-closed）" % empty)

        # 写库前定死「写入用 vault」（P1-A 红线：缺省不回退生产 Vault）
        write_root = None
        if apply and any(f.tim for f in files_by_height.values()):
            try:
                write_root = _resolve_vault_root(str(vault_root) if vault_root else None)
            except RuntimeError as exc:
                return ImportResult(False, ImportCode.DB_GUARD, str(exc))

        work = Path(out_dir or (Path.cwd() / "weather_import_out"))
        work.mkdir(parents=True, exist_ok=True)

        computed = compute_matrices_multi(spec, files_by_height, work, mup_dir=mup_dir)
        if not computed.ok:
            return computed
        blobs_by_height = computed.data["blob_objects"]
        check = self_check_multi(work / "artifacts", heights, files_by_height)

        planned = build_plan_multi(spec, files_by_height, blobs_by_height, db,
                                   owner_id=spec.owner_id, login=spec.owner_login)
        if not planned.ok:
            return planned
        plan = planned.data["plan_obj"]

        (work / "plan.json").write_text(json.dumps({
            "spec": spec.__dict__,
            "files": {("%g" % h): {k: str(v) if v else None for k, v in f.__dict__.items()}
                      for h, f in files_by_height.items()},
            "plan": plan.to_dict(), "self_check": check.data,
            "mast_txt_conversion": conversion_report,
        }, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
        (work / "apply.sql").write_text(plan.sql, encoding="utf-8")
        (work / "rollback.sql").write_text(plan.rollback_sql, encoding="utf-8")

        if require_freq and any(not blobs_by_height[h].freq for h in heights
                                if files_by_height[h].tim):
            return ImportResult(False, ImportCode.FREQ_UNAVAILABLE,
                                "缺少风频矩阵（--require-freq）",
                                data={"warnings": computed.data.get("warnings") or []})
        if not check.ok:
            return ImportResult(False, ImportCode.VERIFY,
                                "矩阵自检未通过，拒绝继续："
                                + _self_check_message(check.data.get("checks")),
                                data={"checks": check.data.get("checks")})

        if not apply:
            return ImportResult(True, ImportCode.OK, "dry-run 完成（未写库）", data={
                "plan": plan.to_dict(), "self_check": check.data, "out_dir": str(work),
                "warnings": computed.data.get("warnings") or [],
                "mast_txt_conversion": conversion_report,
                "mup_dir": computed.data.get("mup_dir"),
                "mup_dir_source": computed.data.get("mup_dir_source"),
            })

        prod_root = _prod_vault_root()
        applied = apply_plan(db, plan, write_root, allow_prod=allow_prod,
                             prod_vault_root=prod_root, file_journal=file_journal)
        if not applied.ok:
            # P2-1：写后失败时 apply_plan 的结构化回滚负载不能在这一层被丢掉——
            # 编排器靠 data.db_rollback.executed 判断「SQL 已跑过、链级不要再跑」。
            return ImportResult(False, applied.code, applied.message, data={
                "plan": plan.to_dict(), "rollback": str(work / "rollback.sql"),
                "out_dir": str(work), "file_journal": applied.data.get("file_journal"),
                "journal_path": _journal_path_text(file_journal),
                "db_rollback": applied.data.get("db_rollback"),
                "auto_rollback": applied.data.get("auto_rollback"),
                "file_journal_scope": applied.data.get("file_journal_scope"),
                "unjournaled_writes": applied.data.get("unjournaled_writes"),
            })
        # journal 收口在 main（只有 CLI 自己派生 journal 时才收口）；库函数不越权。
        vault_files = [write_root.uri_for(hp.vault_rel_path)
                       for hp in plan.height_plans
                       if hp.tim_bytes is not None and write_root]
        return ImportResult(True, ImportCode.OK, "写入并校验通过（%d 个高度）" % len(heights), data={
            "plan": plan.to_dict(), "self_check": check.data, "verify": applied.data,
            "out_dir": str(work), "vault_files": vault_files,
            "journal_path": _journal_path_text(file_journal),
            "mast_txt_conversion": conversion_report,
            "warnings": computed.data.get("warnings") or [],
            "mup_dir": computed.data.get("mup_dir"),
            "mup_dir_source": computed.data.get("mup_dir_source"),
        })
    finally:
        if tmp_root is not None:
            shutil.rmtree(tmp_root, ignore_errors=True)


def run(spec: MastSpec, files: SourceFiles, db: str, apply: bool,
        allow_prod: bool = False, out_dir: Optional[Path] = None,
        vault_root: Optional[Path] = None, mup_dir: Optional[str] = None,
        require_freq: bool = False, tim_from: Optional[str] = None,
        source_db: str = "MUPLocalDb", mast_txt: Optional[str] = None,
        config_xml: Optional[str] = None, missing: str = "fail",
        ti_height: Optional[float] = None, tisd_height: Optional[float] = None,
        encoding: Optional[str] = None, date_format: Optional[str] = None,
        file_journal=None) -> ImportResult:
    if apply and is_prod_db(db) and not allow_prod:
        return ImportResult(False, ImportCode.DB_GUARD,
                            f"拒绝写生产库 {db}；请用副本库，或显式 --danger-write-prod")
    if apply and not is_prod_db(db) and not apply_ok(db):
        return ImportResult(False, ImportCode.DB_GUARD, f"目标库不在允许列表: {db}")
    heights = spec.heights
    if (encoding or date_format) and mast_txt is None:
        # 与 P2-1 同课：用户显式给的字段不允许被静默丢弃
        return ImportResult(False, ImportCode.INPUT,
                            "--encoding/--date-format 只在 --mast-txt 转换路径有意义"
                            "（--tim 是内部格式、TI/TISD 由 C# 宿主读取）；请随 --mast-txt 提供")
    if mast_txt is not None:
        if files.tim is not None or tim_from:
            return ImportResult(False, ImportCode.INPUT,
                                "--mast-txt 与 --tim/--tim-from 冲突：只能有一个时序来源")
        return _run_multi(spec, files, db, apply, allow_prod, out_dir, vault_root,
                          mup_dir, require_freq, mast_txt, config_xml, missing,
                          ti_height, tisd_height, heights, encoding, date_format,
                          file_journal=file_journal)
    if len(heights) > 1:
        # 复审 P2-1：与 --tim 同口径显式拒绝，不得静默丢弃用户指定的时序来源
        if tim_from:
            return ImportResult(False, ImportCode.INPUT,
                                "多高度不支持 --tim-from（与 --tim 同口径：一个内部 .tim 只含"
                                "一个高度的数据）；多高度时序请用 --mast-txt")
        if files.tim is not None:
            return ImportResult(False, ImportCode.INPUT,
                                "多高度时序必须来自 --mast-txt（一个内部 .tim 只含一个高度的数据）")
        if not (files.ti or files.tisd):
            return ImportResult(False, ImportCode.INPUT,
                                "多高度需要 --mast-txt（只有 TI/TISD 时各层没有时序可写）")
        return _run_multi(spec, files, db, apply, allow_prod, out_dir, vault_root,
                          mup_dir, require_freq, None, config_xml, missing,
                          ti_height, tisd_height, heights,
                          file_journal=file_journal)

    if files.tim is None and tim_from:
        try:
            # 源文件永远从「真实数据所在」的 Vault 反查；vault_root 只决定写入落点。
            # 这里不能用 _prod_vault_root（它排除当前 vault）：生产机上客户端就指着生产
            # vault，排除后反而找不到源。
            src_root = _data_vault_root()
            if src_root is None:
                return ImportResult(False, ImportCode.DB_GUARD,
                                    "无法定位数据 Vault（只读源）：请检查 mup_paths 解析"
                                    "或显式设置 MUP_PROD_VAULT_ROOT")
            found = resolve_internal_tim(source_db, tim_from, src_root)
        except Exception as exc:
            return ImportResult(False, ImportCode.DB_GUARD, f"无法按名反查 .tim: {exc}")
        if not found:
            return ImportResult(False, ImportCode.INPUT, f"库内找不到 {tim_from} 的内部 .tim")
        files = SourceFiles(tim=found, ti=files.ti, tisd=files.tisd)
    if files.tim:
        head = Path(files.tim).read_bytes()[:32]
        if b"VERSION2.0" not in head:
            return ImportResult(
                False, ImportCode.INPUT,
                "--tim 必须是 MUP 内部 .tim（首行 VERSION2.0）；"
                "Windographer *-tim.txt 请改用 --mast-txt（自动调 mup_tim_convert），"
                "或改传 Vault 内 DATAFILES/TIMESERIES/*.tim",
            )

    # 写库前先把「写入用 vault」定死：缺省不回退生产 Vault（P1-A 红线），
    # 并在算矩阵之前 fail-closed，避免白跑 C# 宿主。注意 FTP URI 不能被
    # Path() 强制转换（WindowsPath('ftp:/…') 会破坏 URI），只在这里统一解析。
    write_root = None
    if apply and files.tim is not None:
        try:
            write_root = _resolve_vault_root(str(vault_root) if vault_root else None)
        except RuntimeError as exc:
            return ImportResult(False, ImportCode.DB_GUARD, str(exc))

    work = Path(out_dir or (Path.cwd() / "weather_import_out"))
    work.mkdir(parents=True, exist_ok=True)

    computed = compute_matrices(spec, files, work, mup_dir=mup_dir)
    if not computed.ok:
        return computed
    blobs = MatrixBlobs(
        freq=_read_optional(work / "artifacts" / "freq.bin"),
        percentages=_read_optional(work / "artifacts" / "pct.bin"),
        turb=_read_optional(work / "artifacts" / "turb.bin"),
        tisd=_read_optional(work / "artifacts" / "tisd.bin"),
        tim_count=int(computed.data.get("tim_count") or 0),
        warnings=list(computed.data.get("warnings") or []),
    )
    check = self_check(work / "artifacts", files)

    planned = build_plan(spec, files, blobs, db, owner_id=spec.owner_id, login=spec.owner_login)
    if not planned.ok:
        return planned
    plan = planned.data["plan_obj"]

    (work / "plan.json").write_text(json.dumps({
        "spec": spec.__dict__, "files": {k: str(v) if v else None for k, v in files.__dict__.items()},
        "plan": plan.to_dict(), "self_check": check.data,
    }, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    (work / "apply.sql").write_text(plan.sql, encoding="utf-8")
    (work / "rollback.sql").write_text(plan.rollback_sql, encoding="utf-8")

    if require_freq and not blobs.freq:
        return ImportResult(False, ImportCode.FREQ_UNAVAILABLE, "缺少风频矩阵（--require-freq）",
                            data={"warnings": blobs.warnings})
    if not check.ok:
        return ImportResult(False, ImportCode.VERIFY,
                            "矩阵自检未通过，拒绝继续："
                            + _self_check_message(check.data.get("checks")),
                            data={"checks": check.data.get("checks")})

    if not apply:
        return ImportResult(True, ImportCode.OK, "dry-run 完成（未写库）", data={
            "plan": plan.to_dict(), "self_check": check.data, "out_dir": str(work),
            "warnings": blobs.warnings,
            "mup_dir": computed.data.get("mup_dir"),
            "mup_dir_source": computed.data.get("mup_dir_source"),
        })

    prod_root = _prod_vault_root()
    applied = apply_plan(db, plan, write_root, allow_prod=allow_prod,
                         prod_vault_root=prod_root, file_journal=file_journal)
    if not applied.ok:
        return ImportResult(False, applied.code, applied.message, data={
            "plan": plan.to_dict(), "rollback": str(work / "rollback.sql"), "out_dir": str(work),
            "file_journal": applied.data.get("file_journal"),
            "db_rollback": applied.data.get("db_rollback"),
            "auto_rollback": applied.data.get("auto_rollback"),
            "file_journal_scope": applied.data.get("file_journal_scope"),
            "unjournaled_writes": applied.data.get("unjournaled_writes"),
            "journal_path": _journal_path_text(file_journal),
        })
    # journal 收口在 main（只有 CLI 自己派生 journal 时才收口）；库函数不越权。
    vault_file = (write_root.uri_for(plan.vault_rel_path)
                  if (write_root and plan.vault_rel_path) else None)
    return ImportResult(True, ImportCode.OK, "写入并校验通过", data={
        "plan": plan.to_dict(), "self_check": check.data, "verify": applied.data,
        "out_dir": str(work), "vault_file": vault_file,
        "journal_path": _journal_path_text(file_journal),
        "mup_dir": computed.data.get("mup_dir"),
        "mup_dir_source": computed.data.get("mup_dir_source"),
    })


def apply_ok(db: str) -> bool:
    """写库白名单：必须以 _verify / _test / _sandbox 结尾（大小写不敏感）。"""
    name = str(db or "").strip().lower()
    return name.endswith(("_verify", "_test", "_sandbox"))


def resolve_internal_tim(db: str, climatology_name: str, vault_root: Path) -> Optional[Path]:
    """按气象对象名，从库内 Files 反查其内部 .tim 的 Vault 绝对路径。"""
    rows = _query_rows(
        db,
        "SELECT TOP 1 f.Path FROM dbo.Climatologies c "
        "JOIN dbo.ClimatologyHeights h ON h.Climatology_Id=c.Id "
        "JOIN dbo.ClimatologyTimeSeries ts ON ts.ClimatologyHeight_TimeSeries_Id=h.Id "
        "JOIN dbo.Files f ON f.ClimatologyTimeSeries_Id=ts.Id "
        f"WHERE c.Name={_sql_text(climatology_name)};"
    )
    if not rows or not rows[0]:
        return None
    rel = rows[0][0].replace("\\", os.sep)
    candidate = vault_root / rel
    return candidate if candidate.is_file() else None


def _read_optional(path: Path) -> Optional[bytes]:
    if path.is_file() and path.stat().st_size > 0:
        return path.read_bytes()
    return None


# --- CLI --------------------------------------------------------------------
def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="气象数据导入（模式 B）：C# 服务算矩阵 + 数据层写入")
    p.add_argument("--name", required=True, help="气象对象名称（如 副本）")
    p.add_argument("--tim", help="MUP 内部 .tim（VERSION2.0，单高度）")
    p.add_argument("--mast-txt", help="Windographer *-tim.txt：自动调 mup_tim_convert 转内部 .tim"
                                      "（G1；多高度按层各转一份，G2）")
    p.add_argument("--config-xml", help="按塔配置 XML（转换列映射 + 高度权威口径）")
    p.add_argument("--from-config-xml", help="--config-xml 的别名（读默认高度/列映射）")
    p.add_argument("--missing", default="fail", choices=["fail", "skip-record"],
                   help="转换缺测策略（默认 fail）")
    p.add_argument("--encoding", help="--mast-txt 源文件编码（如 utf-8 / gb18030；"
                                      "缺省按 BOM / UTF-8 / GB18030 自动识别），"
                                      "透传 mup_tim_convert")
    p.add_argument("--date-format", help="--mast-txt 日期格式（strptime 句法；缺省自动识别），"
                                         "透传 mup_tim_convert")
    p.add_argument("--tim-from", help="按库内气象对象名反查其内部 .tim")
    p.add_argument("--source-db", default="MUPLocalDb", help="--tim-from 的源库（只读）")
    p.add_argument("--ti", help="湍流强度表 TI.txt")
    p.add_argument("--tisd", help="湍流标准差表 TISD.txt")
    p.add_argument("--height", type=float, action="append", dest="heights",
                   help="测量高度（米），可重复：--height 10 --height 50 --height 100；"
                        "缺省时从 --from-config-xml 的激活列高度/DefaultHeight 读取")
    p.add_argument("--ti-height", type=float, help="--ti 挂到哪个高度（缺省第一层）")
    p.add_argument("--tisd-height", type=float, help="--tisd 挂到哪个高度（缺省第一层）")
    p.add_argument("--lat", type=float, required=True)
    p.add_argument("--lon", type=float, required=True)
    p.add_argument("--elev", type=float, default=0.0)
    p.add_argument("--access-level", default="private", choices=sorted(ACCESS_LEVELS))
    p.add_argument("--owner-id")
    p.add_argument("--owner-login",
                   help="多账号库按登录名解析 OwnerId/CreatorId，缺省读 MUP_OWNER_LOGIN；显式 owner_id 优先")
    p.add_argument("--db", required=True, help="目标数据库名（默认拒绝 MUPLocalDb）")
    p.add_argument("--apply", action="store_true", help="真正写库（默认 dry-run）")
    p.add_argument("--danger-write-prod", action="store_true", help="允许写生产库（MUPLocalDb/MUPDB，需人工授权）")
    p.add_argument("--vault-root")
    p.add_argument("--out-dir")
    p.add_argument("--file-journal",
                   help="写盘文件 journal 路径（缺省 %s，落在 --out-dir 同目录）；"
                        "记录本次新建/覆盖的 vault 文件，校验失败时据此撤销"
                        % mup_file_journal.DEFAULT_JOURNAL_NAME)
    p.add_argument("--require-freq", action="store_true", help="缺风频矩阵时 fail-closed")
    p.add_argument("--mup-dir",
                   help="MUP 安装目录（含 MUPSmartClient.exe；C# 宿主从其中加载 "
                        "MTD.Climatology.Services 程序集）；缺省自动探测：环境变量 "
                        "MUP_INSTALL_DIR → 项目设置 GM_EXE → 注册表 → C:/H:/D:/E: 盘符候选")
    p.add_argument("--json", action="store_true", help="输出 JSON")
    return p


def main(argv: Optional[list[str]] = None) -> int:
    args = _build_parser().parse_args(argv)
    config_xml = args.config_xml or args.from_config_xml
    if args.config_xml and args.from_config_xml and \
            str(args.config_xml) != str(args.from_config_xml):
        print("[FAIL] --config-xml 与 --from-config-xml 给了不同文件；只能有一个来源")
        return 2
    heights = [float(h) for h in (args.heights or [])]
    if not heights and config_xml:
        heights = heights_from_config_xml(config_xml)
    if not heights:
        print("[FAIL] 未提供 --height，且配置 XML 里没有可用高度（激活列 Height/DefaultHeight）")
        return 2
    spec = MastSpec(
        name=args.name, latitude=args.lat, longitude=args.lon, elevation=args.elev,
        height=heights[0], extra_heights=heights[1:],
        access_level=ACCESS_LEVELS[args.access_level], owner_id=args.owner_id,
        owner_login=args.owner_login,
    )
    files = SourceFiles(
        tim=Path(args.tim) if args.tim else None,
        ti=Path(args.ti) if args.ti else None,
        tisd=Path(args.tisd) if args.tisd else None,
    )
    # P0-3：journal 缺省落在 --out-dir（rollback.sql 的同目录）里，路径回写进 payload。
    out_dir = Path(args.out_dir) if args.out_dir else None
    journal_path = (Path(args.file_journal) if args.file_journal
                    else mup_file_journal.default_journal_path(
                        out_dir or (Path.cwd() / "weather_import_out")))
    result = run(
        spec, files, args.db, apply=args.apply, allow_prod=args.danger_write_prod,
        out_dir=out_dir,
        # 不在这里 Path()：FTP URI 会被 WindowsPath 改写成 ftp:/…，交给后端解析。
        vault_root=args.vault_root or None,
        mup_dir=args.mup_dir, require_freq=args.require_freq,
        tim_from=args.tim_from, source_db=args.source_db,
        mast_txt=args.mast_txt, config_xml=config_xml, missing=args.missing,
        ti_height=args.ti_height, tisd_height=args.tisd_height,
        encoding=args.encoding, date_format=args.date_format,
        file_journal=journal_path,
    )
    if args.file_journal is None and result.ok:
        # 只有 CLI 自己派生的 journal 由 CLI 收口（标记 completed，留作审计面）；
        # 编排器 --file-journal 传进来的那份归编排器，写者越权收口会让后续步骤失败时
        # 编排器的级联回滚撤不掉本次写好的文件。
        finalized = _finalize_journal(journal_path)
        if finalized is not None:
            result.data["file_journal_completed"] = finalized
    if args.json:
        print(json.dumps(result.to_dict(), ensure_ascii=False, indent=2, default=str))
    else:
        print(("[OK] " if result.ok else "[FAIL] ") + result.message)
        if result.data.get("plan"):
            plan = result.data["plan"]
            print("  climatology_id=" + plan.get("climatology_id", ""))
            for hp in plan.get("heights", []) or []:
                print("  height=%s vault_rel=%s" % (hp.get("height"), hp.get("vault_rel_path", "")))
            if plan.get("vault_rel_path") and not plan.get("heights"):
                print("  vault_rel=" + plan.get("vault_rel_path", ""))
        conv = result.data.get("mast_txt_conversion")
        if conv:
            print("  mast-txt: %s → %d 行 / %s"
                  % (conv.get("input"), conv.get("records_total", 0), conv.get("heights")))
        for w in result.data.get("warnings") or []:
            print("  warn: " + w)
        for issue in result.issues:
            print("  issue: " + issue.code + " " + issue.message)
    return result.exit_code()


if __name__ == "__main__":
    raise SystemExit(main())
