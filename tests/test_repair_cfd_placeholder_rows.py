# encoding: utf-8
"""tools/repair_cfd_placeholder_rows.py 单元测试（不连库：假查询层 mock mw 读写通道）。

覆盖任务口径的 7 条 + CLI 边界：
1. 扫描形状：CFD 左连接两表，能同时命中「缺 CFDOutputs」「缺 PostCFDOutputs」「两者都缺」；
2. dry-run 不执行任何写语句（_run_sql 零调用）；
3. ambiguous（>1 行 / status≠0 / 结果列非 NULL）不生成 INSERT 且计入报告；
4. 生产库 MUPLocalDb → apply 被拒；*_verify 放行；非白名单/非法标识符也被拒；
5. INSERT 形状：与 mup_cfd_import._outputs_sql 逐字节一致（新 GUID、ExecutionStatus=0、
   CFDOutputs 8 个 NULL 列 / PostCFDOutputs 5 个 NULL 列、CFD_Id 指向既有 CFD）；
6. 写后复核失败 → 自动执行 rollback.sql（按本次生成的行 Id 删除）；
7. 幂等：修复后（干净占位行）二次 dry-run 报 0 缺行；
8. 站点解析通道（--site 中文 hex / 不存在 / 多行歧义）与站点子树过滤形状；
9. CLI：--help 可用；生产库 --apply 在不触库的前提下折成清晰错误（无 traceback）。

复核缺口补测（2026-11-09 追加，00290ee 复审发现，只补测试不改工具行为）：
F1. 回滚谓词：DELETE 必须含 `WHERE Id IN (` 且不含 `WHERE CFD_Id IN`，字面量恰为本次
    生成的 row_id、不含任何既有行 Id；
F2. 扫描/统计计数漂移闸门：(a) scan 说 0 行而统计返回 1 行（并发写疑点）、
    (b) scan 2 行 vs 统计 1 行 —— 两条都要整体中止（DB_GUARD，message 含「不一致」）；
F3. 统计 SQL 文本锁：`SUM(CASE WHEN ISNULL(ExecutionStatus,-1)<>0 …)` 哨兵子串
    （NULL ExecutionStatus 按非 0 处理的口径落点）在两表统计查询里都必须存在。
"""
import contextlib
import json
import os
import re
import subprocess
import sys
import unittest.mock
from pathlib import Path

import pytest

PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_DIR not in sys.path:
    sys.path.insert(0, PROJECT_DIR)
sys.path.insert(0, os.path.join(PROJECT_DIR, "tools"))

import mup_cfd_import as cf  # noqa: E402
import mup_weather_import as mw  # noqa: E402
import repair_cfd_placeholder_rows as rc  # noqa: E402

DB = "MUPLocalDb_gui9_verify"
SITE_ID = "11111111-1111-1111-1111-111111111111"
SITE_NAME = "ExcelP0样例站"
CFD_A = "aaaaaaaa-0000-0000-0000-000000000001"  # 缺 CFDOutputs
CFD_B = "bbbbbbbb-0000-0000-0000-000000000002"  # 缺 PostCFDOutputs
CFD_C = "cccccccc-0000-0000-0000-000000000003"  # 两者都缺
CFD_D = "dddddddd-0000-0000-0000-000000000004"  # 干净占位行（对照，不动）
CFD_E = "eeeeeeee-0000-0000-0000-000000000005"  # CFDOutputs 2 行（歧义）
CFD_F = "ffffffff-0000-0000-0000-000000000006"  # CFDOutputs status≠0（歧义）
CFD_G = "abababab-0000-0000-0000-000000000007"  # CFDOutputs 结果列非 NULL（歧义）

GUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)


def scan_row(cfd_id, n_out, n_post):
    return [cfd_id, "DASCFDObjectDataContainer", str(n_out), str(n_post)]


def out_stat(cfd_id, count=1, bad=0, nonnull=(0,) * 8):
    return [cfd_id, str(count), str(bad)] + [str(n) for n in nonnull]


def post_stat(cfd_id, count=1, bad=0, nonnull=(0,) * 5):
    return [cfd_id, str(count), str(bad)] + [str(n) for n in nonnull]


class FakeDb:
    """按 SQL 形状分发的最小假查询层；_run_sql 记录批次，INSERT 执行后翻转到「已写入」态。

    scan/out_stats/post_stats 是扫描期应答；*_after 是 INSERT 批次执行后的应答
    （写后复核走同一形状的统计 SQL，用翻转态模拟「行已经写进去」/「写进去的不是占位行」）。
    """

    def __init__(self, scan=(), out_stats=(), post_stats=(), attribution=(),
                 site_lookup=(), out_stats_after=(), post_stats_after=()):
        self.scan = list(scan)
        self.out_stats = list(out_stats)
        self.post_stats = list(post_stats)
        self.attribution = list(attribution)
        self.site_lookup = list(site_lookup)
        self.out_stats_after = list(out_stats_after)
        self.post_stats_after = list(post_stats_after)
        self.executed = []      # mw._run_sql 收到的批次（写语句审计）
        self.queries = []       # mw._query_rows 收到的 SQL（形状断言）
        self.insert_seen = False

    def query_rows(self, db, sql, timeout=120, var_width=None):
        self.queries.append(sql)
        if "LEFT JOIN dbo.CFDOutputs" in sql:
            assert "LEFT JOIN dbo.PostCFDOutputs" in sql, "扫描必须同时左连接两张占位表"
            return self.scan
        if "FROM dbo.Sites WHERE" in sql:
            return self.site_lookup
        if "JOIN dbo.Sites s" in sql:
            return self.attribution
        if "GROUP BY CFD_Id" in sql:
            if "FROM dbo.CFDOutputs" in sql:
                return self.out_stats_after if self.insert_seen else self.out_stats
            if "FROM dbo.PostCFDOutputs" in sql:
                return self.post_stats_after if self.insert_seen else self.post_stats
        raise AssertionError("FakeDb 不认识的 SQL 形状: " + sql)

    def run_sql(self, db, sql, timeout=120):
        self.executed.append(sql)
        if "INSERT INTO dbo." in sql:
            self.insert_seen = True
        return True, "", ""


@contextlib.contextmanager
def patched(fake):
    """把假查询层接到 mw 的读写通道上（工具只经由 mw 层触库）。"""
    with unittest.mock.patch.object(mw, "_query_rows", fake.query_rows), \
         unittest.mock.patch.object(mw, "_run_sql", fake.run_sql):
        yield fake


def base_fixture():
    """A 缺 CFDOutputs / B 缺 PostCFDOutputs / C 都缺 / D 干净（三类缺行 + 对照同库）。"""
    return FakeDb(
        scan=[scan_row(CFD_A, 0, 1), scan_row(CFD_B, 1, 0),
              scan_row(CFD_C, 0, 0), scan_row(CFD_D, 1, 1)],
        out_stats=[out_stat(CFD_B), out_stat(CFD_D)],      # B/D 各恰 1 干净行
        post_stats=[post_stat(CFD_A), post_stat(CFD_D)],   # A/D 各恰 1 干净行
        attribution=[[c, SITE_ID, SITE_NAME] for c in (CFD_A, CFD_B, CFD_C, CFD_D)],
        out_stats_after=[out_stat(c) for c in (CFD_A, CFD_B, CFD_C, CFD_D)],
        post_stats_after=[post_stat(c) for c in (CFD_A, CFD_B, CFD_C, CFD_D)])


def repaired_fixture():
    """修复后的库态：四个对象都是干净的 1+1 占位行。"""
    return FakeDb(
        scan=[scan_row(c, 1, 1) for c in (CFD_A, CFD_B, CFD_C, CFD_D)],
        out_stats=[out_stat(c) for c in (CFD_A, CFD_B, CFD_C, CFD_D)],
        post_stats=[post_stat(c) for c in (CFD_A, CFD_B, CFD_C, CFD_D)],
        attribution=[[c, SITE_ID, SITE_NAME] for c in (CFD_A, CFD_B, CFD_C, CFD_D)])


def ambiguous_fixture():
    return FakeDb(
        scan=[scan_row(CFD_E, 2, 0), scan_row(CFD_F, 1, 0),
              scan_row(CFD_G, 1, 0), scan_row(CFD_C, 0, 0)],
        out_stats=[out_stat(CFD_E, count=2), out_stat(CFD_F, bad=1),
                   out_stat(CFD_G, nonnull=(1, 0, 0, 0, 0, 0, 0, 0))],
        post_stats=[],
        attribution=[[c, SITE_ID, SITE_NAME] for c in (CFD_E, CFD_F, CFD_G, CFD_C)],
        post_stats_after=[post_stat(c) for c in (CFD_E, CFD_F, CFD_G, CFD_C)])


def inserts_by_cfd(plan):
    grouped = {}
    for item in plan["inserts"]:
        grouped.setdefault(item["cfd_id"], []).append(item)
    return grouped


# ── 1. 扫描形状：三类缺行同时命中 ─────────────────────────────────────────────
def test_scan_shape_hits_three_missing_classes(monkeypatch, tmp_path):
    with patched(base_fixture()) as fake:
        result = rc.run(db=DB, out_dir=tmp_path)
    assert result.ok, result.message
    data = result.data
    assert data["scanned"] == 4
    missing = {e["cfd_id"]: e["missing_tables"] for e in data["missing"]}
    assert missing == {CFD_A: ["CFDOutputs"],
                       CFD_B: ["PostCFDOutputs"],
                       CFD_C: ["CFDOutputs", "PostCFDOutputs"]}
    # D 是干净占位行，不进 missing
    assert CFD_D not in missing
    for entry in data["missing"]:
        assert entry["site"] == SITE_NAME and entry["site_id"] == SITE_ID
    # 扫描 SQL 形状：CFD 左连接两表 + COUNT(DISTINCT)（防 2×2 笛卡尔计数）
    # 无 --site 时第一条查询就是全库扫描
    scan_sql = fake.queries[0]
    assert "FROM dbo.CFD c" in scan_sql
    assert "LEFT JOIN dbo.CFDOutputs o ON o.CFD_Id=c.Id" in scan_sql
    assert "LEFT JOIN dbo.PostCFDOutputs p ON p.CFD_Id=c.Id" in scan_sql
    assert "COUNT(DISTINCT o.Id)" in scan_sql and "COUNT(DISTINCT p.Id)" in scan_sql
    assert "GROUP BY c.Id, c.Discriminator" in scan_sql
    # 无 --site 时全库扫描：不带站点子树过滤
    assert "cs.Parent_Id" not in scan_sql


# ── 2. dry-run 不执行任何写语句 ──────────────────────────────────────────────
def test_dry_run_executes_no_writes(monkeypatch, tmp_path):
    with patched(base_fixture()) as fake:
        result = rc.run(db=DB, out_dir=tmp_path)
    assert result.ok
    assert result.data["plan"]["insert_count"] == 4  # A:1 + B:1 + C:2
    assert fake.executed == [], "dry-run 绝不能执行任何 SQL 批次"
    assert fake.insert_seen is False


# ── 3. ambiguous：不生成 INSERT，只报告 ──────────────────────────────────────
def test_ambiguous_reported_without_inserts(monkeypatch, tmp_path):
    with patched(ambiguous_fixture()) as fake:
        result = rc.run(db=DB, out_dir=tmp_path)
    assert result.ok
    data = result.data
    ambiguous = {e["cfd_id"]: e["ambiguous_tables"] for e in data["ambiguous"]}
    assert set(ambiguous) == {CFD_E, CFD_F, CFD_G}
    assert ambiguous[CFD_E]["CFDOutputs"] == ["该表有 2 行（>1）"]
    assert any("ExecutionStatus≠0" in r for r in ambiguous[CFD_F]["CFDOutputs"])
    assert any("Mesh" in r for r in ambiguous[CFD_G]["CFDOutputs"])
    # 歧义表不生成 INSERT；但各自缺 PostCFDOutputs 仍照常补（分类逐表独立）
    grouped = inserts_by_cfd(data["plan"])
    for cfd in (CFD_E, CFD_F, CFD_G):
        assert [i["table"] for i in grouped[cfd]] == ["PostCFDOutputs"]
    assert [i["table"] for i in grouped[CFD_C]] == ["CFDOutputs", "PostCFDOutputs"]
    assert data["plan"]["insert_count"] == 5
    assert fake.executed == []


# ── 4. apply 白名单：生产库拒绝 / *_verify 放行 ──────────────────────────────
def test_apply_prod_db_rejected_before_any_db_touch(monkeypatch, tmp_path):
    with patched(base_fixture()) as fake:
        result = rc.run(db="MUPLocalDb", apply=True, out_dir=tmp_path)
    assert not result.ok and result.code == mw.ImportCode.DB_GUARD
    assert "生产库" in result.message
    assert fake.executed == [], "生产库拒绝必须发生在任何读库动作之前（零接触）"
    assert fake.queries == []


def test_apply_nonwhitelist_and_bad_identifier_rejected(monkeypatch, tmp_path):
    with patched(base_fixture()) as fake:
        bad_list = rc.run(db="MUPLocalDb_dev", apply=True, out_dir=tmp_path)
        bad_name = rc.run(db="MUPLocal Db", apply=False, out_dir=tmp_path)
    assert not bad_list.ok and bad_list.code == mw.ImportCode.DB_GUARD
    assert "允许列表" in bad_list.message
    assert not bad_name.ok and bad_name.code == mw.ImportCode.DB_GUARD
    assert fake.executed == [] and fake.queries == []


def test_apply_verify_db_allowed(monkeypatch, tmp_path):
    with patched(base_fixture()) as fake:
        result = rc.run(db=DB, apply=True, out_dir=tmp_path)
    assert result.ok, result.message
    assert len(fake.executed) == 1, "所有 INSERT 必须在同一个事务批次里"
    batch = fake.executed[0]
    assert "BEGIN TRANSACTION" in batch and "COMMIT" in batch
    assert "SET XACT_ABORT ON" in batch
    assert batch.count("INSERT INTO dbo.") == 4
    verify = result.data["verify"]
    assert verify["ok"] and verify["objects"] == 4


# ── 5. INSERT 形状：与 _outputs_sql 逐字节一致 ───────────────────────────────
def test_insert_shape_matches_outputs_sql_exactly(monkeypatch, tmp_path):
    with patched(base_fixture()) as fake:
        result = rc.run(db=DB, apply=True, out_dir=tmp_path)
    assert result.ok
    plan = result.data["plan"]
    row_ids = [i["row_id"] for i in plan["inserts"]]
    assert len(row_ids) == len(set(row_ids)), "行 Id 必须是彼此不同的新 GUID"
    for item in plan["inserts"]:
        assert GUID_RE.match(item["row_id"])
        assert item["row_id"] != item["cfd_id"], "占位行 Id 不能复用 CFD.Id"
        assert item["cfd_id"] in {CFD_A, CFD_B, CFD_C}
    grouped = inserts_by_cfd(plan)
    for cfd_id, items in grouped.items():
        # _outputs_sql 作形状 oracle：列顺序 / NULL 集合 / ExecutionStatus=0 必须逐字节一致
        expected = cf._outputs_sql(cfd_id, {
            "outputs_id": next((i["row_id"] for i in items if i["table"] == "CFDOutputs"), "SENTINEL"),
            "post_outputs_id": next((i["row_id"] for i in items if i["table"] == "PostCFDOutputs"), "SENTINEL")})
        for item in items:
            if item["table"] == "CFDOutputs":
                assert item["sql"] == expected[0]
                assert ",NULL,NULL,0,NULL,NULL,NULL,NULL,NULL," in item["sql"]  # 8 个结果列 NULL + status=0
            else:
                assert item["sql"] == expected[1]
                assert ",0,NULL,NULL,NULL,NULL,NULL," in item["sql"]  # 5 个结果列 NULL + status=0
            assert "N'" + cfd_id + "'" in item["sql"], "CFD_Id 必须指向既有 CFD 行"


# ── 6. 写后复核失败 → 自动回滚 ───────────────────────────────────────────────
def test_post_verify_failure_triggers_rollback(monkeypatch, tmp_path):
    fake = base_fixture()
    # INSERT 执行后，写后复核读到「CFDOutputs 2 行」→ 不变量被破坏
    fake.out_stats_after = [out_stat(CFD_C, count=2)]
    with patched(fake):
        result = rc.run(db=DB, apply=True, out_dir=tmp_path)
    assert not result.ok and result.code == mw.ImportCode.VERIFY
    assert "已自动回滚" in result.message
    assert len(fake.executed) == 2, "批次顺序：先 INSERT 事务，后回滚"
    assert "INSERT INTO dbo." in fake.executed[0]
    rollback = fake.executed[1]
    assert "DELETE FROM dbo." in rollback
    plan = result.data["plan"]
    for item in plan["inserts"]:
        assert "N'" + item["row_id"] + "'" in rollback, "回滚必须按本次生成的行 Id 删除"
    assert "BEGIN TRANSACTION" in rollback and "COMMIT" in rollback
    assert result.data["verify"]["rollback"]["executed"] is True


# ── 7. 幂等：修复后二次 dry-run 报 0 缺行 ────────────────────────────────────
def test_second_dry_run_after_repair_reports_zero_missing(monkeypatch, tmp_path):
    with patched(base_fixture()):
        first = rc.run(db=DB, apply=True, out_dir=tmp_path)
    assert first.ok
    with patched(repaired_fixture()) as fake2:
        second = rc.run(db=DB, out_dir=tmp_path / "second")
    assert second.ok
    assert second.data["missing"] == [] and second.data["ambiguous"] == []
    assert second.data["scanned"] == 4
    assert second.data["plan"]["insert_count"] == 0
    assert fake2.executed == []


def test_apply_with_zero_missing_is_noop(monkeypatch, tmp_path):
    with patched(repaired_fixture()) as fake:
        result = rc.run(db=DB, apply=True, out_dir=tmp_path)
    assert result.ok and "未执行任何写入" in result.message
    assert fake.executed == []


# ── 8. 站点解析通道与子树过滤 ────────────────────────────────────────────────
def test_site_filter_uses_name_or_id_channel(monkeypatch, tmp_path):
    fake = base_fixture()
    fake.site_lookup = [[SITE_ID, SITE_NAME]]
    with patched(fake):
        result = rc.run(db=DB, site=SITE_NAME, out_dir=tmp_path)
    assert result.ok
    resolve_sql, scan_sql = fake.queries[0], fake.queries[1]
    # 中文站点名走 _sql_text 的 hex 通道（防 GBK stdin 改写）
    assert "CONVERT(nvarchar(max), 0x" in resolve_sql
    assert "cs.Parent_Id=N'" + SITE_ID + "'" in scan_sql, "扫描必须限定到站点子树"


def test_site_filter_ascii_selector_matches_id_branch(monkeypatch, tmp_path):
    fake = base_fixture()
    fake.site_lookup = [[SITE_ID, SITE_NAME]]
    with patched(fake):
        result = rc.run(db=DB, site=SITE_ID, out_dir=tmp_path)
    assert result.ok
    assert "OR Id=N'" + SITE_ID + "'" in fake.queries[0]


def test_site_not_found_and_ambiguous_fail_closed(monkeypatch, tmp_path):
    empty = base_fixture()
    empty.site_lookup = []
    multi = base_fixture()
    multi.site_lookup = [[SITE_ID, SITE_NAME], ["22222222-2222-2222-2222-222222222222", SITE_NAME]]
    with patched(empty):
        missing = rc.run(db=DB, site="不存在的站", out_dir=tmp_path)
    assert not missing.ok and missing.code == mw.ImportCode.INPUT
    assert "站点不存在" in missing.message
    with patched(multi):
        ambiguous = rc.run(db=DB, site=SITE_NAME, out_dir=tmp_path)
    assert not ambiguous.ok and ambiguous.code == mw.ImportCode.INPUT
    assert "命中 2 行" in ambiguous.message


# ── 9. 不存在的库名：清晰错误而不是 traceback ────────────────────────────────
def test_unreachable_db_reports_clean_error(monkeypatch, tmp_path):
    def boom(db, sql, timeout=120, var_width=None):
        raise RuntimeError("Database 'NoSuchDb_zcode_verify' does not exist. "
                           "Make sure that the name is entered correctly.")
    with unittest.mock.patch.object(mw, "_query_rows", boom):
        result = rc.run(db="NoSuchDb_zcode_verify", out_dir=tmp_path)
    assert not result.ok and result.code == mw.ImportCode.DB_GUARD
    assert "does not exist" in result.message, "底层错误原文要活着出来"


# ── 10. 产物文件：apply.sql / rollback.sql / plan.json ───────────────────────
def test_artifacts_written_for_dry_run(monkeypatch, tmp_path):
    with patched(base_fixture()):
        result = rc.run(db=DB, out_dir=tmp_path)
    assert result.ok
    plan = result.data["plan"]
    apply_sql = (tmp_path / "apply.sql").read_text(encoding="utf-8")
    rollback_sql = (tmp_path / "rollback.sql").read_text(encoding="utf-8")
    assert apply_sql == plan["apply_sql"]
    assert rollback_sql == plan["rollback_sql"]
    assert apply_sql.count("INSERT INTO dbo.CFDOutputs") == 2
    assert apply_sql.count("INSERT INTO dbo.PostCFDOutputs") == 2
    for item in plan["inserts"]:
        assert "N'" + item["row_id"] + "'" in rollback_sql
    assert rollback_sql.count("DELETE FROM dbo.CFDOutputs") == 1
    assert rollback_sql.count("DELETE FROM dbo.PostCFDOutputs") == 1
    payload = json.loads((tmp_path / "plan.json").read_text(encoding="utf-8"))
    assert payload["ok"] is True and payload["mode"] == "dry-run"
    for key in ("ok", "mode", "db", "scanned", "missing", "ambiguous", "plan", "out_dir"):
        assert key in payload


# ── 11. CLI：--help / 生产库拒写的清晰错误 ───────────────────────────────────
def _cli(*args):
    env = dict(os.environ, PYTHONIOENCODING="utf-8")
    script = os.path.join(PROJECT_DIR, "tools", "repair_cfd_placeholder_rows.py")
    proc = subprocess.run([sys.executable, script, *args],
                          capture_output=True, env=env, timeout=180)
    return proc.returncode, proc.stdout.decode("utf-8", "replace"), proc.stderr.decode("utf-8", "replace")


def test_cli_help_works():
    code, out, err = _cli("--help")
    assert code == 0
    assert "--db" in out and "--apply" in out and "--site" in out
    assert "Traceback" not in out + err


def test_cli_prod_apply_rejected_with_clean_json_error():
    # 生产库拒绝发生在任何读库之前：这个子进程全程不触 DB
    code, out, err = _cli("--db", "MUPLocalDb", "--apply", "--json")
    assert code == 4
    payload = json.loads(out)
    assert payload["ok"] is False and payload["code"] == "db_guard"
    assert "生产库" in payload["message"]
    assert "Traceback" not in out + err


def test_cli_bad_db_name_rejected_without_traceback():
    code, out, err = _cli("--db", "bad name with spaces", "--json")
    assert code == 4
    payload = json.loads(out)
    assert payload["ok"] is False
    assert "Traceback" not in out + err


# ── 12. 复核缺口补测（F1/F2/F3，只补测试不改工具行为）────────────────────────

def test_rollback_deletes_only_by_generated_row_ids(monkeypatch, tmp_path):
    """F1：回滚谓词必须按本次生成的行 Id（WHERE Id IN），绝不按 CFD_Id。

    变异对照：把 WHERE Id IN 改成 WHERE CFD_Id IN（实库将删不到任何行）→ 本条必须变红。
    """
    with patched(base_fixture()):
        result = rc.run(db=DB, out_dir=tmp_path)
    assert result.ok
    rollback = result.data["plan"]["rollback_sql"]
    row_ids_by_table = {}
    for items in inserts_by_cfd(result.data["plan"]).values():
        for item in items:
            row_ids_by_table.setdefault(item["table"], []).append(item["row_id"])
    for table in ("CFDOutputs", "PostCFDOutputs"):
        prefix = "DELETE FROM dbo." + table
        line = next(line for line in rollback.splitlines() if line.startswith(prefix))
        assert "WHERE Id IN (" in line, "回滚必须按本次生成的行 Id 删除"
        assert "WHERE CFD_Id" not in line, "按 CFD_Id 删在实库删不到目标行"
        literals = re.findall(r"N'([0-9a-fA-F-]{36})'", line)
        assert sorted(literals) == sorted(row_ids_by_table[table]), \
            "DELETE 字面量必须恰好是本次新生成的 row_id"
        assert len(literals) == len(row_ids_by_table[table]), "不允许重复或多余的字面量"
    for existing in (CFD_A, CFD_B, CFD_C, CFD_D):
        assert existing not in rollback, "回滚不得引用任何既有行 Id（CFD_Id 等）"


def test_scan_stats_drift_scan_zero_stats_one_fails_closed(monkeypatch, tmp_path):
    """F2(a)：扫描说 0 行、统计却返回 1 行（并发写疑点）→ 整体中止，不带可疑计数继续。"""
    fake = FakeDb(
        scan=[scan_row(CFD_A, 0, 1), scan_row(CFD_B, 1, 0)],
        # B 有 1 行 ⇒ CFDOutputs 统计查询会发出；应答里多出 scan 说 0 行的 A（漂移）
        out_stats=[out_stat(CFD_B), out_stat(CFD_A)],
        post_stats=[post_stat(CFD_A)],
        attribution=[[c, SITE_ID, SITE_NAME] for c in (CFD_A, CFD_B)])
    with patched(fake):
        result = rc.run(db=DB, out_dir=tmp_path)
    assert not result.ok and result.code == mw.ImportCode.DB_GUARD
    assert "不一致" in result.message
    assert fake.executed == [], "中止时绝不能有任何写语句"


def test_scan_stats_drift_count_mismatch_fails_closed(monkeypatch, tmp_path):
    """F2(b)：扫描 2 行 vs 统计 1 行 → 计数漂移，整体中止。"""
    fake = FakeDb(
        scan=[scan_row(CFD_A, 2, 0)],
        out_stats=[out_stat(CFD_A, count=1)],
        post_stats=[],
        attribution=[[CFD_A, SITE_ID, SITE_NAME]])
    with patched(fake):
        result = rc.run(db=DB, out_dir=tmp_path)
    assert not result.ok and result.code == mw.ImportCode.DB_GUARD
    assert "不一致" in result.message
    assert fake.executed == []


def test_stats_sql_locks_isnull_execution_status_sentinel(monkeypatch, tmp_path):
    """F3：统计 SQL 必须携带 ISNULL(ExecutionStatus,-1) 哨兵（NULL 按 非0/ambiguous 的口径落点）。

    变异对照：把哨兵改成裸 ExecutionStatus<>0 → 本条必须变红。
    """
    with patched(base_fixture()) as fake:
        result = rc.run(db=DB, out_dir=tmp_path)
    assert result.ok
    stats_sqls = [q for q in fake.queries if "GROUP BY CFD_Id" in q]
    assert stats_sqls, "必须发过逐表统计查询"
    for sql in stats_sqls:
        assert "SUM(CASE WHEN ISNULL(ExecutionStatus,-1)<>0 THEN 1 ELSE 0 END)" in sql
    assert any("FROM dbo.CFDOutputs" in sql for sql in stats_sqls)
    assert any("FROM dbo.PostCFDOutputs" in sql for sql in stats_sqls)
