# encoding: utf-8
"""tools/repair_synthesis_placeholder_rows.py 单元测试（不连真库：假查询层 mock mw 读写通道）。

覆盖任务口径：
1. clean 综合不生成任何语句（包含单机型与混合机型两类 clean）；
2. 缺 outputs 的补行形状（锁 WRAnalysis_Id 拼写、ExecutionStatus=0、5 个 NULL 结果列）；
3. 缺 WTT + foreign ref → 深拷贝语句序列与元素 UPDATE 及其 FK 安全逆序回滚；
4. outputs_n>1 / wtt_n=0且refs空/多ref/ref不存在 / wtt_n>=1且含foreign ref / 子树不完整 → ambiguous 且零写；
5. apply 白名单与 fail-fast（生产库 MUPLocalDb / 非白名单 / 非法库名在触库前拒绝，queries==[]、executed==[]）；
6. 写后复核失败 → 自动执行 rollback.sql；
7. --synthesis 过滤（命中单个 / 不存在 / 歧义）；
8. 计数漂移闸门（scan 0 vs stats 1、scan 2 vs stats 1、WTT 漂移，均触发 DB_GUARD）；
9. SQL 文本锁：SUM(CASE WHEN ISNULL(ExecutionStatus,-1)<>0 …) 哨兵；
10. CLI 边界：--help 可用，生产库 --apply 在不触库的前提下折成清晰错误。
"""
import contextlib
import json
import os
import re
import sys
import unittest.mock
from pathlib import Path

import pytest

PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_DIR not in sys.path:
    sys.path.insert(0, PROJECT_DIR)
sys.path.insert(0, os.path.join(PROJECT_DIR, "tools"))

import mup_weather_import as mw  # noqa: E402
import repair_synthesis_placeholder_rows as rs  # noqa: E402

DB = "MUPLocalDb_gui9_verify"
GUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)

SYN_1 = "11111111-0000-0000-0000-000000000001"  # clean (outputs=1, wtt=1)
SYN_2 = "22222222-0000-0000-0000-000000000002"  # clean mixed (outputs=1, wtt=2)
SYN_3 = "33333333-0000-0000-0000-000000000003"  # missing outputs only
SYN_4 = "44444444-0000-0000-0000-000000000004"  # missing wtt only (foreign ref to SYN_1)
SYN_5 = "55555555-0000-0000-0000-000000000005"  # both missing (demo 综合6 形状)
SYN_AMB_OUT = "aaaaaaaa-0000-0000-0000-000000000001"  # outputs_n=2
SYN_AMB_WTT_MULTI = "bbbbbbbb-0000-0000-0000-000000000002"  # wtt_n=0, refs=2
SYN_AMB_WTT_NONE = "cccccccc-0000-0000-0000-000000000003"  # wtt_n=0, refs=0
SYN_AMB_WTT_MISS = "dddddddd-0000-0000-0000-000000000004"  # wtt_n=0, ref 不存在
SYN_AMB_OWN_FOREIGN = "eeeeeeee-0000-0000-0000-000000000005"  # wtt_n=1 但含 foreign ref

WTT_1 = "wtt11111-0000-0000-0000-000000000001"
WTT_2A = "wtt2222a-0000-0000-0000-000000000002"
WTT_2B = "wtt2222b-0000-0000-0000-000000000003"
WTT_3 = "wtt33333-0000-0000-0000-000000000004"
WTT_FOREIGN = WTT_1  # foreign ref pointing to SYN_1

CERT_SRC = "cert1111-0000-0000-0000-000000000001"
DES_SRC = "des11111-0000-0000-0000-000000000001"
POW_SRC = "pow11111-0000-0000-0000-000000000001"
THR_SRC = "thr11111-0000-0000-0000-000000000001"


def scan_row(syn_id, name, syn_num, n_out, n_wtt):
    return [syn_id, name, str(syn_num), str(n_out), str(n_wtt)]


def out_stat(syn_id, count=1, bad=0, nonnull=(0,) * 5):
    return [syn_id, str(count), str(bad)] + [str(n) for n in nonnull]


def wtt_stat(syn_id, count=1):
    return [syn_id, str(count)]


class FakeDb:
    """按 SQL 形状分发的假查询层。"""

    def __init__(self, scan=(), outputs_stats=(), wtt_stats=(),
                 element_refs=(), wtt_info=(), src_wtt_rows=(),
                 subtree_counts=(("1", "1", "1", "1"),),
                 outputs_stats_after=(), wtt_stats_after=(),
                 elements_after=(), wtt_rows_after=()):
        self.scan = list(scan)
        self.outputs_stats = list(outputs_stats)
        self.wtt_stats = list(wtt_stats)
        self.element_refs = list(element_refs)
        self.wtt_info = list(wtt_info)
        self.src_wtt_rows = list(src_wtt_rows)
        self.subtree_counts = list(subtree_counts)

        # 写入后的状态（用于复核）
        self.outputs_stats_after = list(outputs_stats_after)
        self.wtt_stats_after = list(wtt_stats_after)
        self.elements_after = list(elements_after)
        self.wtt_rows_after = list(wtt_rows_after)

        self.executed = []
        self.queries = []
        self.insert_seen = False

        # 覆写桩
        self.verify_outputs_override = None
        self.verify_wtt_override = None
        self.verify_subtree_override = None
        self.verify_elements_override = None
        self.src_wtt_subtree_override = None

    def query_rows(self, db, sql, timeout=120, var_width=None):
        self.queries.append(sql)

        # sys.columns 校验
        if "FROM sys.columns" in sql:
            for tbl, schema in rs.REQUIRED_TABLE_SCHEMAS:
                if f"t.name=N'{tbl}'" in sql:
                    return [[col, "nvarchar" if t in ("s", "t") else "int"]
                            for col, t in schema.items()]
            return []

        # 综合选择器解析（严格锁定 hex 通道，拒绝 N'中文' 裸字面量）
        if "FROM dbo.WRAAnalysis WHERE" in sql:
            out = []
            for item in self.scan:
                syn_id, name, syn_num = item[0], item[1], item[2]
                name_clause = f"Name={mw._sql_text(name)}"
                id_clause = f"Id={mw._sql_literal(syn_id)}"
                num_clause = f"SynthesisNumber={syn_num}"
                if name_clause in sql or id_clause in sql or num_clause in sql:
                    out.append([syn_id, name])
            return out

        # 扫描 counts
        if "FROM dbo.WRAAnalysis a" in sql and "LEFT JOIN dbo.WROutputs o" in sql:
            if "WHERE a.Id=" in sql:
                sid = sql.split("WHERE a.Id=N'")[1].split("'")[0]
                return [r for r in self.scan if r[0] == sid]
            return self.scan

        # outputs 统计与写后复核查询
        if "FROM dbo.WROutputs" in sql:
            if "WHERE WRAnalysis_Id=" in sql:
                if self.verify_outputs_override is not None:
                    return self.verify_outputs_override
                sid = sql.split("WHERE WRAnalysis_Id=N'")[1].split("'")[0]
                if self.insert_seen:
                    if self.outputs_stats_after:
                        matched = [r for r in self.outputs_stats_after if r[0] == sid]
                        if matched:
                            return matched
                    return [out_stat(sid, count=1, bad=0)]
                matched = [r for r in self.outputs_stats if r[0] == sid]
                return matched
            if "GROUP BY WRAnalysis_Id" in sql:
                if self.insert_seen and self.outputs_stats_after:
                    return self.outputs_stats_after
                return self.outputs_stats

        # wtt 统计
        if "FROM dbo.WRAWTType" in sql and "GROUP BY WRAAnalysis_Id" in sql:
            if self.insert_seen and self.wtt_stats_after:
                return self.wtt_stats_after
            return self.wtt_stats

        # 元素引用汇总
        if "FROM dbo.WRAAnalysisElements" in sql and "GROUP BY WRAAnalysis_Id" in sql:
            return self.element_refs

        # WRAWTType 信息查询
        if "FROM dbo.WRAWTType w" in sql and "LEFT JOIN dbo.WRAAnalysis a" in sql:
            return self.wtt_info

        # 源 WRAWTType 子树外键查询
        if "SELECT Id, Certification_Id, Design_Id, PowerCurves_Id, ThrustCurves_Id FROM dbo.WRAWTType WHERE Id=" in sql:
            return self.src_wtt_rows

        # 子树 4 行存在性检查
        if "SELECT (SELECT COUNT(*) FROM dbo.WTTypeCertification" in sql:
            if self.insert_seen and self.verify_subtree_override is not None:
                return self.verify_subtree_override
            if not self.insert_seen and self.src_wtt_subtree_override is not None:
                return self.src_wtt_subtree_override
            return self.subtree_counts

        # 写后复核：WRAWTType 行查询
        if "FROM dbo.WRAWTType WHERE WRAAnalysis_Id=" in sql:
            if self.verify_wtt_override is not None:
                return self.verify_wtt_override
            if self.wtt_rows_after:
                return self.wtt_rows_after
            sid = sql.split("WHERE WRAAnalysis_Id=N'")[1].split("'")[0]
            for batch in self.executed:
                m = re.search(
                    r"INSERT INTO dbo\.WRAWTType \([^)]*\) SELECT N'([^']+)', [^,]*, [^,]*, [^,]*, [^,]*, N'([^']+)', N'([^']+)', N'([^']+)', N'([^']+)', N'([^']+)'",
                    batch,
                )
                if m:
                    new_wtt, new_cert, new_des, new_pow, new_thr, syn_id = m.groups()
                    if syn_id.lower() == sid.lower():
                        return [[new_wtt, new_cert, new_des, new_pow, new_thr]]
            return []

        # 写后复核：元素汇总
        if "FROM dbo.WRAAnalysisElements WHERE WRAAnalysis_Id=" in sql:
            if self.verify_elements_override is not None:
                return self.verify_elements_override
            if self.insert_seen:
                return [["6", "0"]]
            return self.elements_after

        raise AssertionError(f"FakeDb 未模拟的 SQL 形状: {sql}")

    def run_sql(self, db, sql, timeout=120):
        self.executed.append(sql)
        if "INSERT INTO dbo." in sql or "UPDATE dbo." in sql:
            self.insert_seen = True
        return True, "", ""


@contextlib.contextmanager
def patched(fake: FakeDb):
    with unittest.mock.patch.object(mw, "_query_rows", fake.query_rows), \
         unittest.mock.patch.object(mw, "_run_sql", fake.run_sql):
        yield fake


def standard_fixture():
    """包含各类综合对象的标准库态：

    SYN_1: clean 单机型
    SYN_2: clean 混合机型 (2 WTTs)
    SYN_3: 缺 outputs (WTT clean)
    SYN_4: 缺 WTT (foreign ref 指向 SYN_1)
    SYN_5: 缺 outputs + 缺 WTT (demo 综合6 同构)
    """
    scan = [
        scan_row(SYN_1, "综合1", 1, 1, 1),
        scan_row(SYN_2, "综合2", 2, 1, 2),
        scan_row(SYN_3, "综合3", 3, 0, 1),
        scan_row(SYN_4, "综合4", 4, 1, 0),
        scan_row(SYN_5, "综合5", 5, 0, 0),
    ]
    outputs_stats = [
        out_stat(SYN_1),
        out_stat(SYN_2),
        out_stat(SYN_4),
    ]
    wtt_stats = [
        wtt_stat(SYN_1, 1),
        wtt_stat(SYN_2, 2),
        wtt_stat(SYN_3, 1),
    ]
    element_refs = [
        [SYN_1, WTT_1, "6"],
        [SYN_2, WTT_2A, "100"],
        [SYN_2, WTT_2B, "2"],
        [SYN_3, WTT_3, "6"],
        [SYN_4, WTT_FOREIGN, "6"],
        [SYN_5, WTT_FOREIGN, "6"],
    ]
    wtt_info = [
        [WTT_1, SYN_1, "综合1"],
        [WTT_2A, SYN_2, "综合2"],
        [WTT_2B, SYN_2, "综合2"],
        [WTT_3, SYN_3, "综合3"],
    ]
    src_wtt_rows = [
        [WTT_FOREIGN, CERT_SRC, DES_SRC, POW_SRC, THR_SRC],
    ]
    return FakeDb(
        scan=scan,
        outputs_stats=outputs_stats,
        wtt_stats=wtt_stats,
        element_refs=element_refs,
        wtt_info=wtt_info,
        src_wtt_rows=src_wtt_rows,
    )


# --- 1. clean 综合不生成任何语句 --------------------------------------------
def test_clean_syntheses_generate_no_statements():
    """两类 clean（单机型与混合机型）均归入 clean，0 repairable，零写零 SQL。"""
    scan = [
        scan_row(SYN_1, "综合1", 1, 1, 1),
        scan_row(SYN_2, "综合2", 2, 1, 2),
    ]
    fake = FakeDb(
        scan=scan,
        outputs_stats=[out_stat(SYN_1), out_stat(SYN_2)],
        wtt_stats=[wtt_stat(SYN_1, 1), wtt_stat(SYN_2, 2)],
        element_refs=[
            [SYN_1, WTT_1, "6"],
            [SYN_2, WTT_2A, "100"],
            [SYN_2, WTT_2B, "2"],
        ],
        wtt_info=[
            [WTT_1, SYN_1, "综合1"],
            [WTT_2A, SYN_2, "综合2"],
            [WTT_2B, SYN_2, "综合2"],
        ],
    )
    with patched(fake):
        res = rs.build_repair_plan(DB)
        assert res.ok
        data = res.data
        assert data["scanned"] == 2
        assert len(data["clean"]) == 2
        assert len(data["repairable"]) == 0
        assert len(data["ambiguous"]) == 0
        assert data["plan"]["statement_count"] == 0
        assert data["plan"]["apply_sql"] == ""
        assert data["plan"]["rollback_sql"] == ""

        # apply 模式下幂等且 executed 保持空
        app_res = rs.run(DB, apply=True)
        assert app_res.ok
        assert "未执行任何写入（幂等）" in app_res.message
        assert fake.executed == []


# --- 2. 缺 outputs 的补行形状（含 WRAnalysis_Id 拼写）-----------------------
def test_missing_outputs_shape():
    """缺 outputs 补 1 行：ExecutionStatus=0，5 个结果列全 NULL，WRAnalysis_Id 少一个 A。"""
    scan = [scan_row(SYN_3, "综合3", 3, 0, 1)]
    fake = FakeDb(
        scan=scan,
        outputs_stats=[],
        wtt_stats=[wtt_stat(SYN_3, 1)],
        element_refs=[[SYN_3, WTT_3, "6"]],
        wtt_info=[[WTT_3, SYN_3, "综合3"]],
    )
    with patched(fake):
        res = rs.build_repair_plan(DB)
        assert res.ok
        data = res.data
        assert len(data["repairable"]) == 1
        entry = data["repairable"][0]
        assert entry["synthesis_id"] == SYN_3
        assert entry["actions"] == ["outputs_missing"]

        plan = data["plan"]
        assert plan["statement_count"] == 1
        sql = plan["apply_sql"]

        # 锁表名、列名与关键字面量
        assert "INSERT INTO dbo.WROutputs (" in sql
        assert "WRAnalysis_Id" in sql
        assert "WRAAnalysis_Id" not in sql  # 严格锁定拼写少一个 A
        assert "ExecutionStatus,Date,Hour_Start,Global_Duration,Computation_Duration,ErrorCode,WRAnalysis_Id" in sql
        assert ",0,NULL,NULL,NULL,NULL,NULL," in sql
        assert f",N'{SYN_3}');" in sql

        # 回滚锁
        rb_sql = plan["rollback_sql"]
        assert f"DELETE FROM dbo.WROutputs WHERE Id IN (N'" in rb_sql


# --- 3. 缺 WTT + foreign ref → 深拷贝语句序列与元素 UPDATE --------------------
def test_missing_wtt_deep_copy_sequence_and_update():
    """缺 WTT + foreign ref：子树 6 条（含曲线）+ WRAWTType 1 条 + 元素 UPDATE 1 条。"""
    scan = [scan_row(SYN_4, "综合4", 4, 1, 0)]
    fake = FakeDb(
        scan=scan,
        outputs_stats=[out_stat(SYN_4)],
        wtt_stats=[],
        element_refs=[[SYN_4, WTT_FOREIGN, "6"]],
        wtt_info=[[WTT_FOREIGN, SYN_1, "综合1"]],
        src_wtt_rows=[[WTT_FOREIGN, CERT_SRC, DES_SRC, POW_SRC, THR_SRC]],
    )
    with patched(fake):
        res = rs.build_repair_plan(DB)
        assert res.ok
        data = res.data
        assert len(data["repairable"]) == 1
        entry = data["repairable"][0]
        assert entry["synthesis_id"] == SYN_4
        assert entry["actions"] == ["wtt_foreign"]
        assert entry["src_wtt_id"] == WTT_FOREIGN
        assert entry["src_synthesis_name"] == "综合1"
        assert entry["elements_to_update"] == 6

        plan = data["plan"]
        assert plan["statement_count"] == 8
        apply_sql = plan["apply_sql"]

        # 验证语句顺序
        lines = [line.strip() for line in apply_sql.splitlines() if line.strip() and not line.startswith("SET ") and line not in ("BEGIN TRANSACTION;", "COMMIT;")]
        assert len(lines) == 8
        assert lines[0].startswith("INSERT INTO dbo.WTTypeCertification")
        assert f"WHERE Id=N'{CERT_SRC}';" in lines[0]

        assert lines[1].startswith("INSERT INTO dbo.WTTypeDesign")
        assert f"WHERE Id=N'{DES_SRC}';" in lines[1]

        assert lines[2].startswith("INSERT INTO dbo.WTTypeCurveCollection")
        assert f"WHERE Id=N'{POW_SRC}';" in lines[2]

        assert lines[3].startswith("INSERT INTO dbo.WTTypeCurve")
        assert f"WHERE WTTypeCurveCollection_Id=N'{POW_SRC}';" in lines[3]

        assert lines[4].startswith("INSERT INTO dbo.WTTypeCurveCollection")
        assert f"WHERE Id=N'{THR_SRC}';" in lines[4]

        assert lines[5].startswith("INSERT INTO dbo.WTTypeCurve")
        assert f"WHERE WTTypeCurveCollection_Id=N'{THR_SRC}';" in lines[5]

        assert lines[6].startswith("INSERT INTO dbo.WRAWTType")
        assert f"WHERE Id=N'{WTT_FOREIGN}';" in lines[6]
        assert f", N'{SYN_4}', TurbulenceIntensity FROM dbo.WRAWTType" in lines[6]

        assert lines[7].startswith("UPDATE dbo.WRAAnalysisElements SET WindTurbineType_Id=")
        assert f"WHERE WRAAnalysis_Id=N'{SYN_4}' AND WindTurbineType_Id=N'{WTT_FOREIGN}';" in lines[7]

        # 回滚逆序检查
        rollback_sql = plan["rollback_sql"]
        rb_lines = [line.strip() for line in rollback_sql.splitlines() if line.strip() and not line.startswith("SET ") and line not in ("BEGIN TRANSACTION;", "COMMIT;")]
        assert rb_lines[0].startswith("UPDATE dbo.WRAAnalysisElements SET WindTurbineType_Id=")
        assert f"SET WindTurbineType_Id=N'{WTT_FOREIGN}' WHERE WRAAnalysis_Id=N'{SYN_4}'" in rb_lines[0]
        assert rb_lines[1].startswith("DELETE FROM dbo.WTTypeCurve WHERE WTTypeCurveCollection_Id IN (")
        assert rb_lines[2].startswith("DELETE FROM dbo.WRAWTType WHERE Id IN (")
        assert rb_lines[3].startswith("DELETE FROM dbo.WTTypeCurveCollection WHERE Id IN (")
        assert rb_lines[4].startswith("DELETE FROM dbo.WTTypeCertification WHERE Id IN (")
        assert rb_lines[5].startswith("DELETE FROM dbo.WTTypeDesign WHERE Id IN (")


# --- 4. 歧义判定：outputs_n>1 / wtt_n>1 / 多 foreign / ref不存在 / 子树残缺 -------
@pytest.mark.parametrize("scenario, scan_item, out_st, w_st, el_r, w_inf, src_w, sub_counts, expected_reason", [
    (
        "outputs_n>1",
        scan_row(SYN_AMB_OUT, "歧义Outputs", 10, 2, 1),
        [out_stat(SYN_AMB_OUT, count=2)],
        [wtt_stat(SYN_AMB_OUT, 1)],
        [[SYN_AMB_OUT, WTT_1, "6"]],
        [[WTT_1, SYN_AMB_OUT, "歧义Outputs"]],
        [],
        (("1", "1", "1", "1"),),
        "该综合有 2 行 WROutputs（>1，歧义）",
    ),
    (
        "wtt_n=0 但无元素引用",
        scan_row(SYN_AMB_WTT_NONE, "无元素", 11, 1, 0),
        [out_stat(SYN_AMB_WTT_NONE)],
        [],
        [],
        [],
        [],
        (("1", "1", "1", "1"),),
        "WRAWTType 缺行且本综合没有元素引用任何机型快照（歧义）",
    ),
    (
        "wtt_n=0 但元素引用了多个不同 WTT",
        scan_row(SYN_AMB_WTT_MULTI, "多WTT引用", 12, 1, 0),
        [out_stat(SYN_AMB_WTT_MULTI)],
        [],
        [[SYN_AMB_WTT_MULTI, WTT_1, "3"], [SYN_AMB_WTT_MULTI, WTT_2A, "3"]],
        [[WTT_1, SYN_1, "综合1"], [WTT_2A, SYN_2, "综合2"]],
        [],
        (("1", "1", "1", "1"),),
        "本综合元素引用了 2 个不同机型快照（歧义）",
    ),
    (
        "wtt_n=0 但引用的 WTT 在库中不存在",
        scan_row(SYN_AMB_WTT_MISS, "悬空WTT", 13, 1, 0),
        [out_stat(SYN_AMB_WTT_MISS)],
        [],
        [[SYN_AMB_WTT_MISS, "non-existent-wtt-id", "6"]],
        [],
        [],
        (("1", "1", "1", "1"),),
        "在 dbo.WRAWTType 中不存在（悬空引用，歧义）",
    ),
    (
        "wtt_n>=1 但元素引用了 foreign WTT",
        scan_row(SYN_AMB_OWN_FOREIGN, "已有WTT但外连", 14, 1, 1),
        [out_stat(SYN_AMB_OWN_FOREIGN)],
        [wtt_stat(SYN_AMB_OWN_FOREIGN, 1)],
        [[SYN_AMB_OWN_FOREIGN, WTT_1, "6"]],
        [[WTT_1, SYN_1, "综合1"]],
        [],
        (("1", "1", "1", "1"),),
        "WRAWTType 已存在但元素引用了他综合的机型快照",
    ),
    (
        "wtt_n=0 且有 foreign ref 但源子树行缺失",
        scan_row(SYN_4, "子树缺失", 15, 1, 0),
        [out_stat(SYN_4)],
        [],
        [[SYN_4, WTT_FOREIGN, "6"]],
        [[WTT_FOREIGN, SYN_1, "综合1"]],
        [[WTT_FOREIGN, CERT_SRC, DES_SRC, POW_SRC, THR_SRC]],
        (("1", "0", "1", "1"),),  # Design 缺失
        "子树行 WTTypeDesign 不存在",
    ),
])
def test_ambiguous_scenarios_yield_zero_writes(
        scenario, scan_item, out_st, w_st, el_r, w_inf, src_w, sub_counts, expected_reason):
    fake = FakeDb(
        scan=[scan_item],
        outputs_stats=out_st,
        wtt_stats=w_st,
        element_refs=el_r,
        wtt_info=w_inf,
        src_wtt_rows=src_w,
        subtree_counts=sub_counts,
    )
    with patched(fake):
        res = rs.build_repair_plan(DB)
        assert res.ok
        data = res.data
        assert len(data["ambiguous"]) == 1
        assert len(data["repairable"]) == 0
        amb = data["ambiguous"][0]
        assert any(expected_reason in r for r in amb["reasons"])
        assert data["plan"]["statement_count"] == 0
        assert data["plan"]["apply_sql"] == ""


# --- 5. apply 白名单与 fail-fast --------------------------------------------
def test_apply_whitelist_and_fail_fast():
    """生产库 MUPLocalDb、非法库名、非白名单库在 --apply 时触库前 fail-fast。"""
    fake = FakeDb()
    with patched(fake):
        # 1. 生产库直接 DB_GUARD
        res1 = rs.run("MUPLocalDb", apply=True)
        assert not res1.ok
        assert res1.code == mw.ImportCode.DB_GUARD
        assert "拒绝写生产库" in res1.message
        assert fake.queries == []
        assert fake.executed == []

        # 2. 生产库大小写变体
        res2 = rs.run("muplocaldb", apply=True)
        assert not res2.ok
        assert res2.code == mw.ImportCode.DB_GUARD
        assert fake.queries == []
        assert fake.executed == []

        # 3. 非白名单库
        res3 = rs.run("MUPLocalDb_production_test2", apply=True)
        assert not res3.ok
        assert res3.code == mw.ImportCode.DB_GUARD
        assert fake.queries == []
        assert fake.executed == []

        # 4. 非法标识符（含分号 SQL 注入尝试）
        res4 = rs.run("MUPLocalDb_verify; DROP TABLE dbo.WROutputs;", apply=True)
        assert not res4.ok
        assert fake.queries == []
        assert fake.executed == []


# --- 6. 写后复核失败自动回滚 ------------------------------------------------
def test_post_verify_failure_auto_rollback():
    """写后复核 WTT 快照 Id 不匹配时自动执行 rollback.sql 并返回 VERIFY。"""
    fake = standard_fixture()
    fake.verify_wtt_override = [["wrong-wtt-id", "cert", "des", "pow", "thr"]]

    with patched(fake):
        res = rs.run(DB, synthesis=SYN_5, apply=True)
        assert not res.ok
        assert res.code == mw.ImportCode.VERIFY
        assert "写后复核失败" in res.message
        assert "已自动回滚" in res.message
        tag = SYN_5[:8]
        assert res.data["verify"]["checks"][f"wtt_id_{tag}"] is False
        assert res.data["verify"]["checks"][f"outputs_count_{tag}"] is True
        assert res.data["verify"]["rollback"]["executed"] is True
        assert res.data["verify"]["rollback"]["ok"] is True
        assert len(fake.executed) == 2
        assert "INSERT INTO dbo.WROutputs" in fake.executed[0]
        assert "DELETE FROM dbo.WROutputs" in fake.executed[1]


def test_post_verify_bad_execution_status_triggers_rollback():
    """复核负例 1：outputs 行存在、count=1、bad_status=1 → VERIFY 且执行 rollback（专杀 M4 变异）。"""
    fake = standard_fixture()
    fake.verify_outputs_override = [out_stat(SYN_5, count=1, bad=1)]  # status 异常
    with patched(fake):
        res = rs.run(DB, synthesis=SYN_5, apply=True)
        assert not res.ok
        assert res.code == mw.ImportCode.VERIFY
        assert "写后复核失败" in res.message
        assert "已自动回滚" in res.message
        tag = SYN_5[:8]
        checks = res.data["verify"]["checks"]
        assert checks[f"outputs_status_{tag}"] is False
        assert checks[f"outputs_count_{tag}"] is True
        assert checks[f"wtt_count_{tag}"] is True  # 证明 WTT 正常，精准由 outputs status 触发
        assert res.data["verify"]["rollback"]["executed"] is True
        assert res.data["verify"]["rollback"]["ok"] is True
        assert len(fake.executed) == 2
        assert "INSERT INTO dbo.WROutputs" in fake.executed[0]
        assert "DELETE FROM dbo.WROutputs" in fake.executed[1]


def test_post_verify_nonnull_result_column_triggers_rollback():
    """复核负例 2：count=1、status=0，但 5 个结果列中任一非 NULL → VERIFY 且执行 rollback。"""
    fake = standard_fixture()
    # 模拟 Date 列非 NULL（nonnull 首列为 1）
    fake.verify_outputs_override = [out_stat(SYN_5, count=1, bad=0, nonnull=(1, 0, 0, 0, 0))]
    with patched(fake):
        res = rs.run(DB, synthesis=SYN_5, apply=True)
        assert not res.ok
        assert res.code == mw.ImportCode.VERIFY
        assert "写后复核失败" in res.message
        assert "已自动回滚" in res.message
        tag = SYN_5[:8]
        checks = res.data["verify"]["checks"]
        assert checks[f"outputs_Date_{tag}"] is False
        assert checks[f"outputs_status_{tag}"] is True
        assert checks[f"outputs_count_{tag}"] is True
        assert res.data["verify"]["rollback"]["executed"] is True
        assert res.data["verify"]["rollback"]["ok"] is True
        assert len(fake.executed) == 2
        assert "DELETE FROM dbo.WROutputs" in fake.executed[1]


def test_post_verify_missing_subtree_triggers_rollback():
    """复核负例 3：子树快照行缺失导致复核失败并触发自动回滚。"""
    fake = standard_fixture()
    fake.verify_subtree_override = [["0", "1", "1", "1"]]  # Cert 子树行缺失
    with patched(fake):
        res = rs.run(DB, synthesis=SYN_5, apply=True)
        assert not res.ok
        assert res.code == mw.ImportCode.VERIFY
        assert "写后复核失败" in res.message
        assert "已自动回滚" in res.message
        tag = SYN_5[:8]
        checks = res.data["verify"]["checks"]
        assert checks[f"subtree_cert_{tag}"] is False
        assert checks[f"subtree_design_{tag}"] is True
        assert res.data["verify"]["rollback"]["executed"] is True
        assert res.data["verify"]["rollback"]["ok"] is True


def test_post_verify_remaining_foreign_elements_triggers_rollback():
    """复核负例 4：元素仍残留 foreign 引用导致复核失败并触发自动回滚。"""
    fake = standard_fixture()
    fake.verify_elements_override = [["5", "1"]]  # 5 个更新成功，1 个仍为 foreign
    with patched(fake):
        res = rs.run(DB, synthesis=SYN_5, apply=True)
        assert not res.ok
        assert res.code == mw.ImportCode.VERIFY
        assert "写后复核失败" in res.message
        assert "已自动回滚" in res.message
        tag = SYN_5[:8]
        checks = res.data["verify"]["checks"]
        assert checks[f"elements_no_foreign_{tag}"] is False
        assert res.data["verify"]["rollback"]["executed"] is True
        assert res.data["verify"]["rollback"]["ok"] is True


def test_post_verify_exception_triggers_safe_rollback():
    """复核负例 3：写后复核若遇到非查询未预期异常（如 _int 抛错），全局保护必须折成 VERIFY 触发回滚（F7）。"""
    fake = standard_fixture()
    # 模拟查询返回畸形非整数数据导致 _int 抛出 RuntimeError
    fake.verify_outputs_override = [[SYN_5, "bad_count", "0", "0", "0", "0", "0", "0"]]
    with patched(fake):
        res = rs.run(DB, synthesis=SYN_5, apply=True)
        assert not res.ok
        assert res.code == mw.ImportCode.VERIFY
        assert "写后复核执行异常" in res.message
        assert "已自动回滚" in res.message
        assert res.data["verify"]["rollback"]["executed"] is True
        assert res.data["verify"]["rollback"]["ok"] is True
        assert len(fake.executed) == 2
        assert "DELETE FROM dbo.WROutputs" in fake.executed[1]


def test_post_verify_query_exception_triggers_safe_rollback():
    """复核负例 4：写后复核查询若直接抛出异常，必须折成 VERIFY 且执行回滚（F7）。"""
    fake = standard_fixture()
    original_query = fake.query_rows

    def broken_query(db, sql, timeout=120, var_width=None):
        if "FROM dbo.WROutputs WHERE WRAnalysis_Id=" in sql:
            raise RuntimeError("模拟复核查询网络中断")
        return original_query(db, sql, timeout=timeout, var_width=var_width)

    fake.query_rows = broken_query
    with patched(fake):
        res = rs.run(DB, synthesis=SYN_5, apply=True)
        assert not res.ok
        assert res.code == mw.ImportCode.VERIFY
        assert "写后复核执行异常" in res.message
        assert "已自动回滚" in res.message
        assert res.data["verify"]["rollback"]["executed"] is True
        assert res.data["verify"]["rollback"]["ok"] is True
        assert len(fake.executed) == 2
        assert "DELETE FROM dbo.WROutputs" in fake.executed[1]


def test_post_verify_internal_exception_does_not_escape():
    """F7 契约：_post_verify 自身必须把内部异常折成 VERIFY（不冒泡），apply_repair 外层只是兜底。

    直接调用 _post_verify，绕过 run()/apply_repair 的第二层 try：若内层 try 被移除，
    异常会直接抛给调用方，本用例即变红（专杀 M-F7）。
    """
    fake = standard_fixture()
    with patched(fake):
        planned = rs.build_repair_plan(DB, synthesis=SYN_5)
        assert planned.ok
        plan = planned.data["plan"]
        fake.verify_outputs_override = [[SYN_5, "bad_count", "0", "0", "0", "0", "0", "0"]]
        res = rs._post_verify(DB, plan)
    assert not res.ok
    assert res.code == mw.ImportCode.VERIFY
    assert "写后复核执行异常" in res.message
    assert res.data.get("verify_exception")
    assert "checks" in res.data


# --- 7. --synthesis 过滤 ---------------------------------------------------
def test_synthesis_filter():
    """--synthesis 限定单个对象：按 Id 或按名称均可正确定位，锁定 hex 通道。"""
    fake = standard_fixture()
    with patched(fake):
        # 1. 按名称过滤
        res1 = rs.build_repair_plan(DB, synthesis="综合5")
        assert res1.ok
        assert res1.data["scanned"] == 1
        assert res1.data["repairable"][0]["synthesis_id"] == SYN_5

        # 断言解析 SQL 必须走 hex 通道（CONVERT(nvarchar(max), 0x...)），且不得含裸 N'综合5' 等非 ASCII 字面量（F6）
        resolve_queries = [q for q in fake.queries if "FROM dbo.WRAAnalysis WHERE" in q]
        assert len(resolve_queries) >= 1
        assert "CONVERT(nvarchar(max), 0x" in resolve_queries[0]
        assert "0x" in resolve_queries[0]
        assert "N'综合5'" not in resolve_queries[0]
        assert not any(ord(c) > 127 for c in resolve_queries[0]), "解析 SQL 不得含任何非 ASCII 字符（防 GBK stdin 改写）"

        # 2. 按 Id 过滤
        res2 = rs.build_repair_plan(DB, synthesis=SYN_1)
        assert res2.ok
        assert res2.data["scanned"] == 1
        assert len(res2.data["clean"]) == 1

        # 3. 不存在的对象抛清晰错
        res3 = rs.build_repair_plan(DB, synthesis="综合999")
        assert not res3.ok
        assert res3.code == mw.ImportCode.INPUT
        assert "综合对象不存在" in res3.message


def test_synthesis_filter_without_hex_channel_is_rejected():
    """若选择器解析不走 hex 通道直拼 N'中文'，会被严格的 FakeDb 拒识（证明 hex 通道有真断言，专杀 M-C）。"""
    fake = standard_fixture()
    # 模拟直接使用 Name=N'综合5' 拼接的错误查询
    sql = "SELECT Id, Name FROM dbo.WRAAnalysis WHERE Name=N'综合5';"
    rows = fake.query_rows(DB, sql)
    # FakeDb 必须拒绝 N'综合5'，返回空
    assert rows == []


# --- 8. 计数漂移闸门 (DB_GUARD) ---------------------------------------------
def test_count_drift_detection_fail_closed():
    """扫描计数与分组统计漂移时整体中止（DB_GUARD）。"""
    # 场景 1: scan 说 outputs=0，但 stats 返回 1 行
    fake1 = FakeDb(
        scan=[scan_row(SYN_3, "综合3", 3, 0, 1)],
        outputs_stats=[out_stat(SYN_3, count=1)],
        wtt_stats=[wtt_stat(SYN_3, 1)],
    )
    with patched(fake1):
        res1 = rs.build_repair_plan(DB)
        assert not res1.ok
        assert res1.code == mw.ImportCode.DB_GUARD
        assert "行数在两次查询之间变化" in res1.message

    # 场景 2: scan 说 outputs=2，但 stats 返回 1 行
    fake2 = FakeDb(
        scan=[scan_row(SYN_1, "综合1", 1, 2, 1)],
        outputs_stats=[out_stat(SYN_1, count=1)],
        wtt_stats=[wtt_stat(SYN_1, 1)],
    )
    with patched(fake2):
        res2 = rs.build_repair_plan(DB)
        assert not res2.ok
        assert res2.code == mw.ImportCode.DB_GUARD
        assert "统计与扫描计数不一致" in res2.message

    # 场景 3: WTT 漂移（scan 0 vs stats 1）
    fake3 = FakeDb(
        scan=[scan_row(SYN_4, "综合4", 4, 1, 0)],
        outputs_stats=[out_stat(SYN_4)],
        wtt_stats=[wtt_stat(SYN_4, 1)],
    )
    with patched(fake3):
        res3 = rs.build_repair_plan(DB)
        assert not res3.ok
        assert res3.code == mw.ImportCode.DB_GUARD
        assert "行数在两次查询之间变化" in res3.message


# --- 9. 回滚谓词与哨兵 SQL 锁 ----------------------------------------------
def test_rollback_predicate_and_sentinel_sql():
    """F1 回滚谓词锁（DELETE 必须含 WHERE Id IN / WTTypeCurveCollection_Id IN，不含既有 Id）；

    F3 统计 SQL 包含 ISNULL(ExecutionStatus,-1)<>0 哨兵。
    """
    fake = standard_fixture()
    with patched(fake):
        res = rs.build_repair_plan(DB, synthesis=SYN_5)
        assert res.ok
        plan = res.data["plan"]
        rb_sql = plan["rollback_sql"]

        # 回滚谓词锁
        assert "DELETE FROM dbo.WROutputs WHERE Id IN (" in rb_sql
        assert "DELETE FROM dbo.WRAWTType WHERE Id IN (" in rb_sql
        assert "DELETE FROM dbo.WTTypeCurveCollection WHERE Id IN (" in rb_sql
        assert "DELETE FROM dbo.WTTypeCurve WHERE WTTypeCurveCollection_Id IN (" in rb_sql
        assert "DELETE FROM dbo.WTTypeCertification WHERE Id IN (" in rb_sql
        assert "DELETE FROM dbo.WTTypeDesign WHERE Id IN (" in rb_sql
        # 绝不全量按综合 Id 删
        assert f"DELETE FROM dbo.WROutputs WHERE WRAnalysis_Id=" not in rb_sql
        assert f"DELETE FROM dbo.WRAWTType WHERE WRAAnalysis_Id=" not in rb_sql

        # 统计 SQL 哨兵锁
        stats_queries = [q for q in fake.queries if "FROM dbo.WROutputs" in q and "GROUP BY WRAnalysis_Id" in q]
        assert len(stats_queries) >= 1
        assert "SUM(CASE WHEN ISNULL(ExecutionStatus,-1)<>0 THEN 1 ELSE 0 END)" in stats_queries[0]


# --- 10. CLI 接口与 --json / --help -----------------------------------------
def test_cli_interface():
    """CLI --help 正常退出；生产库 --apply 折成清晰 JSON 错误。"""
    # --help
    with pytest.raises(SystemExit) as exc:
        rs.main(["--help"])
    assert exc.value.code == 0

    # 生产库 apply 走 main 折成清晰返回码
    fake = FakeDb()
    with patched(fake):
        code = rs.main(["--db", "MUPLocalDb", "--apply", "--json"])
        assert code == 4  # DB_GUARD exit code


# --- 11. sys.columns 缺失列 fail-closed --------------------------------------
def test_sys_columns_mismatch_fails_closed():
    """表列缺失时直接拒绝（fail-closed，防版本漂移）。"""
    fake = standard_fixture()
    original_query = fake.query_rows

    def bad_query(db, sql, timeout=120, var_width=None):
        if "FROM sys.columns" in sql and "t.name=N'WROutputs'" in sql:
            # 缺失 ErrorCode 列
            return [[c, "nvarchar" if t in ("s", "t") else "int"]
                    for c, t in rs.T_OUTPUTS.items() if c != "ErrorCode"]
        return original_query(db, sql, timeout=timeout, var_width=var_width)

    fake.query_rows = bad_query
    with patched(fake):
        res = rs.build_repair_plan(DB)
        assert not res.ok
        assert res.code == mw.ImportCode.DB_GUARD
        assert "表 WROutputs 列与期望不一致" in res.message


# --- 12. DEMO 综合6 全流程 apply 与写后复核成功 -----------------------------
def test_demo_synthesis6_exact_apply_and_verify(tmp_path):
    """DEMO 综合6 同构对象（outputs_missing + wtt_foreign）完整 apply 与复核成功。"""
    fake = standard_fixture()

    # 配置写后复核正常应答
    def smart_query(db, sql, timeout=120, var_width=None):
        if "FROM dbo.WROutputs WHERE WRAnalysis_Id=" in sql:
            return [out_stat(SYN_5, count=1, bad=0)]
        if "FROM dbo.WRAWTType WHERE WRAAnalysis_Id=" in sql:
            # 找到 plan 中生成的 new ids
            new_wtt = fake.plan_items[0]["new_wtt_id"]
            new_cert = fake.plan_items[0]["new_cert_id"]
            new_des = fake.plan_items[0]["new_des_id"]
            new_pow = fake.plan_items[0]["new_pow_id"]
            new_thr = fake.plan_items[0]["new_thr_id"]
            return [[new_wtt, new_cert, new_des, new_pow, new_thr]]
        if "FROM dbo.WRAAnalysisElements WHERE WRAAnalysis_Id=" in sql:
            return [["6", "0"]]
        return fake.query_rows(db, sql, timeout=timeout, var_width=var_width)

    fake.query_rows_impl = smart_query
    fake.plan_items = []

    # 捕获生成的 plan items 用于复核模拟
    original_build = rs.build_repair_plan

    def hook_build(db, synthesis="", out_dir=None):
        res = original_build(db, synthesis=synthesis, out_dir=out_dir)
        if res.ok and res.data.get("plan"):
            fake.plan_items = res.data["plan"]["items"]
        return res

    with unittest.mock.patch.object(rs, "build_repair_plan", hook_build), \
         unittest.mock.patch.object(mw, "_query_rows", smart_query), \
         unittest.mock.patch.object(mw, "_run_sql", fake.run_sql):
        res = rs.run(DB, synthesis=SYN_5, apply=True, out_dir=tmp_path)
        assert res.ok
        assert "修复完成并通过写后复核" in res.message
        assert res.data["verify"]["ok"] is True
        assert len(fake.executed) == 1  # 仅 apply 批次，未触发 rollback
        assert "INSERT INTO dbo.WROutputs" in fake.executed[0]


# --- 13. 修复后二次 dry-run 报 0 需修复（幂等性）------------------------------
def test_second_dry_run_after_repair_reports_zero_repairable(tmp_path):
    """修复后（变成干净占位行与自有 WTT），再次 dry-run 报 0 需修复。"""
    # 模拟修复后的库态：SYN_5 拥有 1 个 outputs 占位行与 1 个自有 WTT
    repaired_scan = [
        scan_row(SYN_1, "综合1", 1, 1, 1),
        scan_row(SYN_2, "综合2", 2, 1, 2),
        scan_row(SYN_5, "综合5", 5, 1, 1),
    ]
    repaired_fake = FakeDb(
        scan=repaired_scan,
        outputs_stats=[out_stat(SYN_1), out_stat(SYN_2), out_stat(SYN_5)],
        wtt_stats=[wtt_stat(SYN_1, 1), wtt_stat(SYN_2, 2), wtt_stat(SYN_5, 1)],
        element_refs=[
            [SYN_1, WTT_1, "6"],
            [SYN_2, WTT_2A, "100"],
            [SYN_2, WTT_2B, "2"],
            [SYN_5, "new-wtt-id", "6"],
        ],
        wtt_info=[
            [WTT_1, SYN_1, "综合1"],
            [WTT_2A, SYN_2, "综合2"],
            [WTT_2B, SYN_2, "综合2"],
            ["new-wtt-id", SYN_5, "综合5"],
        ],
    )
    with patched(repaired_fake):
        res = rs.run(DB, out_dir=tmp_path)
        assert res.ok
        assert len(res.data["repairable"]) == 0
        assert len(res.data["clean"]) == 3
        assert res.data["plan"]["statement_count"] == 0
        assert repaired_fake.executed == []


# --- 14. 产物文件落盘测试 ---------------------------------------------------
def test_artifacts_written_for_dry_run(tmp_path):
    """dry-run 正常落盘 apply.sql / rollback.sql / plan.json。"""
    fake = standard_fixture()
    with patched(fake):
        res = rs.run(DB, synthesis=SYN_5, out_dir=tmp_path)
        assert res.ok
        plan = res.data["plan"]
        apply_sql = (tmp_path / "apply.sql").read_text(encoding="utf-8")
        rollback_sql = (tmp_path / "rollback.sql").read_text(encoding="utf-8")
        plan_json = json.loads((tmp_path / "plan.json").read_text(encoding="utf-8"))

        assert apply_sql == plan["apply_sql"]
        assert rollback_sql == plan["rollback_sql"]
        assert plan_json["ok"] is True
        assert plan_json["mode"] == "dry-run"
        assert len(plan_json["repairable"]) == 1
        assert "verify" in plan_json
        assert plan_json["verify"] is None


# --- 15. 独立变异杀灭测试 ---------------------------------------------------
def test_mutation_2_multi_foreign_wtt_bypass_killed():
    """变异 M2（M-G）：若在 wtt_n=0 且 len(refs)>1 时漏报歧义而错误选择修其中一个，必须被单测杀灭。"""
    fake = FakeDb(
        scan=[scan_row(SYN_AMB_WTT_MULTI, "多WTT引用", 12, 1, 0)],
        outputs_stats=[out_stat(SYN_AMB_WTT_MULTI)],
        wtt_stats=[],
        element_refs=[[SYN_AMB_WTT_MULTI, WTT_1, "3"], [SYN_AMB_WTT_MULTI, WTT_2A, "3"]],
        wtt_info=[[WTT_1, SYN_1, "综合1"], [WTT_2A, SYN_2, "综合2"]],
    )
    with patched(fake):
        res = rs.build_repair_plan(DB)
        assert res.ok
        # 变异若放行则 len(repairable) > 0；正确实现必须 0 repairable + 1 ambiguous
        assert len(res.data["repairable"]) == 0
        assert len(res.data["ambiguous"]) == 1
        assert "本综合元素引用了 2 个不同机型快照（歧义）" in res.data["ambiguous"][0]["reasons"][0]

