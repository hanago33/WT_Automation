# encoding: utf-8
"""绘图综合派发前只读预检（mup_mapping_readiness）的契约测试。

全程假 reader：**不连库、不读文件、不起进程**。判定依据是引擎 IL 取证的事实
（见 mup_mapping_readiness 模块 docstring）：Surf 结果件文件名 `Split('_')[1]`
必须等于综合引用的绘图元素 Id，否则引擎退回 dirmap；dirmap 件缺失时对 null 做
Enumerable.Count，抛「值不能为 null，参数名: source」。
"""
import os
import re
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
            quad_row=None, site_row=None, post_cfd_row=None, surf_meta=None,
            raise_on=None):
    calls = []

    def _query(db, sql):
        calls.append((db, sql))
        if raise_on and raise_on in sql:
            raise RuntimeError("network unreachable")
        if "Quad_HZCoordType" in sql:
            return [quad_row] if quad_row is not None else []
        if "FROM dbo.Sites" in sql:
            return [site_row] if site_row is not None else []
        if "FROM dbo.WRAAnalysisElements e" in sql:
            return mapping_rows if mapping_rows is not None else []
        if "FROM dbo.WRAAnalysis_CFDs r" in sql:
            return cfd_rows if cfd_rows is not None else []
        if "PostCFDOutputs" in sql:
            return [post_cfd_row] if post_cfd_row is not None else []
        if mr.DISC_SURF in sql:
            if "f.Path" in sql:
                if surf_meta is not None:
                    return surf_meta
                return [[name, "", ""] for name in (surf_names or [])]
            return [[name] for name in (surf_names or [])]
        if mr.DISC_DIRMAP in sql:
            return [[str(dirmap)]]
        raise AssertionError("unexpected SQL: " + sql)

    return _query, calls


def _mapping_row(element=ELEMENT, disc=mr.DISC_SITE_MAPPING, label="Mapping(1)"):
    return [element, disc, "site-1", "surface-zone-1", "wtt-1", label]


def _cfd_row():
    return [CFD, "22", "2", CO]


def _quad_row(element=ELEMENT, origin_x=0.0, origin_y=0.0, origin_z=100.0,
              nb_x=104, step_x=100.0, nb_y=104, step_y=100.0,
              edge1=(1.0, 0.0), edge2=(0.0, 1.0)):
    """与 mup_mapping_import._EXISTING_QUAD_COLUMNS 同形（16 列 + 配置连接数）。"""
    return [element, "1", "1", origin_x, origin_y, origin_z,
            edge1[0], edge1[1], 0.0, nb_x, step_x,
            edge2[0], edge2[1], 0.0, nb_y, step_y, 0]


def _site_row(site="site-1", cx=0.0, cy=0.0, radius=100000.0):
    """与 mup_mapping_import._resolve_site 的 SELECT 同形（6 列）。"""
    return [site, "SITE", cx, cy, radius, 0]


def _post_cfd_row(status="2", error="0", date=""):
    return [status, error, date]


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
                assert not re.search(r"\b" + word + r"\b", head), sql


class GeometryAndEvidenceTest(unittest.TestCase):
    """R1/R2：几何余量、Surf 元数据、PostCFD 终态都只 warning，不改 B4 blocking。"""

    def _golden(self, **overrides):
        kwargs = dict(
            mapping_rows=[_mapping_row()], cfd_rows=[_cfd_row()],
            surf_names=[_engine_surf(ELEMENT)],
            quad_row=_quad_row(), site_row=_site_row(),
            post_cfd_row=_post_cfd_row())
        kwargs.update(overrides)
        return _reader(**kwargs)

    def test_margin_fields_and_below_step_warning(self):
        # 现场 2026-12-02 的 104×104 / 100 m 网格：四角距中心 7353.91 m，
        # R 比它大 19 m；margin=19 m=0.19 步 → 只 warning，不阻断。
        query, _ = self._golden(
            quad_row=_quad_row(origin_x=40528000, origin_y=4966060,
                               nb_x=104, step_x=100, nb_y=104, step_y=100),
            site_row=_site_row(cx=40533200, cy=4971260,
                               radius=7372.9105243400945))
        result = mr.mapping_preflight(query, "MUPDB_verify", [SYN])
        assert result["ok"] is True, result["problems"]
        facts = result["syntheses"][SYN]
        geom = facts["mapping_elements"][0]["geometry"]
        assert geom["max_corner_m"] == 7353.911
        assert geom["radius_m"] == 7372.911
        assert geom["margin_m"] == 19.0
        assert geom["step_m"] == 100.0
        assert geom["margin_steps"] == 0.19
        assert len(geom["corners"]) == 4
        joined = "\n".join(facts["warnings"])
        assert "几何余量仅" in joined
        assert "IsInsideCircle" in joined
        assert "不代表引擎会因此失败" in joined
        assert "建议缩小绘图" not in joined
        assert result["warnings"], "warning 必须同时出现在顶层结果里"

    def test_margin_above_step_but_below_200m_still_warns(self):
        """150 m 余量大于 1 个步长，旧口径不提示；用户 2026-12-03 口径仍提示。"""
        query, _ = self._golden(
            quad_row=_quad_row(origin_x=40528000, origin_y=4966060,
                               nb_x=104, step_x=100, nb_y=104, step_y=100),
            site_row=_site_row(cx=40533200, cy=4971260,
                               radius=7353.9105243400945 + 150.0))
        result = mr.mapping_preflight(query, "MUPDB_verify", [SYN])
        assert result["ok"] is True, result["problems"]
        facts = result["syntheses"][SYN]
        geom = facts["mapping_elements"][0]["geometry"]
        assert geom["margin_m"] == 150.0
        joined = "\n".join(facts["warnings"])
        assert "低于建议下限" in joined
        assert "200" in joined

    def test_negative_margin_is_warning_not_second_gate(self):
        query, _ = self._golden(
            quad_row=_quad_row(nb_x=104, step_x=100, nb_y=104, step_y=100),
            site_row=_site_row(cx=0, cy=0, radius=7000.0))
        result = mr.mapping_preflight(query, "MUPDB_verify", [SYN])
        assert result["ok"] is True, "margin<0 仍由写者/高程硬拒，预检不得新增 blocking"
        facts = result["syntheses"][SYN]
        assert facts["problems"] == []
        joined = "\n".join(facts["warnings"])
        assert "四角已超出" in joined
        assert "不改变 skipped/ok" in joined

    def test_geometry_uses_stored_edge_vectors_not_axis_assumption(self):
        """四角按库里的实际边向量还原：旋转网格不能被当成轴对齐矩形。"""
        # 菱形：两条 45° 边各 10 步 × 100 m，原点 (0,0)，中心 (0, 707.107)。
        # 若按“边必然朝 +X/+Y”假设，会得到 1000×1000 的外接框（误判越界）。
        root2 = 2 ** 0.5
        query, _ = self._golden(
            quad_row=_quad_row(
                origin_x=0.0, origin_y=0.0, nb_x=10, step_x=100,
                nb_y=10, step_y=100,
                edge1=(1 / root2, 1 / root2), edge2=(-1 / root2, 1 / root2)),
            site_row=_site_row(cx=0.0, cy=707.1067811865476, radius=1000.0))
        result = mr.mapping_preflight(query, "MUPDB_verify", [SYN])
        assert result["ok"] is True
        geom = result["syntheses"][SYN]["mapping_elements"][0]["geometry"]
        # 四个角到中心都是 707.107 m，余量 292.893 m；轴对齐假设会算成 1224.7 m。
        assert geom["max_corner_m"] == 707.107
        assert geom["margin_m"] == 292.893
        assert [0.0, 1414.214] in geom["corners"], geom["corners"]

    def test_geometry_read_failure_only_warns(self):
        query, _ = self._golden(raise_on="Quad_HZCoordType")
        result = mr.mapping_preflight(query, "MUPDB_verify", [SYN])
        assert result["ok"] is True
        facts = result["syntheses"][SYN]
        assert facts["problems"] == []
        assert "几何余量未核实" in "\n".join(facts["warnings"])

    def test_surf_metadata_path_and_remote_status_are_exposed(self):
        query, _ = self._golden(surf_meta=[
            [_engine_surf(ELEMENT), "SYNTHESIS_FILES/x.surf", "1"]])
        result = mr.mapping_preflight(query, "MUPDB_verify", [SYN])
        detail = result["syntheses"][SYN]["surf_files_detail"][0]
        assert detail["path"] == "SYNTHESIS_FILES/x.surf"
        assert detail["remote_status"] == "1"

    def test_surf_metadata_missing_columns_degrades_to_warning(self):
        query, _ = self._golden(raise_on="f.Path")
        result = mr.mapping_preflight(query, "MUPDB_verify", [SYN])
        assert result["ok"] is True
        facts = result["syntheses"][SYN]
        assert facts["surf_files"] == [_engine_surf(ELEMENT)]
        assert facts["surf_files_detail"][0]["degraded"] is True
        assert "Path/RemoteStatus" in "\n".join(facts["warnings"])

    def test_post_cfd_incomplete_warns_but_does_not_block(self):
        query, _ = self._golden(post_cfd_row=_post_cfd_row(status="0"))
        result = mr.mapping_preflight(query, "MUPDB_verify", [SYN])
        assert result["ok"] is True
        facts = result["syntheses"][SYN]
        joined = "\n".join(facts["warnings"])
        assert "PostCFD 未完成" in joined
        assert "LocalFile" in joined
        assert "surf not available locally" in joined

    def test_post_cfd_completed_does_not_add_postcfd_warning(self):
        query, _ = self._golden(post_cfd_row=_post_cfd_row(status="2", error="0"))
        result = mr.mapping_preflight(query, "MUPDB_verify", [SYN])
        warnings = "\n".join(result["syntheses"][SYN]["warnings"])
        assert "PostCFD" not in warnings

    def test_post_cfd_read_failure_warns(self):
        query, _ = self._golden(raise_on="PostCFDOutputs")
        result = mr.mapping_preflight(query, "MUPDB_verify", [SYN])
        assert result["ok"] is True
        joined = "\n".join(result["syntheses"][SYN]["warnings"])
        assert "PostCFD 终态未核实" in joined

    def test_post_cfd_error_code_warns(self):
        query, _ = self._golden(post_cfd_row=_post_cfd_row(status="2", error="HPC02"))
        result = mr.mapping_preflight(query, "MUPDB_verify", [SYN])
        joined = "\n".join(result["syntheses"][SYN]["warnings"])
        assert "已终止/带错误码" in joined
        assert "HPC02" in joined


if __name__ == "__main__":
    unittest.main()