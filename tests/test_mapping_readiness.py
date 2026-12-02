# encoding: utf-8
"""绘图综合派发前只读预检（mup_mapping_readiness）的契约测试。

全程假 reader：**不连库、不读文件、不起进程**。判定依据是引擎 IL 取证的事实
（见 mup_mapping_readiness 模块 docstring）：Surf 结果件文件名 `Split('_')[1]`
必须等于综合引用的绘图元素 Id，否则引擎退回 dirmap；dirmap 件缺失时对 null 做
Enumerable.Count，抛「值不能为 null，参数名: source」。
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import mup_mapping_readiness as mr  # noqa: E402

CASE = "ea368c7f-9810-487d-be4c-bbcc9339c83e"
SYN = "e1707b4d-87ed-4706-8549-709109fa3f46"
ELEMENT = "2d459fd9-c918-418a-8e7f-52d9e7b4db8f"
CFD = "7d915a5a-da9d-461d-9015-eecab3be9b8a"
CO = "f3acb5bc-0689-45c5-b550-924bed45710d"


def _engine_surf(name_element, case=CASE, code="0222"):
    return "{}_{}_{}.surf".format(case, name_element, code)


def _reader(*, mapping_rows=None, cfd_rows=None, surf_names=None, dirmap=0,
            raise_on=None):
    calls = []

    def _query(db, sql):
        calls.append((db, sql))
        if raise_on and raise_on in sql:
            raise RuntimeError("network unreachable")
        if "FROM dbo.WRAAnalysisElements e" in sql:
            return mapping_rows if mapping_rows is not None else []
        if "FROM dbo.WRAAnalysis_CFDs r" in sql:
            return cfd_rows if cfd_rows is not None else []
        if mr.DISC_SURF in sql:
            return [[name] for name in (surf_names or [])]
        if mr.DISC_DIRMAP in sql:
            return [[str(dirmap)]]
        raise AssertionError("unexpected SQL: " + sql)

    return _query, calls


def _mapping_row(element=ELEMENT, disc=mr.DISC_SITE_MAPPING, label="Mapping(1)"):
    return [element, disc, "site-1", "surface-zone-1", "wtt-1", label]


def _cfd_row():
    return [CFD, "22", "2", CO]


class SurfElementIdTest(unittest.TestCase):
    def test_split_matches_engine_second_segment(self):
        assert mr.surf_element_ids([_engine_surf(ELEMENT)]) == [ELEMENT]

    def test_path_and_backslash_are_reduced_to_file_name(self):
        name = "RESULT_FILES\\" + _engine_surf(ELEMENT)
        assert mr.surf_element_ids([name]) == [ELEMENT]

    def test_name_without_separator_is_ignored(self):
        assert mr.surf_element_ids(["0222.surf", ""]) == []


class MappingPreflightTest(unittest.TestCase):
    def test_golden_shape_passes(self):
        query, calls = _reader(mapping_rows=[_mapping_row()], cfd_rows=[_cfd_row()],
                               surf_names=[_engine_surf(ELEMENT)])
        result = mr.mapping_preflight(query, "MUPDB_verify", [SYN],
                                      names={SYN: "综合4-Mapping"})
        assert result["ok"] is True, result["problems"]
        assert result["checked"] == 1 and result["not_mapping"] == 0
        facts = result["syntheses"][SYN]
        assert facts["surf_element_ids"] == [ELEMENT]
        assert facts["first_cfd"]["id"] == CFD
        assert facts["problems"] == []
        # 首 CFD 必须经 ComputationObject 落到 dbo.CFD（不是 WRAAnalysis_CFDs 的裸 Id）
        first_cfd_sql = [s for d, s in calls if "FROM dbo.WRAAnalysis_CFDs r" in s][0]
        assert "JOIN dbo.ComputationObject" in first_cfd_sql

    def test_missing_surf_and_no_dirmap_blocks_dispatch(self):
        query, _ = _reader(mapping_rows=[_mapping_row()], cfd_rows=[_cfd_row()],
                           surf_names=[_engine_surf("some-other-element")], dirmap=0)
        result = mr.mapping_preflight(query, "MUPDB_verify", [SYN],
                                      names={SYN: "综合4-Mapping"})
        assert result["ok"] is False
        assert len(result["problems"]) == 1
        message = result["problems"][0]["message"]
        assert "综合4-Mapping" in message
        assert ELEMENT in message
        assert "参数名: source" in message
        assert "修法" in message
        # 模块只陈述事实；「派发/不派发」是调用方的策略，不能写死在模块消息里
        # （前台批量仍会按名单发送，只告警）。
        assert "本次不派发" not in message

    def test_missing_surf_with_dirmap_is_allowed_with_note(self):
        query, _ = _reader(mapping_rows=[_mapping_row()], cfd_rows=[_cfd_row()],
                           surf_names=[], dirmap=1)
        result = mr.mapping_preflight(query, "MUPDB_verify", [SYN])
        assert result["ok"] is True, result["problems"]
        facts = result["syntheses"][SYN]
        assert facts["notes"], "退到 dirmap 网格必须留 note"
        assert "dirmap" in facts["notes"][0]

    def test_synthesis_without_mapping_elements_is_not_checked(self):
        query, calls = _reader(mapping_rows=[])
        result = mr.mapping_preflight(query, "MUPDB_verify", [SYN])
        assert result["ok"] is True
        assert result["not_mapping"] == 1 and result["checked"] == 0
        # 没有绘图元素时不多花查询（只要 1 条 mapping 查询）
        assert len(calls) == 1

    def test_missing_site_element_is_blocking(self):
        query, _ = _reader(mapping_rows=[_mapping_row(disc="")], cfd_rows=[_cfd_row()],
                           surf_names=[_engine_surf(ELEMENT)])
        result = mr.mapping_preflight(query, "MUPDB_verify", [SYN])
        assert result["ok"] is False
        assert "不存在" in result["problems"][0]["message"]

    def test_reference_to_non_mapping_element_is_blocking(self):
        query, _ = _reader(
            mapping_rows=[_mapping_row(disc="MTDElementWindTurbine")],
            cfd_rows=[_cfd_row()], surf_names=[_engine_surf(ELEMENT)])
        result = mr.mapping_preflight(query, "MUPDB_verify", [SYN])
        assert result["ok"] is False
        assert "MTDElementWindTurbine" in result["problems"][0]["message"]

    def test_case_only_id_difference_is_reported_as_case(self):
        query, _ = _reader(mapping_rows=[_mapping_row()], cfd_rows=[_cfd_row()],
                           surf_names=[_engine_surf(ELEMENT.upper())])
        result = mr.mapping_preflight(query, "MUPDB_verify", [SYN])
        assert result["ok"] is False
        assert "大小写" in result["problems"][0]["message"]

    def test_no_linked_cfd_is_blocking(self):
        query, _ = _reader(mapping_rows=[_mapping_row()], cfd_rows=[])
        result = mr.mapping_preflight(query, "MUPDB_verify", [SYN])
        assert result["ok"] is False
        assert "没有关联 CFD" in result["problems"][0]["message"]

    def test_empty_element_id_is_blocking(self):
        query, _ = _reader(mapping_rows=[_mapping_row(element="")], cfd_rows=[_cfd_row()],
                           surf_names=[_engine_surf(ELEMENT)])
        result = mr.mapping_preflight(query, "MUPDB_verify", [SYN])
        assert result["ok"] is False
        assert "Element_Id" in result["problems"][0]["message"]

    def test_duplicate_synthesis_ids_are_checked_once(self):
        query, calls = _reader(mapping_rows=[_mapping_row()], cfd_rows=[_cfd_row()],
                               surf_names=[_engine_surf(ELEMENT)])
        result = mr.mapping_preflight(query, "MUPDB_verify", [SYN, SYN, ""])
        assert result["checked"] == 1
        assert len([s for d, s in calls
                    if "FROM dbo.WRAAnalysisElements e" in s]) == 1

    def test_reader_failure_propagates_for_fail_closed_caller(self):
        query, _ = _reader(mapping_rows=[_mapping_row()], cfd_rows=[_cfd_row()],
                           raise_on="FROM dbo.WRAAnalysis_CFDs r")
        with self.assertRaises(RuntimeError):
            mr.mapping_preflight(query, "MUPDB_verify", [SYN])

    def test_golden_style_sql_only_uses_read_statements(self):
        query, calls = _reader(mapping_rows=[_mapping_row()], cfd_rows=[_cfd_row()],
                               surf_names=[_engine_surf(ELEMENT)])
        mr.mapping_preflight(query, "MUPDB_verify", [SYN])
        for db, sql in calls:
            assert db == "MUPDB_verify"
            head = sql.lstrip().upper()
            assert head.startswith("SELECT"), sql
            for word in ("INSERT", "UPDATE", "DELETE", "MERGE", "EXEC"):
                assert word not in head, sql


if __name__ == "__main__":
    unittest.main()