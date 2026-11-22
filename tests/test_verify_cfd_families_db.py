# encoding: utf-8
"""tools/verify_cfd_families_db（U2/N2 真库对照只读诊断）契约测试。

全程零真实库、零子进程：query 注入按 SQL 形状路由的假读通道，
生产 SQL 形状只在假通道里断言字符串。覆盖：
  · U2 对照三形态：9 具名族齐套 / 缺一具名族（含门内计数凑够 9 的 U2 风险形态）/
    具名齐套但多未知族；空族、NULL Discriminator 不算族；
  · N2 取证：单行卡 / 一卡多行、一卡内状态混杂（插新行的直接证据）；无卡 Case；
  · 身份解析 fail-closed：GUID 不存在、站点名多 Case → 退出码 2；
    中文站点名走 UTF-16LE hex 字面量（SQL 批次里不出现非 ASCII 字节）；
  · 读库失败（RuntimeError）→ 退出码 2，不猜、不降级；
  · JSON 结构（tool/caseId/namedDiscriminators/cfd/synthesis）与 both 双段；
  · SQL 口径：族集合查询的外键方向（crf.CFDId=cfd.Id、co.CFD_Id=cfd.Id）、
    WROutputs 行级查询无 MAX、CFD 主查询与门内 cw._cfd_targets 的 SQL 逐字同源；
  · 具名族白名单与 mup_vault_names.CFD_RESULT_DISCRIMINATORS 单一来源。
"""
import contextlib
import io
import json
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import mup_compute_wait as cw  # noqa: E402
import mup_vault_names  # noqa: E402
from tools import verify_cfd_families_db as vf  # noqa: E402

CASE_ID = "ea368c7f-9810-487d-be4c-bbcc9339c83e"
CFD_ID = "11111111-2222-3333-4444-555555555555"
SYN_ID = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
UNKNOWN_DISC = "MTDFileCFDResultWeird"
ORPHAN_ID = "99999999-8888-7777-6666-555555555555"
NAMED = vf.NAMED_DISCRIMINATORS
MISSING_ONE = [d for d in NAMED if d != "MTDFileCFDResultDR"]


def family_rows(cid, discriminators):
    """族集合查询的假返回行：[co.Id, Discriminator, COUNT(*)]。"""
    return [[cid, d, "1"] for d in discriminators]


def cfd_row(cid, direction="1", stability="2", outputs="1", status="2",
            error="", distinct="9"):
    """cw._cfd_targets 主查询的假返回行（7 列，list[str]）。"""
    return [cid, direction, stability, outputs, status, error, distinct]


class FakeDB(object):
    """按 SQL 形状路由的只读假库（行格式与 mup_weather_import._query_rows 一致）。"""

    def __init__(self, case_rows=None, cfd_rows=None, family_rows=None,
                 card_rows=None, wr_rows=None):
        self.case_rows = [[CASE_ID]] if case_rows is None else case_rows
        self.cfd_rows = [] if cfd_rows is None else cfd_rows
        self.family_rows = [] if family_rows is None else family_rows
        self.card_rows = [] if card_rows is None else card_rows
        self.wr_rows = [] if wr_rows is None else wr_rows
        self.sqls = []

    def query(self, db, sql):
        self.sqls.append(sql)
        if "FROM dbo.Cases WHERE Id=" in sql or "dbo.Sites" in sql:
            rows = self.case_rows
        elif "COUNT(DISTINCT f.Discriminator)" in sql:
            rows = self.cfd_rows                      # cw._cfd_targets 主查询
        elif "GROUP BY co.Id, f.Discriminator" in sql:
            rows = self.family_rows                   # 族集合查询
        elif ("(SELECT COUNT(*) FROM dbo.WROutputs o WHERE o.WRAnalysis_Id=a.Id)"
              in sql):
            rows = self.card_rows                     # 综合卡清单
        elif "JOIN dbo.WRAAnalysis a ON o.WRAnalysis_Id=a.Id" in sql:
            rows = self.wr_rows                       # WROutputs 行级明细
        else:
            raise AssertionError("未预期的 SQL：{}".format(sql))
        return rows() if callable(rows) else list(rows)


def run_main(db, argv):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = vf.main(argv, query=db.query)
    return code, out.getvalue(), err.getvalue()


class TestNamedFamilyVerdict(unittest.TestCase):
    """U2 对照的三形态 + 空族/NULL 边界（纯函数级）。"""

    def test_white_list_is_single_source_of_truth(self):
        self.assertEqual(vf.NAMED_DISCRIMINATORS,
                         mup_vault_names.CFD_RESULT_DISCRIMINATORS)
        self.assertEqual(len(vf.NAMED_DISCRIMINATORS), 9)

    def test_all_nine_named_families_complete(self):
        verdict = vf.family_verdict(list(NAMED))
        self.assertTrue(verdict["namedComplete"])
        self.assertEqual(verdict["missingNamed"], [])
        self.assertEqual(verdict["extraUnknown"], [])
        self.assertEqual(verdict["namedCount"], 9)
        self.assertEqual(verdict["distinctCount"], 9)

    def test_missing_one_named_family_with_nine_distinct(self):
        # 8 个具名 + 1 个未知族 = 去重 9 个：门内计数凑够 9，具名族却缺一个 —— U2 命中形态。
        verdict = vf.family_verdict(MISSING_ONE + [UNKNOWN_DISC])
        self.assertFalse(verdict["namedComplete"])
        self.assertEqual(verdict["missingNamed"], ["MTDFileCFDResultDR"])
        self.assertEqual(verdict["extraUnknown"], [UNKNOWN_DISC])
        self.assertEqual(verdict["namedCount"], 8)
        self.assertEqual(verdict["distinctCount"], 9)

    def test_complete_but_one_extra_unknown(self):
        # 9 具名 + 1 未知 = 10：具名全在（不构成 U2 误判），但未知族必须暴露出来。
        verdict = vf.family_verdict(list(NAMED) + [UNKNOWN_DISC])
        self.assertTrue(verdict["namedComplete"])
        self.assertEqual(verdict["extraUnknown"], [UNKNOWN_DISC])
        self.assertEqual(verdict["namedCount"], 9)
        self.assertEqual(verdict["distinctCount"], 10)

    def test_zero_families_misses_everything(self):
        verdict = vf.family_verdict([])
        self.assertFalse(verdict["namedComplete"])
        self.assertEqual(verdict["missingNamed"], sorted(NAMED))
        self.assertEqual(verdict["distinctCount"], 0)

    def test_null_and_empty_tokens_are_not_families(self):
        verdict = vf.family_verdict([vf.NULL_TOKEN, "", "  ", NAMED[0]])
        self.assertEqual(verdict["distinctCount"], 1)
        self.assertEqual(verdict["namedCount"], 1)
        self.assertFalse(verdict["namedComplete"])


class TestCfdCollection(unittest.TestCase):
    """collect_cfd：门内证据列 + 族集合对照 + U2 风险形态标注。"""

    def _collect(self, db):
        return vf.collect_cfd(db.query, "MUPLocalDb", CASE_ID)

    def test_named_complete_object(self):
        db = FakeDB(cfd_rows=[cfd_row(CFD_ID, distinct="9")],
                    family_rows=family_rows(CFD_ID, NAMED))
        cfd = self._collect(db)
        self.assertEqual(cfd["summary"]["cfdCount"], 1)
        obj = cfd["objects"][0]
        self.assertEqual(obj["id"], CFD_ID)
        self.assertTrue(obj["namedComplete"])
        self.assertFalse(obj["u2Divergence"])
        self.assertEqual(obj["gateDistinctCount"], 9)
        self.assertEqual(obj["distinctCount"], 9)
        self.assertEqual(len(obj["discriminators"]), 9)
        self.assertEqual(cfd["summary"]["allNamedComplete"], True)

    def test_gate_count_reached_but_named_incomplete_is_u2_risk_shape(self):
        # 门内 COUNT(DISTINCT)=9 但缺一个具名族：u2Divergence 必须被标出来。
        db = FakeDB(cfd_rows=[cfd_row(CFD_ID, distinct="9")],
                    family_rows=family_rows(CFD_ID, MISSING_ONE + [UNKNOWN_DISC]))
        cfd = self._collect(db)
        obj = cfd["objects"][0]
        self.assertFalse(obj["namedComplete"])
        self.assertTrue(obj["u2Divergence"])
        self.assertEqual(cfd["summary"]["u2DivergentIds"], [CFD_ID])
        self.assertEqual(cfd["summary"]["allNamedComplete"], False)

    def test_named_complete_with_extra_unknown_is_not_divergent(self):
        db = FakeDB(cfd_rows=[cfd_row(CFD_ID, distinct="10")],
                    family_rows=family_rows(CFD_ID, list(NAMED) + [UNKNOWN_DISC]))
        cfd = self._collect(db)
        obj = cfd["objects"][0]
        self.assertTrue(obj["namedComplete"])
        self.assertFalse(obj["u2Divergence"])
        self.assertEqual(cfd["summary"]["objectsWithUnknownFamilies"], [CFD_ID])

    def test_zero_result_families(self):
        db = FakeDB(cfd_rows=[cfd_row(CFD_ID, status="1", distinct="0")],
                    family_rows=[])
        cfd = self._collect(db)
        obj = cfd["objects"][0]
        self.assertFalse(obj["namedComplete"])
        self.assertEqual(obj["missingNamed"], sorted(NAMED))
        self.assertEqual(obj["gateDistinctCount"], 0)
        self.assertFalse(obj["u2Divergence"])   # 门计数没到 9，谈不上凑数

    def test_null_discriminator_reported_but_not_a_family(self):
        db = FakeDB(
            cfd_rows=[cfd_row(CFD_ID, distinct="9")],
            family_rows=family_rows(CFD_ID, NAMED) + [[CFD_ID, vf.NULL_TOKEN, "2"]])
        cfd = self._collect(db)
        obj = cfd["objects"][0]
        self.assertTrue(obj["namedComplete"])           # NULL 撑不起族
        self.assertEqual(obj["extraUnknown"], [])
        self.assertEqual(obj["nullishDiscriminatorRows"], 2)

    def test_case_without_cfd_objects(self):
        db = FakeDB(cfd_rows=[], family_rows=[])
        cfd = self._collect(db)
        self.assertEqual(cfd["summary"]["cfdCount"], 0)
        self.assertIsNone(cfd["summary"]["allNamedComplete"])

    def test_family_key_not_in_main_rows_is_reported_orphan(self):
        db = FakeDB(cfd_rows=[cfd_row(CFD_ID)],
                    family_rows=family_rows(CFD_ID, NAMED)
                    + family_rows(ORPHAN_ID, NAMED))
        cfd = self._collect(db)
        self.assertEqual(cfd["summary"]["orphanFamilyIds"], [ORPHAN_ID])


class TestSynthesisCollection(unittest.TestCase):
    """collect_synthesis：WROutputs 行级证据（N2）。"""

    def _collect(self, db):
        return vf.collect_synthesis(db.query, "MUPLocalDb", CASE_ID)

    def test_single_row_card(self):
        db = FakeDB(card_rows=[[SYN_ID, "综合1", "1", "1"]],
                    wr_rows=[[SYN_ID, "2", ""]])
        syn = self._collect(db)
        card = syn["cards"][0]
        self.assertEqual(card["outputsRows"], 1)
        self.assertEqual(card["rows"],
                         [{"executionStatus": 2, "errorCode": ""}])
        self.assertEqual(syn["summary"]["cardsWithMultipleOutputRows"], [])
        self.assertEqual(syn["summary"]["cardsWithMixedRowStatuses"], [])

    def test_multi_row_card_is_n2_evidence(self):
        db = FakeDB(card_rows=[[SYN_ID, "综合1", "1", "2"]],
                    wr_rows=[[SYN_ID, "2", ""], [SYN_ID, "2", "1000#Cancelled"]])
        syn = self._collect(db)
        card = syn["cards"][0]
        self.assertEqual(card["outputsRows"], 2)
        self.assertEqual(len(card["rows"]), 2)   # 行级，不是 MAX
        self.assertEqual(card["rowStatuses"], [2])
        self.assertEqual(syn["summary"]["cardsWithMultipleOutputRows"], [SYN_ID])

    def test_mixed_row_statuses_are_stronger_n2_evidence(self):
        db = FakeDB(card_rows=[[SYN_ID, "综合1", "1", "2"]],
                    wr_rows=[[SYN_ID, "2", ""], [SYN_ID, "1", ""]])
        syn = self._collect(db)
        self.assertEqual(syn["cards"][0]["rowStatuses"], [1, 2])
        self.assertEqual(syn["summary"]["cardsWithMixedRowStatuses"], [SYN_ID])

    def test_no_cards_is_a_finding_not_an_error(self):
        db = FakeDB(card_rows=[], wr_rows=[])
        syn = self._collect(db)
        self.assertEqual(syn["summary"]["cardCount"], 0)
        self.assertEqual(syn["cards"], [])


class TestResolutionAndExitCodes(unittest.TestCase):
    """Case 解析 fail-closed 与退出码（0 / 2）。"""

    def test_case_guid_not_found_exits_2(self):
        db = FakeDB(case_rows=[])
        code, _out, err = run_main(db, ["cfd", "--db", "MUPLocalDb",
                                        "--case", CASE_ID])
        self.assertEqual(code, vf.EXIT_INPUT)
        self.assertIn("不存在", err)

    def test_ambiguous_site_name_exits_2(self):
        db = FakeDB(case_rows=[[CASE_ID],
                               ["ea368c7f-9810-487d-be4c-bbcc9339c83f"]])
        code, _out, err = run_main(db, ["cfd", "--db", "MUPLocalDb",
                                        "--case", "某站点"])
        self.assertEqual(code, vf.EXIT_INPUT)
        self.assertIn("2 个 Case", err)

    def test_chinese_site_name_goes_through_hex_literal(self):
        db = FakeDB()
        code, _out, _err = run_main(db, ["cfd", "--db", "MUPLocalDb",
                                         "--case", "复现站甲"])
        self.assertEqual(code, vf.EXIT_OK)
        # 站点名字面量必须走 UTF-16LE hex（mw._sql_text），SQL 批次里不出现非 ASCII 字节。
        self.assertTrue(any("CONVERT(nvarchar(max), 0x" in sql for sql in db.sqls),
                        "站点名没有走 hex 字面量: {}".format(db.sqls))
        for sql in db.sqls:
            self.assertTrue(all(ord(ch) < 128 for ch in sql),
                            "SQL 批次含非 ASCII 字节: {}".format(sql))

    def test_read_failure_exits_2(self):
        def broken_query(db, sql):
            raise RuntimeError("sqlcmd failed")

        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = vf.main(["cfd", "--db", "MUPLocalDb", "--case", CASE_ID],
                           query=broken_query)
        self.assertEqual(code, vf.EXIT_INPUT)
        self.assertIn("读库失败", err.getvalue())

    def test_success_exits_0(self):
        db = FakeDB(cfd_rows=[cfd_row(CFD_ID)],
                    family_rows=family_rows(CFD_ID, NAMED))
        code, out, err = run_main(db, ["cfd", "--db", "MUPLocalDb",
                                       "--case", CASE_ID])
        self.assertEqual(code, vf.EXIT_OK)
        self.assertEqual(err, "")
        self.assertIn("named_complete=True", out)


class TestJsonAndBoth(unittest.TestCase):
    """--json 机器可读结构与 both 双段。"""

    def test_json_cfd_structure(self):
        db = FakeDB(cfd_rows=[cfd_row(CFD_ID)],
                    family_rows=family_rows(CFD_ID, NAMED))
        code, out, _err = run_main(db, ["cfd", "--db", "MUPLocalDb",
                                        "--case", CASE_ID, "--json"])
        self.assertEqual(code, vf.EXIT_OK)
        frame = json.loads(out)
        self.assertEqual(frame["tool"], "verify_cfd_families_db")
        self.assertTrue(frame["readonly"])
        self.assertEqual(frame["caseId"], CASE_ID)
        self.assertEqual(frame["namedDiscriminators"], list(NAMED))
        self.assertEqual(frame["cfd"]["objects"][0]["id"], CFD_ID)
        self.assertIsNone(frame.get("synthesis"))

    def test_json_synthesis_structure(self):
        db = FakeDB(card_rows=[[SYN_ID, "综合1", "1", "2"]],
                    wr_rows=[[SYN_ID, "2", ""], [SYN_ID, "2", "1000#Cancelled"]])
        code, out, _err = run_main(db, ["synthesis", "--db", "MUPLocalDb",
                                        "--case", CASE_ID, "--json"])
        self.assertEqual(code, vf.EXIT_OK)
        frame = json.loads(out)
        self.assertIsNone(frame.get("cfd"))
        card = frame["synthesis"]["cards"][0]
        self.assertEqual(card["outputsRows"], 2)
        self.assertEqual([r["errorCode"] for r in card["rows"]],
                         ["", "1000#Cancelled"])

    def test_both_runs_both_sections_with_single_case_resolution(self):
        db = FakeDB(cfd_rows=[cfd_row(CFD_ID)],
                    family_rows=family_rows(CFD_ID, NAMED),
                    card_rows=[[SYN_ID, "综合1", "1", "1"]],
                    wr_rows=[[SYN_ID, "2", ""]])
        code, out, _err = run_main(db, ["both", "--db", "MUPLocalDb",
                                        "--case", CASE_ID, "--json"])
        self.assertEqual(code, vf.EXIT_OK)
        frame = json.loads(out)
        self.assertIn("cfd", frame)
        self.assertIn("synthesis", frame)
        # Case 只解析一次：Cases/Sites 的查询只出现一条。
        case_sqls = [s for s in db.sqls
                     if "FROM dbo.Cases WHERE Id=" in s or "dbo.Sites" in s]
        self.assertEqual(len(case_sqls), 1)


class TestSqlCaliber(unittest.TestCase):
    """SQL 口径必须与 mup_compute_wait 一致（在假通道里断言字符串）。"""

    def test_family_set_sql_uses_gate_foreign_keys(self):
        db = FakeDB(cfd_rows=[cfd_row(CFD_ID)],
                    family_rows=family_rows(CFD_ID, NAMED))
        run_main(db, ["cfd", "--db", "MUPLocalDb", "--case", CASE_ID])
        set_sql = next(s for s in db.sqls
                       if "GROUP BY co.Id, f.Discriminator" in s)
        self.assertIn("JOIN dbo.Files f ON f.Id=crf.FileId", set_sql)
        self.assertIn("crf.CFDId=cfd.Id", set_sql)
        self.assertIn("co.CFD_Id=cfd.Id", set_sql)
        self.assertIn("co.Parent_Id=N'{}'".format(CASE_ID), set_sql)
        self.assertIn("co.Discriminator=N'DASCFDObject'", set_sql)

    def test_wr_outputs_rows_sql_is_row_level_without_max(self):
        db = FakeDB(card_rows=[[SYN_ID, "综合1", "1", "1"]],
                    wr_rows=[[SYN_ID, "2", ""]])
        run_main(db, ["synthesis", "--db", "MUPLocalDb", "--case", CASE_ID])
        rows_sql = next(s for s in db.sqls
                        if "JOIN dbo.WRAAnalysis a ON o.WRAnalysis_Id=a.Id" in s)
        self.assertIn("o.WRAnalysis_Id=a.Id", rows_sql)
        self.assertIn("o.ExecutionStatus", rows_sql)
        self.assertIn("o.ErrorCode", rows_sql)
        self.assertNotIn("MAX(", rows_sql)          # 行级，不是 MAX
        self.assertIn("co.Parent_Id=N'{}'".format(CASE_ID), rows_sql)

    def test_cfd_main_rows_reuse_gate_query_byte_for_byte(self):
        # CFD 主行必须复用 cw._cfd_targets：捕获本工具实际发出的主查询 SQL，
        # 与同参直调 cw._cfd_targets 产出的 SQL 逐字比对（同源，不是仿写）。
        db = FakeDB(cfd_rows=[cfd_row(CFD_ID)],
                    family_rows=family_rows(CFD_ID, NAMED))
        run_main(db, ["cfd", "--db", "MUPLocalDb", "--case", CASE_ID])
        main_sql = next(s for s in db.sqls
                        if "COUNT(DISTINCT f.Discriminator)" in s)
        captured = []

        def capture(_db, sql):
            captured.append(sql)
            return []

        cw._cfd_targets(capture, "MUPLocalDb", CASE_ID)
        self.assertEqual(main_sql, captured[0])
        self.assertIn("o.CFD_Id=cfd.Id", main_sql)
        self.assertIn("crf.CFDId=cfd.Id", main_sql)

    def test_synthesis_cards_sql_filters_by_case_parent(self):
        db = FakeDB(card_rows=[[SYN_ID, "综合1", "1", "1"]],
                    wr_rows=[[SYN_ID, "2", ""]])
        run_main(db, ["synthesis", "--db", "MUPLocalDb", "--case", CASE_ID])
        cards_sql = next(s for s in db.sqls
                         if "(SELECT COUNT(*) FROM dbo.WROutputs o "
                            "WHERE o.WRAnalysis_Id=a.Id)" in s)
        self.assertIn("FROM dbo.WRAAnalysis a", cards_sql)
        self.assertIn("JOIN dbo.ComputationObject co ON co.Id=a.ComputationObject_Id",
                      cards_sql)
        self.assertIn("co.Parent_Id=N'{}'".format(CASE_ID), cards_sql)
        self.assertIn("ORDER BY a.SynthesisNumber", cards_sql)


if __name__ == "__main__":
    unittest.main()
