# encoding: utf-8
"""骨架库（skeleton DB）构建与校验工具。

把一个「从生产库 COPY_ONLY 还原出来的副本库」清成 MUP 可登录、全链可跑的**空站骨架**：

    COPY_ONLY BACKUP → RESTORE WITH MOVE → 清用户数据（71 张整表 + 3 张按行）→ 自检

为什么必须「还原 + 清」而不是「建空库 + 建表」：
  - MUP 客户端**不会**给空库建 schema（内网实测：空库 0 张表、0 条迁移历史，
    登录被 `IsUpToDate` 判为「数据库版本早于客户端版本」直接拒）；
  - 生产库 100 张用户表、0 视图 / 0 存储过程 / 0 触发器 / 0 非 dbo schema，
    没有任何可用的 DDL 生成入口；158 条外键也无法靠手写建表复现；
  - `__MigrationHistory` 的 93 行只影响**登录**（`IsUpToDate` 是纯 COUNT 比较，
    行内容不参与），且没有自动补行路径。

分类（本机生产库 2026-11-16 实测，行数自洽 842 + 4741 + 274 = 5857）：
  - 26 张保留 = 登录硬门 + 计算参数 + 地形目录 + 机型字典 + 身份权限 + 空字典；
  - 71 张清空 = 从 Sites/Cases/Projects/WRAAnalysis/CFD/Climatologies/
    ComputationObject/Elements 出发的外键传递闭包；
  - 3 张混合表按行清（`Files` / `GeoData` / `ExchangeRates`），随软件发行的种子行必须留。

保留集与混合表判据都是**代码常量**（`KEEP_TABLES` / `ROW_CLEAR_WHERE`），不靠
「跑一遍生产库重新算」。但「哪些表要清」仍按**目标副本库**的外键闭包求——这样
新版本多出来的表会落进「未分类」并原样保留（fail-closed），不会被误清。
`--verify` **不断言绝对行数**：内网生产库有人天天在用，机型曲线、参数集、地形目录
每天都在长，写死行数过几天必然假失败。判定只看与时间无关的事实——保留表齐备、
三张硬门表非空、用户数据归零；给了 `--source-db` 时再加一条相对断言（保留表行数
必须与刚备份的源库一致）。`--expect-file` 仍保留，属可选的绝对行数加固。

安全边界：
  - 生产库只 SELECT（`--prod-db` 仅用于 BACKUP 源与逻辑文件名读取）；
  - 目标库必须过 `mw.apply_ok()`（`_verify` / `_test` / `_sandbox` 结尾）且不是生产库；
  - 清空走 `NOCHECK CONSTRAINT ALL` → `DELETE` → `WITH CHECK CHECK CONSTRAINT ALL`，
    单批 + `XACT_ABORT ON` + 显式事务：`WITH CHECK` 失败时整批回滚，不会留下半清状态。

用法::

    # 只打印计划，不写任何东西
    py -3.11 mup_skeleton_db.py --db MUPLocalDb_sandbox --dry-run

    # 从生产库备份还原出一个新副本库并清成骨架（物理文件落 --backup-dir）
    py -3.11 mup_skeleton_db.py --db MUPLocalDb_sandbox --backup-dir D:\\MUP_bak

    # 副本库已由 DBA 还原好：只清库，不做备份/还原
    py -3.11 mup_skeleton_db.py --db MUPDB_intranet_verify

    # 校验（不断言绝对行数；给 --source-db 则要求保留表与源库逐表一致）
    py -3.11 mup_skeleton_db.py --db MUPDB_intranet_verify --verify --source-db MUPDB
"""
from __future__ import annotations

import argparse
import json
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

REPO_ROOT = Path(__file__).resolve().parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import mup_sql  # noqa: E402
import mup_weather_import as mw  # noqa: E402

# 用户数据的「根」：本身是用户对象，且没有指向其它用户对象的 FK。
# 从这里做外键传递闭包 = 整表清空集合（再扣掉下面的混合表）。
USER_ROOTS = ("Sites", "Cases", "Projects", "WRAAnalysis", "CFD",
              "Climatologies", "ComputationObject")

# 显式补充：无 FK 但语义上属于用户数据（`Elements.Parent_Id` 指向 Site）。
EXTRA_USER = ("Elements",)

# ── 保留集（26 张，代码常量，不从生产库重算）───────────────────────────────
# 顺序按报告里的类别分组，便于人工核对；集合语义，顺序本身无意义。
KEEP_TABLES = (
    # 登录硬门（清空 ⇒ 登录被 IsUpToDate 拒，且无自动补行路径）
    "__MigrationHistory",
    # 计算参数（清空 ⇒ CFD 板块 db_guard：无 DAS_/NSParameters_）
    "Parameters",
    # 地形目录（清空 ⇒ terrain 板块 precondition_missing：无 MTDOGCStreamOrography）
    "OgcStream",
    # 机型字典（风机选型 / 功率曲线）
    "WTTypeCurve",
    "WTTypeCurveCollection",
    "WTTypeDesign",
    "WTTypeCertification",
    "WTTypeDocumentCollection",
    "WTTypeHubCollection",
    # 身份 / 权限
    "Identities",
    "Group_Users",
    # 其余空字典：表结构要在，行可以空
    "Conditions",
    "CurtailmentOperationModes",
    "ForeignContextObject",
    "GeolocationDatas",
    "Group_Groups",
    "LUParameters",
    "LUValue",
    "LUWTInfo",
    "OPTWTLConnexion",
    "OPTWTLConnexionNetwork",
    "WTTypeDocumentCategory",
    "WTTypeFactories",
    "WTTypeHub",
    "WTTypeManufacturer",
    "WTTypeTowerTube",
)

# ── 混合表（3 张，按行清，种子行必须留）────────────────────────────────────
# 这些表**永远不进整表清空集合**。ROW_CLEAR_WHERE 描述的是「要删掉的行」。
MIXED_TABLES = ("Files", "GeoData", "ExchangeRates")

ROW_CLEAR_WHERE = {
    # 随软件发行：DATA\ 下的纹理 / 3D 模型 / 粗糙度对应表（含 ESA2020.txt，
    # 粗糙度写者按 DisplayName 查它）、DATAFILES\WORDTEMPLATE\ 报告模板。
    # 清掉这 32 行 ⇒ roughness 步骤 input_invalid。
    "Files": "NOT (Path LIKE N'DATA\\%' OR Path LIKE N'DATAFILES\\WORDTEMPLATE\\%')",
    # MTDGeoDataOGC = 官方地形目录（与 OgcStream 11 行一一对应）；MTDGeoDataFile = 用户 tif。
    # 清掉 OGC 行 ⇒ terrain 写后探针 missing + site --replace 被 ON DELETE NO_ACTION 拒。
    "GeoData": "Discriminator <> N'MTDGeoDataOGC'",
    # 生产 16 行全是币种字典（EUR/CNY/GBP/USD 两两组合，Rate=1.0）。成本为零，保留。
    "ExchangeRates": "Discriminator <> N'MTDExchangeDefaultRate'",
}

# ── 登录/计算硬门：这些保留表必须**非空** ─────────────────────────────────
# 只断言「有行」，不断言具体行数：内网生产库有人天天在用，机型曲线、参数集、
# 地形目录的行数每天都在变，任何写死的绝对行数过几天就是错的。
#   __MigrationHistory → EF6 `IsUpToDate` 是纯 COUNT 比较，空表=落后=登录被拦
#   Parameters         → 计算参数集，空表 ⇒ CFD 算不出来
#   OgcStream          → 官方地形目录，空表 ⇒ 地形挂载无源可选
REQUIRED_NON_EMPTY = ("__MigrationHistory", "Parameters", "OgcStream")

# ── 仅作参考的本机快照（2026-11-16），**不参与判定** ──────────────────────
# 用途只有一个：没给 `--source-db` 时，把目标库与本机快照的差异打成提示，
# 让人一眼看出「这份副本比本机新/旧多少」。行数不等是正常的（生产在增长），
# 所以它永远进 notes，不进 problems，不影响退出码。
REFERENCE_SNAPSHOT_20261116 = {
    "__MigrationHistory": 93,
    "Parameters": 419,
    "OgcStream": 11,
    "WTTypeCurve": 280,
    "WTTypeCurveCollection": 18,
    "WTTypeDesign": 8,
    "WTTypeCertification": 8,
    "WTTypeDocumentCollection": 1,
    "WTTypeHubCollection": 1,
    "Identities": 2,
    "Group_Users": 1,
    "Conditions": 0,
    "CurtailmentOperationModes": 0,
    "ForeignContextObject": 0,
    "GeolocationDatas": 0,
    "Group_Groups": 0,
    "LUParameters": 0,
    "LUValue": 0,
    "LUWTInfo": 0,
    "OPTWTLConnexion": 0,
    "OPTWTLConnexionNetwork": 0,
    "WTTypeDocumentCategory": 0,
    "WTTypeFactories": 0,
    "WTTypeHub": 0,
    "WTTypeManufacturer": 0,
    "WTTypeTowerTube": 0,
}


# ── SQL 通道（测试可整体替换这两个函数）────────────────────────────────────


def _rows(db: str, sql: str, timeout: int = 300) -> list[list[str]]:
    return mw._query_rows(db, sql, timeout=timeout)


def _exec(db: str, sql: str, timeout: int = 3600) -> tuple[bool, str, str]:
    return mup_sql.run_sql(db, sql, timeout=timeout)


def _q(name: str) -> str:
    """表名 → [name]（只接受 sysname，非法字符直接拒绝而不是转义后硬塞）。"""
    if not name or any(c in name for c in "[]'\"\\;"):
        raise ValueError("非法表名: %r" % (name,))
    return "[%s]" % name


# ── 分类 ──────────────────────────────────────────────────────────────────


def user_tables(db: str) -> list[str]:
    """全部用户表（sys.tables，排除系统表）。"""
    rows = _rows(db, "SELECT name FROM sys.tables WHERE is_ms_shipped = 0 ORDER BY name;")
    return [r[0] for r in rows]


def fk_closure(db: str) -> set[str]:
    """从 USER_ROOTS + EXTRA_USER 出发的外键传递闭包（父 → 子方向）。"""
    rows = _rows(db, "SELECT OBJECT_NAME(fk.parent_object_id), "
                     "OBJECT_NAME(fk.referenced_object_id) FROM sys.foreign_keys fk;")
    parents: dict[str, set[str]] = {}
    for child, parent in rows:
        parents.setdefault(child, set()).add(parent)
    user = set(USER_ROOTS) | set(EXTRA_USER)
    changed = True
    while changed:
        changed = False
        for child, ps in parents.items():
            if child in user:
                continue
            if ps & user:
                user.add(child)
                changed = True
    return user


def row_counts(db: str, tables) -> dict[str, int]:
    """单条 UNION ALL 批量取行数（100 张表一次往返）。"""
    names = list(tables)
    if not names:
        return {}
    parts = " UNION ALL ".join(
        "SELECT N'%s' AS t, COUNT_BIG(*) AS n FROM dbo.%s" % (t.replace("'", "''"), _q(t))
        for t in names)
    return {r[0]: int(r[1]) for r in _rows(db, parts)}


@dataclass
class Plan:
    db: str
    clear: list[str] = field(default_factory=list)          # 整表清空
    mixed: dict[str, str] = field(default_factory=dict)     # 表 → 删行 WHERE
    keep: list[str] = field(default_factory=list)           # 整表保留
    unclassified: list[str] = field(default_factory=list)   # 闭包外且不在保留集：原样不动
    missing_keep: list[str] = field(default_factory=list)   # 保留集里目标库没有的表
    rows_before: dict[str, int] = field(default_factory=dict)

    def as_dict(self) -> dict:
        return {
            "db": self.db,
            "clear": self.clear,
            "mixed": self.mixed,
            "keep": self.keep,
            "unclassified": self.unclassified,
            "missing_keep": self.missing_keep,
            "rows_before": {k: v for k, v in sorted(self.rows_before.items()) if v},
        }


def plan(db: str) -> Plan:
    """求「清什么 / 留什么」。不写库。

    规则：
      1. 整表清空 = 外键闭包 − 混合表 − KEEP_TABLES；
      2. 闭包里出现 KEEP_TABLES 的表 ⇒ 分类漂移，直接拒绝（不猜谁对）；
      3. 既不在闭包也不在保留集的表 ⇒ 未分类，原样保留并报出来（fail-closed）。
    """
    all_tables = user_tables(db)
    all_set = set(all_tables)
    closure = fk_closure(db)
    keep_set = set(KEEP_TABLES)
    mixed_set = set(MIXED_TABLES)

    drift = sorted((closure & keep_set) & all_set)
    if drift:
        raise RuntimeError(
            "分类漂移：以下表同时落在「外键闭包」与「保留集」里，拒绝继续：%s\n"
            "（先确认它到底属于用户数据还是字典，再改 KEEP_TABLES 或 USER_ROOTS）"
            % ", ".join(drift))

    clear = sorted((closure - mixed_set - keep_set) & all_set)
    mixed = {t: ROW_CLEAR_WHERE[t] for t in MIXED_TABLES if t in all_set}
    keep = sorted(keep_set & all_set)
    missing_keep = sorted(keep_set - all_set)
    unclassified = sorted(all_set - closure - keep_set - mixed_set)

    counted = row_counts(db, all_tables)
    return Plan(db=db, clear=clear, mixed=mixed, keep=keep,
                unclassified=unclassified, missing_keep=missing_keep,
                rows_before=counted)


# ── 清空 SQL ──────────────────────────────────────────────────────────────


def build_clear_sql(clear, mixed: dict[str, str]) -> str:
    """NOCHECK ALL → 逐表 DELETE（游标 + OUTPUT 计数）→ WITH CHECK CHECK ALL。

    单批 + 显式事务 + XACT_ABORT：`WITH CHECK CHECK` 因残留孤儿行失败时整批回滚，
    不会留下「约束关着、数据半清」的库。
    """
    clear = list(clear)
    if not clear and not mixed:
        raise ValueError("清空集合为空，拒绝生成 SQL")
    clear_vals = ", ".join("(N'%s')" % t.replace("'", "''") for t in clear) or "(N'')"
    mixed_vals = ",\n    ".join(
        "(N'%s', N'%s')" % (t.replace("'", "''"), w.replace("'", "''"))
        for t, w in sorted(mixed.items())) or "(N'', N'1 = 0')"

    return """SET NOCOUNT ON;
SET XACT_ABORT ON;
BEGIN TRANSACTION;

DECLARE @tbl TABLE (name SYSNAME PRIMARY KEY);
INSERT INTO @tbl(name) VALUES
    {clear_vals};
DECLARE @mixed TABLE (name SYSNAME PRIMARY KEY, where_clause NVARCHAR(MAX));
INSERT INTO @mixed(name, where_clause) VALUES
    {mixed_vals};

DECLARE @sql NVARCHAR(MAX) = N'';
SELECT @sql = @sql + N'ALTER TABLE dbo.' + QUOTENAME(name)
    + N' NOCHECK CONSTRAINT ALL;' + CHAR(10) FROM @tbl;
SELECT @sql = @sql + N'ALTER TABLE dbo.' + QUOTENAME(name)
    + N' NOCHECK CONSTRAINT ALL;' + CHAR(10) FROM @mixed;
EXEC sp_executesql @sql;

DECLARE @name SYSNAME, @where NVARCHAR(MAX), @n INT, @out NVARCHAR(MAX) = N'';
DECLARE cur CURSOR LOCAL FAST_FORWARD FOR SELECT name FROM @tbl ORDER BY name;
OPEN cur;
FETCH NEXT FROM cur INTO @name;
WHILE @@FETCH_STATUS = 0
BEGIN
    SET @sql = N'DELETE FROM dbo.' + QUOTENAME(@name) + N'; SET @n = @@ROWCOUNT;';
    SET @n = 0;
    EXEC sp_executesql @sql, N'@n INT OUTPUT', @n OUTPUT;
    SET @out = @out + @name + N'|' + CAST(@n AS NVARCHAR(20)) + CHAR(10);
    FETCH NEXT FROM cur INTO @name;
END
CLOSE cur;
DEALLOCATE cur;

DECLARE cur2 CURSOR LOCAL FAST_FORWARD FOR SELECT name, where_clause FROM @mixed ORDER BY name;
OPEN cur2;
FETCH NEXT FROM cur2 INTO @name, @where;
WHILE @@FETCH_STATUS = 0
BEGIN
    SET @sql = N'DELETE FROM dbo.' + QUOTENAME(@name) + N' WHERE ' + @where
        + N'; SET @n = @@ROWCOUNT;';
    SET @n = 0;
    EXEC sp_executesql @sql, N'@n INT OUTPUT', @n OUTPUT;
    SET @out = @out + @name + N'|' + CAST(@n AS NVARCHAR(20)) + CHAR(10);
    FETCH NEXT FROM cur2 INTO @name, @where;
END
CLOSE cur2;
DEALLOCATE cur2;

SET @sql = N'';
SELECT @sql = @sql + N'ALTER TABLE dbo.' + QUOTENAME(name)
    + N' WITH CHECK CHECK CONSTRAINT ALL;' + CHAR(10) FROM @tbl;
SELECT @sql = @sql + N'ALTER TABLE dbo.' + QUOTENAME(name)
    + N' WITH CHECK CHECK CONSTRAINT ALL;' + CHAR(10) FROM @mixed;
EXEC sp_executesql @sql;

COMMIT TRANSACTION;
SELECT @out;
""".format(clear_vals=clear_vals, mixed_vals=mixed_vals)


def clear_db(p: Plan, dry_run: bool = False, sql_out: Optional[Path] = None) -> dict[str, int]:
    """执行清空。返回 {表: 删除行数}（幂等：已清过的库再跑一次应得全 0）。"""
    sql = build_clear_sql(p.clear, p.mixed)
    if sql_out:
        Path(sql_out).write_text(sql, encoding="utf-8")
    if dry_run:
        return {}
    ok, out, err = _exec(p.db, sql)
    if not ok:
        raise RuntimeError("清空失败（整批已回滚）：%s" % (err or out))
    deleted: dict[str, int] = {}
    for line in out.splitlines():
        line = line.strip()
        if not line or "|" not in line:
            continue
        name, n = line.split("|", 1)
        deleted[name] = int(n)
    return deleted


# ── 备份 / 还原 ───────────────────────────────────────────────────────────


def source_prod_db(explicit: Optional[str] = None) -> str:
    """备份源。显式给就用；否则只有恰好一个生产库名时才自动选。"""
    if explicit:
        return explicit
    names = sorted(mup_sql.prod_db_names())
    if len(names) == 1:
        return names[0]
    raise RuntimeError(
        "生产库名不唯一（%s），请用 --prod-db 显式指定备份源" % (names or "空"))


def build_copy_db(copy_db: str, prod_db: str, bak_dir: Path,
                  replace: bool = False) -> str:
    """COPY_ONLY 备份生产 → RESTORE WITH MOVE 成白名单副本库，返回说明文字。

    `.bak` 只是搬运手段，还原后即删；物理文件落在 bak_dir（须是**服务器可见**的路径）。
    """
    exists = _rows("master", "SELECT CASE WHEN DB_ID(N'%s') IS NULL THEN 0 ELSE 1 END;"
                   % copy_db.replace("'", "''"))
    if exists and exists[0][0] == "1" and not replace:
        raise RuntimeError(
            "副本库 %s 已存在，RESTORE 会整库覆盖（里面可能有别的会话写的行）；"
            "确认要覆盖才加 --replace，或换一个唯一名" % copy_db)
    logical = _rows(prod_db, "SELECT name, type_desc FROM sys.database_files ORDER BY file_id;")
    if not logical:
        raise RuntimeError("读不到 %s 的逻辑文件名" % prod_db)
    bak_dir = Path(bak_dir)
    bak_dir.mkdir(parents=True, exist_ok=True)
    bak = bak_dir / ("%s_skeleton_src.bak" % copy_db)
    ok, out, err = _exec(
        "master", "BACKUP DATABASE %s TO DISK = N'%s' WITH COPY_ONLY, INIT;"
        % (_q(prod_db), str(bak).replace("'", "''")))
    if not ok:
        raise RuntimeError("COPY_ONLY 备份失败: %s" % (err or out))
    moves = ", ".join(
        "MOVE N'%s' TO N'%s'" % (
            row[0].replace("'", "''"),
            str(bak_dir / ("%s.%s" % (copy_db, "ldf" if row[1] == "LOG" else "mdf"))
                ).replace("'", "''"))
        for row in logical)
    ok, out, err = _exec(
        "master", "RESTORE DATABASE %s FROM DISK = N'%s' WITH %s, REPLACE;"
        % (_q(copy_db), str(bak).replace("'", "''"), moves))
    if bak.exists():
        bak.unlink()  # 备份只是搬运手段，用完即删
    if not ok:
        raise RuntimeError("RESTORE 副本库失败: %s" % (err or out))
    return "副本库 %s 已从 %s 的 COPY_ONLY 备份还原（%d 个物理文件，.bak 已删）" % (
        copy_db, prod_db, len(logical))


# ── 校验 ──────────────────────────────────────────────────────────────────


def load_expected(expect_file: Optional[str]) -> dict[str, int]:
    """读 --expect-file 的显式行数断言。接受 {'keep_rows': {...}} 或扁平 {表: 行数}。

    这是**可选的加固**，不是默认路线：内网生产库每天在变，把今天的行数写死成
    断言，明天就会假失败。默认 `--verify` 不断言绝对行数（见 `verify`）。
    """
    if not expect_file:
        return {}
    data = json.loads(Path(expect_file).read_text(encoding="utf-8"))
    if isinstance(data, dict) and isinstance(data.get("keep_rows"), dict):
        data = data["keep_rows"]
    if not isinstance(data, dict):
        raise RuntimeError("--expect-file 必须是 JSON 对象：{表名: 期望行数}")
    expected: dict[str, int] = {}
    for key, value in data.items():
        if key not in KEEP_TABLES:
            raise RuntimeError("--expect-file 里的 %r 不在保留集 26 张表里" % (key,))
        expected[key] = int(value)
    return expected


def verify(db: str, expected: Optional[dict[str, int]] = None,
           source_db: Optional[str] = None,
           notes: Optional[list[str]] = None) -> list[str]:
    """断言「副本是干净骨架」。返回问题清单（空 = 通过）。

    默认**不断言绝对行数**——生产库有人天天在用，机型曲线/参数集/地形目录每天都在
    长，写死行数必然假失败。判定只看三类与时间无关的事实：

    1. 26 张保留表都在（缺表 ⇒ 结构不对，登录或计算必断）；
    2. `REQUIRED_NON_EMPTY` 三张非空（迁移历史空=登录被拦，参数集空=算不出，地形目录空=挂载无源）；
    3. 用户数据归零、混合表无用户行（这是清库的直接目的）。

    给了 `source_db` 时再加一条**相对**断言：保留表行数必须与源库一致（清库没碰保留表）。
    这比写死行数可靠得多——源库天天变，比较对象跟着变。

    绝对行数只在显式给了 `expected`（`--expect-file`）时才查，属可选的加固。
    """
    problems: list[str] = []
    notes = notes if notes is not None else []

    actual = row_counts(db, list(KEEP_TABLES))
    for table in KEEP_TABLES:
        if table not in actual:
            problems.append("保留表 %s 在库里不存在" % table)
    for table in REQUIRED_NON_EMPTY:
        got = actual.get(table)
        if got is not None and got == 0:
            problems.append("保留表 %s 为空（登录/计算硬门，必须非空）" % table)

    # 相对断言：与源库逐表比，清库不得改动保留表。
    if source_db:
        src = row_counts(source_db, list(KEEP_TABLES))
        for table in KEEP_TABLES:
            if table in actual and table in src and actual[table] != src[table]:
                problems.append("保留表 %s 行数 %d 与源库 %s 的 %d 不一致"
                                % (table, actual[table], source_db, src[table]))
    else:
        for table in sorted(REFERENCE_SNAPSHOT_20261116):
            got = actual.get(table)
            ref = REFERENCE_SNAPSHOT_20261116[table]
            if got is not None and got != ref:
                notes.append("保留表 %s 有 %d 行（2026-11-16 本机快照为 %d）；"
                             "行数不同是正常的，要严格比对请给 --source-db"
                             % (table, got, ref))

    # 显式断言（可选加固）
    for table, want in sorted((expected or {}).items()):
        got = actual.get(table)
        if got is not None and got != want:
            problems.append("保留表 %s 行数 %d ≠ 指定期望 %d" % (table, got, want))

    # 用户数据必须为空：外键闭包（扣掉混合表与保留集）应全为 0。
    try:
        p = plan(db)
    except RuntimeError as exc:  # 分类漂移等
        problems.append(str(exc))
        return problems
    left = {t: n for t, n in p.rows_before.items() if t in p.clear and n}
    if left:
        problems.append("仍有用户数据未清：%s" % left)
    for table, where in p.mixed.items():
        n = _rows(db, "SELECT COUNT(*) FROM dbo.%s WHERE %s;" % (_q(table), where))
        if n and int(n[0][0]):
            problems.append("混合表 %s 仍有 %s 行用户数据（WHERE %s）"
                            % (table, n[0][0], where))
    return problems


# ── CLI ───────────────────────────────────────────────────────────────────


def _guard(db: str) -> Optional[str]:
    """目标库安全闸：白名单后缀 + 非生产库。返回错误文案或 None。"""
    if not mw.apply_ok(db):
        return "目标库 %s 不在白名单（须以 _verify / _test / _sandbox 结尾）" % db
    if mup_sql.is_prod_db(db):
        return "拒绝操作生产库 %s（生产库只允许 SELECT）" % db
    return None


def main(argv: Optional[list[str]] = None) -> int:
    p = argparse.ArgumentParser(
        description="骨架库构建/校验：COPY_ONLY 还原 → 清用户数据 → 自检（生产库只读）")
    p.add_argument("--db", required=True,
                   help="目标副本库（必须以 _verify / _test / _sandbox 结尾）")
    p.add_argument("--backup-dir", default=None,
                   help="同时做 COPY_ONLY 备份+还原时，副本库物理文件的落地目录（服务器可见路径）")
    p.add_argument("--prod-db", default=None,
                   help="备份源生产库（缺省取唯一的 MUP_PROD_DBS 成员）")
    p.add_argument("--replace", action="store_true",
                   help="允许 RESTORE 覆盖已存在的副本库")
    p.add_argument("--dry-run", action="store_true",
                   help="只打印将清的表和行数，不写库")
    p.add_argument("--verify", action="store_true",
                   help="只校验（保留表存在且硬门非空、用户数据已清），不写库")
    p.add_argument("--source-db", default=None,
                   help="--verify 的相对基线：保留表行数应与该库一致。注意比的是"
                        "**当前**源库，源库若正在被写入会出现假差异；紧接备份后跑最准")
    p.add_argument("--expect-file", default=None,
                   help="可选加固：JSON 指定保留表的绝对期望行数（{'keep_rows': {...}} 或扁平）")
    p.add_argument("--sql-out", default=None,
                   help="把待执行清库 SQL 写到该文件（便于 DBA 审核）")
    p.add_argument("--json", action="store_true", help="输出 JSON 报告")
    args = p.parse_args(argv)

    bad = _guard(args.db)
    if bad:
        print("[FAIL] " + bad)
        return 2

    if args.verify:
        notes: list[str] = []
        try:
            problems = verify(args.db, load_expected(args.expect_file),
                              source_db=args.source_db, notes=notes)
        except Exception as exc:  # noqa: BLE001
            print("[FAIL] 校验无法完成: %s" % exc)
            return 3
        if notes:
            print("[NOTE] %d 项与本机 2026-11-16 快照不同（不影响判定）：" % len(notes))
            for item in notes:
                print("  - " + item)
        if problems:
            print("[FAIL] 校验未通过（%d 项）：" % len(problems))
            for item in problems:
                print("  - " + item)
            return 4
        print("[OK] 保留表齐备、硬门非空、用户数据已清")
        return 0

    report: dict = {"db": args.db, "dry_run": bool(args.dry_run)}

    if args.backup_dir:
        if args.dry_run:
            print("[dry-run] 将执行：COPY_ONLY 备份 → RESTORE WITH MOVE → 清库")
        else:
            try:
                prod = source_prod_db(args.prod_db)
                if mup_sql.is_prod_db(args.db) or args.db.lower() == prod.lower():
                    print("[FAIL] 目标库与生产库同名: %s" % args.db)
                    return 2
                print(build_copy_db(args.db, prod, Path(args.backup_dir), replace=args.replace))
            except Exception as exc:  # noqa: BLE001
                print("[FAIL] 建副本库失败: %s" % exc)
                return 3

    try:
        p_ = plan(args.db)
    except Exception as exc:  # noqa: BLE001
        print("[FAIL] 无法规划清库集合: %s" % exc)
        return 3

    report["plan"] = p_.as_dict()
    print("整表清空 %d 张，按行清空 %d 张，整表保留 %d 张"
          % (len(p_.clear), len(p_.mixed), len(p_.keep)))
    total_clear = sum(p_.rows_before.get(t, 0) for t in p_.clear)
    print("待清用户行数（整表）: %d" % total_clear)
    if p_.unclassified:
        print("未分类表（闭包外且不在保留集，原样不动）: %s" % ", ".join(p_.unclassified))
    if p_.missing_keep:
        print("[WARN] 保留集里有 %d 张表在目标库不存在: %s"
              % (len(p_.missing_keep), ", ".join(p_.missing_keep)))
    print("整表保留集合:")
    for t in p_.keep:
        print("  %-42s %6d" % (t, p_.rows_before.get(t, 0)))
    if p_.mixed:
        print("按行清空（保留种子行）:")
        for t, w in sorted(p_.mixed.items()):
            user_rows = _rows(args.db, "SELECT COUNT(*) FROM dbo.%s WHERE %s;" % (_q(t), w))
            print("  %-42s %6d 行 / 共 %d 行, WHERE %s"
                  % (t, int(user_rows[0][0]) if user_rows else -1,
                     p_.rows_before.get(t, 0), w))

    if args.dry_run:
        sql = build_clear_sql(p_.clear, p_.mixed)
        if args.sql_out:
            Path(args.sql_out).write_text(sql, encoding="utf-8")
            print("[dry-run] 清库 SQL 已写到 %s" % args.sql_out)
        if args.json:
            print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0

    try:
        deleted = clear_db(p_, sql_out=Path(args.sql_out) if args.sql_out else None)
    except Exception as exc:  # noqa: BLE001
        print("[FAIL] 清空失败: %s" % exc)
        return 3
    report["deleted"] = deleted
    changed = {k: v for k, v in deleted.items() if v}
    print("本次删除行数合计 %d（%d 张表有变更）" % (sum(deleted.values()), len(changed)))
    if changed:
        for t, n in sorted(changed.items()):
            print("  %-42s %6d" % (t, n))
    else:
        print("  （0 行变更 ⇒ 已是骨架态，幂等）")

    # 自检：保留表行数不变 + 清空表归零 + 混合表只剩种子行。
    after = row_counts(args.db, sorted(p_.rows_before))
    report["rows_after"] = {k: v for k, v in sorted(after.items()) if v}
    problems: list[str] = []
    for t in p_.keep:
        if after.get(t, 0) != p_.rows_before.get(t, 0):
            problems.append("保留表 %s 行数被改动：%d → %d"
                            % (t, p_.rows_before.get(t, 0), after.get(t, 0)))
    leftover = {t: after.get(t, 0) for t in p_.clear if after.get(t, 0)}
    if leftover:
        problems.append("仍有非空的用户数据表：%s" % leftover)
    print("保留表行数（应与清理前一致）:")
    for t in p_.keep:
        print("  %-42s %6d" % (t, after.get(t, 0)))
    if problems:
        print("[FAIL] 自检未通过：")
        for item in problems:
            print("  - " + item)
        if args.json:
            print(json.dumps(report, ensure_ascii=False, indent=2))
        return 4
    print("[OK] 骨架库就绪。建议接着跑：--verify")
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
