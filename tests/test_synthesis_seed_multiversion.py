# encoding: utf-8
"""seed 逐元素机型版本（W29-A4）：--element-version / --mapping-version。

覆盖：
  · 同一机型的两个风机元素用不同版本 -> 各建一套 WRAWTType 子树，元素分别挂对；
  · 未给版本的风机元素沿用全局 --wt-type-version；
  · 版本不属于该元素/绘图所选机型 -> fail-closed 并列出可用版本；
  · 未知元素选择器 / 两个选择器指向同一元素 -> fail-closed；
  · 绘图版本独立于元素快照；同 (机型,版本) 复用一套元素快照；
  · 克隆路径拒绝 --element-version / --mapping-version；
  · 写后校验的 9 列版本过滤口径（正例 + 库侧过滤行数漂移负例）；
  · 同一机型多版本时给出 UNKNOWN 提示（MUP 按元素取曲线行为未实测）。

不触库：复用 tests/test_synthesis_import_seed.py 的假种子读通道与
tests/test_synthesis_seed_multitype.py 的多机型夹具/写后校验替身。
"""
from __future__ import annotations

import re
import unittest
from unittest import mock

import mup_synthesis_import as si
import mup_weather_import as mw

from tests.test_synthesis_import_seed import (
    DB_OK, _vhex, seed_spec,
)
from tests.test_synthesis_seed_multitype import (
    MultiTypeSeedDb, TestMultiTypeSeedVerify,
    WT_A, WT_B, _decode_version, _inserted_rows, _inserts, _last_id_token,
)

_CURVE_VERSIONS = {
    "pow-a": [("Cp0.429", 2), ("Cp0.500", 3)],
    "thr-a": [("Cp0.429", 2), ("Cp0.500", 3)],
    "pow-b": [("Cp1.0", 2)],
    "thr-b": [("Cp1.0", 2)],
}


class VersionedSeedDb(MultiTypeSeedDb):
    """WTG-A 两个版本、WTG-B 一个版本；曲线侧按集合给出对应版本行数。"""

    def __call__(self, db, sql, timeout=600):
        s = " ".join(sql.split())
        if "SELECT Name, Id, ISNULL(Type,0) FROM dbo.WTTypeVersion" in s:
            self.calls.append(s)
            wt_id = _last_id_token(s)
            if wt_id == WT_A:
                return [["Cp0.429", "VER-A1", "0"], ["Cp0.500", "VER-A2", "0"]]
            return [["Cp1.0", "VER-B1", "0"]]
        if ("FROM dbo.WTTypeCurve WHERE WTTypeCurveCollection_Id=" in s
                and "GROUP BY" in s):
            self.calls.append(s)
            for collection, rows in _CURVE_VERSIONS.items():
                if "N'" + collection + "'" in s:
                    return [[_vhex(text), str(count)] for text, count in rows]
        return super().__call__(db, sql, timeout=timeout)


def _spec(**kw):
    base = dict(site="DEMO", seed=True, reference_climatology="testMESO",
                element_type=["W1=WTG-A", "W2=WTG-A"],
                mapping_type=["Mapping(1)=WTG-A"])
    base.update(kw)
    return si.SynthesisSpec(**base)


def _build(spec, fake=None):
    with (fake or VersionedSeedDb()) as db:
        return si.build_plan(spec, DB_OK)


def _element_mounts(plan) -> dict[str, str]:
    return {_unlit(r["Element_Id"]): _unlit(r["WindTurbineType_Id"])
            for r in _inserts(plan.sql, "WRAAnalysisElements")
            if r["WindTurbineType_Id"] != "NULL"}


def _unlit(literal: str) -> str:
    text = literal.strip()
    assert text.startswith("N'") and text.endswith("'"), text
    return text[2:-1].replace("''", "'")


def _snapshot_versions(plan) -> dict[str, str]:
    """新 WRAWTType Id -> Version（解码自 INSERT 语句）。"""
    return {_unlit(r["Id"]): _decode_version(r["Version"])
            for r in _inserts(plan.sql, "WRAWTType")}


class TestElementVersionResolution(unittest.TestCase):
    def test_per_element_versions_build_distinct_snapshots(self):
        spec = _spec(element_version=["W1=Cp0.429", "W2=Cp0.500"])
        result = _build(spec)
        self.assertTrue(result.ok, result.message)
        plan = result.data["plan_obj"]

        self.assertEqual(plan.wt_type_count, 3)   # 元素槽位 2 + 绘图槽位 1
        versions = list(_snapshot_versions(plan).values())
        self.assertEqual(versions, ["Cp0.429", "Cp0.500", "Cp0.429"])
        mounts = _element_mounts(plan)
        version_of = _snapshot_versions(plan)
        self.assertNotEqual(mounts["EL-W1"], mounts["EL-W2"])
        self.assertEqual(version_of[mounts["EL-W1"]], "Cp0.429")
        self.assertEqual(version_of[mounts["EL-W2"]], "Cp0.500")
        self.assertEqual(sorted(plan.wt_type_curve_versions.values()),
                         ["Cp0.429", "Cp0.429", "Cp0.500"])
        curves = _inserted_rows(plan.sql, "WTTypeCurve")
        self.assertEqual(len(curves), 6)   # 3 槽位 × 功率/推力
        self.assertTrue(all(" AND Version=" in line for line in curves))

    def test_uncovered_element_inherits_global_version(self):
        spec = _spec(element_version=["W1=Cp0.429"],
                     wt_type_version="Cp0.500")
        result = _build(spec)
        self.assertTrue(result.ok, result.message)
        plan = result.data["plan_obj"]
        version_of = _snapshot_versions(plan)
        mounts = _element_mounts(plan)
        self.assertEqual(version_of[mounts["EL-W1"]], "Cp0.429")
        self.assertEqual(version_of[mounts["EL-W2"]], "Cp0.500")

    def test_version_of_wrong_model_fails_closed(self):
        spec = _spec(element_version=["W1=Cp1.0"])
        result = _build(spec)
        self.assertFalse(result.ok)
        self.assertEqual(result.code, mw.ImportCode.INPUT)
        self.assertIn("Cp1.0", result.message)
        self.assertIn("可用版本", result.message)

    def test_element_version_unknown_or_duplicate(self):
        unknown = _build(_spec(element_version=["W9=Cp0.429"]))
        self.assertFalse(unknown.ok)
        self.assertIn("不是本配置的风机元素", unknown.message)

        duplicate = _build(_spec(element_version=["W1=Cp0.429",
                                                  "EL-W1=Cp0.500"]))
        self.assertFalse(duplicate.ok)
        self.assertIn("同一风机元素被指定了多次", duplicate.message)

    def test_same_version_reuses_one_element_snapshot(self):
        spec = _spec(element_version=["W1=Cp0.429", "W2=Cp0.429"],
                     mapping_type=None)
        result = _build(spec)
        self.assertTrue(result.ok, result.message)
        plan = result.data["plan_obj"]
        self.assertEqual(plan.wt_type_count, 2)   # 元素 1 + 绘图 1
        self.assertEqual(list(_snapshot_versions(plan).values()),
                         ["Cp0.429", "Cp0.429"])


class TestMappingVersionResolution(unittest.TestCase):
    def test_mapping_version_builds_own_snapshot(self):
        spec = _spec(element_version=["W1=Cp0.429", "W2=Cp0.429"],
                     mapping_version=["Mapping(1)=Cp0.500"])
        result = _build(spec)
        self.assertTrue(result.ok, result.message)
        plan = result.data["plan_obj"]
        mounts = _element_mounts(plan)
        version_of = _snapshot_versions(plan)
        element_ids = {mounts["EL-W1"], mounts["EL-W2"]}
        mapping_id = mounts["EL-MAP"]
        self.assertNotIn(mapping_id, element_ids)
        self.assertEqual(version_of[mapping_id], "Cp0.500")
        self.assertEqual(plan.wt_type_curve_versions[mapping_id], "Cp0.500")

    def test_mapping_version_of_wrong_model_fails_closed(self):
        spec = _spec(mapping_type=["Mapping(1)=WTG-B"],
                     mapping_version=["Mapping(1)=Cp0.429"])
        result = _build(spec)
        self.assertFalse(result.ok)
        self.assertIn("Cp0.429", result.message)
        self.assertIn("可用版本", result.message)


class TestVersionFlagsValidation(unittest.TestCase):
    def test_clone_rejects_element_version(self):
        spec = si.SynthesisSpec(site="DEMO", clone_from="综合1",
                                element_version=["W1=Cp0.429"],
                                mapping_version=["Mapping(1)=Cp0.429"])
        issues = spec.validate()
        self.assertTrue(any(i.code == mw.ImportCode.INPUT
                            and "--element-version" in i.message for i in issues))
        self.assertTrue(any(i.code == mw.ImportCode.INPUT
                            and "--mapping-version" in i.message for i in issues))

    def test_parser_accepts_repeatable_versions(self):
        p = si._build_parser()
        args = p.parse_args(["--site", "DEMO", "--db", DB_OK, "--seed",
                             "--reference-climatology", "testMESO",
                             "--element-version", "W1=Cp0.429",
                             "--element-version", "W2=Cp0.500",
                             "--mapping-version", "Mapping(1)=Cp0.429"])
        self.assertEqual(args.element_version, ["W1=Cp0.429", "W2=Cp0.500"])
        self.assertEqual(args.mapping_version, ["Mapping(1)=Cp0.429"])

    def test_non_seed_without_clone_requires_seed(self):
        spec = si.SynthesisSpec(site="DEMO", element_version=["W1=Cp0.429"])
        issues = spec.validate()
        self.assertTrue(any("--element-version 只在 --seed 下有效" in i.message
                            for i in issues))


class TestMultiVersionWarning(unittest.TestCase):
    def test_multi_version_warning_present(self):
        result = _build(_spec(element_version=["W1=Cp0.429", "W2=Cp0.500"]))
        self.assertTrue(result.ok, result.message)
        messages = [w["message"] for w in result.data["warnings"]]
        self.assertTrue(any("同一机型" in m and "UNKNOWN" in m for m in messages),
                        messages)


class TestVersionedVerify(unittest.TestCase):
    def _plan(self):
        result = _build(_spec(element_version=["W1=Cp0.429", "W2=Cp0.500"]))
        self.assertTrue(result.ok, result.message)
        return result.data["plan_obj"]

    def test_verify_versioned_snapshot_counts(self):
        plan = self._plan()
        good = ["1", "1", "1", "3", "3", "3", "3", "0", "0"]
        fake = TestMultiTypeSeedVerify._fake(plan, subtree=[good, good, good])
        with mock.patch.object(si, "_rows", side_effect=fake):
            result = si._verify_seed(DB_OK, plan)
        self.assertTrue(result.data["checks"]["wt_type_snapshot"], result.message)

    def test_verify_detects_filtered_count_drift(self):
        plan = self._plan()
        bad = ["1", "1", "1", "3", "2", "3", "3", "0", "0"]
        fake = TestMultiTypeSeedVerify._fake(plan, subtree=[bad])
        with mock.patch.object(si, "_rows", side_effect=fake):
            result = si._verify_seed(DB_OK, plan)
        self.assertFalse(result.data["checks"]["wt_type_snapshot"])
        self.assertFalse(result.ok)
        self.assertIn("wt_type_snapshot", result.data["failed"])

    def test_verify_detects_foreign_version_curves(self):
        plan = self._plan()
        bad = ["1", "1", "1", "3", "3", "3", "3", "1", "0"]
        fake = TestMultiTypeSeedVerify._fake(plan, subtree=[bad])
        with mock.patch.object(si, "_rows", side_effect=fake):
            result = si._verify_seed(DB_OK, plan)
        self.assertFalse(result.data["checks"]["wt_type_snapshot"])


class TestVersionedVerifySql(unittest.TestCase):
    """写后校验 SQL 的语法面（2026-11-30 内网实跑暴露）。

    版本过滤的 9 列快照查询曾多出一个右括号（`Version<>N'…'));`），真实库执行时
    SQL 语法错 → `verify_failed` → 自动回滚，整条综合分析创建失败；假读通道只按
    子查询顺序返回数字，看不到 SQL 语法，所以模块测试必须单独核括号配平。
    """

    def _plan(self):
        result = _build(_spec(element_version=["W1=Cp0.429", "W2=Cp0.500"]))
        self.assertTrue(result.ok, result.message)
        return result.data["plan_obj"]

    @staticmethod
    def _balanced(sql):
        """去掉字符串字面量后比较括号数（字面量里的括号不参与 SQL 语法）。"""
        stripped = re.sub(r"N?'(?:[^']|'')*'", "''", " ".join(sql.split()))
        return stripped.count("(") == stripped.count(")"), stripped

    def _capture_verify_sql(self, plan):
        good = ["1", "1", "1", "3", "3", "3", "3", "0", "0"]
        fake = TestMultiTypeSeedVerify._fake(plan, subtree=[good, good, good])
        sqls = []

        def capture(db, sql, timeout=600):
            sqls.append(" ".join(sql.split()))
            return fake(db, sql, timeout=timeout)

        with mock.patch.object(si, "_rows", side_effect=capture):
            result = si._verify_seed(DB_OK, plan)
        return result, sqls

    def test_all_verify_seed_sql_is_paren_balanced(self):
        plan = self._plan()
        result, sqls = self._capture_verify_sql(plan)
        self.assertTrue(result.data["checks"]["wt_type_snapshot"], result.message)
        self.assertTrue(sqls)
        for sql in sqls:
            balanced, stripped = self._balanced(sql)
            self.assertTrue(balanced, stripped)

    def test_versioned_snapshot_query_tail_has_no_extra_paren(self):
        plan = self._plan()
        _result, sqls = self._capture_verify_sql(plan)
        versioned = [sql for sql in sqls if "Version<>" in sql]
        self.assertEqual(len(versioned), 3)      # 3 个快照槽位各一条
        for sql in versioned:
            self.assertRegex(sql, r"AND Version<>N'Cp[0-9.]+'\);$")
            self.assertNotRegex(sql, r"\)\);\s*$")


if __name__ == "__main__":
    unittest.main()