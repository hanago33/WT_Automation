# encoding: utf-8
"""mup_turbine_import 纯函数测试（不写库、不起 PowerShell 宿主）。

PS 序列化宿主与金样逐字节比对走可选集成测试（WT_TURBINE_PS_IT=1），
数据库写测只在副本库（见 99_synthesis/2026-11-04-turbine-import-api-zcode.md）。
"""
import os
import shutil
import sys
import tempfile
import unittest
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


GOLDEN_POINTS = "".join(
    '      <DataPoint WindSpeed="{s}" PowerOutput="{p}" ThrustCoEfficient="{c}"/>\n'.format(
        s=3.0 + 0.5 * i,
        p=[0.0, 42.0, 115.0, 235.0, 410.0, 645.0, 950.0, 1330.0, 1800.0, 2370.0, 3050.0,
           3830.0, 4700.0, 5600.0, 6250.0][i] if i < 15 else 6250.0,
        c=round(0.82 - 0.01 * i, 2))
    for i in range(35))


def _existing_row(row_id="old-id", turbine_model="WT6250D220", complete=True):
    """probe_existing_type 的 10 列查询结果（Id/model/四引用/四计数）。"""
    refs = ["cert-1", "design-1", "power-1", "thrust-1"] if complete else ["", "", "", ""]
    counts = ["1", "1", "1", "1"] if complete else ["0", "0", "0", "0"]
    return [row_id, turbine_model] + refs + counts


def _existing_id_row(row_id="old-id", name="WT6250D220-Test",
                     turbine_model="WT6250D220", complete=True):
    """_type_by_id 的 11 列查询结果（Id/Name/model/四引用/四计数）。"""
    refs = ["cert-1", "design-1", "power-1", "thrust-1"] if complete else ["", "", "", ""]
    counts = ["1", "1", "1", "1"] if complete else ["0", "0", "0", "0"]
    return [row_id, name, turbine_model] + refs + counts


def _probe_rows(db, sql):
    """同名探测 / 版本 / 归档名冲突 / 写后校验的 SQL 桩（按 SQL 形状分派）。"""
    s = sql.strip()
    # _verify_version：两条标量计数，期望 [1, 1]
    if s.startswith("SELECT (SELECT COUNT(*) FROM dbo.WTTypeVersion"):
        return [[1, 1]]
    if s.startswith("SELECT COUNT(*) FROM dbo.WTTypeVersion"):
        return [[1]]
    if s.startswith("SELECT Name, Id FROM dbo.WTTypeVersion"):
        return [["Cp0.429", "version-1"]]
    if s.startswith("SELECT TOP 1 Id FROM dbo.WTTypeVersion"):
        return []          # 版本归档名未被占用
    if s.startswith("SELECT TOP 1 Id FROM dbo.Identities"):
        return [["owner-1"]]
    if s.startswith("SELECT TOP 1 Id FROM dbo.WTType WHERE Name="):
        return []          # 整型归档名未被占用
    if s.startswith("SELECT t.Id, ISNULL(t.Name"):
        return [_existing_id_row()]   # _type_by_id
    if s.startswith("SELECT TOP 2 t.Id"):
        return [_existing_row()]      # probe_existing_type（10 列）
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
        """打桩 _query_rows（无同名冲突 + 显式 owner），纯离线生成 12 行计划。"""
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

    def test_build_plan_12_inserts_in_dependency_order(self):
        with tempfile.TemporaryDirectory() as tmp:
            plan, q = self._plan_with_stub_db(tmp)
            self.assertEqual(q.call_count, 1)  # 仅同名冲突检查；owner 走显式 ID
            order = [ln.split("INSERT INTO dbo.", 1)[1].split(" ", 1)[0]
                     for ln in plan.sql.splitlines() if "INSERT INTO dbo." in ln]
            self.assertEqual(len(order), 12)
            self.assertEqual(order[-1], "WTTypeVersion")   # 版本行是 WTType 的子行，最后写
            self.assertEqual(order[-2], "WTType")
            self.assertEqual(order[:4], ["WTTypeCurveCollection"] * 4)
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
            # 回滚为逆序（版本 → 主表 → 曲线 → … → 集合）
            r_order = [ln.split("DELETE FROM dbo.", 1)[1].split(" ", 1)[0]
                       for ln in plan.rollback_sql.splitlines() if "DELETE FROM dbo." in ln]
            self.assertEqual(r_order[0], "WTTypeVersion")
            self.assertEqual(r_order[1], "WTType")
            self.assertEqual(r_order[-1], "WTTypeCurveCollection")
            # 无库级落点仅入档
            self.assertEqual(plan.not_persisted.get("manufacturer"), "CRRC")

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

    def test_run_dry_run_end_to_end_with_ps(self):
        """PowerShell 可用时的完整 dry-run（不写库）；CI 无 PS 时跳过。"""
        if not shutil.which("powershell"):
            self.skipTest("powershell unavailable")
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
        self.assertEqual(plan.sql.count("INSERT INTO dbo."), 12)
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


class TestTurbineAddVersion(unittest.TestCase):
    """W19：同机型多性能曲线版本（只追加 WTTypeVersion 元数据行）。"""

    DB = "MUPLocalDb_mupx_verify"

    def _build(self, version="Cp0.500", policy="fail", type_id=None,
               rows=None):
        rows = rows or _probe_rows
        with mock.patch.object(t, "_query_rows", side_effect=rows):
            return t.build_version_plan(
                self.DB, "WT6250D220-Test", version, type_id=type_id,
                owner_id="owner-1", version_on_existing=policy)

    def test_add_version_inserts_exactly_one_version_row(self):
        res = self._build()
        self.assertTrue(res.ok, res.message)
        self.assertEqual(res.code, t.ImportCode.OK)
        plan = res.data["plan_obj"]
        self.assertEqual(plan.mode, "add-version")
        self.assertEqual(plan.wttype_id, "old-id")
        self.assertEqual(plan.version_name, "Cp0.500")
        self.assertEqual(plan.sql.count("INSERT INTO dbo."), 1)
        self.assertIn("INSERT INTO dbo.WTTypeVersion", plan.sql)
        for table in ("WTTypeDesign", "WTTypeCertification", "WTTypeCurve",
                      "WTTypeHubCollection", "WTTypeDocumentCollection"):
            self.assertNotIn("INSERT INTO dbo." + table, plan.sql)
        self.assertNotIn("UPDATE dbo.WTTypeVersion", plan.sql)
        self.assertIn("BEGIN TRANSACTION", plan.sql)
        self.assertIn("COMMIT", plan.sql)
        payload = res.data["plan"]
        self.assertEqual(payload["insert_count"], 1)
        self.assertIn("schema_limitation", payload["not_persisted"])
        self.assertIn("metadata-only", payload["not_persisted"]["schema_limitation"])

    def test_add_version_rollback_deletes_only_new_row(self):
        plan = self._build().data["plan_obj"]
        self.assertIn("DELETE FROM dbo.WTTypeVersion WHERE Id=", plan.rollback_sql)
        self.assertEqual(plan.rollback_sql.count("DELETE FROM dbo."), 1)
        self.assertNotIn("DELETE FROM dbo.WTType ", plan.rollback_sql)
        self.assertNotIn("DELETE FROM dbo.WTType;", plan.rollback_sql)
        self.assertIn(plan.version_id, plan.rollback_sql)

    def test_existing_version_fail_is_conflict(self):
        res = self._build(version="Cp0.429", policy="fail")
        self.assertFalse(res.ok)
        self.assertEqual(res.code, t.ImportCode.CONFLICT)
        self.assertIn("已存在版本", res.message)

    def test_existing_version_skip_returns_skipped(self):
        res = self._build(version="Cp0.429", policy="skip")
        self.assertTrue(res.ok)
        self.assertEqual(res.code, t.ImportCode.SKIPPED)
        self.assertTrue(res.data["skipped"])
        self.assertNotIn("plan_obj", res.data)
        self.assertEqual(res.data["version_names"], ["Cp0.429"])

    def test_existing_version_replace_archives_then_inserts(self):
        res = self._build(version="Cp0.429", policy="replace-version")
        self.assertTrue(res.ok, res.message)
        plan = res.data["plan_obj"]
        self.assertEqual(plan.mode, "replace-version")
        archived = plan.archived["archived_name"]
        self.assertTrue(archived.startswith("Cp0.429~old-"))
        self.assertIn("UPDATE dbo.WTTypeVersion SET Name=", plan.sql)
        self.assertIn(archived, plan.sql)
        self.assertEqual(plan.sql.count("INSERT INTO dbo."), 1)
        # 回滚：先删新行，再把归档名恢复
        self.assertLess(plan.rollback_sql.index("DELETE FROM dbo.WTTypeVersion"),
                        plan.rollback_sql.index("UPDATE dbo.WTTypeVersion SET Name="))
        self.assertIn("Cp0.429", plan.rollback_sql)
        self.assertIn(archived, plan.rollback_sql)

    def test_version_name_case_insensitive_match(self):
        res = self._build(version="cp0.429", policy="fail")
        self.assertEqual(res.code, t.ImportCode.CONFLICT)

    def test_missing_type_is_precondition(self):
        def rows(db, sql):
            if "FROM dbo.WTType t WHERE t.Name=" in sql:
                return []
            return _probe_rows(db, sql)

        res = self._build(rows=rows)
        self.assertFalse(res.ok)
        self.assertEqual(res.code, t.ImportCode.PRECONDITION)
        self.assertEqual(res.exit_code(), 7)
        self.assertIn("add-version 要求 WTType 已存在", res.message)

    def test_incomplete_type_blocks_add_version(self):
        def rows(db, sql):
            if "FROM dbo.WTType t WHERE t.Name=" in sql:
                return [_existing_row(complete=False)]
            return _probe_rows(db, sql)

        res = self._build(rows=rows)
        self.assertEqual(res.code, t.ImportCode.CONFLICT)
        self.assertIn("不能安全追加版本", res.message)

    def test_invalid_version_policy_is_input(self):
        res = self._build(policy="replace")
        self.assertEqual(res.code, t.ImportCode.INPUT)
        self.assertIn("version_on_existing", res.message)

    def test_blank_or_too_long_version_name_is_input(self):
        self.assertEqual(self._build(version="  ").code, t.ImportCode.INPUT)
        self.assertEqual(self._build(version="x" * 251).code, t.ImportCode.INPUT)

    def test_version_list_read_failure_is_db_guard(self):
        def rows(db, sql):
            if sql.strip().startswith("SELECT Name, Id FROM dbo.WTTypeVersion"):
                raise RuntimeError("boom")
            return _probe_rows(db, sql)

        res = self._build(rows=rows)
        self.assertEqual(res.code, t.ImportCode.DB_GUARD)
        self.assertIn("既有版本列表", res.message)

    def test_archive_name_probe_failure_is_db_guard(self):
        def rows(db, sql):
            if sql.strip().startswith("SELECT TOP 1 Id FROM dbo.WTTypeVersion"):
                raise RuntimeError("perm denied")
            return _probe_rows(db, sql)

        res = self._build(version="Cp0.429", policy="replace-version", rows=rows)
        self.assertEqual(res.code, t.ImportCode.DB_GUARD)
        self.assertIn("归档名", res.message)

    def test_type_id_takes_priority_over_name(self):
        seen = []

        def rows(db, sql):
            seen.append(sql)
            return _probe_rows(db, sql)

        res = self._build(type_id="old-id", rows=rows)
        self.assertTrue(res.ok, res.message)
        self.assertTrue(any(sql.strip().startswith("SELECT t.Id, ISNULL(t.Name")
                            for sql in seen))
        self.assertFalse(any("FROM dbo.WTType t WHERE t.Name=" in sql for sql in seen))

    def test_apply_version_plan_writes_once_and_verifies(self):
        plan = self._build().data["plan_obj"]
        with mock.patch.object(t, "_run_sql", return_value=(True, "", "")) as run_sql, \
                mock.patch.object(t, "_verify_version",
                                  return_value=t.ImportResult(
                                      True, t.ImportCode.OK, "版本写后校验通过")) as verify:
            res = t.apply_version_plan(self.DB, plan)
        self.assertTrue(res.ok, res.message)
        run_sql.assert_called_once_with(self.DB, plan.sql)
        verify.assert_called_once_with(self.DB, plan)

    def test_apply_version_plan_verify_failure_rolls_back(self):
        plan = self._build().data["plan_obj"]
        with mock.patch.object(t, "_run_sql", side_effect=[
                (True, "", ""), (True, "", "")]) as run_sql, \
                mock.patch.object(t, "_verify_version",
                                  return_value=t.ImportResult(
                                      False, t.ImportCode.VERIFY, "写后校验不一致")):
            res = t.apply_version_plan(self.DB, plan)
        self.assertFalse(res.ok)
        self.assertEqual(res.code, t.ImportCode.VERIFY)
        self.assertEqual(run_sql.call_args_list[1][0][1], plan.rollback_sql)
        self.assertTrue(res.data["rollback"]["executed"])
        self.assertIn("已自动回滚", res.message)

    def test_apply_version_plan_rejects_prod_db(self):
        plan = self._build().data["plan_obj"]
        res = t.apply_version_plan("MUPLocalDb", plan)
        self.assertEqual(res.code, t.ImportCode.DB_GUARD)
        self.assertIn("拒绝写生产库", res.message)

    def test_run_add_version_dry_run_writes_plan_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(t, "_query_rows", side_effect=_probe_rows):
                spec = t.TurbineSpec(name="WT6250D220-Test",
                                     version_name="Cp0.500", owner_id="owner-1")
                res = t.run(spec, Path(""), self.DB, apply=False,
                            on_existing="add-version",
                            out_dir=Path(tmp))
            self.assertTrue(res.ok, res.message)
            self.assertIn("dry-run", res.message)
            self.assertEqual(res.code, t.ImportCode.OK)
            self.assertIn("metadata-only", res.data["warning"])
            self.assertTrue((Path(tmp) / "plan.json").exists())
            self.assertTrue((Path(tmp) / "apply.sql").exists())
            self.assertTrue((Path(tmp) / "rollback.sql").exists())

    def test_run_add_version_apply_uses_single_transaction(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(t, "_query_rows", side_effect=_probe_rows), \
                    mock.patch.object(t, "_run_sql",
                                      return_value=(True, "", "")) as run_sql:
                spec = t.TurbineSpec(name="WT6250D220-Test",
                                     version_name="Cp0.500", owner_id="owner-1")
                res = t.run(spec, Path(""), self.DB, apply=True,
                            on_existing="add-version", out_dir=Path(tmp))
            self.assertTrue(res.ok, res.message)
            self.assertEqual(run_sql.call_count, 1)
            self.assertIn("BEGIN TRANSACTION", run_sql.call_args[0][1])


class TestTurbineExistingReference(unittest.TestCase):
    """W19：机型库直接选用——只校验存在，不写任何行。"""

    DB = "MUPLocalDb_mupx_verify"

    def test_resolves_by_name_and_returns_skipped(self):
        with mock.patch.object(t, "_query_rows", side_effect=_probe_rows):
            res = t.build_existing_reference_plan(
                self.DB, "WT6250D220-Test", "Cp0.429")
        self.assertTrue(res.ok, res.message)
        self.assertEqual(res.code, t.ImportCode.SKIPPED)
        self.assertTrue(res.data["verified"])
        self.assertEqual(res.data["plan"]["insert_count"], 0)
        self.assertEqual(res.data["plan"]["mode"], "verify-existing")
        self.assertEqual(res.data["plan"]["wttype_id"], "old-id")
        self.assertEqual(res.data["plan"]["version_id"], "version-1")

    def test_missing_version_is_precondition_with_available_list(self):
        with mock.patch.object(t, "_query_rows", side_effect=_probe_rows):
            res = t.build_existing_reference_plan(
                self.DB, "WT6250D220-Test", "Cp9.999")
        self.assertFalse(res.ok)
        self.assertEqual(res.code, t.ImportCode.PRECONDITION)
        self.assertIn("Cp0.429", res.message)

    def test_version_id_takes_priority_over_name(self):
        with mock.patch.object(t, "_query_rows", side_effect=_probe_rows):
            res = t.build_existing_reference_plan(
                self.DB, "WT6250D220-Test", "ignored",
                version_id="version-1")
        self.assertTrue(res.ok, res.message)
        self.assertEqual(res.data["plan"]["version_name"], "Cp0.429")

    def test_run_verify_existing_dry_run_and_apply_write_zero_rows(self):
        for apply in (False, True):
            with tempfile.TemporaryDirectory() as tmp, \
                    mock.patch.object(t, "_query_rows", side_effect=_probe_rows), \
                    mock.patch.object(t, "_run_sql") as run_sql:
                spec = t.TurbineSpec(name="WT6250D220-Test",
                                     version_name="Cp0.429")
                res = t.run(spec, Path(""), self.DB, apply=apply,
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
        def rows(db, sql):
            if sql.strip().startswith("SELECT TOP 2 t.Id"):
                return [_existing_row("a"), _existing_row("b")]
            return _probe_rows(db, sql)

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
    """P1-2: turbine _run_sql 认证通道与 MUP_PROD_DBS 门禁测试（fake subprocess，不连库）。"""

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
            }), unittest.mock.patch.object(t.subprocess, "run", side_effect=fake_run):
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
            }), unittest.mock.patch.object(t.subprocess, "run", side_effect=fake_run):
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


if __name__ == "__main__":
    unittest.main()

