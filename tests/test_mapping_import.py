# encoding: utf-8
"""mup_mapping_import 单元测试（不连库、不启动 GUI/HASP）。

覆盖：生产金样几何复现（test 站与 DEMO 站两条）、角点顺序与「天上地下」闸门、
高度 0-9000 前置门、同名查重、Configuration_Element 挂载（配置不存在 fail-closed）、
回滚脚本只删本行、生产库/非白名单库拒写、写后校验能发现问题。
"""
import os
import sys
import json
import tempfile
import unittest
import unittest.mock
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import mup_mapping_import as mp
import mup_weather_import as mw

SITE_ID = "276b9616-655b-4ec5-a52b-539e01519489"
CASE_ID = "3fda28d9-ba92-4aec-b7cf-a099350aed3a"
CONF_ID = "33d4c0cd-4ba7-4d2d-9150-8100aceb4af8"
DEMO_ID = "323235aa-bc89-45cd-9c3a-6757e3a1f469"
DEMO_CASE_ID = "ea368c7f-9810-487d-be4c-bbcc9339c83e"
SITE_202608_ID = "6c2a6d1e-2b7f-4e0a-9c25-1a4b6f0d7e33"
# 生产副本库 202608_Test 的绘图框（excel_chain_20261115_232903/mapping-9）
CHAIN_QUAD = dict(nw_x=43539346.7, nw_y=5158585.4, se_x=43566546.7, se_y=5131385.4,
                  height=125.0, step=100.0)
# 生产 test 站 Mapping(1) 金样（2026-11-04 侦察实测）
GOLDEN = dict(nw_x=43538274.0, nw_y=5160116.0, se_x=43569974.0, se_y=5130516.0,
              height=125.0, step=100.0)


def make_spec(**kwargs):
    fields = dict(site="test")
    fields.update(GOLDEN)
    fields.update(kwargs)
    return mp.MappingSpec(**fields)


def rows_for(sql: str) -> list:
    """按 SQL 语义返回行，避免依赖调用顺序（比 side_effect 列表稳）。"""
    if "FROM dbo.Sites" in sql:
        # 站点定位：mock 按查询里的站点名/Id 回对应的行（几何不同，闸门也不同）
        if "DEMO" in sql:
            return [[DEMO_ID, "DEMO", "38560818.0", "3164215.0", "8000.0", "607"]]
        if "202608_Test" in sql:
            # 生产副本库实测：Sites 中心 = DEM 包围盒中心，绘图框中心比它偏 ~2180 m
            return [[SITE_202608_ID, "202608_Test", "43550906.17029979",
                     "5144221.16993208", "19237.0", "725"]]
        return [[SITE_ID, "test", "43554124.0", "5145316.0", "22185.537", "725"]]
    if "FROM dbo.Cases" in sql:
        return [[DEMO_CASE_ID]] if "DEMO" in sql else [[CASE_ID]]
    if "dbo.Configurations" in sql:
        return [[CONF_ID]]
    if "Point_HZ BETWEEN" in sql:
        return [["5"]]
    if "Quad_Origin_X" in sql and "FROM dbo.Elements WHERE Parent_Id=" in sql:
        # 站内全部绘图行（同图/重叠预检，_SITE_QUADS_SQL）：默认站内没有既有绘图。
        # 需要既有图的用例自己覆盖这条查询。
        return []
    if "Quad_Origin_X" in sql and "FROM dbo.Elements" in sql:
        # 同名绘图回读（--on-existing skip 用）：默认返回与 make_spec()/GOLDEN 完全一致的行
        # → 几何一致，整步 SKIPPED。形状：Id,State,hz,oX,oY,oZ,e1x,e1y,e1z,e1n,e1s,
        # e2x,e2y,e2z,e2n,e2s,配置连接行数。
        return [[SITE_ID + "-map", "0", "1",
                 "43538274.0", "5130516.0", "125.0",
                 "1", "0", "0", "317", "100.0",
                 "0", "1", "0", "296", "100.0", "1"]]
    if "FROM dbo.Elements" in sql and "Label" in sql:
        return [["Mapping(1)"]]
    return []


def build(spec=None, on_existing="fail"):
    spec = spec or make_spec()
    with unittest.mock.patch.object(mw, "_query_rows", side_effect=lambda db, sql: rows_for(sql)):
        return spec, mp.build_plan(spec, "MUPLocalDb_mapcfd_verify", on_existing=on_existing)


class TestGoldenGeometry(unittest.TestCase):
    def test_test_site_golden_is_reproduced(self):
        _, res = build()
        self.assertTrue(res.ok, res.message)
        plan = res.data["plan"]
        self.assertEqual(plan["nb_step_x"], 317)
        self.assertEqual(plan["nb_step_y"], 296)
        self.assertEqual(plan["origin"], [43538274.0, 5130516.0])
        self.assertEqual(plan["height"], 125.0)
        self.assertEqual(plan["step"], 100.0)
        self.assertEqual(plan["hz_coord_type"], 1)

    def test_demo_golden_is_reproduced(self):
        # DEMO 站 Mapping(1)：Origin(38555118,3161959,80) 步长 100 → 123 × 61
        spec = make_spec(site="DEMO", nw_x=38555118.0, nw_y=3168059.0,
                         se_x=38567418.0, se_y=3161959.0, height=80.0)
        with unittest.mock.patch.object(mw, "_query_rows",
                                        side_effect=lambda db, sql: rows_for(sql)):
            res = mp.build_plan(spec, "MUPLocalDb_mapcfd_verify")
        self.assertTrue(res.ok, res.message)
        self.assertEqual(res.data["plan"]["nb_step_x"], 123)
        self.assertEqual(res.data["plan"]["nb_step_y"], 61)
        self.assertEqual(res.data["plan"]["origin"], [38555118.0, 3161959.0])

    def test_insert_sql_carries_every_geometry_column(self):
        _, res = build()
        sql = res.data["plan_obj"].sql
        for token in ("MTDElementMapping", SITE_ID, "43538274.0", "5130516.0", "125.0",
                      "317,", "296,", "100.0", "Quad_HZCoordType", "State", "0,0"):
            self.assertIn(token, sql, token)
        self.assertIn("dbo.Configuration_Element", sql)
        self.assertTrue(sql.startswith("SET NOCOUNT ON; SET XACT_ABORT ON; BEGIN TRANSACTION;"))
        self.assertIn("COMMIT;", sql)

    def test_label_auto_numbers_past_existing(self):
        _, res = build()
        self.assertEqual(res.data["plan"]["label"], "Mapping(2)")

    def test_non_integer_span_is_rejected_at_plan_time(self):
        # G-1（zcode 双轮实机）：过去只 note+取整，apply 会真写一行、写后校验才报 exit 5，
        # 调用方以为输入被拒实则库里已有残留行。现在计划期硬拒。
        spec = make_spec(se_x=GOLDEN["se_x"] + 50.0)
        self.assertTrue(any(i.code == mw.ImportCode.INPUT and "不是步长" in i.message
                            for i in spec.validate()), spec.validate())
        _, res = build(spec)
        self.assertFalse(res.ok)
        self.assertEqual(res.code, mw.ImportCode.INPUT)
        self.assertEqual(res.exit_code(), 2)
        detail = [i.detail for i in res.issues if i.detail]
        self.assertTrue(detail, res.issues)
        self.assertEqual(detail[0]["nb_step_rounded"], 318)
        self.assertAlmostEqual(detail[0]["corner_delta_m"], 50.0, places=6)

    def test_non_integer_north_south_span_also_rejected(self):
        _, res = build(make_spec(nw_y=GOLDEN["nw_y"] + 55.0))
        self.assertFalse(res.ok)
        self.assertEqual(res.code, mw.ImportCode.INPUT)
        self.assertTrue(any("南北向" in i.message for i in res.issues), res.issues)

    def test_integer_span_carries_no_span_note(self):
        # 超期的「取整 note」表达已删除：整数跨度路径不再出现「不是步长」字样。
        _, res = build()
        self.assertTrue(res.ok, res.message)
        self.assertEqual(res.data["plan"]["notes"], [])

    def test_span_gate_rejects_before_any_db_read(self):
        # 计划期硬拒 ⇒ 连站点解析都不该发生（自动化不能拿到半程状态）。
        with unittest.mock.patch.object(
                mw, "_query_rows",
                side_effect=AssertionError("must not query the db")) as query:
            res = mp.build_plan(make_spec(se_x=GOLDEN["se_x"] + 50.0),
                                "MUPLocalDb_mapcfd_verify")
        self.assertEqual(query.call_count, 0)
        self.assertFalse(res.ok)
        self.assertEqual(res.code, mw.ImportCode.INPUT)

    def test_non_finite_corner_does_not_crash_the_span_gate(self):
        for bad_val in (float("nan"), float("inf"), float("-inf")):
            issues = make_spec(nw_x=bad_val).validate()
            self.assertTrue(any(i.code == mw.ImportCode.INPUT and "有限数值" in i.message for i in issues), (bad_val, issues))
            issues_y = make_spec(nw_y=bad_val).validate()
            self.assertTrue(any(i.code == mw.ImportCode.INPUT and "有限数值" in i.message for i in issues_y), (bad_val, issues_y))
        for bad_step in (float("nan"), float("inf"), float("-inf"), 0.0, -10.0):
            issues_step = make_spec(step=bad_step).validate()
            self.assertTrue(any(i.code == mw.ImportCode.INPUT for i in issues_step), (bad_step, issues_step))


class TestGates(unittest.TestCase):
    def test_missing_height_is_rejected_with_purpose_message(self):
        # 2026-11-27：绘图高度没有跨项目默认值（旧 125 只是 test 站金样值）。
        # 缺省必须 fail-closed，并告诉用户该填「想看的图谱高度」。
        _, res = build(make_spec(height=None))
        self.assertFalse(res.ok)
        self.assertEqual(res.code, mw.ImportCode.INPUT)
        self.assertTrue(any("绘图高度" in i.message and "美迪问答第12期" in i.message
                            for i in res.issues), [i.message for i in res.issues])

    def test_height_zero_still_allowed(self):
        # 图纸面 0 m（地表）在 GUI 允许区间内，不能和「未填」混为一谈
        _, res = build(make_spec(height=0.0))
        self.assertTrue(res.ok, res.message)

    def test_reversed_corners_rejected(self):
        _, res = build(make_spec(se_y=5200000.0))
        self.assertFalse(res.ok)
        self.assertEqual(res.code, mw.ImportCode.INPUT)
        self.assertTrue(any("角点顺序" in i.message for i in res.issues))

    def test_coordinates_far_from_site_rejected(self):
        # 「别天上地下」：跨度和顺序都合法，但离站点 500+ km
        _, res = build(make_spec(nw_x=43000000.0, nw_y=5200000.0,
                                 se_x=43010000.0, se_y=5190000.0))
        self.assertFalse(res.ok)
        self.assertTrue(any("合理性闸门" in res.message or "坐标系" in i.message
                            for i in res.issues), res.message)

    def test_quad_outside_site_radius_rejected(self):
        """202608_Test 实测形状：四角都在，但最远角超 R 1998.8 m。

        该站 Sites 中心取自 DEM 包围盒中心，与绘图框中心差 ~2180 m；
        旧闸门 radius×3=57.7 km 完全放行，新规则按 GUI 的「正方形外接圆」判。
        """
        _, res = build(make_spec(site="202608_Test", **CHAIN_QUAD))
        self.assertFalse(res.ok)
        self.assertEqual(res.code, mw.ImportCode.INPUT)
        issue = [i for i in res.issues if "超出站点计算域" in i.message]
        self.assertTrue(issue, res.message)
        detail = issue[0].detail
        self.assertAlmostEqual(detail["radius_m"], 19237.0, places=6)
        self.assertAlmostEqual(detail["max_corner_m"], 21235.77, delta=0.5)
        self.assertAlmostEqual(detail["over_m"], 1998.77, delta=0.5)
        self.assertEqual(len(detail["corners"]), 4)

    def test_quad_inside_site_radius_passes(self):
        """两条生产金样都必须过：test 最远角 21685.5 / R 22185.5，DEMO 7637.8 / R 8000。"""
        _, res = build()
        self.assertTrue(res.ok, res.message)
        spec = make_spec(site="DEMO", nw_x=38555118.0, nw_y=3168059.0,
                         se_x=38567418.0, se_y=3161959.0, height=80.0)
        self.assertLessEqual(spec.max_corner_distance(38560818.0, 3164215.0), 8000.0)

    def test_corner_radius_gate_matches_mup_without_tolerance(self):
        """闸门判据与 MUP 同口径：角点距离 ≤ R 通过，超出哪怕 4 cm 也拒绝。

        MUP 的 `MTDElementQuad::IsInsideCircle` → `Trigonometry::PointInCircle` 是无容差的
        `distance <= Radius`；我们过去留 1 m 余量，内网 2026-11-27 一角超 R 0.3 m 被放行，
        高程作业 Failed、16 个 CFD 作业 Cancel。这里钉死「不再放行」。
        """
        spec = make_spec()
        far = spec.max_corner_distance(43554124.0, 5145316.0)
        # 距离正好相等：MUP 判据含边界，放行
        self.assertEqual(spec.sanity_issues(43554124.0, 5145316.0, far), [])
        # 只差 4 cm 也必须拒绝（旧 1 m 容差会放过）
        issues = spec.sanity_issues(43554124.0, 5145316.0, far - 0.04)
        self.assertTrue(issues, "R 小于角点距离时必须拒绝")
        self.assertIn("超出站点计算域", issues[0].message)
        self.assertIn("没有容差", issues[0].message)

    def test_intranet_20261127_asymmetric_snap_rejected_centered_pass(self):
        """内网实测回归：旧「NW 不动、SE 内缩」制造 −13.8/+13.7 m 中心偏移 → 一角超 R。

        站点中心 (40533190.77, 4971257.925)、R=7373；跨度 5427.5→5400（对称收缩后
        NW=(40527990.77, 4976457.925)、SE=(40538390.77, 4966057.925)，最远角 7353.9）。
        """
        center = (40533190.77, 4971257.925)
        old = make_spec(nw_x=40527977.0, nw_y=4976471.6,
                        se_x=40538377.0, se_y=4966071.6, height=125.0)
        self.assertAlmostEqual(old.max_corner_distance(*center), 7373.32, delta=0.05)
        issues = old.sanity_issues(center[0], center[1], 7373.0)
        self.assertTrue(issues, "旧的不对称取整框必须被闸门拦下")
        self.assertAlmostEqual(issues[0].detail["over_m"], 0.32, delta=0.05)

        new = make_spec(nw_x=40527990.77, nw_y=4976457.925,
                        se_x=40538390.77, se_y=4966057.925, height=140.0)
        self.assertLessEqual(new.max_corner_distance(*center), 7373.0 - 15.0)
        self.assertEqual(new.sanity_issues(center[0], center[1], 7373.0), [])

    def test_zero_radius_falls_back_to_coarse_offset_gate(self):
        """Radius 缺失时不能静默放行：粗粒度中心偏移仍然生效。"""
        issues = make_spec(nw_x=43000000.0, nw_y=5200000.0,
                           se_x=43010000.0, se_y=5190000.0).sanity_issues(
            43554124.0, 5145316.0, 0.0)
        self.assertTrue(issues, "Radius=0 时必须退回粗粒度闸门")
        self.assertIn("坐标系", issues[0].message)
        # 同中心的小框在 Radius=0 下放行（旧行为保留）
        self.assertEqual(make_spec().sanity_issues(43554124.0, 5145316.0, 0.0), [])

    def test_height_outside_0_9000_rejected(self):
        _, res = build(make_spec(height=9500.0))
        self.assertFalse(res.ok)
        self.assertEqual(res.code, mw.ImportCode.INPUT)

    def test_zero_step_rejected(self):
        self.assertTrue(any("步长" in i.message for i in make_spec(step=0.0).validate()))

    def test_missing_site_fails_closed(self):
        with unittest.mock.patch.object(mw, "_query_rows", return_value=[]):
            res = mp.build_plan(make_spec(), "MUPLocalDb_mapcfd_verify")
        self.assertFalse(res.ok)
        self.assertEqual(res.code, mw.ImportCode.DB_GUARD)

    def test_site_without_projection_rejected(self):
        def fake(db, sql):
            if "FROM dbo.Sites" in sql:
                return [[SITE_ID, "test", "0", "0", "0", "0"]]
            return rows_for(sql)
        with unittest.mock.patch.object(mw, "_query_rows", side_effect=fake):
            res = mp.build_plan(make_spec(), "MUPLocalDb_mapcfd_verify")
        self.assertFalse(res.ok)
        self.assertIn("投影", res.message)

    def test_no_reference_element_blocks_like_gui(self):
        def fake(db, sql):
            if "Point_HZ BETWEEN" in sql:
                return [["0"]]
            return rows_for(sql)
        with unittest.mock.patch.object(mw, "_query_rows", side_effect=fake):
            res = mp.build_plan(make_spec(), "MUPLocalDb_mapcfd_verify")
        self.assertFalse(res.ok)
        # P4：这是「缺前置条件」（要先补元素），不是「同名已存在」，也不能与库守卫混成一个 code。
        self.assertEqual(res.code, mw.ImportCode.PRECONDITION)
        self.assertEqual(res.exit_code(), 7)
        # 显式放行后应当通过
        spec = make_spec(require_reference_element=False)
        with unittest.mock.patch.object(mw, "_query_rows", side_effect=fake):
            ok = mp.build_plan(spec, "MUPLocalDb_mapcfd_verify")
        self.assertTrue(ok.ok, ok.message)

    def test_duplicate_label_conflicts(self):
        _, res = build(make_spec(label="Mapping(1)"))
        self.assertFalse(res.ok)
        self.assertEqual(res.code, mw.ImportCode.CONFLICT)

    def test_on_existing_skip_reuses_duplicate_label(self):
        """--on-existing skip + 几何与工作簿一致：整步 SKIPPED（不新建、不写库）。"""
        _, res = build(make_spec(label="Mapping(1)"), on_existing="skip")
        self.assertTrue(res.ok, res.message)
        self.assertEqual(res.code, mw.ImportCode.SKIPPED)
        self.assertTrue(res.data["skipped"])
        self.assertNotIn("plan_obj", res.data)

    def test_on_existing_skip_updates_stale_geometry_in_place(self):
        """同名但几何/高度不同（上次写坏的框）：沿用同一 Elements 行、原地改 Quad_*。

        内网 2026-11-27：旧框中心偏 (−13.8,+13.7) m，一角超 R → 高程 Failed；只报 SKIPPED
        会把坏框原样留下，重跑永远失败。这里断言 UPDATE（不是 INSERT/DELETE）且回滚脚本
        能还原旧值。
        """
        stale = ["SITE-MAP", "2", "1",
                 "43538274.0", "5130486.0", "125.0",   # origin 偏 30 m，State 带 2（越界）
                 "1", "0", "0", "317", "100.0",
                 "0", "1", "0", "296", "100.0", "1"]

        def fake(db, sql):
            if "Quad_Origin_X" in sql and "FROM dbo.Elements" in sql:
                return [stale]
            return rows_for(sql)

        with unittest.mock.patch.object(mw, "_query_rows", side_effect=fake):
            res = mp.build_plan(make_spec(label="Mapping(1)"), "MUPLocalDb_mapcfd_verify",
                                on_existing="skip")
        self.assertTrue(res.ok, res.message)
        self.assertEqual(res.code, mw.ImportCode.OK)
        self.assertTrue(res.data.get("updated"))
        plan = res.data["plan_obj"]
        self.assertEqual(plan.mode, "update")
        self.assertEqual(plan.element_id, "SITE-MAP")
        self.assertIn("UPDATE dbo.Elements SET", plan.sql)
        self.assertNotIn("INSERT INTO dbo.Elements", plan.sql)
        self.assertIn("Quad_Origin_Y=5130516.0", plan.sql)
        self.assertIn("State=0", plan.sql)
        # 旧值进回滚脚本（State=2 + 旧 Origin）
        self.assertIn("State=2", plan.rollback_sql)
        self.assertIn("Quad_Origin_Y=5130486.0", plan.rollback_sql)
        self.assertNotIn("DELETE FROM dbo.Elements", plan.rollback_sql)
        # 既有连接行（count=1）不动：不补挂、也不在回滚里删
        self.assertFalse(plan.insert_link)
        self.assertNotIn("dbo.Configuration_Element", plan.sql)
        self.assertNotIn("dbo.Configuration_Element", plan.rollback_sql)

    def test_on_existing_skip_update_adds_missing_config_link(self):
        """沿用行的配置连接为 0 时补一条，回滚只删本次补的那条。"""
        stale = ["SITE-MAP", "0", "1",
                 "43538275.0", "5130516.0", "125.0",
                 "1", "0", "0", "317", "100.0",
                 "0", "1", "0", "296", "100.0", "0"]

        def fake(db, sql):
            if "Quad_Origin_X" in sql and "FROM dbo.Elements" in sql:
                return [stale]
            return rows_for(sql)

        with unittest.mock.patch.object(mw, "_query_rows", side_effect=fake):
            res = mp.build_plan(make_spec(label="Mapping(1)"), "MUPLocalDb_mapcfd_verify",
                                on_existing="skip")
        self.assertTrue(res.ok, res.message)
        plan = res.data["plan_obj"]
        self.assertTrue(plan.insert_link)
        self.assertIn("INSERT INTO dbo.Configuration_Element", plan.sql)
        self.assertIn("DELETE FROM dbo.Configuration_Element", plan.rollback_sql)

    def test_missing_configuration_fails_closed(self):
        """E-P0（2026-11-16）：配置不存在不再静默降级成「只写 Elements 行」。

        元素写入侧（mup_element_import._resolve_config）一直是 fail-closed 的；同一个
        「配置不存在」在绘图侧却只留一行 note 就照写，库里于是多出一个挂不上配置的绘图
        ——GUI 里看不到它属于哪个配置，比一次失败调用更难发现。现在两边同口径：
        PRECONDITION（exit 7）+ 列出该案例可用配置名；只有显式 --no-link 才允许不写连接行。
        """
        def fake(db, sql):
            if "dbo.Configurations" in sql:
                return []
            return rows_for(sql)
        with unittest.mock.patch.object(mw, "_query_rows", side_effect=fake):
            res = mp.build_plan(make_spec(), "MUPLocalDb_mapcfd_verify")
        self.assertFalse(res.ok)
        self.assertEqual(res.code, mw.ImportCode.PRECONDITION)
        self.assertEqual(res.exit_code(), 7)
        self.assertIn("配置不存在: CaseElementConfiguration", res.message)
        self.assertIn("该案例可用", res.message)
        self.assertIn("--no-link", res.message, "失败报文必须给出唯一合法的放行方式")

    def test_missing_configuration_lists_available_names(self):
        """报文要列出该案例现有配置名（对齐 _resolve_config 的「可用: …」）。"""
        def fake(db, sql):
            if "SELECT Name FROM dbo.Configurations" in sql:
                return [["Mapping"], ["Nomapping"]]
            if "dbo.Configurations" in sql:
                return []
            return rows_for(sql)
        with unittest.mock.patch.object(mw, "_query_rows", side_effect=fake):
            res = mp.build_plan(make_spec(config_name="NoMapping|缺"), "MUPLocalDb_mapcfd_verify")
        self.assertFalse(res.ok)
        self.assertEqual(res.code, mw.ImportCode.PRECONDITION)
        self.assertIn("Mapping", res.message)
        self.assertIn("Nomapping", res.message)

    def test_no_link_skips_config_lookup_and_link_rows(self):
        """--no-link：**不查配置**、不写连接行（显式放弃挂载是合法路径）。"""
        captured: list[str] = []

        def fake(db, sql):
            captured.append(sql)
            return rows_for(sql)

        with unittest.mock.patch.object(mw, "_query_rows", side_effect=fake):
            res = mp.build_plan(make_spec(), "MUPLocalDb_mapcfd_verify",
                                link_configuration=False)
        self.assertTrue(res.ok, res.message)
        self.assertFalse(res.data["plan"]["link_configuration"])
        self.assertNotIn("Configuration_Element", res.data["plan_obj"].sql)
        self.assertFalse([s for s in captured if "dbo.Configurations" in s],
                         "--no-link 不该读 Configurations")


class TestWriteGuards(unittest.TestCase):
    def test_prod_db_refused_case_insensitively(self):
        _, res = build()
        for name in ("MUPLocalDb", "muplocaldb", " MUPLocalDb "):
            got = mp.apply_plan(name, res.data["plan_obj"])
            self.assertFalse(got.ok)
            self.assertEqual(got.code, mw.ImportCode.DB_GUARD, name)

    def test_non_whitelisted_db_refused(self):
        _, res = build()
        got = mp.apply_plan("SomeOtherDb", res.data["plan_obj"])
        self.assertFalse(got.ok)
        self.assertEqual(got.code, mw.ImportCode.DB_GUARD)

    def test_run_refuses_apply_on_prod_before_reading_plan(self):
        got = mp.run(make_spec(), "MUPLocalDb", apply=True)
        self.assertFalse(got.ok)
        self.assertEqual(got.code, mw.ImportCode.DB_GUARD)

    def test_rollback_only_touches_own_element(self):
        _, res = build()
        sql = res.data["plan_obj"].rollback_sql
        self.assertIn("WHERE ElementId=", sql)
        self.assertIn("WHERE Id=", sql)
        self.assertNotIn("WHERE Parent_Id", sql)
        self.assertNotIn("WHERE Label", sql)
        self.assertNotIn("DELETE FROM dbo.Elements;", sql)
        self.assertNotIn("dbo.Cases", sql)
        self.assertNotIn("dbo.Sites", sql)

    def test_verify_catches_wrong_nbstep(self):
        _, res = build()
        plan = res.data["plan_obj"]
        # 末列 "1" = Label 库内判等 0/1（批次B：_verify 第 17 列，_sql_text_eq；
        # P0-5 同族收口后裸 Label 列已删除，行首直接从 Discriminator 开始）。
        row = [mp.DISC_MAPPING, plan.site_id, "0", "1",
               "43538274.0", "5130516.0", "125.0",
               "1", "0", "999", "100.0", "0", "1", "296", "100.0", "1", "1"]
        with unittest.mock.patch.object(mw, "_query_rows", return_value=[row]):
            got = mp._verify("MUPLocalDb_mapcfd_verify", plan)
        self.assertFalse(got.ok)
        self.assertEqual(got.code, mw.ImportCode.VERIFY)
        self.assertFalse(got.data["checks"]["edge1_nbstep"])

    def test_verify_passes_on_matching_row(self):
        _, res = build()
        plan = res.data["plan_obj"]
        row = [mp.DISC_MAPPING, plan.site_id, "0", "1",
               "43538274.0", "5130516.0", "125.0",
               "1", "0", "317", "100.0", "0", "1", "296", "100.0", "1", "1"]
        with unittest.mock.patch.object(mw, "_query_rows", return_value=[row]):
            got = mp._verify("MUPLocalDb_mapcfd_verify", plan)
        self.assertTrue(got.ok, got.message)
        self.assertTrue(all(got.data["checks"].values()))

    def test_verify_tolerates_pipe_and_non_ascii_label(self):
        """P0-5 同族：`|`/中文 Label 不得再毒化 verify 读回形状——裸 Label 列已删，
        判等只走末列 0/1，读回行里没有任何用户文本（`|` 拆行 → 列错位 → 误回滚）。"""
        _, res = build()
        plan = res.data["plan_obj"]
        plan.label = "绘图|乙"
        row = [mp.DISC_MAPPING, plan.site_id, "0", "1",
               "43538274.0", "5130516.0", "125.0",
               "1", "0", "317", "100.0", "0", "1", "296", "100.0", "1", "1"]
        captured: list[str] = []
        with unittest.mock.patch.object(mw, "_query_rows",
                                        side_effect=lambda db, sql:
                                        captured.append(sql) or [row]):
            got = mp._verify("MUPLocalDb_mapcfd_verify", plan)
        self.assertTrue(got.ok, got.message)
        self.assertTrue(got.data["checks"]["label"])
        self.assertIn("SELECT Discriminator", captured[0])
        self.assertNotIn("SELECT Label", captured[0])


class TestDryRunArtifacts(unittest.TestCase):
    def test_default_out_dir_is_system_temp(self):
        with unittest.mock.patch.object(mw, "_query_rows",
                                        side_effect=lambda db, sql: rows_for(sql)), \
                unittest.mock.patch.object(mw, "_run_sql") as run_sql:
            got = mp.run(make_spec(), "MUPLocalDb_mapcfd_verify", apply=False)
        run_sql.assert_not_called()          # dry-run 绝不碰库
        self.assertTrue(got.ok, got.message)
        self.assertEqual(Path(got.data["out_dir"]).parent, Path(tempfile.gettempdir()))
        self.assertIn("mup_mapping_import", got.data["out_dir"])

    def test_dry_run_writes_three_scripts_and_touches_no_db(self):
        with unittest.mock.patch.object(mw, "_query_rows", side_effect=lambda db, sql: rows_for(sql)), \
                unittest.mock.patch.object(mw, "_run_sql") as run_sql:
            work = Path(tempfile.mkdtemp(prefix="mup_map_test_"))
            got = mp.run(make_spec(), "MUPLocalDb_mapcfd_verify", apply=False, out_dir=work)
        self.assertTrue(got.ok, got.message)
        run_sql.assert_not_called()
        for name in ("plan.json", "apply.sql", "rollback.sql"):
            self.assertTrue((work / name).is_file(), name)

    def test_apply_writes_then_verifies(self):
        _, res = build()
        plan = res.data["plan_obj"]
        row = [mp.DISC_MAPPING, plan.site_id, "0", "1",
               "43538274.0", "5130516.0", "125.0",
               "1", "0", "317", "100.0", "0", "1", "296", "100.0", "1", "1"]
        with unittest.mock.patch.object(mw, "_run_sql", return_value=(True, "", "")), \
                unittest.mock.patch.object(mw, "_query_rows", return_value=[row]):
            got = mp.apply_plan("MUPLocalDb_mapcfd_verify", plan)
        self.assertTrue(got.ok, got.message)


class TestCli(unittest.TestCase):
    def test_main_reports_failure_exit_code(self):
        with unittest.mock.patch.object(mw, "_query_rows", side_effect=lambda db, sql: rows_for(sql)):
            code = mp.main(["--site", "test", "--nw-x", "43538274", "--nw-y", "5160116",
                            "--se-x", "43569974", "--se-y", "5130516",
                            "--height", "9001", "--db", "MUPLocalDb_mapcfd_verify", "--json"])
        self.assertEqual(code, 2)

    def test_main_accepts_bounds_style_corners(self):
        argv = ["--site", "test", "--x-min", "43538274", "--x-max", "43569974",
                "--y-min", "5130516", "--y-max", "5160116", "--height", "125",
                "--step", "100", "--db", "MUPLocalDb_mapcfd_verify"]
        with unittest.mock.patch.object(mw, "_query_rows",
                                        side_effect=lambda db, sql: rows_for(sql)):
            with unittest.mock.patch("builtins.print"):
                code = mp.main(argv)
        self.assertEqual(code, 0)


class TestUiBoundsInput(unittest.TestCase):
    """校准 2026-11-05：GUI 属性行是 XMin/XMax/YMin/YMax（MBAMappingViewModel_PropertyLine_*），
    库里是西南角原点 + 两条边 ⇒ 两种写法必须落到同一行。"""

    def test_from_bounds_matches_the_corner_form(self):
        spec = mp.MappingSpec.from_bounds("test", 43538274.0, 43569974.0,
                                          5130516.0, 5160116.0, height=125.0, step=100.0)
        self.assertEqual((spec.nw_x, spec.nw_y), (43538274.0, 5160116.0))
        self.assertEqual((spec.se_x, spec.se_y), (43569974.0, 5130516.0))
        _, res = build(spec)
        self.assertTrue(res.ok, res.message)
        self.assertEqual(res.data["plan"]["nb_step_x"], 317)
        self.assertEqual(res.data["plan"]["nb_step_y"], 296)
        self.assertEqual(res.data["plan"]["origin"], [43538274.0, 5130516.0])

    def test_cli_bounds_group_parses(self):
        args = mp._build_parser().parse_args(
            ["--site", "test", "--x-min", "43538274", "--x-max", "43569974",
             "--y-min", "5130516", "--y-max", "5160116", "--db", "MUPLocalDb_mapcfd_verify"])
        spec, warning = mp._spec_from_args(args)
        self.assertEqual(warning, "")
        self.assertEqual((spec.nw_x, spec.nw_y, spec.se_x, spec.se_y),
                         (43538274.0, 5160116.0, 43569974.0, 5130516.0))

    def test_half_given_group_is_rejected_not_guessed(self):
        args = mp._build_parser().parse_args(
            ["--site", "test", "--x-min", "43538274", "--x-max", "43569974",
             "--db", "MUPLocalDb_mapcfd_verify"])
        spec, warning = mp._spec_from_args(args)
        self.assertIsNone(spec)
        self.assertIn("必须给全", warning)

    def test_conflicting_styles_prefer_the_bounds_row(self):
        args = mp._build_parser().parse_args(
            ["--site", "test", "--x-min", "43538274", "--x-max", "43569974",
             "--y-min", "5130516", "--y-max", "5160116",
             "--nw-x", "1", "--nw-y", "2", "--se-x", "3", "--se-y", "4",
             "--db", "MUPLocalDb_mapcfd_verify"])
        spec, warning = mp._spec_from_args(args)
        self.assertIn("为准", warning)
        self.assertEqual(spec.nw_x, 43538274.0)


class TestPreconditionCode(unittest.TestCase):
    """P4：缺前置 ≠ 库守卫。站点下没有 Case 时必须报 precondition_missing(7)。"""

    def test_site_without_case_is_precondition(self):
        def fake(db, sql):
            if "FROM dbo.Cases" in sql:
                return []
            return rows_for(sql)
        with unittest.mock.patch.object(mw, "_query_rows", side_effect=fake):
            res = mp.build_plan(make_spec(), "MUPLocalDb_mapcfd_verify")
        self.assertFalse(res.ok)
        self.assertEqual(res.code, mw.ImportCode.PRECONDITION)
        self.assertEqual(res.exit_code(), 7)
        self.assertTrue(any(i.detail.get("missing") == "dbo.Cases" for i in res.issues),
                        res.issues)


class TestApplyAutoRollback(unittest.TestCase):
    """G-2：写后校验失败必须自动执行 rollback.sql（对齐 element 的 E-P2-2）。"""

    # 库里 NbStep=999 与计划 317 不一致 ⇒ 校验失败（G-1 时代的取整残留形状）。
    # 两行末列 "1" = Label 库内判等 0/1（批次B：_verify 第 17 列，_sql_text_eq；
    # P0-5 同族收口后裸 Label 列已删除，行首直接从 Discriminator 开始）。
    BAD_ROW = [mp.DISC_MAPPING, SITE_ID, "0", "1",
               "43538274.0", "5130516.0", "125.0",
               "1", "0", "999", "100.0", "0", "1", "296", "100.0", "1", "1"]
    GOOD_ROW = [mp.DISC_MAPPING, SITE_ID, "0", "1",
                "43538274.0", "5130516.0", "125.0",
                "1", "0", "317", "100.0", "0", "1", "296", "100.0", "1", "1"]

    def _rows(self, readback):
        """计划期查询走语义 mock，写后回读查询返回指定行。"""
        def fake(db, sql):
            if "FROM dbo.Elements WHERE Id=" in sql:
                return readback
            return rows_for(sql)
        return fake

    def test_verify_failure_executes_rollback_and_reports_it(self):
        _, res = build()
        plan = res.data["plan_obj"]
        seen: list[str] = []

        def fake_run(db, sql, *args, **kwargs):
            seen.append(sql)
            return (True, "", "")

        with unittest.mock.patch.object(mw, "_run_sql", side_effect=fake_run), \
                unittest.mock.patch.object(mw, "_query_rows", side_effect=self._rows([self.BAD_ROW])):
            got = mp.apply_plan("MUPLocalDb_mapcfd_verify", plan)
        self.assertFalse(got.ok)
        self.assertEqual(got.code, mw.ImportCode.VERIFY)
        self.assertIn("已自动回滚", got.message)
        self.assertEqual(len(seen), 2, seen)
        self.assertIn("INSERT INTO dbo.Elements", seen[0])
        self.assertIn("DELETE FROM dbo.Elements", seen[1])
        self.assertIn("WHERE Id=N'" + plan.element_id + "'", seen[1])
        self.assertIn("WHERE ElementId=N'" + plan.element_id + "'", seen[1])
        self.assertNotIn("WHERE Parent_Id", seen[1])
        self.assertTrue(got.data["rollback"]["executed"])
        self.assertTrue(got.data["rollback"]["ok"])
        self.assertFalse(got.data["checks"]["edge1_nbstep"])

    def test_rollback_failure_is_reported_loudly(self):
        _, res = build()
        plan = res.data["plan_obj"]
        calls: list[str] = []

        def fake_run(db, sql, *args, **kwargs):
            calls.append(sql)
            return (True, "", "") if len(calls) == 1 else (False, "", "boom")

        with unittest.mock.patch.object(mw, "_run_sql", side_effect=fake_run), \
                unittest.mock.patch.object(mw, "_query_rows", side_effect=self._rows([self.BAD_ROW])):
            got = mp.apply_plan("MUPLocalDb_mapcfd_verify", plan)
        self.assertFalse(got.ok)
        self.assertIn("需人工介入", got.message)
        self.assertFalse(got.data["rollback"]["ok"])
        self.assertEqual(got.data["rollback"]["error"], "boom")

    def test_write_failure_does_not_run_rollback(self):
        _, res = build()
        plan = res.data["plan_obj"]
        with unittest.mock.patch.object(mw, "_run_sql",
                                        return_value=(False, "", "insert blew up")) as run_sql, \
                unittest.mock.patch.object(mw, "_query_rows") as query:
            got = mp.apply_plan("MUPLocalDb_mapcfd_verify", plan)
        self.assertFalse(got.ok)
        self.assertEqual(got.code, mw.ImportCode.DB_WRITE)
        self.assertEqual(run_sql.call_count, 1)
        query.assert_not_called()

    def test_success_path_runs_only_the_insert(self):
        seen: list[str] = []

        def fake_run(db, sql, *args, **kwargs):
            seen.append(sql)
            return (True, "", "")

        with unittest.mock.patch.object(mw, "_run_sql", side_effect=fake_run), \
                unittest.mock.patch.object(mw, "_query_rows", side_effect=self._rows([self.GOOD_ROW])):
            got = mp.run(make_spec(), "MUPLocalDb_mapcfd_verify", apply=True)
        self.assertTrue(got.ok, got.message)
        self.assertEqual(len(seen), 1, seen)
        self.assertIn("rollback.sql", got.data["rollback"])

    def test_failure_payload_carries_rollback_path_and_verify(self):
        work = Path(tempfile.mkdtemp(prefix="mup_map_rb_"))
        with unittest.mock.patch.object(mw, "_run_sql", return_value=(True, "", "")), \
                unittest.mock.patch.object(mw, "_query_rows", side_effect=self._rows([self.BAD_ROW])):
            got = mp.run(make_spec(), "MUPLocalDb_mapcfd_verify", apply=True, out_dir=work)
        self.assertFalse(got.ok)
        self.assertEqual(got.code, mw.ImportCode.VERIFY)
        self.assertEqual(Path(got.data["rollback"]), work / "rollback.sql")
        self.assertTrue((work / "rollback.sql").is_file())
        self.assertIn("rollback", got.data["verify"])

    def test_cli_failure_payload_carries_rollback_and_auto_rollback_ran(self):
        """CLI 出口也要能看到回滚：自动化编排只读 --json 负载。"""
        work = tempfile.mkdtemp(prefix="mup_map_cli_")
        argv = ["--site", "test", "--nw-x", "43538274", "--nw-y", "5160116",
                "--se-x", "43569974", "--se-y", "5130516", "--height", "125",
                "--step", "100", "--db", "MUPLocalDb_mapcfd_verify",
                "--apply", "--out-dir", work, "--json"]
        seen: list[str] = []

        def fake_run(db, sql, *args, **kwargs):
            seen.append(sql)
            return (True, "", "")

        with unittest.mock.patch.object(mw, "_query_rows", side_effect=self._rows([self.BAD_ROW])), \
                unittest.mock.patch.object(mw, "_run_sql", side_effect=fake_run), \
                unittest.mock.patch("builtins.print") as out:
            code = mp.main(argv)
        self.assertEqual(code, 5)
        payload = json.loads(out.call_args_list[-1].args[0])
        self.assertEqual(payload["code"], mw.ImportCode.VERIFY)
        self.assertTrue(payload["data"]["rollback"].endswith("rollback.sql"))
        self.assertTrue(payload["data"]["verify"]["rollback"]["executed"])
        self.assertEqual(len(seen), 2, seen)
        self.assertIn("DELETE FROM dbo.Elements", seen[1])

    def test_malformed_readback_fails_closed_instead_of_crashing(self):
        """回读列缺（例如被 sqlcmd 裁剪/错位）必须是 verify_failed + 自动回滚，不是 IndexError。"""
        _, res = build()
        plan = res.data["plan_obj"]
        seen: list[str] = []

        def fake_run(db, sql, *args, **kwargs):
            seen.append(sql)
            return (True, "", "")

        with unittest.mock.patch.object(mw, "_run_sql", side_effect=fake_run), \
                unittest.mock.patch.object(mw, "_query_rows",
                                           side_effect=self._rows([["Mapping(2)"]])):
            got = mp.apply_plan("MUPLocalDb_mapcfd_verify", plan)
        self.assertFalse(got.ok)
        self.assertEqual(got.code, mw.ImportCode.VERIFY)
        self.assertIn("列数不足", got.message)
        self.assertEqual(len(seen), 2, seen)

    def test_unparseable_readback_fails_closed_instead_of_crashing(self):
        _, res = build()
        plan = res.data["plan_obj"]
        row = list(self.GOOD_ROW)
        row[5] = "43538274.0...truncated"
        with unittest.mock.patch.object(mw, "_run_sql", return_value=(True, "", "")), \
                unittest.mock.patch.object(mw, "_query_rows", side_effect=self._rows([row])):
            got = mp.apply_plan("MUPLocalDb_mapcfd_verify", plan)
        self.assertFalse(got.ok)
        self.assertEqual(got.code, mw.ImportCode.VERIFY)
        self.assertIn("无法解析", got.message)


class TestSqlTextMappingBatchB(unittest.TestCase):
    """批次B：mapping 面中文名 hex 形状钉死——读侧（站点按名解析、配置名、Label 查重）
    + 写侧 Elements.Label，ASCII 维持 N'...'（计划形状零变化）；写后校验的 Label
    判等改为库内 0/1（不过 sqlcmd 文本通道）。"""

    @staticmethod
    def _hex_of(text):
        return "CONVERT(nvarchar(max), 0x%s)" % text.encode("utf-16-le").hex().upper()

    def test_chinese_site_name_resolves_with_hex_name_branch(self):
        captured: list[str] = []

        def fake(db, sql):
            captured.append(sql)
            return rows_for(sql)

        with unittest.mock.patch.object(mw, "_query_rows", side_effect=fake):
            res = mp.build_plan(make_spec(site="样例站"), "MUPLocalDb_zh_verify")
        self.assertTrue(res.ok, res.message)
        sites_sql = next(s for s in captured if "FROM dbo.Sites" in s)
        self.assertIn("WHERE Name=" + self._hex_of("样例站"), sites_sql)
        # 非 ASCII 选择器不带 Id 分支：N'中文' 会被 GBK stdin 通道改写甚至吞引号
        # 炸批次（实测 Msg 105），见 mw._sql_name_or_id
        self.assertNotIn(" OR Id=", sites_sql)

    def test_guid_site_selector_keeps_plain_n_literal_shape(self):
        captured: list[str] = []

        def fake(db, sql):
            captured.append(sql)
            return rows_for(sql)

        with unittest.mock.patch.object(mw, "_query_rows", side_effect=fake):
            res = mp.build_plan(make_spec(site=SITE_ID), "MUPLocalDb_zh_verify")
        self.assertTrue(res.ok, res.message)
        sites_sql = next(s for s in captured if "FROM dbo.Sites" in s)
        # ASCII（GUID）选择器：计划形状与批次B 之前逐字节一致
        self.assertIn("WHERE Name=N'%s' OR Id=N'%s'" % (SITE_ID, SITE_ID), sites_sql)
        self.assertNotIn("CONVERT(nvarchar", sites_sql)

    def test_chinese_label_written_and_deduped_with_hex(self):
        captured: list[str] = []

        def fake(db, sql):
            captured.append(sql)
            if "AND Label=" in sql and self._hex_of("绘图1") in sql:
                return []          # 库里没有同名绘图（hex 字面量精确路由）
            return rows_for(sql)

        with unittest.mock.patch.object(mw, "_query_rows", side_effect=fake):
            res = mp.build_plan(make_spec(label="绘图1"), "MUPLocalDb_zh_verify")
        self.assertTrue(res.ok, res.message)
        plan = res.data["plan_obj"]
        self.assertIn("," + self._hex_of("绘图1") + ",", plan.sql)   # INSERT Elements.Label
        dup_sql = next(s for s in captured if "AND Label=" in s)
        self.assertIn("AND Label=" + self._hex_of("绘图1"), dup_sql)
        # 自动编号（ASCII Mapping(1)）与配置名维持 N'...'
        res2_sql: list[str] = []

        def fake2(db, sql):
            res2_sql.append(sql)
            return rows_for(sql)

        with unittest.mock.patch.object(mw, "_query_rows", side_effect=fake2):
            res2 = mp.build_plan(make_spec(), "MUPLocalDb_zh_verify")
        self.assertTrue(res2.ok, res2.message)
        # 自动编号是 ASCII：库内已有 Mapping(1)（rows_for 路由）→ 自动取 Mapping(2)，
        # 形状维持 N'...'（ASCII 计划形状零变化）
        self.assertIn(",N'Mapping(2)',", res2.data["plan_obj"].sql)
        conf_sql = next(s for s in res2_sql if "dbo.Configurations" in s)
        # 2026-11-16：配置解析改由 mup_element_import._require_config 统一 owner
        # （不存在 ⇒ PRECONDITION），SQL 形状随之变成按 Case_Id + Name 精确查。
        self.assertIn("WHERE Case_Id=", conf_sql)
        self.assertIn("Name=N'CaseElementConfiguration'", conf_sql)

    def test_verify_label_equality_is_in_library_01(self):
        _, res = build()
        plan = res.data["plan_obj"]
        # 第 17 列=Label 库内判等结果（P0-5 同族收口后裸 Label 列已删除，读回行里
        # 不再有任何用户文本，`|` 与乱码都无法拆行）。
        row = [mp.DISC_MAPPING, plan.site_id, "0", "1",
               "43538274.0", "5130516.0", "125.0",
               "1", "0", "317", "100.0", "0", "1", "296", "100.0", "1", "1"]
        with unittest.mock.patch.object(mw, "_query_rows", return_value=[row]):
            got = mp._verify("MUPLocalDb_zh_verify", plan)
        self.assertTrue(got.ok, got.message)
        self.assertTrue(got.data["checks"]["label"])
        # 判等列为 0 → label 失配（写后校验抓漂移的能力不丢）
        bad = list(row)
        bad[16] = "0"
        with unittest.mock.patch.object(mw, "_query_rows", return_value=[bad]):
            got = mp._verify("MUPLocalDb_zh_verify", plan)
        self.assertFalse(got.ok)
        self.assertFalse(got.data["checks"]["label"])


def _label_token(label):
    """站内绘图行末列的 Label 通道形状（NULL / UTF-16LE hex，与 _SITE_QUADS_SQL 一致）。"""
    if label is None:
        return "NULL"
    return label.encode("utf-16-le").hex().upper()


def _quad_row(element_id, label, **override):
    """站内全部绘图行的回读形状：Id,State,Quad_* 16 列 + Label token（共 18 列）。"""
    vals = dict(state="0", hz="1", ox=GOLDEN["nw_x"], oy=GOLDEN["se_y"],
                oz=GOLDEN["height"], e1n="317", e1s="100.0",
                e2n="296", e2s="100.0")
    vals.update(override)
    return [element_id, vals["state"], vals["hz"], str(vals["ox"]), str(vals["oy"]),
            str(vals["oz"]), "1", "0", "0", vals["e1n"], vals["e1s"],
            "0", "1", "0", vals["e2n"], vals["e2s"], _label_token(label)]


def _existing_row(element_id):
    """同名绘图回读形状：Id,State,Quad_* 16 列 + 配置连接行数（共 17 列，无 Label）。"""
    return [element_id, "0", "1", str(GOLDEN["nw_x"]), str(GOLDEN["se_y"]),
            str(GOLDEN["height"]), "1", "0", "0", "317", "100.0",
            "0", "1", "0", "296", "100.0", "1"]


def _same_location_db(same_rows, dup_rows=None, existing_rows=None):
    """按 SQL 语义回答计划期查询；同图预检/同名回读分开路由。"""
    def fake(db, sql):
        if "FROM dbo.Sites" in sql:
            return [[SITE_ID, "test", "43554124.0", "5145316.0", "22185.537", "725"]]
        if "Quad_Origin_X" in sql and "FROM dbo.Elements WHERE Parent_Id=" in sql:
            return same_rows
        if "AND Label=" in sql:
            return dup_rows or []
        if "FROM dbo.Cases" in sql:
            return [[CASE_ID]]
        if "dbo.Configurations" in sql:
            return [[CONF_ID]]
        if "Point_HZ BETWEEN" in sql:
            return [["5"]]
        if "FROM dbo.Elements WHERE Id=" in sql:
            return existing_rows or []
        raise AssertionError("unexpected SQL: " + sql)
    return fake


class TestSameLocationAdoption(unittest.TestCase):
    """2026-12-02 内网重叠网格：旧查重只按 Label 相等，``Mapping1`` 与 ``Mapping(1)``
    被当成两张图 → 重跑再建一张同坐标同高度的网格。写者必须按几何识别「同图」，
    在 --on-existing skip 下沿用同一行并改名（配置按 Label 找元素，改名才找得到）。"""

    def _build(self, spec, fake, on_existing="skip"):
        with unittest.mock.patch.object(mw, "_query_rows", side_effect=fake):
            return mp.build_plan(spec, "MUPLocalDb_mapcfd_verify",
                                 on_existing=on_existing)

    def test_skip_adopts_identical_grid_under_different_label(self):
        fake = _same_location_db([_quad_row("MAP-OLD", "Mapping1")],
                                 existing_rows=[_existing_row("MAP-OLD")])
        res = self._build(make_spec(label="Mapping(1)"), fake)
        self.assertTrue(res.ok, res.message)
        self.assertTrue(res.data.get("adopted"))
        plan = res.data["plan_obj"]
        self.assertEqual(plan.mode, "adopt")
        self.assertEqual(plan.element_id, "MAP-OLD")
        self.assertEqual(plan.label, "Mapping(1)")
        self.assertIn("Label=N'Mapping(1)'", plan.sql)
        self.assertIn("Label=N'Mapping1'", plan.rollback_sql)
        self.assertNotIn("INSERT INTO dbo.Elements", plan.sql)
        # 既有连接行（count=1）不动
        self.assertFalse(plan.insert_link)
        self.assertNotIn("Configuration_Element", plan.sql)

    def test_skip_empty_label_keeps_existing_name(self):
        """工作簿 label 留空 ⇒ 沿用行**保留原名**（不要为了自动编号把综合正在引用的
        那张图改名；配置按 Label 找元素）。"""
        fake = _same_location_db([_quad_row("MAP-OLD", "Mapping1")],
                                 existing_rows=[_existing_row("MAP-OLD")])
        res = self._build(make_spec(label=""), fake)
        self.assertTrue(res.ok, res.message)
        plan = res.data["plan_obj"]
        self.assertEqual(plan.mode, "adopt")
        self.assertEqual(plan.label, "Mapping1")
        self.assertNotIn("改名为", res.message)

    def test_adopt_restores_null_label_on_rollback(self):
        fake = _same_location_db([_quad_row("MAP-OLD", None)],
                                 existing_rows=[_existing_row("MAP-OLD")])
        res = self._build(make_spec(label="Mapping(1)"), fake)
        self.assertTrue(res.ok, res.message)
        self.assertIn("Label=NULL", res.data["plan_obj"].rollback_sql)

    def test_fail_conflicts_on_identical_grid_with_other_label(self):
        fake = _same_location_db([_quad_row("MAP-OLD", "Mapping1")])
        res = self._build(make_spec(label="Mapping(1)"), fake, on_existing="fail")
        self.assertFalse(res.ok)
        self.assertEqual(res.code, mw.ImportCode.CONFLICT)
        self.assertIn("Mapping1", res.message)
        self.assertIn("MAP-OLD", res.message)
        self.assertIn("重叠", res.message)

    def test_multiple_identical_grids_block_even_under_skip(self):
        fake = _same_location_db(
            [_quad_row("MAP-A", "Mapping1"), _quad_row("MAP-B", "Mapping(1)")],
            existing_rows=[_existing_row("MAP-A")])
        res = self._build(make_spec(label="Mapping(1)"), fake)
        self.assertFalse(res.ok)
        self.assertEqual(res.code, mw.ImportCode.CONFLICT)
        self.assertIn("MAP-A", res.message)
        self.assertIn("MAP-B", res.message)
        self.assertIn("surf_element_ids", res.message)

    def test_same_label_and_geometry_is_still_skipped(self):
        fake = _same_location_db([_quad_row("MAP-1", "Mapping1")],
                                 dup_rows=[["MAP-1"]],
                                 existing_rows=[_existing_row("MAP-1")])
        res = self._build(make_spec(label="Mapping1"), fake)
        self.assertTrue(res.ok, res.message)
        self.assertEqual(res.code, mw.ImportCode.SKIPPED)
        self.assertTrue(res.data["skipped"])

    def test_same_name_stale_plus_other_identical_conflicts(self):
        stale = _quad_row("MAP-1", "Mapping1", oy=GOLDEN["se_y"] + 30.0)
        fake = _same_location_db([stale, _quad_row("MAP-OTHER", "Mapping2")],
                                 dup_rows=[["MAP-1"]],
                                 existing_rows=[_existing_row("MAP-1")])
        res = self._build(make_spec(label="Mapping1"), fake)
        self.assertFalse(res.ok)
        self.assertEqual(res.code, mw.ImportCode.CONFLICT)
        self.assertIn("MAP-OTHER", res.message)

    def test_no_existing_drawing_keeps_insert_path(self):
        fake = _same_location_db([])
        res = self._build(make_spec(label="Mapping(1)"), fake)
        self.assertTrue(res.ok, res.message)
        plan = res.data["plan_obj"]
        self.assertEqual(plan.mode, "insert")
        self.assertIn("INSERT INTO dbo.Elements", plan.sql)
        self.assertFalse(res.data.get("adopted"))


class TestSpecFromRow(unittest.TestCase):
    """Excel 行的几何口径必须与 CLI `_spec_from_args` 同源（范围式优先）。"""

    def _spec_from_args(self, argv):
        args = mp._build_parser().parse_args(argv + ["--db", "MUPLocalDb_zh_verify"])
        spec, _warning = mp._spec_from_args(args)
        return spec

    def test_bounds_are_authoritative_over_corners(self):
        row = {"x-min": "43538274", "x-max": "43569974",
               "y-min": "5130516", "y-max": "5160116",
               "nw-x": "1", "nw-y": "2", "se-x": "3", "se-y": "4",
               "height": "125", "step": "100", "label": "Mapping(1)"}
        spec = mp.MappingSpec.from_row(row, site="test")
        expected = self._spec_from_args(["--site", "test",
                                         "--x-min", "43538274", "--x-max", "43569974",
                                         "--y-min", "5130516", "--y-max", "5160116",
                                         "--nw-x", "1", "--nw-y", "2",
                                         "--se-x", "3", "--se-y", "4",
                                         "--height", "125", "--step", "100",
                                         "--label", "Mapping(1)"])
        self.assertEqual((spec.nw_x, spec.nw_y, spec.se_x, spec.se_y),
                         (expected.nw_x, expected.nw_y, expected.se_x, expected.se_y))
        self.assertEqual(spec.step, expected.step)
        self.assertEqual(spec.label, expected.label)

    def test_missing_geometry_or_height_returns_none(self):
        self.assertIsNone(mp.MappingSpec.from_row({}, site="test"))
        self.assertIsNone(mp.MappingSpec.from_row(
            {"nw-x": "1", "nw-y": "2", "se-x": "3", "se-y": "4"}, site="test"))
        self.assertIsNone(mp.MappingSpec.from_row(
            {"nw-x": "1", "nw-y": "2", "se-x": "3", "se-y": "4", "height": "125",
             "step": "0"}, site="test"))

    def test_step_defaults_to_100_like_cli(self):
        row = {"nw-x": "43538274", "nw-y": "5160116",
               "se-x": "43569974", "se-y": "5130516", "height": "125"}
        spec = mp.MappingSpec.from_row(row, site="test")
        self.assertEqual(spec.step, 100.0)


if __name__ == "__main__":
    unittest.main()
