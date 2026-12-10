# encoding: utf-8
"""mup_turbine_import 纯函数测试（不写库、不起 PowerShell 宿主）。

PS 序列化宿主与金样逐字节比对走可选集成测试（WT_TURBINE_PS_IT=1），
数据库写测只在副本库（见 99_synthesis/2026-11-04-turbine-import-api-zcode.md）。
"""
import json
import os
import re
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import mup_turbine_import as t


def _write_wtg(path: Path, points="", air_density="1.225", rotor="220",
               description="WT6250D220 (6250 kW)", root="WindTurbineGenerator"):
    path.write_text(
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<{root} FormatVersion="1.01" Description="{desc}" ManufacturerName="CRRC" '
        'RotorDiameter="{rotor}">\n'
        '  <PerformanceTable AirDensity="{rho}">\n'
        '    <StartStopStrategy HighSpeedCutOut="25.0"/>\n'
        '    <DataTable>\n{points}\n    </DataTable>\n'
        '  </PerformanceTable>\n'
        '</{root}>\n'.format(root=root, desc=description, rotor=rotor, rho=air_density,
                             points=points),
        encoding="utf-8")
    return path


# .wtg 的 PowerOutput 单位是 W（MUP 原生导入 ÷1000 成 kW），样例 6250 kW
# 机型写作 6250000 W；解析后的 power_kw 仍是 kW。
GOLDEN_POINTS = "".join(
    '      <DataPoint WindSpeed="{s}" PowerOutput="{p}" ThrustCoEfficient="{c}"/>\n'.format(
        s=3.0 + 0.5 * i,
        p=1000.0 * ([0.0, 42.0, 115.0, 235.0, 410.0, 645.0, 950.0, 1330.0, 1800.0,
                     2370.0, 3050.0, 3830.0, 4700.0, 5600.0, 6250.0][i]
                    if i < 15 else 6250.0),
        c=round(0.82 - 0.01 * i, 2))
    for i in range(35))


def _existing_row(row_id="old-id", turbine_model="WT6250D220", complete=True):
    """probe_existing_type 的 12 列查询结果（Id/model/四引用/四计数/Owner/权限）。"""
    refs = ["cert-1", "design-1", "power-1", "thrust-1"] if complete else ["", "", "", ""]
    counts = ["1", "1", "1", "1"] if complete else ["0", "0", "0", "0"]
    return [row_id, turbine_model] + refs + counts + ["owner-1", "2"]


def _existing_id_row(row_id="old-id", name="WT6250D220-Test",
                     turbine_model="WT6250D220", complete=True):
    """_type_by_id 的 11 列查询结果（Id/Name/model/四引用/四计数）。"""
    refs = ["cert-1", "design-1", "power-1", "thrust-1"] if complete else ["", "", "", ""]
    counts = ["1", "1", "1", "1"] if complete else ["0", "0", "0", "0"]
    return [row_id, name, turbine_model] + refs + counts


def _version_hex(text):
    """与写者同口径：Version 文本 → UTF-16LE hex（sqlcmd `|` 安全通道）。"""
    return str(text).encode("utf-16-le").hex().upper()


def _curve_versions(db, sql):
    """曲线版本事实的默认桩：库里只有 Cp0.429 一个版本、单密度 1.225。"""
    s = sql.strip()
    if s.startswith("SELECT COUNT(*) FROM dbo.WTTypeCurve") or \
            s.startswith("SELECT DISTINCT CONVERT"):
        if "Version=N'Cp0.429'" in s:
            return [["1"]] if s.startswith("SELECT COUNT(*)") else [["1.225000"]]
        return [["0"]] if s.startswith("SELECT COUNT(*)") else []
    if "GROUP BY" in s and "dbo.WTTypeCurve" in s:
        return [[_version_hex("Cp0.429"), "1"]]
    raise AssertionError("未知曲线事实 SQL: " + s[:160])


def _probe_rows(db, sql):
    """同名探测 / 版本 / 曲线事实 / 写后校验的 SQL 桩（按 SQL 形状分派）。"""
    s = sql.strip()
    # _verify_version：类型行 [1, 1, 1]、版本行 [1, 1]
    if s.startswith("SELECT (SELECT COUNT(*) FROM dbo.WTType WHERE Id="):
        return [[1, 1, 1]]
    if s.startswith("SELECT (SELECT COUNT(*) FROM dbo.WTTypeVersion"):
        return [[1, 1]]
    if s.startswith("SELECT COUNT(*) FROM dbo.WTTypeVersion"):
        return [[1]]
    if s.startswith("SELECT Name, Id, ISNULL(Type,0) FROM dbo.WTTypeVersion"):
        return [["Cp0.429", "version-1", "0"]]
    if s.startswith("SELECT TOP 1 Id FROM dbo.Identities"):
        return [["owner-1"]]
    if s.startswith("SELECT TOP 2 Id FROM dbo.WTTypeManufacturer"):
        return []          # item5：库里没有同名制造商 → 走新建分支
    if s.startswith("SELECT TOP 1 Id FROM dbo.WTType WHERE Name="):
        return []          # 整型归档名未被占用
    if s.startswith("SELECT t.Id, ISNULL(t.Name"):
        return [_existing_id_row()]   # _type_by_id
    if s.startswith("SELECT TOP 2 t.Id"):
        return [_existing_row()]      # probe_existing_type（10 列）
    if s.startswith("SELECT CASE WHEN PersistedValues="):
        return [["1"]]     # blob 逐字节比对
    if "dbo.WTTypeCurve" in s:
        return _curve_versions(db, s)
    return [_existing_row()]


class TestTurbineImportUnit(unittest.TestCase):
    def test_apply_ok_whitelist(self):
        self.assertTrue(t.apply_ok("MUPLocalDb_mupx_verify"))
        self.assertTrue(t.apply_ok("x_test"))
        self.assertTrue(t.apply_ok("x_sandbox"))
        self.assertFalse(t.apply_ok("MUPLocalDb"))
        self.assertFalse(t.apply_ok("master"))

    def test_apply_plan_rejects_case_variants_of_prod_db(self):
        """修复生产库判定大小写敏感缺陷：任何大小写变体均被拒绝。"""
        for name in ("MUPLocalDb", "muplocaldb", "MUPLOCALDB", " Muplocaldb "):
            res = t.apply_plan(name, None)
            self.assertFalse(res.ok)
            self.assertEqual(res.code, t.ImportCode.DB_GUARD)
            self.assertIn("拒绝写生产库", res.message)

    def test_apply_plan_rejects_non_whitelist_db(self):
        """F-04 / F-07: apply_plan 补 apply_ok(db) 第二道闸，拒绝非白名单库。"""
        for bad_db in ("master", "tempdb", "MUPLocalDb_invalid", "CustomDB"):
            res = t.apply_plan(bad_db, None)
            self.assertFalse(res.ok)
            self.assertEqual(res.code, t.ImportCode.DB_GUARD)
            self.assertIn("目标库不在允许列表", res.message)

    def test_turbine_spec_validate(self):
        ok = t.TurbineSpec(name="WT6250D220-Test", version_name="Cp0.429")
        self.assertEqual(ok.validate(), [])
        bad = t.TurbineSpec(name="", version_name="", access_level=9)
        self.assertEqual(len(bad.validate()), 3)

    def test_parse_wtg_golden_sample(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = _write_wtg(Path(tmp) / "a.wtg", points=GOLDEN_POINTS)
            res = t.parse_wtg(p)
            self.assertTrue(res.ok, res.message)
            meta = res.data["wtg_meta"]
            self.assertEqual(meta["rotor_diameter"], 220.0)
            self.assertEqual(meta["air_density"], 1.225)
            self.assertEqual(meta["description"], "WT6250D220 (6250 kW)")
            self.assertEqual(len(res.data["points"]), 35)
            self.assertEqual(res.data["points"][0]["wind_speed"], 3.0)
            self.assertEqual(res.data["points"][-1]["power_kw"], 6250.0)

    def test_parse_wtg_failures(self):
        with tempfile.TemporaryDirectory() as tmp:
            res = t.parse_wtg(Path(tmp) / "missing.wtg")
            self.assertEqual(res.code, t.ImportCode.INPUT)
            bad_root = _write_wtg(Path(tmp) / "bad_root.wtg", root="SomethingElse")
            self.assertEqual(t.parse_wtg(bad_root).code, t.ImportCode.INPUT)
            no_table = ('<WindTurbineGenerator RotorDiameter="1"><Comments/></WindTurbineGenerator>')
            p2 = Path(tmp) / "no_table.wtg"
            p2.write_text(no_table, encoding="utf-8")
            self.assertEqual(t.parse_wtg(p2).code, t.ImportCode.INPUT)
            no_points = _write_wtg(Path(tmp) / "no_points.wtg")
            self.assertEqual(t.parse_wtg(no_points).code, t.ImportCode.INPUT)

    def test_parse_wtg_accepts_multiple_performance_tables(self):
        """P1-11（2026-11-14 反转）：多张 PerformanceTable（不同空气密度）= 多套曲线，允许。

        一张表 = 一个密度的一套「功率+推力」；同密度重复仍拒绝、表内多 DataTable 仍拒绝
        （见 test_turbine_multidensity.py 与下方 test_parse_wtg_rejects_multiple_datatables）。
        """

        with tempfile.TemporaryDirectory() as tmp:
            multi = (
                '<?xml version="1.0" encoding="UTF-8"?>\n'
                '<WindTurbineGenerator FormatVersion="1.01" RotorDiameter="220">\n'
                '  <PerformanceTable AirDensity="1.225">\n'
                '    <DataTable>\n'
                '      <DataPoint WindSpeed="3.0" PowerOutput="0.0" ThrustCoEfficient="0.82"/>\n'
                '    </DataTable>\n'
                '  </PerformanceTable>\n'
                '  <PerformanceTable AirDensity="1.1">\n'
                '    <DataTable>\n'
                '      <DataPoint WindSpeed="3.0" PowerOutput="0.0" ThrustCoEfficient="0.80"/>\n'
                '    </DataTable>\n'
                '  </PerformanceTable>\n'
                '</WindTurbineGenerator>\n')
            p = Path(tmp) / "multi_table.wtg"
            p.write_text(multi, encoding="utf-8")
            res = t.parse_wtg(p)
            self.assertTrue(res.ok, res.message)
            self.assertEqual([c["air_density"] for c in res.data["curves"]], [1.225, 1.1])
            # 单表兼容视图：第一套
            self.assertEqual(res.data["wtg_meta"]["air_density"], 1.225)

    def test_parse_wtg_rejects_multiple_datatables(self):
        """P1-11：同一 PerformanceTable 内多张 DataTable 同样 INPUT 拒绝（不静默合并）。"""
        with tempfile.TemporaryDirectory() as tmp:
            multi = (
                '<?xml version="1.0" encoding="UTF-8"?>\n'
                '<WindTurbineGenerator FormatVersion="1.01" RotorDiameter="220">\n'
                '  <PerformanceTable AirDensity="1.225">\n'
                '    <DataTable>\n'
                '      <DataPoint WindSpeed="3.0" PowerOutput="0.0" ThrustCoEfficient="0.82"/>\n'
                '    </DataTable>\n'
                '    <DataTable>\n'
                '      <DataPoint WindSpeed="3.0" PowerOutput="0.0" ThrustCoEfficient="0.80"/>\n'
                '    </DataTable>\n'
                '  </PerformanceTable>\n'
                '</WindTurbineGenerator>\n')
            p = Path(tmp) / "multi_datatable.wtg"
            p.write_text(multi, encoding="utf-8")
            res = t.parse_wtg(p)
            self.assertEqual(res.code, t.ImportCode.INPUT)
            self.assertFalse(res.ok)
            self.assertIn("当前只支持一套", res.message)
            self.assertIn("DataTable", res.message)

    def test_parse_wtg_rejects_missing_datatable(self):
        """P1-11 回归：PerformanceTable 内一张 DataTable 都没有 → INPUT，不得抛 IndexError。

        改动前由「无 DataPoint」兜底；改成取 data_tables[0] 后必须显式处理空表。
        """
        with tempfile.TemporaryDirectory() as tmp:
            xml = ('<?xml version="1.0" encoding="UTF-8"?>\n'
                   '<WindTurbineGenerator FormatVersion="1.01" RotorDiameter="220">\n'
                   '  <PerformanceTable AirDensity="1.225">\n'
                   '    <StartStopStrategy HighSpeedCutOut="25.0"/>\n'
                   '  </PerformanceTable>\n'
                   '</WindTurbineGenerator>\n')
            p = Path(tmp) / "no_datatable.wtg"
            p.write_text(xml, encoding="utf-8")
            res = t.parse_wtg(p)
            self.assertEqual(res.code, t.ImportCode.INPUT)
            self.assertFalse(res.ok)
            self.assertIn("没有 DataTable", res.message)

    def test_derive_design_matches_il_rules(self):
        """CutIn/CutOut/RatedPower/RatedWindSpeed 对应 RefreshCharacteristics() 的 IL 规则。"""
        pts = [t.CurvePoint(3.0 + 0.5 * i, [0.0, 42.0, 115.0, 235.0, 410.0, 645.0, 950.0,
                                            1330.0, 1800.0, 2370.0, 3050.0, 3830.0, 4700.0,
                                            5600.0, 6250.0][i] if i < 15 else 6250.0, 0.5)
               for i in range(35)]
        d = t.derive_design(pts)
        self.assertEqual((d.cut_in_speed, d.cut_out_speed), (3.0, 20.0))
        self.assertEqual(d.rated_power_mw, 6.25)
        self.assertEqual(d.rated_wind_speed, 10.0)   # 首个达额定点（10.0 与 10.5 同值取小）
        self.assertEqual(d.theoretical_rated_power_kw, 6250.0)
        # .wtg 的 HighSpeedCutOut(25) 不参与：CutOut 只看曲线末点。

    def test_f32_single_domain_equality(self):
        self.assertEqual(t._f32(6250 / 1000.0), t._f32(6.25))
        rated = max(t._f32(p / 1000.0) for p in (6250.0, 6250.0))
        self.assertEqual(t._f32(6250 / 1000.0), rated)

    def test_sql_helpers(self):
        self.assertEqual(t._sql_literal("a'b"), "N'a''b'")
        self.assertEqual(t._sql_literal(None), "NULL")
        self.assertEqual(t._sql_hex(b"\xab\x01"), "0xAB01")
        self.assertEqual(t._sql_float(6.25), "6.25")

    def _plan_with_stub_db(self, tmp):
        """打桩 _query_rows（无同名冲突 + 显式 owner），纯离线生成 15 行计划。"""
        with mock.patch.object(t, "_query_rows", return_value=[]) as m:
            spec = t.TurbineSpec(name="WT6250D220-Test", version_name="Cp0.429",
                                 turbine_model="WT6250D220", owner_id="owner-1")
            parsed = t.parse_wtg(_write_wtg(Path(tmp) / "a.wtg", points=GOLDEN_POINTS))
            self.assertTrue(parsed.ok)
            meta = parsed.data["wtg_meta"]
            wtg = t.WindTurbineFile(
                path=Path(tmp) / "a.wtg", description=meta["description"],
                manufacturer=meta["manufacturer"], rotor_diameter=meta["rotor_diameter"],
                suggested_heights=meta["suggested_heights"], air_density=meta["air_density"],
                points=[t.CurvePoint(**p) for p in parsed.data["points"]])
            derived = t.derive_design(wtg.points)
            planned = t.build_plan(spec, wtg, derived, b"\x01power", b"\x02thrust",
                                   "MUPLocalDb_mupx_verify", owner_id="owner-1")
            self.assertTrue(planned.ok, planned.message)
            return planned.data["plan_obj"], m

    def test_build_plan_15_inserts_in_dependency_order(self):
        with tempfile.TemporaryDirectory() as tmp:
            plan, q = self._plan_with_stub_db(tmp)
            self.assertEqual(q.call_count, 2)  # 同名冲突检查 + item5 制造商同名查询
            order = [ln.split("INSERT INTO dbo.", 1)[1].split(" ", 1)[0]
                     for ln in plan.sql.splitlines() if "INSERT INTO dbo." in ln]
            self.assertEqual(len(order), 15)
            self.assertEqual(order[:4], ["WTTypeCurveCollection"] * 4)
            # item5：轮毂高度集合 + 轮毂高度行 + 文档集合 + 新建制造商
            self.assertEqual(order[4:8], ["WTTypeHubCollection", "WTTypeHub",
                                          "WTTypeDocumentCollection", "WTTypeManufacturer"])
            # 产能行是 WTType 的子行（FK WTType_Id），排在主表之后、版本之前
            self.assertEqual(order[-3], "WTType")
            self.assertEqual(order[-2], "WTTypeManufacturerProductivity")
            self.assertEqual(order[-1], "WTTypeVersion")   # 版本行是 WTType 的子行，最后写
            # 推力 TI=NULL、功率 TI=-100 哨兵；blob 以 0x 字面量入库
            self.assertIn(t._sql_hex(b"\x01power"), plan.sql)
            self.assertIn(t._sql_hex(b"\x02thrust"), plan.sql)
            self.assertIn("-100.0", plan.sql)
            self.assertIn("MUPWindTurbineTypeAirDensityTurbulenceIntensityCurve", plan.sql)
            self.assertIn("MTDWindTurbineTypeAirDensityCurveCollection", plan.sql)
            self.assertIn("MTDWindTurbineTypeNoiseCurveCollection", plan.sql)
            # 认证默认（金样 0fd1fbf1）：Norm=3(Iec_4)/Wohler=1/ClassI/Vref50/Iref0.16
            self.assertIn(",3,1,1,1,50.0,0.16,8,0.0,0.2,1.225,10.0,0);", plan.sql)
            # 设计派生（金样 96a1f3b4）：220/3 blades/3.0/20.0/6.25/10.0/6250
            self.assertIn(",220.0,3,1,0.0,0.0,3.0,20.0,6.25,10.0,6250.0);", plan.sql)
            # 回滚为逆序（版本 → 产能 → 主表 → 曲线 → … → 制造商 → 集合）
            r_order = [ln.split("DELETE FROM dbo.", 1)[1].split(" ", 1)[0]
                       for ln in plan.rollback_sql.splitlines() if "DELETE FROM dbo." in ln]
            self.assertEqual(r_order[0], "WTTypeVersion")
            self.assertEqual(r_order[1], "WTTypeManufacturerProductivity")
            self.assertEqual(r_order[2], "WTType")
            self.assertEqual(r_order[-1], "WTTypeCurveCollection")
            # item5：制造商/轮毂高度已有库级落点（不再是 not_persisted 档案）
            self.assertEqual(plan.manufacturer_name, "CRRC")
            self.assertTrue(plan.manufacturer_created)
            self.assertEqual(plan.hub_heights, [125.0])
            self.assertEqual(plan.default_hub_height, 125.0)
            self.assertNotIn("manufacturer", plan.not_persisted)
            self.assertNotIn("hub_height_m", plan.not_persisted)
            self.assertIn("wtg_file", plan.not_persisted)

    def test_build_plan_rejects_duplicate_name(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(t, "_query_rows", return_value=[_existing_row()]):
                spec = t.TurbineSpec(name="WT6250D220-Test", version_name="Cp0.429",
                                     owner_id="owner-1")
                parsed = t.parse_wtg(_write_wtg(Path(tmp) / "a.wtg", points=GOLDEN_POINTS))
                wtg = t.WindTurbineFile(
                    path=Path(tmp) / "a.wtg",
                    rotor_diameter=parsed.data["wtg_meta"]["rotor_diameter"],
                    air_density=parsed.data["wtg_meta"]["air_density"],
                    points=[t.CurvePoint(**p) for p in parsed.data["points"]])
                res = t.build_plan(spec, wtg, t.derive_design(wtg.points),
                                   b"p", b"t", "MUPLocalDb_mupx_verify")
                self.assertEqual(res.code, t.ImportCode.CONFLICT)

    def test_run_guards_before_any_write(self):
        spec = t.TurbineSpec(name="x", version_name="Cp1.0")
        with tempfile.TemporaryDirectory() as tmp:
            res = t.run(spec, Path(tmp) / "no.wtg", "MUPLocalDb", apply=True)
            self.assertEqual(res.code, t.ImportCode.DB_GUARD)   # 生产库先拒
            res = t.run(spec, Path(tmp) / "no.wtg", "bad_db", apply=True)
            self.assertEqual(res.code, t.ImportCode.DB_GUARD)   # 白名单外拒绝
            res = t.run(spec, Path(tmp) / "no.wtg", "MUPLocalDb_mupx_verify", apply=False)
            self.assertEqual(res.code, t.ImportCode.INPUT)      # 缺文件再拒

    def test_run_rejects_muplocaldb_and_non_whitelist(self):
        """F-07: run 拒绝 muplocaldb（大小写变体）与非白名单库。"""
        spec = t.TurbineSpec(name="x", version_name="Cp1.0")
        with tempfile.TemporaryDirectory() as tmp:
            wtg_file = Path(tmp) / "dummy.wtg"
            # 1. 拒绝 muplocaldb 大小写变体
            for prod in ("muplocaldb", "MUPLOCALDB", "MUPLocalDb", " muplocaldb "):
                res = t.run(spec, wtg_file, prod, apply=True)
                self.assertFalse(res.ok)
                self.assertEqual(res.code, t.ImportCode.DB_GUARD)
                self.assertIn("拒绝写生产库", res.message)
            # 2. 拒绝非白名单库
            for bad in ("bad_db", "master", "tempdb", "MUPLocalDb_mupx"):
                res = t.run(spec, wtg_file, bad, apply=True)
                self.assertFalse(res.ok)
                self.assertEqual(res.code, t.ImportCode.DB_GUARD)
                self.assertIn("目标库不在允许列表", res.message)

    def test_run_dry_run_end_to_end(self):
        """完整 dry-run（不写库）：blob 由进程内 mup_dataset 生成并反解自检。"""
        with tempfile.TemporaryDirectory() as tmp:
            wtg = _write_wtg(Path(tmp) / "a.wtg", points=GOLDEN_POINTS)
            spec = t.TurbineSpec(name="WT6250D220-Test", version_name="Cp0.429",
                                 owner_id="owner-1")
            res = t.run(spec, wtg, "MUPLocalDb_mupx_verify", apply=False,
                        out_dir=Path(tmp) / "out")
            self.assertTrue(res.ok, res.message)
            kv = res.data["self_check"]
            self.assertEqual(kv["POWER_RT"], "OK")
            self.assertEqual(kv["THRUST_RT"], "OK")
            self.assertEqual(int(kv["POWER_LEN"]), int(kv["THRUST_LEN"]))
            self.assertTrue((Path(tmp) / "out" / "apply.sql").is_file())
            self.assertTrue((Path(tmp) / "out" / "rollback.sql").is_file())
            self.assertTrue((Path(tmp) / "out" / "plan.json").is_file())

    def test_launcher_wiring_present(self):
        import inspect
        import WT_Launcher
        self.assertTrue(hasattr(WT_Launcher.LauncherApp, "_simple_turbine_data_layer"))
        src = inspect.getsource(WT_Launcher)
        self.assertIn("mup_turbine_import", src)


class TestTurbineOnExisting(unittest.TestCase):
    """W18-3：同名机型 skip/replace 的非破坏处置（写者 owner 层）。"""

    def _spec(self):
        return t.TurbineSpec(name="WT6250D220-Test", version_name="Cp0.429",
                             turbine_model="WT6250D220", owner_id="owner-1")

    def _wtg(self, tmp):
        parsed = t.parse_wtg(_write_wtg(Path(tmp) / "a.wtg", points=GOLDEN_POINTS))
        self.assertTrue(parsed.ok, parsed.message)
        meta = parsed.data["wtg_meta"]
        return t.WindTurbineFile(
            path=Path(tmp) / "a.wtg", description=meta["description"],
            manufacturer=meta["manufacturer"], rotor_diameter=meta["rotor_diameter"],
            suggested_heights=meta["suggested_heights"],
            air_density=meta["air_density"],
            points=[t.CurvePoint(**p) for p in parsed.data["points"]])

    def test_probe_reports_skip_ok_and_versions(self):
        with mock.patch.object(t, "_query_rows", side_effect=_probe_rows):
            facts = t.probe_existing_type("MUPLocalDb_mupx_verify", "WT6250D220-Test")
        self.assertTrue(facts["checked"])
        self.assertTrue(facts["exists"])
        self.assertTrue(facts["skip_ok"])
        self.assertEqual(facts["id"], "old-id")
        self.assertEqual(facts["version_count"], 1)
        self.assertEqual(facts["versions"][0]["name"], "Cp0.429")

    def test_probe_incomplete_blocks_skip(self):
        with mock.patch.object(t, "_query_rows",
                               return_value=[_existing_row(complete=False)]):
            facts = t.probe_existing_type("MUPLocalDb_mupx_verify", "X")
        self.assertTrue(facts["exists"])
        self.assertFalse(facts["skip_ok"])
        self.assertIn("缺", facts["reason"])

    def test_probe_duplicate_blocks_replace(self):
        with mock.patch.object(t, "_query_rows",
                               return_value=[_existing_row("a"), _existing_row("b")]):
            facts = t.probe_existing_type("MUPLocalDb_mupx_verify", "X")
        self.assertTrue(facts["duplicate"])
        self.assertFalse(facts["skip_ok"])
        self.assertIn("不唯一", facts["reason"])

    def test_build_plan_skip_returns_skipped_without_inserts(self):
        with tempfile.TemporaryDirectory() as tmp:
            wtg = self._wtg(tmp)
            with mock.patch.object(t, "_query_rows", side_effect=_probe_rows):
                res = t.build_plan(
                    self._spec(), wtg, t.derive_design(wtg.points),
                    b"p", b"t", "MUPLocalDb_mupx_verify",
                    owner_id="owner-1", on_existing="skip")
        self.assertTrue(res.ok, res.message)
        self.assertEqual(res.code, t.ImportCode.SKIPPED)
        self.assertTrue(res.data["skipped"])
        self.assertNotIn("plan_obj", res.data)

    def test_build_plan_skip_incomplete_is_conflict(self):
        with tempfile.TemporaryDirectory() as tmp:
            wtg = self._wtg(tmp)
            with mock.patch.object(t, "_query_rows",
                                   return_value=[_existing_row(complete=False)]):
                res = t.build_plan(
                    self._spec(), wtg, t.derive_design(wtg.points),
                    b"p", b"t", "MUPLocalDb_mupx_verify",
                    owner_id="owner-1", on_existing="skip")
        self.assertFalse(res.ok)
        self.assertEqual(res.code, t.ImportCode.CONFLICT)
        self.assertIn("不能直接沿用", res.message)

    def test_build_plan_replace_archives_and_restores(self):
        with tempfile.TemporaryDirectory() as tmp:
            wtg = self._wtg(tmp)
            with mock.patch.object(t, "_query_rows", side_effect=_probe_rows):
                res = t.build_plan(
                    self._spec(), wtg, t.derive_design(wtg.points),
                    b"p", b"t", "MUPLocalDb_mupx_verify",
                    owner_id="owner-1", on_existing="replace")
        self.assertTrue(res.ok, res.message)
        plan = res.data["plan_obj"]
        archived = plan.replaced["archived_name"]
        self.assertTrue(archived.startswith("WT6250D220-Test~old-"))
        self.assertEqual(plan.sql.count("INSERT INTO dbo."), 15)
        self.assertIn("UPDATE dbo.WTType SET Name=", plan.sql)
        self.assertIn(archived, plan.sql)
        self.assertIn("UPDATE dbo.WTType SET Name=", plan.rollback_sql)
        self.assertIn(archived, plan.rollback_sql)

    def test_build_plan_rejects_invalid_policy(self):
        with tempfile.TemporaryDirectory() as tmp:
            wtg = self._wtg(tmp)
            res = t.build_plan(
                self._spec(), wtg, t.derive_design(wtg.points),
                b"p", b"t", "MUPLocalDb_mupx_verify",
                owner_id="owner-1", on_existing="bogus")
        self.assertEqual(res.code, t.ImportCode.INPUT)
        self.assertIn("on_existing", res.message)

    def test_run_skip_does_not_need_source_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(t, "parse_wtg") as parse, \
                    mock.patch.object(t, "_query_rows", side_effect=_probe_rows):
                res = t.run(self._spec(), Path(tmp) / "missing.wtg",
                            "MUPLocalDb_mupx_verify", apply=True,
                            on_existing="skip")
        self.assertTrue(res.ok, res.message)
        self.assertEqual(res.code, t.ImportCode.SKIPPED)
        parse.assert_not_called()

    def test_run_skip_incomplete_is_conflict(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(t, "_query_rows",
                                   return_value=[_existing_row(complete=False)]):
                res = t.run(self._spec(), Path(tmp) / "missing.wtg",
                            "MUPLocalDb_mupx_verify", apply=True,
                            on_existing="skip")
        self.assertEqual(res.code, t.ImportCode.CONFLICT)
        self.assertIn("不能直接沿用", res.message)


class TestTurbineItem5ManufacturerAndHub(unittest.TestCase):
    """item5：制造商落 WTTypeManufacturer(+Productivity)、轮毂高度落 WTTypeHub。

    库面依据：INFORMATION_SCHEMA 实测列 + 迁移 DLL 里 2017 年的制造商/轮毂高度种子
    + GUI ViewModel Reset 默认（Productivity=0.0 / IsAutomatic=0）。本类只钉计划
    形状与写后校验分派，不写库。
    """

    DB = "MUPLocalDb_mupx_verify"

    def _wtg(self, tmp, manufacturer="CRRC", heights=None):
        heights_xml = ""
        if heights:
            heights_xml = "  <SuggestedHeights>\n" + "".join(
                "    <Height>{}</Height>\n".format(h) for h in heights) + \
                "  </SuggestedHeights>\n"
        xml = ('<?xml version="1.0" encoding="UTF-8"?>\n'
               '<WindTurbineGenerator FormatVersion="1.01" Description="WT6250D220 (6250 kW)" '
               'ManufacturerName="{}" RotorDiameter="220">\n'
               '  <PerformanceTable AirDensity="1.225">\n'
               '    <DataTable>\n{points}\n    </DataTable>\n'
               '  </PerformanceTable>\n'
               '{heights}</WindTurbineGenerator>\n').format(
                   manufacturer, points=GOLDEN_POINTS, heights=heights_xml)
        path = Path(tmp) / "a.wtg"
        path.write_text(xml, encoding="utf-8")
        parsed = t.parse_wtg(path)
        self.assertTrue(parsed.ok, parsed.message)
        meta = parsed.data["wtg_meta"]
        return t.WindTurbineFile(
            path=path, description=meta["description"],
            manufacturer=meta["manufacturer"], rotor_diameter=meta["rotor_diameter"],
            suggested_heights=meta["suggested_heights"],
            air_density=meta["air_density"],
            points=[t.CurvePoint(**p) for p in parsed.data["points"]])

    def _plan(self, tmp, rows=None, manufacturer="CRRC", heights=None,
              hub_height=None):
        wtg = self._wtg(tmp, manufacturer=manufacturer, heights=heights)
        spec = t.TurbineSpec(name="WT6250D220-Test", version_name="Cp0.429",
                             turbine_model="WT6250D220", owner_id="owner-1",
                             hub_height=hub_height)
        seen = []

        def query(_db, sql):
            seen.append(sql)
            if sql.strip().startswith("SELECT TOP 2 Id FROM dbo.WTTypeManufacturer"):
                return rows if rows is not None else []
            return []

        with mock.patch.object(t, "_query_rows", side_effect=query):
            planned = t.build_plan(spec, wtg, t.derive_design(wtg.points),
                                   b"p", b"t", self.DB, owner_id="owner-1")
        return planned, seen

    def test_manufacturer_created_and_productivity_row_written(self):
        with tempfile.TemporaryDirectory() as tmp:
            planned, _seen = self._plan(tmp)
        self.assertTrue(planned.ok, planned.message)
        plan = planned.data["plan_obj"]
        self.assertTrue(plan.manufacturer_created)
        self.assertTrue(plan.manufacturer_id)
        self.assertTrue(plan.productivity_id)
        self.assertIn("INSERT INTO dbo.WTTypeManufacturer "
                      "(Id,Name,Description,Documents_Id,CreationDate,ModificationDate,"
                      "CreatorId,OwnerId) VALUES (", plan.sql)
        self.assertIn("N'CRRC'", plan.sql)
        self.assertIn("INSERT INTO dbo.WTTypeManufacturerProductivity "
                      "(Id,Productivity,IsAutomatic,WTTypeManufacturer_Id,WTType_Id) "
                      "VALUES (", plan.sql)
        self.assertIn(t._sql_literal(plan.manufacturer_id), plan.sql)
        # 回滚删除新建制造商时带 NOT EXISTS 守卫（产能行可能被别处引用）
        self.assertIn("DELETE FROM dbo.WTTypeManufacturer WHERE Id=", plan.rollback_sql)
        self.assertIn("AND NOT EXISTS (SELECT 1 FROM dbo.WTTypeManufacturerProductivity",
                      plan.rollback_sql)
        payload = planned.data["plan"]
        self.assertEqual(payload["manufacturer"],
                         {"name": "CRRC", "id": plan.manufacturer_id,
                          "created": True, "productivity_id": plan.productivity_id})
        self.assertEqual(payload["hubs"]["heights"], [125.0])
        self.assertEqual(payload["hubs"]["default_height"], 125.0)

    def test_existing_manufacturer_reused_without_insert_or_delete(self):
        with tempfile.TemporaryDirectory() as tmp:
            planned, seen = self._plan(tmp, rows=[["manu-1"]])
        self.assertTrue(planned.ok, planned.message)
        plan = planned.data["plan_obj"]
        self.assertFalse(plan.manufacturer_created)
        self.assertEqual(plan.manufacturer_id, "manu-1")
        self.assertNotIn("INSERT INTO dbo.WTTypeManufacturer (", plan.sql)
        self.assertIn("INSERT INTO dbo.WTTypeManufacturerProductivity", plan.sql)
        self.assertIn(t._sql_literal("manu-1"), plan.sql)
        self.assertNotIn("DELETE FROM dbo.WTTypeManufacturer WHERE", plan.rollback_sql)
        # 查重 SQL 走 ASCII N'...'（与 WTType 同名查重同口径）
        manu_sql = [s for s in seen
                    if s.startswith("SELECT TOP 2 Id FROM dbo.WTTypeManufacturer")]
        self.assertEqual(len(manu_sql), 1)
        self.assertIn("WHERE Name=N'CRRC'", manu_sql[0])

    def test_duplicate_manufacturer_rows_is_db_guard(self):
        with tempfile.TemporaryDirectory() as tmp:
            planned, _seen = self._plan(tmp, rows=[["a"], ["b"]])
        self.assertFalse(planned.ok)
        self.assertEqual(planned.code, t.ImportCode.DB_GUARD)
        self.assertIn("不唯一", planned.message)

    def test_hub_rows_from_suggested_heights_mark_first_as_default(self):
        with tempfile.TemporaryDirectory() as tmp:
            planned, _seen = self._plan(tmp, heights=[125.0, 140.0])
        self.assertTrue(planned.ok, planned.message)
        plan = planned.data["plan_obj"]
        self.assertEqual(plan.hub_heights, [125.0, 140.0])
        self.assertEqual(plan.default_hub_height, 125.0)
        self.assertEqual(len(plan.hub_row_ids), 2)
        hub = t._sql_literal(plan.hub_collection_id)
        self.assertIn("INSERT INTO dbo.WTTypeHub (Id,Height,"
                      "DefaultWTTypeHubCollection_Id,WTTypeHubCollection_Id) VALUES (",
                      plan.sql)
        self.assertEqual(plan.sql.count(",125.0," + hub + ","), 1)   # 默认行
        self.assertEqual(plan.sql.count(",140.0,NULL,"), 1)          # 非默认行
        # 回滚按集合删轮毂行（不按 Id 列举）
        self.assertIn("DELETE FROM dbo.WTTypeHub WHERE WTTypeHubCollection_Id=" + hub,
                      plan.rollback_sql)

    def test_explicit_hub_height_is_default_and_added_when_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            planned, _seen = self._plan(tmp, heights=[125.0], hub_height=140.0)
        plan = planned.data["plan_obj"]
        self.assertEqual(plan.hub_heights, [125.0, 140.0])
        self.assertEqual(plan.default_hub_height, 140.0)

    def test_default_hub_height_125_when_nothing_parsed(self):
        with tempfile.TemporaryDirectory() as tmp:
            planned, _seen = self._plan(tmp)
        plan = planned.data["plan_obj"]
        self.assertEqual(plan.hub_heights, [125.0])
        self.assertEqual(plan.default_hub_height, 125.0)

    def test_chinese_manufacturer_uses_hex_text(self):
        with tempfile.TemporaryDirectory() as tmp:
            planned, seen = self._plan(tmp, manufacturer="中车")
        self.assertTrue(planned.ok, planned.message)
        plan = planned.data["plan_obj"]
        hex_text = "CONVERT(nvarchar(max), 0x" + \
            "中车".encode("utf-16-le").hex().upper() + ")"
        manu_sql = [s for s in seen
                    if s.startswith("SELECT TOP 2 Id FROM dbo.WTTypeManufacturer")]
        self.assertIn(hex_text, manu_sql[0])
        self.assertIn(hex_text, plan.sql)
        self.assertNotIn("N'中车'", plan.sql)

    def _fake_rows(self, main, mfr="1", prod="1", hub="1", default="1",
                   height="1"):
        def fake_rows(db, sql):
            s = sql.strip()
            if s.startswith("SELECT (SELECT COUNT(*) FROM dbo.WTType WHERE Id="):
                return [main]
            if s.startswith("SELECT COUNT(*) FROM "
                            "dbo.WTTypeManufacturerProductivity"):
                return [[prod]]
            if s.startswith("SELECT COUNT(*) FROM dbo.WTTypeManufacturer WHERE"):
                return [[mfr]]
            if "AND DefaultWTTypeHubCollection_Id=" in s:
                return [[default]]
            if "AND Height=" in s:
                return [[height]]
            if s.startswith("SELECT COUNT(*) FROM dbo.WTTypeHub WHERE"):
                return [[hub]]
            return [["1"]]
        return fake_rows

    MAIN = ["1", "1", "1", "1", "1", "1", "4", "1", "1"]

    def test_verify_checks_manufacturer_and_hub_rows(self):
        with tempfile.TemporaryDirectory() as tmp:
            planned, _seen = self._plan(tmp, heights=[125.0, 140.0])
        plan = planned.data["plan_obj"]
        with mock.patch.object(
                t, "_query_rows",
                side_effect=self._fake_rows(self.MAIN, hub="2")):
            res = t._verify(self.DB, plan)
        self.assertTrue(res.ok, res.message)

    def test_verify_reports_manufacturer_row_drift(self):
        with tempfile.TemporaryDirectory() as tmp:
            planned, _seen = self._plan(tmp)
        plan = planned.data["plan_obj"]
        with mock.patch.object(
                t, "_query_rows",
                side_effect=self._fake_rows(self.MAIN, mfr="0")):
            res = t._verify(self.DB, plan)
        self.assertFalse(res.ok)
        self.assertEqual(res.code, t.ImportCode.VERIFY)
        self.assertIn("制造商行", res.message)

    def test_verify_reports_missing_default_hub_row(self):
        with tempfile.TemporaryDirectory() as tmp:
            planned, _seen = self._plan(tmp, heights=[125.0, 140.0])
        plan = planned.data["plan_obj"]
        with mock.patch.object(
                t, "_query_rows",
                side_effect=self._fake_rows(self.MAIN, hub="2", default="0")):
            res = t._verify(self.DB, plan)
        self.assertFalse(res.ok)
        self.assertIn("默认轮毂高度行", res.message)

    def test_verify_reports_hub_row_count_drift(self):
        with tempfile.TemporaryDirectory() as tmp:
            planned, _seen = self._plan(tmp, heights=[125.0, 140.0])
        plan = planned.data["plan_obj"]
        with mock.patch.object(
                t, "_query_rows",
                side_effect=self._fake_rows(self.MAIN, hub="1")):
            res = t._verify(self.DB, plan)
        self.assertFalse(res.ok)
        self.assertIn("轮毂高度行数", res.message)


class _GuardFailed(Exception):
    """写者 SQL 里的 RAISERROR 守卫被触发（桩按语句求值）。"""


class _FakeVersionDb:
    """版本追加路径的最小库桩（读按 SQL 形状分派，写按语句形状更新内存状态）。

    刻意只认 mup_turbine_import 真正发出的形状：未知 SQL 直接 AssertionError，
    免得「桩默默返回空行」把写者的回归掩盖掉。文本列用 ASCII（hex 文本通道另有
    TestSqlTextTurbineBatchB 覆盖）。
    """

    def __init__(self, type_name="WT6250D220-Test", type_id="old-id",
                 power="power-1", thrust="thrust-1", complete=True,
                 curves=None, versions=None):
        self.type_id = type_id
        self.type_name = type_name
        self.power = power
        self.thrust = thrust
        self.complete = complete
        self.curves = list(curves or [])      # {"id","collection","version","density","blob"}
        # {"id","name","type"(=WTType_Id),"vtype"(=WTTypeVersion.Type，缺省 0)}
        self.versions = list(versions or [])
        self.statements = []

    # ---- 读 ----------------------------------------------------------------
    def _refs(self):
        cert, design = ("cert-1", "design-1") if self.complete else ("", "")
        return [cert, design, self.power, self.thrust]

    def _counts(self):
        power = sum(1 for row in self.curves if row["collection"] == self.power)
        thrust = sum(1 for row in self.curves if row["collection"] == self.thrust)
        cert = 1 if self.complete else 0
        design = 1 if self.complete else 0
        return [str(cert), str(design), str(power), str(thrust)]

    def _probe_row(self):
        """probe_existing_type 的 12 列：Id/model/四引用/四计数/Owner/权限。"""
        return [self.type_id, "WT6250D220"] + self._refs() + self._counts() + \
            ["owner-1", "2"]

    def _id_row(self):
        """_type_by_id 的 11 列：Id/Name/model/四引用/四计数。"""
        return [self.type_id, self.type_name, "WT6250D220"] + self._refs() + self._counts()

    def query(self, db, sql):
        s = " ".join(sql.split())
        if s.startswith("SELECT TOP 1 Id FROM dbo.Identities"):
            return [["owner-1"]]
        if s.startswith("SELECT TOP 2 t.Id"):
            name = re.search(r"WHERE t\.Name=N'((?:[^']|'')*)'", s).group(1)
            return [self._probe_row()] if name == self.type_name else []
        if s.startswith("SELECT t.Id, ISNULL(t.Name"):
            ident = re.search(r"WHERE t\.Id=N'([^']*)'", s).group(1)
            return [self._id_row()] if ident == self.type_id else []
        if s.startswith("SELECT Name, Id, ISNULL(Type,0) FROM dbo.WTTypeVersion"):
            ident = re.search(r"WTType_Id=N'([^']*)'", s).group(1)
            return sorted([[row["name"], row["id"], str(row.get("vtype") or 0)]
                           for row in self.versions
                           if row["type"] == ident])
        if s.startswith("SELECT (SELECT COUNT(*) FROM dbo.WTType WHERE Id="):
            found = re.findall(r"(?:Id|Name)=N'([^']*)'", s)
            ident, name = found[0], found[1]
            by_id = 1 if ident == self.type_id else 0
            by_name = 1 if name == self.type_name else 0
            return [[by_id, by_name, 1 if by_id and by_name else 0]]
        if s.startswith("SELECT (SELECT COUNT(*) FROM dbo.WTTypeVersion"):
            hit = re.search(r"WHERE Id=N'([^']*)' AND WTType_Id=N'([^']*)' AND "
                            r"Name=N'((?:[^']|'')*)' AND ISNULL\(Type,0\)=0", s)
            named = re.search(r"WHERE WTType_Id=N'([^']*)' AND "
                              r"Name=N'((?:[^']|'')*)' AND ISNULL\(Type,0\)=0\);$", s)
            first = 1 if hit and any(
                row["id"] == hit.group(1) and row["type"] == hit.group(2)
                and row["name"] == hit.group(3)
                and int(row.get("vtype") or 0) == 0 for row in self.versions) else 0
            second = 1 if named and any(
                row["type"] == named.group(1) and row["name"] == named.group(2)
                and int(row.get("vtype") or 0) == 0 for row in self.versions) else 0
            return [[first, second]]
        if s.startswith("SELECT COUNT(*) FROM dbo.WTTypeCurve"):
            coll = re.search(r"WTTypeCurveCollection_Id=N'([^']*)'", s).group(1)
            version = re.search(r"AND Version=N'((?:[^']|'')*)'", s).group(1)
            return [[str(sum(1 for row in self.curves
                             if row["collection"] == coll and row["version"] == version))]]
        if s.startswith("SELECT DISTINCT CONVERT"):
            coll = re.search(r"WTTypeCurveCollection_Id=N'([^']*)'", s).group(1)
            version = re.search(r"AND Version=N'((?:[^']|'')*)'", s).group(1)
            values = sorted({float(row["density"]) for row in self.curves
                             if row["collection"] == coll and row["version"] == version})
            return [["{:f}".format(value)] for value in values]
        if s.startswith("SELECT CASE WHEN PersistedValues="):
            blob = re.search(r"PersistedValues=(0x[0-9A-F]*)", s).group(1)
            ident = re.search(r"WHERE Id=N'([^']*)'", s).group(1)
            for row in self.curves:
                if row["id"] == ident:
                    return [["1" if row["blob"].hex().upper() == blob[2:] else "0"]]
            return []
        if "GROUP BY" in s and "dbo.WTTypeCurve" in s:
            coll = re.search(r"WTTypeCurveCollection_Id=N'([^']*)'", s).group(1)
            counts = {}
            for row in self.curves:
                if row["collection"] != coll:
                    continue
                counts[row["version"]] = counts.get(row["version"], 0) + 1
            return [[_version_hex(name), str(count)]
                    for name, count in sorted(counts.items())]
        raise AssertionError("未知查询 SQL: " + s[:180])

    # ---- 写 ----------------------------------------------------------------
    def run(self, db, sql):
        self.statements.append(sql)
        last = 0
        for line in [item.strip() for item in sql.splitlines() if item.strip()]:
            if line.startswith("SET NOCOUNT ON") or line == "COMMIT;":
                continue
            if line.startswith("IF NOT EXISTS (SELECT 1 FROM dbo.WTType WHERE Id="):
                m = re.search(r"WHERE Id=N'([^']*)' AND Name=N'((?:[^']|'')*)' AND "
                              r"PowerCurves_Id=N'([^']*)' AND ThrustCurves_Id=N'([^']*)'", line)
                ok = (m.group(1) == self.type_id and m.group(2) == self.type_name
                      and m.group(3) == self.power and m.group(4) == self.thrust)
                if not ok:
                    raise _GuardFailed(line)
                continue
            if line.startswith("IF EXISTS (SELECT 1 FROM dbo.WTTypeVersion"):
                m = re.search(r"WTType_Id=N'([^']*)' AND Name=N'((?:[^']|'')*)'", line)
                if any(row["type"] == m.group(1) and row["name"] == m.group(2)
                       for row in self.versions):
                    raise _GuardFailed(line)
                continue
            if line.startswith("IF @@ROWCOUNT"):
                expected = int(re.search(r"@@ROWCOUNT <> (\d+)", line).group(1))
                if last != expected:
                    raise _GuardFailed(line)
                continue
            if line.startswith("INSERT INTO dbo.WTTypeCurve"):
                m = re.search(
                    r"VALUES \(N'([^']*)',(0x[0-9A-F]*),CAST\(([-0-9.eE]+) AS real\),"
                    r"N'([^']*)',(\d+),N'((?:[^']|'')*)',N'([^']*)',(NULL|-?[0-9.]+)\);",
                    line)
                self.curves.append({"id": m.group(1),
                                    "blob": bytes.fromhex(m.group(2)[2:]),
                                    "density": float(m.group(3)),
                                    "collection": m.group(4),
                                    "version": m.group(6).replace("''", "'")})
                last = 1
                continue
            if line.startswith("INSERT INTO dbo.WTTypeVersion"):
                m = re.search(
                    r"VALUES \(N'([^']*)',N'((?:[^']|'')*)',(NULL|N'(?:[^']|'')*'),"
                    r"SYSDATETIME\(\),SYSDATETIME\(\),N'([^']*)',N'([^']*)',(\d+),"
                    r"N'([^']*)'\);", line)
                self.versions.append({"id": m.group(1),
                                      "name": m.group(2).replace("''", "'"),
                                      "vtype": int(m.group(6)),
                                      "type": m.group(7)})
                last = 1
                continue
            if line.startswith("DELETE FROM dbo.WTTypeCurve"):
                ids = set(re.findall(r"N'([^']*)'", line))
                before = len(self.curves)
                self.curves = [row for row in self.curves if row["id"] not in ids]
                last = before - len(self.curves)
                continue
            if line.startswith("DELETE FROM dbo.WTTypeVersion"):
                m = re.search(r"Id=N'([^']*)' AND WTType_Id=N'([^']*)' AND "
                              r"Name=N'((?:[^']|'')*)'", line)
                before = len(self.versions)
                self.versions = [row for row in self.versions
                                 if not (row["id"] == m.group(1)
                                         and row["type"] == m.group(2)
                                         and row["name"] == m.group(3))]
                last = before - len(self.versions)
                continue
            raise AssertionError("未知写入语句: " + line[:180])
        return last

    # ---- 断言辅助 ----------------------------------------------------------
    def rows_of(self, collection, version):
        return [row for row in self.curves
                if row["collection"] == collection and row["version"] == version]


def _curve(collection, version, density, ident="c-1", blob=b"\x01"):
    return {"id": ident, "collection": collection, "version": version,
            "density": density, "blob": blob}


def _spec(version="Cp0.500"):
    return t.TurbineSpec(name="WT6250D220-Test", version_name=version,
                         owner_id="owner-1")


def _blob_inputs(densities=(1.225,), version="Cp0.500", tag=b"\x01"):
    return [t.CurveInput(air_density=rho, version=version,
                         power_blob=tag + b"p", thrust_blob=tag + b"t")
            for rho in densities]


def _run_stub(db):
    """_run_sql 桩：把脚本喂给内存桩；守卫触发即返回失败（不落地任何行）。"""
    def run(_db, sql, **kwargs):
        try:
            db.run(None, sql)
        except _GuardFailed:
            return False, "", "guard"
        return True, "", ""
    return run


class TestTurbineAddVersion(unittest.TestCase):
    """W19：同机型多性能曲线版本 = 既有集合里追加曲线行 + 版本元数据行。"""

    DB = "MUPLocalDb_mupx_verify"

    def _db(self, **overrides):
        base = dict(curves=[_curve("power-1", "Cp0.429", 1.225, "c-old-p", b"\x00p"),
                            _curve("thrust-1", "Cp0.429", 1.225, "c-old-t", b"\x00t")],
                    versions=[{"id": "version-1", "name": "Cp0.429", "type": "old-id"}])
        base.update(overrides)
        return _FakeVersionDb(**base)

    def _build(self, db=None, curves=None, version="Cp0.500", policy="fail",
               type_id=None, description=None):
        db = db or self._db()
        curves = curves if curves is not None else _blob_inputs(version=version)
        with mock.patch.object(t, "_query_rows", side_effect=db.query):
            result = t.build_version_plan(
                self.DB, "WT6250D220-Test", version, type_id=type_id,
                owner_id="owner-1", version_on_existing=policy,
                version_description=description, curves=curves)
        return result, db

    def test_plan_appends_two_curve_rows_per_density_and_one_version_row(self):
        res, _db = self._build(curves=_blob_inputs((1.225, 1.1)))
        self.assertTrue(res.ok, res.message)
        plan = res.data["plan_obj"]
        self.assertEqual(plan.version_action, "insert")
        self.assertEqual(plan.curve_count, 2)
        self.assertEqual(plan.power_coll_id, "power-1")
        self.assertEqual(plan.thrust_coll_id, "thrust-1")
        self.assertEqual(plan.sql.count("INSERT INTO dbo.WTTypeCurve"), 4)
        self.assertEqual(plan.sql.count("INSERT INTO dbo.WTTypeVersion"), 1)
        for table in ("WTTypeDesign", "WTTypeCertification", "WTTypeHubCollection",
                      "WTTypeDocumentCollection", "WTTypeCurveCollection"):
            self.assertNotIn("INSERT INTO dbo." + table, plan.sql)
        self.assertNotIn("UPDATE dbo.WTTypeVersion", plan.sql)
        self.assertIn("BEGIN TRANSACTION", plan.sql)
        self.assertEqual([c.air_density for c in plan.curves], [1.225, 1.1])
        self.assertTrue(all(c.version == "Cp0.500" for c in plan.curves))
        payload = res.data["plan"]
        self.assertEqual(payload["curve_insert_count"], 4)
        self.assertEqual(payload["version_insert_count"], 1)
        self.assertEqual(payload["insert_count"], 5)
        self.assertEqual(payload["curve_count"], 2)
        self.assertEqual(payload["mode"], "add-version")
        self.assertIn("schema_scope", payload["not_persisted"])
        self.assertEqual(payload["before"]["power"], {"Cp0.429": 1})

    def test_plan_requires_curve_source(self):
        res, _db = self._build(curves=[])
        self.assertEqual(res.code, t.ImportCode.INPUT)
        self.assertIn("add-version 需要曲线来源", res.message)

    def test_rollback_deletes_only_new_rows(self):
        res, _db = self._build()
        plan = res.data["plan_obj"]
        for curve in plan.curves:
            self.assertIn(curve.power_curve_id, plan.rollback_sql)
            self.assertIn(curve.thrust_curve_id, plan.rollback_sql)
        self.assertEqual(plan.rollback_sql.count("DELETE FROM dbo.WTTypeCurve"), 1)
        self.assertEqual(plan.rollback_sql.count("DELETE FROM dbo."), 2)
        self.assertNotIn("DELETE FROM dbo.WTType WHERE", plan.rollback_sql)
        self.assertIn(plan.version_id, plan.rollback_sql)
        self.assertIn("@@ROWCOUNT <> 2", plan.rollback_sql)

    def test_reuse_version_row_skips_version_insert_and_warns(self):
        db = self._db()
        db.versions.append({"id": "version-2", "name": "Cp0.500", "type": "old-id"})
        res, _db = self._build(db=db)
        self.assertTrue(res.ok, res.message)
        plan = res.data["plan_obj"]
        self.assertEqual(plan.version_action, "reuse")
        self.assertEqual(plan.version_id, "version-2")
        self.assertNotIn("INSERT INTO dbo.WTTypeVersion", plan.sql)
        self.assertNotIn("DELETE FROM dbo.WTTypeVersion", plan.rollback_sql)
        self.assertTrue(any("复用该行" in warning for warning in plan.warnings))
        self.assertEqual(res.data["plan"]["version_insert_count"], 0)

    def test_reuse_warns_when_description_not_persisted(self):
        db = self._db()
        db.versions.append({"id": "version-2", "name": "Cp0.500", "type": "old-id"})
        res, _db = self._build(db=db, description="新描述")
        self.assertTrue(res.ok, res.message)
        self.assertTrue(any("未落库" in warning for warning in res.data["plan_obj"].warnings))

    def test_same_version_with_curves_fail_is_conflict(self):
        res, _db = self._build(version="Cp0.429")
        self.assertFalse(res.ok)
        self.assertEqual(res.code, t.ImportCode.CONFLICT)
        self.assertIn("已存在曲线行", res.message)

    def test_same_version_with_curves_skip_writes_nothing(self):
        res, db = self._build(version="Cp0.429", policy="skip")
        self.assertTrue(res.ok)
        self.assertEqual(res.code, t.ImportCode.SKIPPED)
        self.assertTrue(res.data["skipped"])
        self.assertNotIn("plan_obj", res.data)
        self.assertEqual(res.data["version_action"], "blocked")
        self.assertEqual(len(db.curves), 2)

    def test_version_row_without_curves_is_appendable(self):
        """版本行有、曲线没有（370e290 遗留的伪版本）→ 允许追加曲线。"""
        db = self._db()
        db.versions.append({"id": "version-9", "name": "v2", "type": "old-id"})
        res, _db = self._build(db=db, version="v2")
        self.assertTrue(res.ok, res.message)
        self.assertEqual(res.data["plan_obj"].version_action, "reuse")

    def test_cross_version_same_density_is_allowed(self):
        """不同版本可以同密度（IL：GetPowerCurves 按 curve.Version 过滤）。"""
        res, _db = self._build(curves=_blob_inputs((1.225,)), version="Cp0.500")
        self.assertTrue(res.ok, res.message)

    def test_same_version_density_conflict_helper(self):
        db = self._db()
        self.assertEqual(
            db.query(None, "SELECT DISTINCT CONVERT(x) FROM dbo.WTTypeCurve "
                           "WHERE WTTypeCurveCollection_Id=N'power-1' "
                           "AND Version=N'Cp0.429';"),
            [["1.225000"]])
        self.assertEqual(t._density_conflicts([1.225], [1.2250000004]), [1.225])
        self.assertEqual(t._density_conflicts([1.1], [1.225]), [])
        self.assertEqual(t._density_conflicts([1.225, 1.1], [1.225]), [1.225])

    def test_curve_rows_for_same_version_block_add(self):
        """曲线侧已有同 Version 的行（版本行缺失）→ 拒绝，不静默重复写同一版本。"""
        db = self._db()
        db.curves.append(_curve("power-1", "Cp0.500", 1.225, "c-x", b"\x00p"))
        res, _db = self._build(db=db, curves=_blob_inputs((1.225,)))
        self.assertFalse(res.ok)
        self.assertEqual(res.code, t.ImportCode.CONFLICT)
        self.assertIn("已存在曲线行", res.message)

    def test_invalid_version_policy_is_input(self):
        for policy in ("replace-version", "bogus"):
            res, _db = self._build(policy=policy)
            self.assertEqual(res.code, t.ImportCode.INPUT)
            self.assertIn("version_on_existing", res.message)

    def test_blank_or_too_long_version_name_is_input(self):
        self.assertEqual(self._build(version="  ")[0].code, t.ImportCode.INPUT)
        self.assertEqual(self._build(version="x" * 251)[0].code, t.ImportCode.INPUT)

    def test_missing_type_is_precondition(self):
        db = self._db()
        with mock.patch.object(t, "_query_rows", side_effect=db.query):
            res = t.build_version_plan(
                self.DB, "NoSuchType", "Cp0.500", type_id="missing-id",
                owner_id="owner-1", curves=_blob_inputs())
        self.assertFalse(res.ok)
        self.assertEqual(res.code, t.ImportCode.PRECONDITION)
        self.assertEqual(res.exit_code(), 7)
        self.assertIn("add-version 要求 WTType 已存在", res.message)

    def test_incomplete_type_blocks_add_version(self):
        db = self._db(complete=False)
        res, _db = self._build(db=db)
        self.assertEqual(res.code, t.ImportCode.CONFLICT)
        self.assertIn("不能安全追加版本", res.message)

    def test_version_list_read_failure_is_db_guard(self):
        db = self._db()
        real_query = db.query

        def query(_db, sql):
            if "SELECT Name, Id, ISNULL(Type,0) FROM dbo.WTTypeVersion" in sql:
                raise RuntimeError("boom")
            return real_query(_db, sql)

        with mock.patch.object(t, "_query_rows", side_effect=query):
            res = t.build_version_plan(
                self.DB, "WT6250D220-Test", "Cp0.500", owner_id="owner-1",
                curves=_blob_inputs())
        self.assertEqual(res.code, t.ImportCode.DB_GUARD)
        self.assertIn("既有版本列表", res.message)

    def test_curve_facts_read_failure_is_db_guard(self):
        db = self._db()

        def query(_db, sql):
            if "GROUP BY" in sql and "dbo.WTTypeCurve" in sql:
                raise RuntimeError("perm denied")
            return db.query(_db, sql)

        with mock.patch.object(t, "_query_rows", side_effect=query):
            res = t.build_version_plan(
                self.DB, "WT6250D220-Test", "Cp0.500", owner_id="owner-1",
                curves=_blob_inputs())
        self.assertEqual(res.code, t.ImportCode.DB_GUARD)
        self.assertIn("既有曲线版本", res.message)

    def test_type_id_takes_priority_over_name(self):
        db = self._db()
        seen = []

        def query(_db, sql):
            seen.append(sql)
            return db.query(_db, sql)

        with mock.patch.object(t, "_query_rows", side_effect=query):
            res = t.build_version_plan(
                self.DB, "ignored", "Cp0.500", type_id="old-id",
                owner_id="owner-1", curves=_blob_inputs())
        self.assertTrue(res.ok, res.message)
        self.assertTrue(any(sql.strip().startswith("SELECT t.Id, ISNULL(t.Name")
                            for sql in seen))
        self.assertFalse(any("FROM dbo.WTType t WHERE t.Name=" in sql for sql in seen))

    def test_version_name_case_variant_reuses_library_text(self):
        """版本名大小写不同不能写第二条 Version（GetAvailableVersions 会去重成两个）。"""
        db = self._db()
        db.versions.append({"id": "version-2", "name": "Cp0.500", "type": "old-id"})
        res, _db = self._build(db=db, version="cp0.500")
        self.assertTrue(res.ok, res.message)
        self.assertEqual(res.data["plan_obj"].version_name, "Cp0.500")
        self.assertIn("N'Cp0.500'", res.data["plan_obj"].sql)

    def test_noise_version_row_is_not_reused_as_performance(self):
        """Type=1（噪声）同名版本不能复用为性能版本：冲突并提示换版本名。"""
        db = self._db()
        db.versions = [{"id": "noise-1", "name": "Cp0.500",
                        "type": "old-id", "vtype": 1}]
        res, _db = self._build(db=db)
        self.assertFalse(res.ok)
        self.assertEqual(res.code, t.ImportCode.CONFLICT)
        self.assertIn("噪声版本", res.message)
        self.assertEqual(res.data["noise_version"]["id"], "noise-1")

    def test_noise_version_row_ignored_when_performance_row_exists(self):
        """同名 Type=0/Type=1 并存时复用 Type=0 行，不因噪声行误判不唯一。"""
        db = self._db()
        db.versions = [{"id": "version-1", "name": "Cp0.500",
                        "type": "old-id", "vtype": 0},
                       {"id": "noise-1", "name": "Cp0.500",
                        "type": "old-id", "vtype": 1}]
        res, _db = self._build(db=db)
        self.assertTrue(res.ok, res.message)
        self.assertEqual(res.data["plan_obj"].version_action, "reuse")
        self.assertEqual(res.data["plan_obj"].version_id, "version-1")

    def test_probe_counts_performance_and_noise_versions(self):
        db = self._db()
        db.versions = [{"id": "version-1", "name": "Cp0.429",
                        "type": "old-id", "vtype": 0},
                       {"id": "noise-1", "name": "N1",
                        "type": "old-id", "vtype": 1}]
        with mock.patch.object(t, "_query_rows", side_effect=db.query):
            facts = t.probe_existing_type(self.DB, "WT6250D220-Test")
        self.assertTrue(facts["checked"], facts.get("error"))
        self.assertEqual(facts["version_count"], 2)
        self.assertEqual(facts["performance_version_count"], 1)
        self.assertEqual(facts["noise_version_count"], 1)
        self.assertEqual(t._performance_version_names(facts["versions"]), ["Cp0.429"])
        self.assertEqual([row["type"] for row in facts["versions"]], [0, 1])

    def test_verify_rejects_version_row_written_as_noise_type(self):
        """写后校验只认 Type=0 的版本行：同名行是 Type=1 时按校验失败处理。"""
        db = self._db()
        res, _db = self._build(db=db)
        plan = res.data["plan_obj"]
        db.versions.append({"id": plan.version_id, "name": plan.version_name,
                            "type": "old-id", "vtype": 1})
        with mock.patch.object(t, "_query_rows", side_effect=db.query):
            checked = t._verify_version(self.DB, plan)
        self.assertFalse(checked.ok)
        self.assertEqual(checked.code, t.ImportCode.VERIFY)
        self.assertIn("版本行写后校验不一致", checked.message)

    def test_apply_writes_rows_and_verifies_against_fake_db(self):
        db = self._db()
        res, _db = self._build(db=db, curves=_blob_inputs((1.225, 1.1)))
        plan = res.data["plan_obj"]
        with mock.patch.object(t, "_query_rows", side_effect=db.query), \
                mock.patch.object(t, "_run_sql", side_effect=_run_stub(db)):
            applied = t.apply_version_plan(self.DB, plan)
        self.assertTrue(applied.ok, applied.message)
        self.assertEqual(len(db.rows_of("power-1", "Cp0.500")), 2)
        self.assertEqual(len(db.rows_of("thrust-1", "Cp0.500")), 2)
        self.assertEqual(len(db.rows_of("power-1", "Cp0.429")), 1)
        self.assertEqual([row["name"] for row in db.versions].count("Cp0.500"), 1)

    def test_apply_verify_failure_executes_rollback(self):
        db = self._db()
        res, _db = self._build(db=db)
        plan = res.data["plan_obj"]
        calls = []
        stub = _run_stub(db)

        def run(_db, sql, **kwargs):
            calls.append(sql)
            return stub(_db, sql, **kwargs)

        with mock.patch.object(t, "_query_rows", side_effect=db.query), \
                mock.patch.object(t, "_run_sql", side_effect=run), \
                mock.patch.object(t, "_verify_version",
                                  return_value=t.ImportResult(
                                      False, t.ImportCode.VERIFY, "写后校验不一致")):
            applied = t.apply_version_plan(self.DB, plan)
        self.assertFalse(applied.ok)
        self.assertEqual(applied.code, t.ImportCode.VERIFY)
        self.assertEqual(calls[-1], plan.rollback_sql)
        self.assertTrue(applied.data["rollback"]["executed"])
        self.assertIn("已自动回滚", applied.message)
        self.assertEqual(db.rows_of("power-1", "Cp0.500"), [])
        self.assertFalse(any(row["name"] == "Cp0.500" for row in db.versions))

    def test_apply_guard_failure_writes_nothing(self):
        db = self._db()
        res, _db = self._build(db=db)
        plan = res.data["plan_obj"]
        db.type_name = "renamed-elsewhere"   # 计划之后类型行被人改名 → 守卫必须拦住
        with mock.patch.object(t, "_query_rows", side_effect=db.query), \
                mock.patch.object(t, "_run_sql", side_effect=_run_stub(db)):
            applied = t.apply_version_plan(self.DB, plan)
        self.assertFalse(applied.ok)
        self.assertEqual(applied.code, t.ImportCode.DB_WRITE)
        self.assertEqual(db.rows_of("power-1", "Cp0.500"), [])
        self.assertFalse(any(row["name"] == "Cp0.500" for row in db.versions))

    def test_apply_version_plan_rejects_prod_db(self):
        res, _db = self._build()
        plan = res.data["plan_obj"]
        applied = t.apply_version_plan("MUPLocalDb", plan)
        self.assertEqual(applied.code, t.ImportCode.DB_GUARD)
        self.assertIn("拒绝写生产库", applied.message)

    def test_run_add_version_requires_source(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(t, "_query_rows", side_effect=self._db().query):
                res = t.run(_spec(), Path(""), self.DB, apply=False,
                            on_existing="add-version", out_dir=Path(tmp))
        self.assertEqual(res.code, t.ImportCode.INPUT)
        self.assertIn("--wtg 或 --curves-json", res.message)

    def _fake_parse(self, sets=None):
        sets = sets or [(1.225, [(3.0, 0.0, 0.8), (12.0, 6250.0, 0.2)])]
        curves = [{"air_density": rho,
                   "points": [{"wind_speed": s, "power_kw": p, "thrust_ct": c}
                              for s, p, c in points]} for rho, points in sets]
        return t.ImportResult(True, t.ImportCode.OK, "ok", data={
            "curves": curves,
            "points": curves[0]["points"],
            "wtg_meta": {"path": "a.wtg", "description": "WT6250D220 (6250 kW)",
                         "manufacturer": "CRRC", "rotor_diameter": 220.0,
                         "suggested_heights": [125.0],
                         "air_density": curves[0]["air_density"],
                         "points": len(curves[0]["points"]),
                         "curves": [{"air_density": c["air_density"],
                                     "points": len(c["points"])} for c in curves]}})

    def _blob_ok(self):
        return t.ImportResult(True, t.ImportCode.OK, "ok",
                              data={"power_blob": b"\x01p", "thrust_blob": b"\x01t",
                                    "kv": {"STATUS": "OK"}})

    def test_run_add_version_dry_run_writes_plan_files(self):
        db = self._db()
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(t, "_query_rows", side_effect=db.query), \
                    mock.patch.object(t, "parse_wtg", return_value=self._fake_parse()), \
                    mock.patch.object(t, "build_blobs", return_value=self._blob_ok()), \
                    mock.patch.object(t, "_run_sql") as run_sql:
                res = t.run(_spec(), Path("a.wtg"), self.DB, apply=False,
                            on_existing="add-version", out_dir=Path(tmp))
                run_sql.assert_not_called()
            self.assertTrue(res.ok, res.message)
            self.assertIn("dry-run", res.message)
            self.assertEqual(res.data["plan"]["curve_count"], 1)
            self.assertEqual(res.data["version_action"], "insert")
            for name in ("plan.json", "apply.sql", "rollback.sql"):
                self.assertTrue((Path(tmp) / name).exists(), name)
            plan_json = json.loads((Path(tmp) / "plan.json").read_text(encoding="utf-8"))
            self.assertEqual(plan_json["plan"]["version_name"], "Cp0.500")
            self.assertTrue(plan_json["plan"]["curves"])
            self.assertTrue(plan_json["curves"][0]["self_check"])

    def test_run_add_version_apply_uses_single_transaction(self):
        db = self._db()
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(t, "_query_rows", side_effect=db.query), \
                    mock.patch.object(t, "parse_wtg", return_value=self._fake_parse()), \
                    mock.patch.object(t, "build_blobs", return_value=self._blob_ok()), \
                    mock.patch.object(t, "_run_sql",
                                      side_effect=_run_stub(db)) as run_sql:
                res = t.run(_spec(), Path("a.wtg"), self.DB, apply=True,
                            on_existing="add-version", out_dir=Path(tmp))
            self.assertTrue(res.ok, res.message)
            self.assertEqual(run_sql.call_count, 1)
            self.assertIn("BEGIN TRANSACTION", run_sql.call_args[0][1])
            self.assertEqual(len(db.rows_of("power-1", "Cp0.500")), 1)
            self.assertEqual(len(db.rows_of("thrust-1", "Cp0.500")), 1)

    def test_run_add_version_skip_policy_writes_no_sql(self):
        db = self._db()
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(t, "_query_rows", side_effect=db.query), \
                    mock.patch.object(t, "parse_wtg", return_value=self._fake_parse()), \
                    mock.patch.object(t, "build_blobs") as build_blobs, \
                    mock.patch.object(t, "_run_sql") as run_sql:
                res = t.run(_spec(version="Cp0.429"), Path("a.wtg"), self.DB,
                            apply=True, on_existing="add-version",
                            version_on_existing="skip", out_dir=Path(tmp))
                build_blobs.assert_not_called()
                run_sql.assert_not_called()
            self.assertTrue(res.ok)
            self.assertEqual(res.code, t.ImportCode.SKIPPED)

    def test_run_add_version_rejects_mixed_versions(self):
        sources = [t.CurveSource(Path("a.wtg"), version_name="v1"),
                   t.CurveSource(Path("b.wtg"), version_name="v2")]
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(t, "_query_rows", side_effect=self._db().query), \
                    mock.patch.object(t, "parse_wtg", return_value=self._fake_parse()):
                res = t.run(_spec(), Path(""), self.DB, apply=False,
                            on_existing="add-version", out_dir=Path(tmp),
                            curve_sources=sources)
        self.assertEqual(res.code, t.ImportCode.INPUT)
        self.assertIn("一次只写一个版本", res.message)


class TestTurbineExistingReference(unittest.TestCase):
    """W19：机型库直接选用——两侧（版本行 + 曲线 Version）一致才算可用，不写行。"""

    DB = "MUPLocalDb_mupx_verify"

    def _db(self, **overrides):
        base = dict(curves=[_curve("power-1", "Cp0.429", 1.225, "c-old-p", b"\x00p"),
                            _curve("thrust-1", "Cp0.429", 1.225, "c-old-t", b"\x00t")],
                    versions=[{"id": "version-1", "name": "Cp0.429", "type": "old-id"}])
        base.update(overrides)
        return _FakeVersionDb(**base)

    def test_resolves_by_name_and_returns_skipped(self):
        db = self._db()
        with mock.patch.object(t, "_query_rows", side_effect=db.query):
            res = t.build_existing_reference_plan(
                self.DB, "WT6250D220-Test", "Cp0.429")
        self.assertTrue(res.ok, res.message)
        self.assertEqual(res.code, t.ImportCode.SKIPPED)
        self.assertTrue(res.data["verified"])
        self.assertEqual(res.data["plan"]["insert_count"], 0)
        self.assertEqual(res.data["plan"]["mode"], "verify-existing")
        self.assertEqual(res.data["plan"]["wttype_id"], "old-id")
        self.assertEqual(res.data["plan"]["version_id"], "version-1")
        self.assertEqual(res.data["plan"]["power_curve_rows"], 1)
        self.assertEqual(res.data["plan"]["thrust_curve_rows"], 1)
        self.assertTrue(res.data["plan"]["consistent"])
        self.assertIn("曲线侧一致", res.message)

    def test_missing_version_is_precondition_with_available_list(self):
        db = self._db()
        with mock.patch.object(t, "_query_rows", side_effect=db.query):
            res = t.build_existing_reference_plan(self.DB, "WT6250D220-Test", "Cp9.999")
        self.assertFalse(res.ok)
        self.assertEqual(res.code, t.ImportCode.PRECONDITION)
        self.assertIn("Cp0.429", res.message)

    def test_version_row_without_curves_is_precondition(self):
        """版本行有、曲线没有 = 370e290 的伪版本：MUP 选不出曲线，引用必须拒绝。"""
        db = self._db(curves=[], versions=[{"id": "version-1", "name": "Cp0.429",
                                           "type": "old-id"}])
        with mock.patch.object(t, "_query_rows", side_effect=db.query):
            res = t.build_existing_reference_plan(self.DB, "WT6250D220-Test", "Cp0.429")
        self.assertFalse(res.ok)
        self.assertEqual(res.code, t.ImportCode.PRECONDITION)
        self.assertIn("曲线侧", res.message)
        self.assertIn("add-version", res.message)

    def test_curves_without_version_row_is_precondition(self):
        db = self._db(versions=[])
        with mock.patch.object(t, "_query_rows", side_effect=db.query):
            res = t.build_existing_reference_plan(self.DB, "WT6250D220-Test", "Cp0.429")
        self.assertFalse(res.ok)
        self.assertEqual(res.code, t.ImportCode.PRECONDITION)
        self.assertIn("曲线侧存在同名 Version", res.message)

    def test_version_id_takes_priority_over_name(self):
        db = self._db()
        with mock.patch.object(t, "_query_rows", side_effect=db.query):
            res = t.build_existing_reference_plan(
                self.DB, "WT6250D220-Test", "ignored", version_id="version-1")
        self.assertTrue(res.ok, res.message)
        self.assertEqual(res.data["plan"]["version_name"], "Cp0.429")

    def test_noise_version_reference_is_rejected(self):
        """Type=1 噪声版本不能当性能曲线版本「直接选用」。"""
        db = self._db(versions=[{"id": "noise-1", "name": "N1",
                                 "type": "old-id", "vtype": 1}])
        with mock.patch.object(t, "_query_rows", side_effect=db.query):
            res = t.build_existing_reference_plan(self.DB, "WT6250D220-Test", "N1")
        self.assertFalse(res.ok)
        self.assertEqual(res.code, t.ImportCode.PRECONDITION)
        self.assertIn("噪声版本", res.message)

    def test_run_verify_existing_dry_run_and_apply_write_zero_rows(self):
        for apply in (False, True):
            db = self._db()
            with tempfile.TemporaryDirectory() as tmp, \
                    mock.patch.object(t, "_query_rows", side_effect=db.query), \
                    mock.patch.object(t, "_run_sql") as run_sql:
                res = t.run(t.TurbineSpec(name="WT6250D220-Test",
                                          version_name="Cp0.429"),
                            Path(""), self.DB, apply=apply,
                            verify_existing=True,
                            existing_type="WT6250D220-Test",
                            existing_version="Cp0.429",
                            out_dir=Path(tmp))
                self.assertTrue(res.ok, res.message)
                self.assertEqual(res.code, t.ImportCode.SKIPPED)
                run_sql.assert_not_called()
                self.assertIn("沿用库内机型", res.message)
                self.assertTrue((Path(tmp) / "plan.json").exists())

    def test_resolve_type_id_first_ambiguous_name_rejected(self):
        def rows(_db, sql):
            if sql.strip().startswith("SELECT TOP 2 t.Id"):
                return [_existing_row("a"), _existing_row("b")]
            return _probe_rows(_db, sql)

        with mock.patch.object(t, "_query_rows", side_effect=rows):
            facts = t._resolve_type(self.DB, None, "Dup")
        self.assertTrue(facts["duplicate"])
        self.assertFalse(facts["skip_ok"])

class TestSqlTextTurbineBatchB(unittest.TestCase):
    """批次B：turbine 面中文名 hex 形状钉死（写侧 WTType/WTTypeVersion/曲线 Version
    + 读侧同名查重），ASCII 维持 N'...'（计划形状零变化）。"""

    def _plan(self, tmp, spec):
        with mock.patch.object(t, "_query_rows", return_value=[]) as m:
            parsed = t.parse_wtg(_write_wtg(Path(tmp) / "a.wtg", points=GOLDEN_POINTS))
            wtg = t.WindTurbineFile(
                path=Path(tmp) / "a.wtg",
                description=parsed.data["wtg_meta"]["description"],
                manufacturer=parsed.data["wtg_meta"]["manufacturer"],
                rotor_diameter=parsed.data["wtg_meta"]["rotor_diameter"],
                suggested_heights=parsed.data["wtg_meta"]["suggested_heights"],
                air_density=parsed.data["wtg_meta"]["air_density"],
                points=[t.CurvePoint(**p) for p in parsed.data["points"]])
            planned = t.build_plan(spec, wtg, t.derive_design(wtg.points),
                                   b"\x01power", b"\x02thrust", "MUPLocalDb_zh_verify",
                                   owner_id="owner-1")
            self.assertTrue(planned.ok, planned.message)
            return planned.data["plan_obj"], m

    @staticmethod
    def _hex_of(text):
        return "CONVERT(nvarchar(max), 0x%s)" % text.encode("utf-16-le").hex().upper()

    def test_chinese_user_text_columns_use_hex(self):
        spec = t.TurbineSpec(name="样例机型", version_name="样例版本",
                             turbine_model="样例型号", country="中国",
                             description="Excel 样例机型", currency="人民币",
                             owner_id="owner-1")
        with tempfile.TemporaryDirectory() as tmp:
            plan, query = self._plan(tmp, spec)
        # 读侧同名查重 WHERE
        dedupe_sql = query.call_args_list[0].args[1]
        self.assertIn("WHERE t.Name=" + self._hex_of("样例机型"), dedupe_sql)
        # 写侧：WTType.Name/TurbineModel/Country/Description/Currency、
        # 两条曲线的 Version、WTTypeVersion.Name 全部 hex
        for text in ("样例机型", "样例型号", "中国", "Excel 样例机型",
                     "人民币", "样例版本"):
            self.assertIn(self._hex_of(text), plan.sql, text)
        # GUID/Discriminator 维持 N'...'（抽一份金样判别值）
        self.assertIn("N'MUPWindTurbineTypeAirDensityTurbulenceIntensityCurve'", plan.sql)

    def test_ascii_user_text_columns_keep_n_literal(self):
        spec = t.TurbineSpec(name="WT6250D220-Test", version_name="Cp0.429",
                             turbine_model="WT6250D220", country="CN",
                             description="sample", currency="EUR",
                             owner_id="owner-1")
        with tempfile.TemporaryDirectory() as tmp:
            plan, query = self._plan(tmp, spec)
        dedupe_sql = query.call_args_list[0].args[1]
        self.assertIn("WHERE t.Name=N'WT6250D220-Test'", dedupe_sql)
        self.assertNotIn("CONVERT(nvarchar", plan.sql)
        self.assertIn("N'Cp0.429'", plan.sql)
        self.assertIn("N'EUR'", plan.sql)


class TestTurbineRunSqlAuthAndGuards(unittest.TestCase):
    """P1-2: turbine _run_sql 认证通道与 MUP_PROD_DBS 门禁测试（fake subprocess，不连库）。

    sqlcmd 的唯一执行者是 mup_sql（t._run_sql 只是委托），所以截获点是 mup_sql.subprocess。
    """

    def test_run_sql_argv_contains_user_not_password(self):
        with tempfile.TemporaryDirectory() as tmp:
            pwd_file = Path(tmp) / "pw.txt"
            pwd = "TurbineSecretPwd!123"
            pwd_file.write_text(pwd + "\n", encoding="utf-8")

            seen = {}

            class FakeProc:
                returncode = 0
                stdout = b""
                stderr = b""

            def fake_run(command, **kwargs):
                seen["command"] = list(command)
                seen["env"] = kwargs.get("env")
                return FakeProc()

            with unittest.mock.patch.dict(os.environ, {
                "MUP_SQL_USER": "sa",
                "MUP_SQL_PASSWORD_FILE": str(pwd_file),
            }), unittest.mock.patch.object(t.mup_sql.subprocess, "run", side_effect=fake_run):
                ok, _out, _err = t._run_sql("MUPLocalDb_mupx_verify", "SELECT 1")

            self.assertTrue(ok)
            cmd = seen["command"]
            self.assertIn("-U", cmd)
            self.assertEqual(cmd[cmd.index("-U") + 1], "sa")
            self.assertNotIn(pwd, cmd)

    def test_run_sql_env_contains_sqlcmdpassword(self):
        with tempfile.TemporaryDirectory() as tmp:
            pwd_file = Path(tmp) / "pw.txt"
            pwd = "TurbineEnvPwd@2026"
            pwd_file.write_text(pwd + "\n", encoding="utf-8")

            seen = {}

            class FakeProc:
                returncode = 0
                stdout = b""
                stderr = b""

            def fake_run(command, **kwargs):
                seen["env"] = kwargs.get("env")
                return FakeProc()

            with unittest.mock.patch.dict(os.environ, {
                "MUP_SQL_USER": "sa",
                "MUP_SQL_PASSWORD_FILE": str(pwd_file),
            }), unittest.mock.patch.object(t.mup_sql.subprocess, "run", side_effect=fake_run):
                t._run_sql("MUPLocalDb_mupx_verify", "SELECT 1")

            self.assertIsNotNone(seen.get("env"))
            self.assertEqual(seen["env"].get("SQLCMDPASSWORD"), pwd)

    def test_run_sql_returns_failure_when_user_set_but_no_password_file(self):
        """MUP_SQL_USER 设置、MUP_SQL_PASSWORD_FILE 未设 → 返回 (False, "", reason)，不抛异常。"""
        with unittest.mock.patch.dict(os.environ, {"MUP_SQL_USER": "sa"}, clear=False):
            os.environ.pop("MUP_SQL_PASSWORD_FILE", None)
            ok, out, err = t._run_sql("MUPLocalDb_mupx_verify", "SELECT 1")

        self.assertFalse(ok)
        self.assertEqual(out, "")
        self.assertNotEqual(err, "")

    def test_turbine_guard_mupdb_configured_in_prod_dbs(self):
        """设置 MUP_PROD_DBS=MUPDB 后：
        1. apply_plan("MUPDB", ..., allow_prod=True) 与其余写者同口径——生产库由
           显式授权放行，不再被副本后缀白名单二次拦截（旧 turbine 独有缺陷）；
        2. allow_prod=False 被生产库门禁拦截；
        3. MUPDB_intranet_verify 放行门禁。
        """
        import mup_sql
        with unittest.mock.patch.dict(os.environ, {"MUP_PROD_DBS": "MUPDB"}):
            self.assertTrue(mup_sql.is_prod_db("MUPDB"))

            # 1. allow_prod=True：门禁放行，真的走到 _run_sql（这里注入失败以证明到达写入）
            plan = mock.Mock(sql="SELECT 1")
            with mock.patch.object(t, "_run_sql", return_value=(False, "", "boom")):
                res_allow = t.apply_plan("MUPDB", plan, allow_prod=True)
            self.assertFalse(res_allow.ok)
            self.assertEqual(res_allow.code, t.ImportCode.DB_WRITE)
            self.assertIn("写库失败", res_allow.message)

            # 2. allow_prod=False → DB_GUARD 生产库拒绝
            res_deny = t.apply_plan("MUPDB", None, allow_prod=False)
            self.assertFalse(res_deny.ok)
            self.assertEqual(res_deny.code, t.ImportCode.DB_GUARD)
            self.assertIn("拒绝写生产库", res_deny.message)

            # 3. MUPDB_intranet_verify 放行门禁
            self.assertFalse(mup_sql.is_prod_db("MUPDB_intranet_verify"))
            self.assertTrue(t.apply_ok("MUPDB_intranet_verify"))


class TestApplyPlanVerifyRollback(unittest.TestCase):
    """P0-5：verify 失败 → 自动执行 rollback.sql 并把回滚结果写进负载（P2-C 范式）。

    守卫现状复核（2026-11-14）：apply_plan 已有 is_prod_db（allow_prod 显式开关）与
    apply_ok 两道闸，清单里「turbine apply_plan 绕过 apply_ok」这一半不成立——本类只
    钉死新补的回滚分支，不为已满足的点造改动。
    """

    def _plan(self, tmp):
        """打桩 _query_rows（无同名冲突 + 显式 owner），纯离线生成计划。"""
        with mock.patch.object(t, "_query_rows", return_value=[]):
            spec = t.TurbineSpec(name="WT6250D220-Test", version_name="Cp0.429",
                                 turbine_model="WT6250D220", owner_id="owner-1")
            parsed = t.parse_wtg(_write_wtg(Path(tmp) / "a.wtg", points=GOLDEN_POINTS))
            self.assertTrue(parsed.ok)
            meta = parsed.data["wtg_meta"]
            wtg = t.WindTurbineFile(
                path=Path(tmp) / "a.wtg", description=meta["description"],
                manufacturer=meta["manufacturer"], rotor_diameter=meta["rotor_diameter"],
                suggested_heights=meta["suggested_heights"], air_density=meta["air_density"],
                points=[t.CurvePoint(**p) for p in parsed.data["points"]])
            planned = t.build_plan(spec, wtg, t.derive_design(wtg.points),
                                   b"\x01power", b"\x02thrust",
                                   "MUPLocalDb_mupx_verify", owner_id="owner-1")
            self.assertTrue(planned.ok, planned.message)
            plan = planned.data["plan_obj"]
            self.assertTrue(plan.rollback_sql)
            return plan

    def _fail_verify(self):
        return t.ImportResult(False, t.ImportCode.VERIFY, "写后校验不一致",
                              data={"counts": [0, 1]})

    def test_verify_failure_executes_rollback(self):
        with tempfile.TemporaryDirectory() as tmp:
            plan = self._plan(tmp)
            with mock.patch.object(t, "_run_sql", side_effect=[
                    (True, "", ""), (True, "(12 rows affected)", "")]) as run_sql, \
                    mock.patch.object(t, "_verify", return_value=self._fail_verify()):
                res = t.apply_plan("MUPLocalDb_mupx_verify", plan)
            self.assertFalse(res.ok)
            self.assertEqual(res.code, t.ImportCode.VERIFY)
            self.assertEqual(run_sql.call_count, 2)
            self.assertEqual(run_sql.call_args_list[1][0][1], plan.rollback_sql)
            self.assertTrue(res.data["rollback"]["executed"])
            self.assertTrue(res.data["rollback"]["ok"])
            self.assertEqual(res.data["verify_message"], "写后校验不一致")
            self.assertIn("写后校验失败（写后校验不一致），已自动回滚", res.message)

    def test_rollback_failure_reports_manual_intervention(self):
        with tempfile.TemporaryDirectory() as tmp:
            plan = self._plan(tmp)
            with mock.patch.object(t, "_run_sql", side_effect=[
                    (True, "", ""), (False, "", "perm denied")]), \
                    mock.patch.object(t, "_verify", return_value=self._fail_verify()):
                res = t.apply_plan("MUPLocalDb_mupx_verify", plan)
            self.assertFalse(res.ok)
            self.assertEqual(res.code, t.ImportCode.VERIFY)
            self.assertIn("且自动回滚失败（需人工介入）", res.message)
            self.assertFalse(res.data["rollback"]["ok"])
            self.assertEqual(res.data["rollback"]["error"], "perm denied")
            self.assertEqual(res.data["verify_message"], "写后校验不一致")

    def test_verify_pass_keeps_untouched_behavior(self):
        """verify 通过时行为不变：不执行回滚、原样返回 _verify 的结果。"""
        with tempfile.TemporaryDirectory() as tmp:
            plan = self._plan(tmp)
            ok = t.ImportResult(True, t.ImportCode.OK, "写后校验通过", data={"counts": [1]})
            with mock.patch.object(t, "_run_sql", return_value=(True, "", "")) as run_sql, \
                    mock.patch.object(t, "_verify", return_value=ok):
                res = t.apply_plan("MUPLocalDb_mupx_verify", plan)
            self.assertTrue(res.ok)
            run_sql.assert_called_once()
            run_sql.assert_called_with("MUPLocalDb_mupx_verify", plan.sql)
            self.assertNotIn("rollback", res.data)


class TestParseWtgCache(unittest.TestCase):
    def setUp(self):
        t._clear_wtg_cache()

    def tearDown(self):
        t._clear_wtg_cache()

    def test_cache_hit_avoids_reparse(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = _write_wtg(Path(tmp) / "cached.wtg", points=GOLDEN_POINTS)
            with mock.patch("xml.etree.ElementTree.parse", wraps=ET.parse) as mocked_parse:
                res1 = t.parse_wtg(p)
                self.assertTrue(res1.ok)
                self.assertEqual(mocked_parse.call_count, 1)

                res2 = t.parse_wtg(p)
                self.assertTrue(res2.ok)
                self.assertEqual(mocked_parse.call_count, 1)
                self.assertEqual(res1.data["wtg_meta"], res2.data["wtg_meta"])

    def test_mtime_change_invalidates_cache(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = _write_wtg(Path(tmp) / "mtime.wtg", points=GOLDEN_POINTS)
            with mock.patch("xml.etree.ElementTree.parse", wraps=ET.parse) as mocked_parse:
                res1 = t.parse_wtg(p)
                self.assertTrue(res1.ok)
                self.assertEqual(mocked_parse.call_count, 1)

                # 修改 mtime 触发失效
                st = p.stat()
                new_mtime = st.st_mtime + 10.0
                os.utime(p, (new_mtime, new_mtime))

                res2 = t.parse_wtg(p)
                self.assertTrue(res2.ok)
                self.assertEqual(mocked_parse.call_count, 2)

    def test_failed_parse_is_not_cached(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "invalid.wtg"
            p.write_text("<invalid>xml", encoding="utf-8")
            with mock.patch("xml.etree.ElementTree.parse", wraps=ET.parse) as mocked_parse:
                res1 = t.parse_wtg(p)
                self.assertFalse(res1.ok)
                self.assertEqual(mocked_parse.call_count, 1)

                res2 = t.parse_wtg(p)
                self.assertFalse(res2.ok)
                self.assertEqual(mocked_parse.call_count, 2)

    def test_mutation_of_returned_object_does_not_pollute_cache(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = _write_wtg(Path(tmp) / "mutate.wtg", points=GOLDEN_POINTS)
            res1 = t.parse_wtg(p)
            self.assertTrue(res1.ok)
            orig_ws = res1.data["points"][0]["wind_speed"]

            # 修改调用方拿到的对象
            res1.data["points"][0]["wind_speed"] = 999.0
            res1.data["wtg_meta"]["description"] = "MUTATED"

            res2 = t.parse_wtg(p)
            self.assertTrue(res2.ok)
            self.assertEqual(res2.data["points"][0]["wind_speed"], orig_ws)
            self.assertNotEqual(res2.data["wtg_meta"]["description"], "MUTATED")

    def test_fifo_eviction_when_cache_limit_exceeded(self):
        with tempfile.TemporaryDirectory() as tmp:
            paths = []
            for i in range(18):
                p = _write_wtg(Path(tmp) / f"wtg_{i}.wtg", points=GOLDEN_POINTS)
                paths.append(p)
                t.parse_wtg(p)

            self.assertEqual(len(t._WTG_CACHE), t._WTG_CACHE_MAX_ENTRIES)
            self.assertEqual(len(t._WTG_CACHE), 16)
            key0 = (str(paths[0].resolve()), paths[0].stat().st_mtime_ns, paths[0].stat().st_size)
            self.assertNotIn(key0, t._WTG_CACHE)
            key17 = (str(paths[17].resolve()), paths[17].stat().st_mtime_ns, paths[17].stat().st_size)
            self.assertIn(key17, t._WTG_CACHE)


class TestTurbineOwnerLogin(unittest.TestCase):
    """多账号库：主 turbine 解析器也接受 --owner-login，并落到 spec 上。"""

    def test_parser_accepts_owner_login(self):
        args = t._build_parser().parse_args([
            "--db", "MUPLocalDb_x_verify", "--name", "WT1", "--version-name", "V1",
            "--wtg", "x.wtg", "--owner-login", "operator_t",
        ])
        self.assertEqual(args.owner_login, "operator_t")

    def test_pick_owner_delegate_forwards_login(self):
        with mock.patch.object(t.mw, "_pick_owner", return_value=("id-a", "")) as pick:
            owner, err = t._pick_owner("MUPLocalDb_x_verify", None, "operator_t")
        self.assertEqual((owner, err), ("id-a", ""))
        pick.assert_called_once_with("MUPLocalDb_x_verify", None, "operator_t")


if __name__ == "__main__":
    unittest.main()

