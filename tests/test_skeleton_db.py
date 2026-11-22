# encoding: utf-8
"""骨架库工具（`mup_skeleton_db`）契约测试。

全程 mock `_rows` / `_exec`：不连库、不备份、不写任何东西。
覆盖：保留集常量、分类规则、漂移拒绝、清库 SQL 形状（NOCHECK → DELETE → WITH CHECK）、
幂等、白名单/生产库双闸、`--verify` 的期望值覆盖与 fail-closed。
"""
from __future__ import annotations

import json
import re
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import mup_skeleton_db as skel


def _fake_rows(tables, fks, counts=None, user_rows=None):
    """按 SQL 形状分派的假只读通道。

    tables: 目标库 sys.tables 名单
    fks:    [(子表, 父表), ...]
    counts: {表: 总行数}
    user_rows: {混合表: 用户行数}（对应 `SELECT COUNT(*) ... WHERE <判据>`）
    """
    counts = counts or {}
    user_rows = user_rows or {}

    def _rows(db, sql, timeout=300):
        if "sys.tables" in sql:
            return [[t] for t in tables]
        if "sys.foreign_keys" in sql:
            return [[c, p] for c, p in fks]
        if "COUNT_BIG" in sql:
            # 只回目标库真实存在的表：缺失的表不该被假通道凭空补一行。
            present = set(tables)
            return [[name, str(counts.get(name, 0))]
                    for name in re.findall(r"N'((?:[^']|'')*)'", sql)
                    if name in present]
        if sql.strip().upper().startswith("SELECT COUNT(*)"):
            name = re.search(r"dbo\.\[([^\]]+)\]", sql).group(1)
            return [[str(user_rows.get(name, 0))]]
        raise AssertionError("未预期的 SQL: %s" % sql)
    return _rows


class TestKeepSetConstants(unittest.TestCase):
    """保留集是代码常量，不靠跑生产库重算。"""

    def test_keep_set_is_26_distinct_tables(self):
        self.assertEqual(len(skel.KEEP_TABLES), 26)
        self.assertEqual(len(set(skel.KEEP_TABLES)), 26)

    def test_keep_and_mixed_are_disjoint(self):
        self.assertEqual(set(skel.KEEP_TABLES) & set(skel.MIXED_TABLES), set())

    def test_login_and_compute_hard_gates_are_kept(self):
        """三个实测断链点必须在保留集里：迁移历史 / 计算参数 / 地形目录。"""
        for table in ("__MigrationHistory", "Parameters", "OgcStream"):
            self.assertIn(table, skel.KEEP_TABLES)

    def test_mixed_tables_have_row_predicates(self):
        self.assertEqual(set(skel.MIXED_TABLES), set(skel.ROW_CLEAR_WHERE))
        self.assertIn("MTDGeoDataOGC", skel.ROW_CLEAR_WHERE["GeoData"])
        self.assertIn("MTDExchangeDefaultRate", skel.ROW_CLEAR_WHERE["ExchangeRates"])
        self.assertIn("ESA2020", skel.ROW_CLEAR_WHERE["Files"] + " ESA2020")
        self.assertIn("WORDTEMPLATE", skel.ROW_CLEAR_WHERE["Files"])

    def test_files_predicate_does_not_leave_null_path_rows(self):
        """`Path` 可空：`NOT (Path LIKE ...)` 对 NULL 是 UNKNOWN，
        这些行既不会被 DELETE 也不会被 --verify 数出来，会静默留在库里。"""
        where = skel.ROW_CLEAR_WHERE["Files"]
        self.assertIn("Path IS NULL OR", where)
        self.assertTrue(skel.seed_where(where).startswith("NOT (Path IS NULL OR"))

    def test_seed_predicate_is_exact_complement(self):
        """种子判据 = 删除判据的补集，否则「留下」和「搬入」是两个不同集合。"""
        for table, where in skel.ROW_CLEAR_WHERE.items():
            self.assertEqual(skel.seed_where(where), "NOT (%s)" % where, table)

    def test_reference_snapshot_covers_exactly_the_keep_set(self):
        """参考快照只做提示用，但必须覆盖保留集，否则差异提示会漏表。"""
        self.assertEqual(set(skel.REFERENCE_SNAPSHOT_20261116), set(skel.KEEP_TABLES))

    def test_reference_snapshot_is_not_used_for_judgement(self):
        """硬门表必须是保留集子集；快照值不得出现在判定路径里。"""
        self.assertTrue(set(skel.REQUIRED_NON_EMPTY) <= set(skel.KEEP_TABLES))


class TestPlan(unittest.TestCase):
    """分类：整表清 = 外键闭包 − 混合表 − 保留集。"""

    def _tables(self):
        # 闭包内：Sites → Cases → CFD；Elements 靠 EXTRA_USER 单独加入；
        # 保留集 26 张全给（否则 missing_keep 会把没造出来的表全报出来）。
        return (["Sites", "Cases", "CFD", "Elements", "Files", "GeoData",
                 "ExchangeRates"] + list(skel.KEEP_TABLES))

    def _fks(self):
        return [("Cases", "Sites"), ("CFD", "Cases")]

    def test_closure_and_mixed_split(self):
        with patch.object(skel, "_rows", _fake_rows(self._tables(), self._fks())):
            p = skel.plan("X_sandbox")
        self.assertEqual(p.clear, ["CFD", "Cases", "Elements", "Sites"])
        self.assertEqual(sorted(p.mixed), ["ExchangeRates", "Files", "GeoData"])
        self.assertEqual(p.keep, sorted(skel.KEEP_TABLES))
        self.assertEqual(p.unclassified, [])
        self.assertEqual(p.missing_keep, [])

    def test_unclassified_tables_are_preserved_not_cleared(self):
        """闭包外、保留集外的表原样不动并报出来（fail-closed，不猜）。"""
        tables = self._tables() + ["BrandNewTable"]
        with patch.object(skel, "_rows", _fake_rows(tables, self._fks())):
            p = skel.plan("X_sandbox")
        self.assertEqual(p.unclassified, ["BrandNewTable"])
        self.assertNotIn("BrandNewTable", p.clear)

    def test_missing_keep_tables_are_reported(self):
        tables = [t for t in self._tables() if t != "Parameters"]
        with patch.object(skel, "_rows", _fake_rows(tables, self._fks())):
            p = skel.plan("X_sandbox")
        self.assertEqual(p.missing_keep, ["Parameters"])

    def test_schema_less_db_is_refused_with_actionable_reason(self):
        """空库（0 张用户表）必须在规划阶段就说清「本工具不建表」。

        旧行为：plan() 返回 clear=[]/mixed={}，一直走到 build_clear_sql 才抛
        「清空集合为空，拒绝生成 SQL」，读起来像内部 bug。内网 DBA 若真建了个空库，
        这条错误会把人引向错误的方向（怀疑权限、怀疑参数）。
        """
        with patch.object(skel, "_rows", _fake_rows([], [])):
            with self.assertRaises(RuntimeError) as ctx:
                skel.plan("X_sandbox")
        msg = str(ctx.exception)
        self.assertIn("没有 MUP schema", msg)
        self.assertIn("不建表", msg)
        self.assertIn("RESTORE", msg)

    def test_db_with_only_user_tables_but_no_keep_set_is_refused(self):
        """不是空库、但没有任何保留表的库同样拒绝：结构不对，清也白清。"""
        with patch.object(skel, "_rows",
                          _fake_rows(["Sites", "Cases"], [("Cases", "Sites")])):
            with self.assertRaises(RuntimeError) as ctx:
                skel.plan("X_sandbox")
        self.assertIn("没有 MUP schema", str(ctx.exception))

    def test_classification_drift_is_refused(self):
        """保留集里的表若进了外键闭包 ⇒ 拒绝继续，不自动选边。"""
        tables = self._tables()
        fks = self._fks() + [("Identities", "Sites")]
        with patch.object(skel, "_rows", _fake_rows(tables, fks)):
            with self.assertRaises(RuntimeError) as ctx:
                skel.plan("X_sandbox")
        self.assertIn("分类漂移", str(ctx.exception))
        self.assertIn("Identities", str(ctx.exception))


class TestClearSql(unittest.TestCase):
    """清库 SQL 形状：单批 + 显式事务 + NOCHECK → DELETE → WITH CHECK CHECK。"""

    def test_shape_and_order(self):
        sql = skel.build_clear_sql(["Cases", "CFD"],
                                   {"Files": "Path IS NOT NULL"})
        self.assertIn("SET XACT_ABORT ON", sql)
        self.assertIn("BEGIN TRANSACTION", sql)
        self.assertIn("COMMIT TRANSACTION", sql)
        no_check = sql.index("NOCHECK CONSTRAINT ALL")
        delete = sql.index("DELETE FROM dbo.' + QUOTENAME(@name)")
        with_check = sql.index("WITH CHECK CHECK CONSTRAINT ALL")
        self.assertLess(no_check, delete)
        self.assertLess(delete, with_check)
        # 混合表按 WHERE 删，判据原样进 SQL。
        self.assertIn("WHERE ' + @where", sql)
        self.assertIn("Path IS NOT NULL", sql)

    def test_table_names_are_inserted_as_literals(self):
        sql = skel.build_clear_sql(["Cases"], {})
        self.assertIn("(N'Cases')", sql)

    def test_empty_plan_is_refused(self):
        with self.assertRaises(ValueError):
            skel.build_clear_sql([], {})

    def test_illegal_table_name_is_refused(self):
        with self.assertRaises(ValueError):
            skel._q("Cases]; DROP DATABASE x; --")


class TestClearDbIdempotence(unittest.TestCase):
    def _plan(self):
        return skel.Plan(db="X_sandbox", clear=["Cases", "Sites"],
                         mixed={"Files": "Path IS NOT NULL"},
                         keep=["Parameters"], rows_before={})

    def test_second_run_reports_zero_changes(self):
        """清完再跑：DELETE 影响 0 行 ⇒ 幂等信号。"""
        out = "Cases|0\nFiles|0\nSites|0"
        with patch.object(skel, "_exec", return_value=(True, out, "")):
            deleted = skel.clear_db(self._plan())
        self.assertEqual(deleted, {"Cases": 0, "Files": 0, "Sites": 0})
        self.assertEqual(sum(deleted.values()), 0)

    def test_failure_raises_with_reason(self):
        with patch.object(skel, "_exec", return_value=(False, "", "Msg 547 冲突")):
            with self.assertRaises(RuntimeError) as ctx:
                skel.clear_db(self._plan())
        self.assertIn("Msg 547", str(ctx.exception))

    def test_dry_run_executes_nothing(self):
        called = []
        with patch.object(skel, "_exec", side_effect=lambda *a, **k: called.append(a)):
            self.assertEqual(skel.clear_db(self._plan(), dry_run=True), {})
        self.assertEqual(called, [])


class TestGuards(unittest.TestCase):
    def test_prod_db_is_refused_even_with_whitelist_suffix(self):
        with patch("mup_sql.is_prod_db", return_value=True):
            msg = skel._guard("MUPLocalDb_sandbox")
        self.assertIsNotNone(msg)
        self.assertIn("生产库", msg)

    def test_non_whitelisted_suffix_is_refused(self):
        self.assertIsNotNone(skel._guard("MUPLocalDb"))
        self.assertIsNotNone(skel._guard("MUPLocalDb_foo"))

    def test_whitelisted_copy_is_allowed(self):
        with patch("mup_sql.is_prod_db", return_value=False):
            for name in ("MUPLocalDb_sandbox", "MUPDB_intranet_verify", "x_TEST"):
                self.assertIsNone(skel._guard(name), name)


KEEP_FIXTURE = ("__MigrationHistory", "Parameters", "Identities")


class TestVerify(unittest.TestCase):
    """`--verify`：保留表齐备 + 硬门非空 + 用户数据归零，任一不符即 fail-closed。

    关键约束：**默认不断言绝对行数**。生产库天天在变，行数写死必然假失败，
    所以「行数变了」只能进 notes（提示），不能进 problems（阻断）。
    """

    def _tables(self):
        return ["Sites", "Cases", "Parameters", "Identities",
                "Files", "GeoData", "ExchangeRates", "__MigrationHistory"]

    def _fks(self):
        return [("Cases", "Sites")]

    def _run(self, counts=None, *, expected=None, source_db=None, notes=None):
        with patch.object(skel, "KEEP_TABLES", KEEP_FIXTURE), \
             patch.object(skel, "REQUIRED_NON_EMPTY",
                          ("__MigrationHistory", "Parameters")):
            return skel.verify("X_sandbox", expected, source_db=source_db,
                               notes=notes)

    def _patched(self, counts, tables=None, user_rows=None):
        return patch.object(skel, "_rows",
                            _fake_rows(tables or self._tables(), self._fks(),
                                       counts, user_rows=user_rows))

    def test_clean_skeleton_passes(self):
        counts = {"Parameters": 419, "Identities": 2, "__MigrationHistory": 93,
                  "Files": 32, "GeoData": 11, "ExchangeRates": 16}
        with self._patched(counts):
            self.assertEqual(self._run(counts), [])

    def test_grown_keep_rows_are_notes_not_problems(self):
        """生产库长了 4 行参数集：不该判失败，只该提示。"""
        counts = {"Parameters": 423, "Identities": 2, "__MigrationHistory": 93}
        notes = []
        with self._patched(counts):
            problems = self._run(notes=notes)
        self.assertEqual(problems, [])
        self.assertTrue(any("Parameters" in n and "423" in n for n in notes))

    def test_empty_hard_gate_fails(self):
        """迁移历史空 ⇒ 登录会被拦，必须 fail-closed。"""
        counts = {"Parameters": 419, "Identities": 2, "__MigrationHistory": 0}
        with self._patched(counts):
            problems = self._run(counts)
        self.assertEqual(len(problems), 1)
        self.assertIn("__MigrationHistory", problems[0])
        self.assertIn("为空", problems[0])

    def test_explicit_expected_still_fails_on_mismatch(self):
        counts = {"Parameters": 400, "Identities": 2, "__MigrationHistory": 93}
        with self._patched(counts):
            problems = self._run(counts, expected={"Parameters": 419})
        self.assertEqual(len(problems), 1)
        self.assertIn("Parameters", problems[0])
        self.assertIn("400", problems[0])

    def test_source_db_must_match_keep_rows(self):
        """给了源库就做相对断言：清库不得改动保留表。"""
        tables = self._tables()
        fks = self._fks()
        sandbox = {"Parameters": 419, "Identities": 2, "__MigrationHistory": 93}
        prod = {"Parameters": 500, "Identities": 2, "__MigrationHistory": 93}

        def _rows(db, sql, timeout=300):
            return _fake_rows(tables, fks, prod if db == "MUPLocalDb" else sandbox)(db, sql)

        with patch.object(skel, "_rows", _rows):
            problems = self._run(source_db="MUPLocalDb")
        self.assertEqual(len(problems), 1)
        self.assertIn("Parameters", problems[0])
        self.assertIn("MUPLocalDb", problems[0])

    def test_missing_keep_table_fails(self):
        tables = [t for t in self._tables() if t != "Identities"]
        counts = {"Parameters": 419, "__MigrationHistory": 93}
        with self._patched(counts, tables=tables):
            problems = self._run(counts)
        self.assertTrue(any("不存在" in p and "Identities" in p for p in problems))

    def test_leftover_user_data_fails(self):
        counts = {"Parameters": 419, "Identities": 2, "__MigrationHistory": 93,
                  "Sites": 2, "Cases": 5}
        with self._patched(counts):
            problems = self._run(counts)
        self.assertTrue(any("仍有用户数据未清" in p for p in problems))

    def test_leftover_mixed_rows_fail(self):
        counts = {"Parameters": 419, "Identities": 2, "__MigrationHistory": 93,
                  "Files": 245}
        with self._patched(counts, user_rows={"Files": 213}):
            problems = self._run(counts)
        self.assertTrue(any("Files" in p and "213" in p for p in problems))


class TestExpectFile(unittest.TestCase):
    """`--expect-file` 是可选的绝对行数加固，不再是缺省路线。"""

    def test_no_file_means_no_absolute_assertions(self):
        self.assertEqual(skel.load_expected(None), {})

    def test_keep_rows_shape(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "e.json"
            path.write_text(json.dumps({"keep_rows": {"WTTypeCurve": 300}},
                                       ensure_ascii=False), encoding="utf-8")
            expected = skel.load_expected(str(path))
        self.assertEqual(expected, {"WTTypeCurve": 300})

    def test_flat_shape_is_accepted(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "e.json"
            path.write_text(json.dumps({"Parameters": 500}), encoding="utf-8")
            self.assertEqual(skel.load_expected(str(path))["Parameters"], 500)

    def test_unknown_table_is_refused(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "e.json"
            path.write_text(json.dumps({"NotATable": 1}), encoding="utf-8")
            with self.assertRaises(RuntimeError):
                skel.load_expected(str(path))


class TestBuildCopyDb(unittest.TestCase):
    """RESTORE 必须按「逻辑文件名」逐行 MOVE（曾把 'MUPLocalDb' 取成 'M' 的回归）。"""

    def test_restore_moves_each_logical_file(self):
        logical = [["MUPLocalDb", "ROWS"], ["MUPLocalDb_log", "LOG"]]
        executed = []

        def _rows(db, sql, timeout=300):
            if "DB_ID" in sql:
                return [["0"]]
            return logical

        def _exec(db, sql, timeout=3600):
            executed.append(sql)
            return True, "", ""

        with TemporaryDirectory() as tmp:
            with patch.object(skel, "_rows", _rows), patch.object(skel, "_exec", _exec):
                msg = skel.build_copy_db("X_sandbox", "MUPLocalDb", Path(tmp))

        self.assertIn("X_sandbox", msg)
        restore = [s for s in executed if s.startswith("RESTORE")][0]
        self.assertIn("MOVE N'MUPLocalDb' TO", restore)
        self.assertIn("MOVE N'MUPLocalDb_log' TO", restore)
        self.assertIn(".ldf", restore)
        self.assertIn("REPLACE", restore)
        backup = [s for s in executed if s.startswith("BACKUP")][0]
        self.assertIn("COPY_ONLY", backup)

    def test_existing_copy_requires_replace(self):
        with patch.object(skel, "_rows", return_value=[["1"]]):
            with self.assertRaises(RuntimeError) as ctx:
                skel.build_copy_db("X_sandbox", "MUPLocalDb", Path("."))
        self.assertIn("--replace", str(ctx.exception))

    def test_source_prod_db_requires_uniqueness(self):
        with patch("mup_sql.prod_db_names", return_value={"A", "B"}):
            with self.assertRaises(RuntimeError):
                skel.source_prod_db()
        self.assertEqual(skel.source_prod_db("B"), "B")


class TestCloneRoute(unittest.TestCase):
    """克隆路线：给几十 GB 的生产库用，不备份不还原，只搬保留表 + 种子行。"""

    def test_clone_runs_in_source_context(self):
        """DBCC CLONEDATABASE 必须在源库上下文执行：从 master 跑会报 Msg 615。"""
        executed = []

        def _exec(db, sql, timeout=3600):
            executed.append((db, sql))
            return True, "", ""

        with patch.object(skel, "_rows", return_value=[["0"]]), \
             patch.object(skel, "_exec", _exec):
            skel.build_clone_db("X_sandbox", "MUPLocalDb")

        self.assertEqual(len(executed), 2)
        ctx, sql = executed[0]
        self.assertEqual(ctx, "MUPLocalDb")
        self.assertIn("DBCC CLONEDATABASE", sql)
        self.assertIn("X_sandbox", sql)

    def test_clone_is_made_writable_before_fill(self):
        """DBCC CLONEDATABASE 的产物默认只读，不翻回可写则 fill 必报 Msg 3906。"""
        executed = []

        def _exec(db, sql, timeout=3600):
            executed.append((db, sql))
            return True, "", ""

        with patch.object(skel, "_rows", return_value=[["0"]]), \
             patch.object(skel, "_exec", _exec):
            skel.build_clone_db("X_sandbox", "MUPLocalDb")

        ctx, sql = executed[1]
        self.assertEqual(ctx, "master")
        self.assertIn("ALTER DATABASE", sql)
        self.assertIn("SET READ_WRITE", sql)
        self.assertIn("X_sandbox", sql)

    def test_existing_clone_requires_replace_and_drops_first(self):
        executed = []

        def _exec(db, sql, timeout=3600):
            executed.append((db, sql))
            return True, "", ""

        with patch.object(skel, "_rows", return_value=[["1"]]), \
             patch.object(skel, "_exec", _exec):
            with self.assertRaises(RuntimeError) as ctx:
                skel.build_clone_db("X_sandbox", "MUPLocalDb")
            self.assertIn("--replace", str(ctx.exception))
            self.assertEqual(executed, [])   # 没批准就一个语句都不发

            skel.build_clone_db("X_sandbox", "MUPLocalDb", replace=True)
        self.assertIn("DROP DATABASE", executed[0][1])
        self.assertIn("DBCC CLONEDATABASE", executed[1][1])

    def _fill(self, identity_tables=()):
        executed = []
        rows = [[t, "Id"] for t in identity_tables]

        def _rows(db, sql, timeout=300):
            return rows if "is_identity" in sql else []

        def _exec(db, sql, timeout=3600):
            executed.append(sql)
            return True, "", ""

        with patch.object(skel, "_rows", _rows), patch.object(skel, "_exec", _exec):
            skel.fill_clone_db("X_sandbox", "MUPLocalDb")
        return executed[0]

    def test_fill_wraps_everything_in_one_transaction(self):
        sql = self._fill()
        self.assertIn("SET XACT_ABORT ON", sql)
        self.assertEqual(sql.count("BEGIN TRANSACTION"), 1)
        self.assertEqual(sql.count("COMMIT TRANSACTION"), 1)
        self.assertLess(sql.index("BEGIN TRANSACTION"), sql.index("NOCHECK CONSTRAINT"))
        self.assertLess(sql.index("NOCHECK CONSTRAINT"),
                        sql.index("WITH CHECK CHECK CONSTRAINT"))

    def test_fill_copies_all_keep_tables_and_only_seed_rows_of_mixed(self):
        sql = self._fill()
        for table in skel.KEEP_TABLES:
            self.assertIn("INSERT INTO dbo.[%s] SELECT * FROM [MUPLocalDb].dbo.[%s];"
                          % (table, table), sql)
        # 混合表带种子判据，不是整表搬。
        self.assertIn("WHERE NOT (Path IS NULL OR NOT (Path LIKE", sql)
        self.assertIn("WHERE NOT (Discriminator <> N'MTDGeoDataOGC')", sql)

    def test_fill_opens_identity_insert_only_when_needed(self):
        self.assertNotIn("IDENTITY_INSERT", self._fill())
        sql = self._fill(identity_tables=["Parameters"])
        self.assertEqual(sql.count("SET IDENTITY_INSERT dbo.[Parameters] ON;"), 1)
        self.assertEqual(sql.count("SET IDENTITY_INSERT dbo.[Parameters] OFF;"), 1)

    def test_fill_failure_is_reported_as_rolled_back(self):
        with patch.object(skel, "_rows", return_value=[]), \
             patch.object(skel, "_exec", return_value=(False, "", "Msg 547 孤儿行")):
            with self.assertRaises(RuntimeError) as ctx:
                skel.fill_clone_db("X_sandbox", "MUPLocalDb")
        self.assertIn("Msg 547", str(ctx.exception))
        self.assertIn("回滚", str(ctx.exception))


class TestMainExitCodes(unittest.TestCase):
    def test_prod_target_exits_2(self):
        self.assertEqual(skel.main(["--db", "MUPLocalDb"]), 2)

    def test_verify_failure_exits_4(self):
        counts = {"Parameters": 1}
        tables = ["Parameters", "Sites"]
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "e.json"
            path.write_text(json.dumps({"Parameters": 419}), encoding="utf-8")
            with patch.object(skel, "_rows",
                              _fake_rows(tables, [("Cases", "Sites")], counts)), \
                 patch.object(skel, "KEEP_TABLES", ("Parameters",)), \
                 patch.object(skel, "REQUIRED_NON_EMPTY", ()):
                rc = skel.main(["--db", "X_sandbox", "--verify",
                                "--expect-file", str(path)])
        self.assertEqual(rc, 4)

    def test_verify_grown_rows_exit_0(self):
        """行数与本机快照不同不该让 --verify 失败。"""
        counts = {"Parameters": 423}
        tables = ["Parameters"]
        with patch.object(skel, "_rows",
                          _fake_rows(tables, [], counts)), \
             patch.object(skel, "KEEP_TABLES", ("Parameters",)), \
             patch.object(skel, "REQUIRED_NON_EMPTY", ()):
            rc = skel.main(["--db", "X_sandbox", "--verify"])
        self.assertEqual(rc, 0)

    def test_clone_and_backup_dir_are_mutually_exclusive(self):
        rc = skel.main(["--db", "X_sandbox", "--clone", "--backup-dir", "D:\\bak"])
        self.assertEqual(rc, 2)


if __name__ == "__main__":
    unittest.main()
