# encoding: utf-8
"""配置创建（mup_element_import.build_config_plan / create_config）纯函数测试 + Excel 接线。

覆盖（不写库、不启动 MUP）：
  · 按**显式元素清单**建配置：配置行 1 条 + 连接行 N 条，回滚逆序正确；
  · 元素标识解析：label 优先、元素 Id 兜底；解析不到 / 同名跨类型 / 清单重复分别 fail-closed；
  · (Case_Id,Name) 同名：默认 CONFLICT，--replace 先删后建且旧行快照进回滚；
  · 空清单默认 INPUT，--allow-empty 放行；
  · 写后校验：配置行缺失 / 连接行数不符 / 旧配置行没被让位 都判 VERIFY；
  · Excel：config-create 列 true/false、config-elements 解析（空格/空项/中文逗号）、
    额外调用必须排在组内元素调用之后。

背景：用户报「元素的配置项完全没有配置」，一般一个站点要两个配置——NoMapping（全部风机+
测风塔）与 Mapping（同上 + 绘图）。配置组成**逐配置任意**（副本库 Mapping=1 绘图+2 塔+3 机、
Nomapping=2 塔+3 机；生产 DEMO「不带绘图」=1 塔+6 机、「没绘图」=1 塔+144 机），
没有任何推导规则，所以接口只吃显式清单。
"""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import mup_element_import as el
import mup_excel_build as eb
import mup_weather_import as mw

DB = "MUPLocalDb_cfg_verify"
SITE = "site-1"
SITE_NAME = "样例站"
CASE = "case-1"

DISC_MAST = "MTDElementMast"
DISC_TURBINE = "MTDElementWindTurbine"

# (元素 Id, Label, Discriminator)
ELEMENTS = [
    ("e-mast1", "M1", DISC_MAST),
    ("e-w1", "W1", DISC_TURBINE),
    ("e-w2", "W2", DISC_TURBINE),
]


def _hex(text):
    """读通道形状：CONVERT(varchar(max), CONVERT(varbinary(max), col), 2)。

    只回 hex 数字本身（不带 0x 前缀）——写侧 mw._sql_text 才带 CONVERT(nvarchar(max), 0x..)。
    """
    return text.encode("utf-16-le").hex().upper()


def _fake(*, elements=None, config_ids=(), config_names=(), links=(),
          snapshot=None):
    """按 SQL 语义路由的假读通道（不依赖调用顺序）。"""
    elements = ELEMENTS if elements is None else elements

    def query(db, sql):
        if "FROM dbo.Sites WHERE Name=" in sql:
            return [[SITE, SITE_NAME]]
        if "FROM dbo.Cases WHERE Parent_Id=" in sql:
            return [[CASE]]
        if "FROM dbo.Elements WHERE Parent_Id=" in sql:
            return [[eid, _hex(label), disc] for eid, label, disc in elements]
        if "SELECT Id FROM dbo.Configurations WHERE Case_Id=" in sql:
            return [[cid] for cid in config_ids]
        if "SELECT Name FROM dbo.Configurations WHERE Case_Id=" in sql:
            return [[name] for name in config_names]
        if "CASE WHEN Name IS NULL" in sql:
            return [snapshot] if snapshot else []
        if "FROM dbo.Configuration_Element WHERE ConfigurationId=" in sql:
            return [[eid] for eid in links]
        return []

    return query


def _plan(*keys, config_name="Mapping", **kwargs):
    with mock.patch.object(mw, "_query_rows", side_effect=_fake(**kwargs.get("fake", {}))):
        return el.build_config_plan(DB, config_name, list(keys), site=SITE_NAME, **{
            k: v for k, v in kwargs.items() if k != "fake"})


class TestBuildConfigPlan(unittest.TestCase):
    def test_explicit_list_builds_config_row_plus_links(self):
        res = _plan("M1", "W1", "W2")
        self.assertTrue(res.ok, res.message)
        plan = res.data["plan_obj"]
        stmts = [line for line in plan.sql.splitlines() if line.startswith(("INSERT", "DELETE"))]
        self.assertEqual(sum("INSERT INTO dbo.Configurations" in s for s in stmts), 1)
        self.assertEqual(sum("INSERT INTO dbo.Configuration_Element" in s for s in stmts), 3)
        # 配置行先于连接行（Configuration_Element 引用 Configurations）
        self.assertLess(plan.sql.index("INSERT INTO dbo.Configurations"),
                        plan.sql.index("INSERT INTO dbo.Configuration_Element"))
        self.assertIn("BEGIN TRANSACTION", plan.sql)
        self.assertTrue(plan.sql.rstrip().endswith("COMMIT;"))
        # 无 replace 时计划里不该出现 DELETE
        self.assertNotIn("DELETE", plan.sql)
        # 每个元素 Id 都进连接行，且顺序=输入顺序
        for eid in ("e-mast1", "e-w1", "e-w2"):
            self.assertIn("N'" + eid + "'", plan.sql)
        self.assertLess(plan.sql.index("N'e-mast1'"), plan.sql.index("N'e-w1'"))
        self.assertEqual(plan.to_dict()["element_count"], 3)

    def test_rollback_deletes_new_links_then_new_config(self):
        res = _plan("M1", "W1")
        plan = res.data["plan_obj"]
        rb = plan.rollback_sql
        self.assertLess(rb.index("DELETE FROM dbo.Configuration_Element"),
                        rb.index("DELETE FROM dbo.Configurations"))
        self.assertIn("WHERE ConfigurationId=N'" + plan.config_id + "'", rb)
        self.assertIn("WHERE Id=N'" + plan.config_id + "'", rb)
        self.assertNotIn("INSERT", rb, "无 replace 时回滚不需要还原任何旧行")

    def test_element_id_is_accepted_as_backstop(self):
        """"label 优先、元素 Id 兜底"：CLI 的 --element 两者都收。"""
        res = _plan("e-w1")
        self.assertTrue(res.ok, res.message)
        self.assertEqual([e["id"] for e in res.data["plan_obj"].elements], ["e-w1"])

    def test_missing_label_lists_missing_and_available(self):
        res = _plan("M1", "不存在甲", "不存在乙")
        self.assertFalse(res.ok)
        self.assertEqual(res.code, mw.ImportCode.PRECONDITION)
        self.assertEqual(res.exit_code(), 7)
        self.assertIn("不存在甲", res.message)
        self.assertIn("不存在乙", res.message)
        # 现有 label 也要列出来（对齐 _resolve_config 的「该案例可用: …」风格）
        self.assertIn("M1(测风点)", res.message)
        self.assertIn("W1(风机)", res.message)

    def test_ambiguous_label_asks_for_element_id(self):
        dup = [("e-a", "X", DISC_MAST), ("e-b", "X", DISC_TURBINE)]
        res = _plan("X", fake={"elements": dup})
        self.assertFalse(res.ok)
        self.assertEqual(res.code, mw.ImportCode.PRECONDITION)
        self.assertIn("改用元素 Id", res.message)
        self.assertIn("e-a", res.message)
        self.assertIn("e-b", res.message)

    def test_duplicate_key_rejected(self):
        res = _plan("M1", "M1")
        self.assertFalse(res.ok)
        self.assertEqual(res.code, mw.ImportCode.INPUT)
        self.assertIn("元素清单重复", res.message)

    def test_empty_list_requires_allow_empty(self):
        res = _plan()
        self.assertFalse(res.ok)
        self.assertEqual(res.code, mw.ImportCode.INPUT)
        self.assertTrue(any("--allow-empty" in issue.message for issue in res.issues),
                        res.issues)

    def test_allow_empty_builds_config_without_links(self):
        res = _plan(allow_empty=True)
        self.assertTrue(res.ok, res.message)
        plan = res.data["plan_obj"]
        self.assertEqual(plan.elements, [])
        self.assertEqual(plan.sql.count("INSERT INTO dbo.Configuration_Element"), 0)
        self.assertIn("INSERT INTO dbo.Configurations", plan.sql)

    def test_empty_config_name_rejected(self):
        res = _plan("M1", config_name="  ")
        self.assertFalse(res.ok)
        self.assertEqual(res.code, mw.ImportCode.INPUT)

    def test_existing_name_conflicts_with_available_list(self):
        res = _plan("M1", fake={"config_ids": ["old-cfg"],
                                "config_names": ["Mapping", "Nomapping"]})
        self.assertFalse(res.ok)
        self.assertEqual(res.code, mw.ImportCode.CONFLICT)
        self.assertEqual(res.exit_code(), 6)
        self.assertIn("配置已存在: Mapping", res.message)
        self.assertIn("Nomapping", res.message)
        self.assertIn("--replace", res.message)

    def test_duplicate_rows_with_same_name_are_not_silently_replaced(self):
        """schema 无唯一约束允许同名两行 ⇒ 无法安全 --replace，直接拒。"""
        res = _plan("M1", replace=True, fake={"config_ids": ["old-1", "old-2"]})
        self.assertFalse(res.ok)
        self.assertEqual(res.code, mw.ImportCode.INPUT)
        self.assertIn("无唯一约束", res.message)

    def test_replace_deletes_old_first_then_rebuilds(self):
        snap = ["14", _hex("Mapping")]     # DATALENGTH('Mapping'*2) = 14
        res = _plan("M1", replace=True,
                    fake={"config_ids": ["old-cfg"], "links": ["e-old1", "e-old2"],
                          "snapshot": snap})
        self.assertTrue(res.ok, res.message)
        plan = res.data["plan_obj"]
        sql = plan.sql
        self.assertLess(sql.index("DELETE FROM dbo.Configuration_Element"),
                        sql.index("DELETE FROM dbo.Configurations"))
        self.assertLess(sql.index("DELETE FROM dbo.Configurations"),
                        sql.index("INSERT INTO dbo.Configurations"))
        self.assertIn("WHERE ConfigurationId=N'old-cfg'", sql)
        # 回滚：删新行（连接→配置）→ 还原旧配置行 → 还原旧连接行
        rb = plan.rollback_sql
        self.assertLess(rb.index("DELETE FROM dbo.Configuration_Element"),
                        rb.index("DELETE FROM dbo.Configurations"))
        self.assertLess(rb.index("DELETE FROM dbo.Configurations"),
                        rb.index("INSERT INTO dbo.Configurations"))
        self.assertIn("INSERT INTO dbo.Configurations (Id,Name,Case_Id) VALUES (N'old-cfg',N'Mapping'",
                      rb)
        self.assertLess(rb.index("N'e-old1'"), rb.index("N'e-old2'"))
        self.assertEqual(plan.to_dict()["replaced_config"]["id"], "old-cfg")
        self.assertEqual(plan.to_dict()["replaced_config"]["element_ids"], ["e-old1", "e-old2"])

    def test_replace_restores_database_original_name_not_user_input(self):
        """旧行名按库内原值还原（大小写/尾空格不敏感的比较不能把行悄悄改名）。"""
        snap = ["20", _hex("mapping ")]    # 库内是 'mapping '（8 字符 = 16 字节？见下）
        res = _plan("M1", replace=True,
                    fake={"config_ids": ["old-cfg"], "snapshot": snap})
        self.assertTrue(res.ok, res.message)
        self.assertIn("N'mapping '", res.data["plan_obj"].rollback_sql)


class TestVerifyConfig(unittest.TestCase):
    def _plan_obj(self):
        with mock.patch.object(mw, "_query_rows", side_effect=_fake()):
            res = el.build_config_plan(DB, "Mapping", ["M1", "W1"], site=SITE_NAME)
        self.assertTrue(res.ok, res.message)
        return res.data["plan_obj"]

    def _verify(self, plan, row):
        seen = []

        def query(db, sql):
            seen.append(sql)
            return [row]

        with mock.patch.object(mw, "_query_rows", side_effect=query):
            got = el._verify_config(DB, plan)
        return got, seen

    def test_matching_row_passes(self):
        got, seen = self._verify(self._plan_obj(), ["1", "1", "2", "2", "2", "0"])
        self.assertTrue(got.ok, got.message)
        self.assertEqual(got.data["element_count"], 2)
        sql = seen[0]
        # P0-5 同族：用户文本不进裸列输出通道，名称判等走库内表达式
        self.assertIn("CASE WHEN Name", sql)
        self.assertNotIn("SELECT Name", sql)
        self.assertNotIn(", Name", sql)

    def test_missing_config_row_fails(self):
        got, _ = self._verify(self._plan_obj(), ["0", "0", "2", "2", "2", "0"])
        self.assertFalse(got.ok)
        self.assertEqual(got.code, mw.ImportCode.VERIFY)
        self.assertFalse(got.data["checks"]["config_row"])

    def test_link_count_mismatch_fails(self):
        got, _ = self._verify(self._plan_obj(), ["1", "1", "1", "2", "2", "0"])
        self.assertFalse(got.ok)
        self.assertEqual(got.code, mw.ImportCode.VERIFY)
        self.assertFalse(got.data["checks"]["link_count"])

    def test_missing_one_element_fails(self):
        got, _ = self._verify(self._plan_obj(), ["1", "1", "2", "2", "1", "0"])
        self.assertFalse(got.ok)
        self.assertFalse(got.data["checks"]["every_element_linked"])

    def test_replace_leaving_old_row_fails(self):
        with mock.patch.object(mw, "_query_rows", side_effect=_fake(
                config_ids=["old-cfg"], snapshot=["14", _hex("Mapping")])):
            plan = el.build_config_plan(DB, "Mapping", ["M1"], site=SITE_NAME,
                                        replace=True).data["plan_obj"]
        got, _ = self._verify(plan, ["1", "1", "1", "1", "1", "1"])
        self.assertFalse(got.ok)
        self.assertFalse(got.data["checks"]["replaced_config_removed"])

    def test_empty_config_verifies_with_zero_links(self):
        with mock.patch.object(mw, "_query_rows", side_effect=_fake()):
            plan = el.build_config_plan(DB, "空配置", [], site=SITE_NAME,
                                        allow_empty=True).data["plan_obj"]
        got, _ = self._verify(plan, ["1", "1", "0", "0", "0", "0"])
        self.assertTrue(got.ok, got.message)


class TestApplyAndRun(unittest.TestCase):
    def _plan_obj(self):
        with mock.patch.object(mw, "_query_rows", side_effect=_fake()):
            return el.build_config_plan(DB, "Mapping", ["M1"], site=SITE_NAME).data["plan_obj"]

    def test_prod_refused_without_flag(self):
        plan = self._plan_obj()
        got = el.apply_config_plan("MUPLocalDb", plan)
        self.assertFalse(got.ok)
        self.assertEqual(got.code, mw.ImportCode.DB_GUARD)
        self.assertIn("--danger-write-prod", got.message)

    def test_non_whitelisted_db_refused(self):
        got = el.apply_config_plan("SomeOtherDb", self._plan_obj())
        self.assertFalse(got.ok)
        self.assertEqual(got.code, mw.ImportCode.DB_GUARD)

    def test_prod_allowed_with_flag_reaches_write(self):
        plan = self._plan_obj()
        with mock.patch.object(mw, "_run_sql", return_value=(True, "", "")) as run, \
                mock.patch.object(mw, "_query_rows", return_value=[["1", "1", "1", "1", "1", "0"]]):
            got = el.apply_config_plan("MUPLocalDb", plan, allow_prod=True)
        self.assertTrue(got.ok, got.message)
        run.assert_called_once()

    def test_verify_failure_triggers_auto_rollback(self):
        plan = self._plan_obj()
        calls = []

        def run_sql(db, sql, *a, **k):
            calls.append(sql)
            return (True, "", "")

        with mock.patch.object(mw, "_run_sql", side_effect=run_sql), \
                mock.patch.object(mw, "_query_rows", return_value=[["1", "1", "0", "0", "0", "0"]]):
            got = el.apply_config_plan(DB, plan)
        self.assertFalse(got.ok)
        self.assertEqual(got.code, mw.ImportCode.VERIFY)
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[1], plan.rollback_sql)
        self.assertTrue(got.data["rollback"]["executed"])
        self.assertTrue(got.data["rollback"]["ok"])

    def test_dry_run_writes_three_scripts_and_touches_no_db(self):
        work = Path(tempfile.mkdtemp(prefix="cfg_create_"))
        with mock.patch.object(mw, "_query_rows", side_effect=_fake()), \
                mock.patch.object(mw, "_run_sql") as run:
            got = el.create_config(DB, "Mapping", ["M1", "W1"], site=SITE_NAME,
                                   out_dir=work)
        run.assert_not_called()
        self.assertTrue(got.ok, got.message)
        for name in ("plan.json", "apply.sql", "rollback.sql"):
            self.assertTrue((work / name).is_file(), name)
        payload = json.loads((work / "plan.json").read_text(encoding="utf-8"))
        self.assertEqual(payload["plan"]["config_name"], "Mapping")
        self.assertEqual(payload["plan"]["element_count"], 2)

    def test_apply_writes_then_verifies(self):
        work = Path(tempfile.mkdtemp(prefix="cfg_create_"))
        with mock.patch.object(mw, "_query_rows",
                               side_effect=_fake()), \
                mock.patch.object(mw, "_run_sql", return_value=(True, "", "")):
            planned = el.create_config(DB, "Mapping", ["M1"], site=SITE_NAME, out_dir=work)
            self.assertTrue(planned.ok, planned.message)
        base = _fake()

        def query(db, sql):
            # 只有写后校验那条 SQL 回结果行；其余（站点/案例/元素/配置）仍走路由表。
            if "(SELECT COUNT(*) FROM dbo.Configurations WHERE Id=" in sql:
                return [["1", "1", "1", "1", "1", "0"]]
            return base(db, sql)

        with mock.patch.object(mw, "_query_rows", side_effect=query), \
                mock.patch.object(mw, "_run_sql", return_value=(True, "", "")):
            got = el.create_config(DB, "Mapping", ["M1"], site=SITE_NAME,
                                   out_dir=work, apply=True)
        self.assertTrue(got.ok, got.message)
        self.assertIn("配置写入并校验通过", got.message)

    def test_run_refuses_prod_before_building_plan(self):
        with mock.patch.object(mw, "_query_rows",
                               side_effect=AssertionError("must not query the db")):
            got = el.create_config("MUPLocalDb", "Mapping", ["M1"], site=SITE_NAME, apply=True)
        self.assertFalse(got.ok)
        self.assertEqual(got.code, mw.ImportCode.DB_GUARD)


class TestCli(unittest.TestCase):
    def test_config_mode_requires_config_name_pairing(self):
        code = el.main(["--db", DB, "--config-name", "Mapping", "--element", "M1",
                        "--mast", "M1,1,2,3", "--site", SITE_NAME])
        self.assertEqual(code, 2)

    def test_config_and_config_name_are_mutually_exclusive(self):
        code = el.main(["--db", DB, "--config-name", "Mapping", "--config",
                        "CaseElementConfiguration", "--element", "M1"])
        self.assertEqual(code, 2)

    def test_element_flag_without_config_name_rejected(self):
        code = el.main(["--db", DB, "--element", "M1", "--mast", "M1,1,2,3",
                        "--site", SITE_NAME])
        self.assertEqual(code, 2)

    def test_danger_write_prod_forwarded_for_element_path(self):
        """元素写入路径现在与建配置路径一样吃同一开关（旧版这里直接 INPUT 拒绝）。"""
        ok = mw.ImportResult(True, mw.ImportCode.OK, "ok", data={})
        with mock.patch.object(el, "run", return_value=ok) as run:
            code = el.main(["--db", DB, "--mast", "M1,1,2,3", "--site", SITE_NAME,
                            "--danger-write-prod"])
        self.assertEqual(code, 0)
        self.assertTrue(run.call_args.kwargs["allow_prod"])

    def test_config_mode_dry_run_json(self):
        work = Path(tempfile.mkdtemp(prefix="cfg_cli_"))
        with mock.patch.object(mw, "_query_rows", side_effect=_fake()), \
                mock.patch("sys.stdout"):
            code = el.main(["--db", DB, "--config-name", "Mapping", "--element", "M1",
                            "--element", "W1", "--site", SITE_NAME,
                            "--out-dir", str(work), "--json"])
        self.assertEqual(code, 0)


def _row(**over):
    row = {name: None for name in eb.ELEMENT_COLUMNS}
    row.update({"kind": "mast", "label": "M1", "x": 1.0, "y": 2.0, "z": 3.0,
                "site": SITE_NAME, "case": "WT", "config": "Mapping", "_row": 2})
    # kwargs 不能带连字符，按列名口径归一（config_create → config-create）。
    row.update({key.replace("_", "-"): value for key, value in over.items()})
    return row


class TestExcelWiring(unittest.TestCase):
    def _argv(self, rows, site=SITE_NAME):
        return eb.build_argv("element", rows, DB, False, site, [Path(".")], None, None)

    def test_no_config_create_keeps_single_call(self):
        calls = self._argv([_row(label="M1"), _row(label="W1", kind="turbine")])
        self.assertEqual(len(calls), 1)
        self.assertNotIn("--config-name", calls[0])
        self.assertNotIn("--element", calls[0])

    def test_config_create_appends_config_call_after_group(self):
        rows = [_row(label="M1"),
                _row(label="W1", kind="turbine", config_create=True,
                     **{"config-elements": "M1, W1, M1"})]
        calls = self._argv(rows)
        self.assertEqual(len(calls), 2, calls)
        # 第 1 条仍是原样的元素调用（分组/合并逻辑不动）
        self.assertIn("--mast", calls[0])
        self.assertIn("--turbine", calls[0])
        self.assertNotIn("--config-name", calls[0])
        # 第 2 条只建配置：不带 --mast/--turbine，元素清单去重保序
        self.assertNotIn("--mast", calls[1])
        self.assertNotIn("--turbine", calls[1])
        self.assertEqual(calls[1][calls[1].index("--config-name") + 1], "Mapping")
        elements = [calls[1][i + 1] for i, token in enumerate(calls[1]) if token == "--element"]
        self.assertEqual(elements, ["M1", "W1"])

    def test_config_create_false_does_not_fire(self):
        rows = [_row(label="M1", config_create=False,
                     **{"config-elements": "M1"})]
        calls = self._argv(rows)
        self.assertEqual(len(calls), 1)
        self.assertNotIn("--config-name", calls[0])

    def test_empty_config_elements_rejected(self):
        rows = [_row(label="M1", config_create=True,
                     **{"config-elements": " , ，; "})]
        with self.assertRaises(eb.BuildError):
            self._argv(rows)

    def test_config_create_without_config_name_rejected(self):
        rows = [_row(label="M1", config_create=True, config=None,
                     **{"config-elements": "M1"})]
        with self.assertRaises(eb.BuildError):
            self._argv(rows)

    def test_extra_call_stays_inside_its_own_group(self):
        rows = [_row(label="M1", site="甲站"),
                _row(label="M2", site="乙站", config="NoMapping", config_create=True,
                     **{"config-elements": "M2"})]
        calls = self._argv(rows, site=None)
        self.assertEqual(len(calls), 3, calls)
        # 甲站组只有元素调用；乙站组的配置调用紧跟在本组元素调用之后
        self.assertEqual(calls[0][calls[0].index("--site") + 1], "甲站")
        self.assertEqual(calls[1][calls[1].index("--site") + 1], "乙站")
        self.assertEqual(calls[2][calls[2].index("--site") + 1], "乙站")
        self.assertEqual(calls[2][calls[2].index("--config-name") + 1], "NoMapping")
        self.assertIn("--mast", calls[1])

    def test_split_element_list_handles_spaces_and_empty_items(self):
        self.assertEqual(eb._split_element_list(" M1 , W1 ，,； "), ["M1", "W1"])

    def test_one_config_call_per_site_case_config_across_call_groups(self):
        """同一个配置的元素行落在**多个调用组**时，配置调用只能有一条、且排在全部元素调用之后。

        调用分组键包含 vp-* / referential / allow-unverified-result-point / pcm
        （见 build_argv 的 element 分支）。典型填法：mast 行填 vp-*、turbine 行不填 ⇒
        同一 (site,case,config) 被拆成两组。若按调用组各发一条配置调用：
          1) 同名配置会建两次，第二条必 CONFLICT；
          2) 第一条配置调用排在自己组的元素行之后、却在别组元素行之前 ⇒ 写者解析不到
             尚未写入的元素（PRECONDITION），整步必失败。
        """
        rows = [_row(label="M1", vp_hmin=20, vp_hmax=200, vp_step=20,
                     config_create=True, **{"config-elements": "M1, WT1"}),
                _row(label="WT1", kind="turbine", config_create=True,
                     **{"config-elements": "WT1;M1"})]
        calls = self._argv(rows)
        element_calls = [c for c in calls if "--config-name" not in c]
        config_calls = [c for c in calls if "--config-name" in c]
        self.assertEqual(len(element_calls), 2, calls)      # 两组元素调用（原分组逻辑不动）
        self.assertEqual(len(config_calls), 1, calls)       # 配置只建一次
        self.assertEqual(calls[-1], config_calls[0])        # 且排在全部元素调用之后
        elements = [calls[-1][i + 1] for i, token in enumerate(calls[-1])
                    if token == "--element"]
        self.assertEqual(elements, ["M1", "WT1"])           # 并集、去重保序
        self.assertEqual(eb._split_element_list(""), [])
        self.assertEqual(eb._split_element_list(None), [])
        # label 里的空格是名字的一部分，不按空白切
        self.assertEqual(eb._split_element_list("C1831 塔,风塔甲"), ["C1831 塔", "风塔甲"])


class TestConfigSheet(unittest.TestCase):
    """config sheet：绘图之后建用户自定义布局（2026-11-26 起 element → mapping → config）。

    与 element sheet 的 config-create 列的区别：
      · config-create 是元素行上的附加调用，元素清单必须已存在（element 步内）；
      · config sheet 是独立一步，按 label 清单建 Nomapping/Mapping；绘图元素由更早的
        mapping 步建好，所以清单里可以直接写绘图 label（MUP GUI 的次序：先绘图，再从
        图上已有元素勾出「布局」）。
    """

    def _argv(self, rows, site=SITE_NAME):
        return eb.build_argv("config", rows, DB, False, site, [Path(".")], None, None)

    def _row(self, **over):
        row = {name: None for name in eb.CONFIG_COLUMNS}
        row.update({"site": SITE_NAME, "name": "Nomapping",
                    "elements": "M1,W1", "_row": 2})
        row.update(over)
        return row

    def test_chain_places_config_after_mapping(self):
        """2026-11-26：config 排在 mapping 之后——字典里绘图已存在，布局清单才能带它。

        依据（MUP 自身次序）：GUI 的「布局」是从图上已有元素勾出；MUPWRAAnalysis
        ExplorerViewModel::CreateLayout 也按「综合名」从已有 ElementsId 建布局；而
        CFD 读的 case.Elements 恒是默认配置 CaseElementConfiguration，与自定义布局无关。
        """
        sheets = [item[0] for item in eb.CHAIN]
        self.assertLess(sheets.index("element"), sheets.index("mapping"))
        self.assertLess(sheets.index("mapping"), sheets.index("config"))
        self.assertLess(sheets.index("config"), sheets.index("cfd"))
        entry = next(item for item in eb.CHAIN if item[0] == "config")
        self.assertIsNone(entry[1], "config 不是 GUI 独立板块，section=None 是显式契约")
        self.assertEqual(entry[2], "configuration_elements_rows")
        self.assertEqual(eb.INTERFACE_SCRIPTS["config"], "mup_element_import.py")
        self.assertEqual(eb.CONTAINER_CONSUMERS["config"], ("site",))

    def test_builds_one_config_call_with_repeated_elements(self):
        self.assertEqual(self._argv([self._row(elements="M1, W1；C1831 塔")]), [[
            "--site", SITE_NAME, "--config-name", "Nomapping",
            "--element", "M1", "--element", "W1", "--element", "C1831 塔"]])

    def test_case_and_replace_forwarded(self):
        argv = self._argv([self._row(case="WT", **{"replace": True})])[0]
        self.assertEqual(argv[argv.index("--case") + 1], "WT")
        self.assertIn("--replace", argv)
        argv = self._argv([self._row(**{"replace": False})])[0]
        self.assertNotIn("--replace", argv)

    def test_empty_element_list_is_build_error(self):
        with self.assertRaises(eb.BuildError):
            self._argv([self._row(elements=" , ；")])

    def test_name_and_elements_are_required(self):
        self.assertTrue(eb.CONFIG_COLUMNS["name"]["required"])
        self.assertTrue(eb.CONFIG_COLUMNS["elements"]["required"])
        for column in ("name", "elements"):
            with self.assertRaises(eb.BuildError):
                eb._coerce(column, eb.CONFIG_COLUMNS[column], None,
                           "sheet「config」第 2 行")


class TestStaticValidation(unittest.TestCase):
    def _errors(self, rows):
        tables = {"element": [dict(r, _row=i + 2) for i, r in enumerate(rows)]}
        errors, warnings = eb.validate_tables(tables, [Path(".")],
                                             query_rows=lambda db, sql: [],
                                             db=None)
        return errors, warnings

    def test_missing_config_name_is_an_error(self):
        errors, _ = self._errors([_row(config=None, config_create=True,
                                       **{"config-elements": "M1"})])
        self.assertTrue(any("config-create=true 需要 config" in e for e in errors), errors)

    def test_missing_config_elements_is_an_error(self):
        errors, _ = self._errors([_row(config_create=True)])
        self.assertTrue(any("config-elements" in e for e in errors), errors)

    def test_config_elements_without_create_is_a_warning(self):
        errors, warnings = self._errors([_row(**{"config-elements": "M1"})])
        self.assertFalse([e for e in errors if "config" in e], errors)
        self.assertTrue(any("不生效" in w for w in warnings), warnings)


if __name__ == "__main__":
    unittest.main()
