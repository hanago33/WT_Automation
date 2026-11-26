# encoding: utf-8
"""PCM point rules, PowerShell/.NET round-trip, and element importer integration."""
import base64
import json
import math
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import mup_element_import as el
import mup_pcm as pcm
import mup_sql
import mup_weather_import as mw

HAS_POWERSHELL = shutil.which("powershell") is not None
# Optional byte-exact production sample; supplied by the test environment.
GOLD_M1 = Path(os.environ["MUP_PCM_GOLD_M1"]) if os.environ.get("MUP_PCM_GOLD_M1") else None
GOLD_W1 = Path(__file__).resolve().parent / "fixtures" / "pcm_w1_production.b64"


class TestPointRules(unittest.TestCase):
    def test_mast_point_shape_and_z(self):
        pts = pcm.build_element_points("M1", "中文塔", "mast", 38561055, 3163552,
                                       90, 1322.07726791352)
        self.assertEqual(len(pts), 1)
        p = pts[0]
        self.assertEqual((p.key, p.sub_key, p.posres, p.hz_coord_type),
                         ("MainPoint", "", "-1", "1"))
        self.assertEqual(p.label, "中文塔")
        self.assertEqual((p.x, p.y, p.h), (38561055, 3163552, 90))
        self.assertAlmostEqual(p.z, 1412.07726791352)
        self.assertIsNone(p.id_point)

    def test_turbine_shape_order_labels_and_heights(self):
        pts = pcm.build_element_points("W1", "W" * 28, "turbine", 1, 2, 90, 100)
        self.assertEqual(len(pts), 11)
        self.assertEqual(pts[0].key, "MainPoint")
        self.assertEqual([p.key for p in pts[1:]], ["VirtualProfile"] * 10)
        self.assertEqual([p.h for p in pts[1:]],
                         [20, 40, 60, 80, 100, 120, 140, 160, 180, 200])
        self.assertEqual([p.z for p in pts[1:]],
                         [120, 140, 160, 180, 200, 220, 240, 260, 280, 300])
        self.assertEqual(pts[1].label, "W" * 27 + "#20")
        self.assertEqual(pts[-1].label, "W" * 26 + "#200")
        self.assertTrue(all(len(p.label) <= 30 for p in pts[1:]))
        self.assertEqual(pts[0].label, "W" * 28)

    def test_step_boundary_and_limit(self):
        pts = pcm.build_element_points("W", "W", "turbine", 1, 2, 90, 0,
                                       vp_hmin=20, vp_hmax=21, vp_step=20)
        self.assertEqual(len(pts), 2)  # inclusive hmin only; no partial step beyond hmax
        with self.assertRaises(pcm.PcmError):
            pcm.build_element_points("W", "W", "turbine", 1, 2, 90, 0,
                                     vp_hmin=20, vp_hmax=22000, vp_step=2)

    def test_assign_ids_is_continuous(self):
        elems = [
            pcm.ElementPcm("M", "M", "mast",
                           pcm.build_element_points("M", "M", "mast", 1, 2, 90, 0)),
            pcm.ElementPcm("W", "W", "turbine",
                           pcm.build_element_points("W", "W", "turbine", 1, 2, 90, 0)),
        ]
        got = pcm.assign_ids(elems, 100)
        self.assertEqual([p.id_point for p in got[0].points], [100])
        self.assertEqual([p.id_point for p in got[1].points], list(range(101, 112)))

    def test_input_validation_fail_closed(self):
        for kwargs in ({"height": 0}, {"ground_z": math.inf},
                       {"vp_step": 0}, {"vp_hmax": 10, "vp_hmin": 20}):
            args = dict(element_id="M", label="M", kind="mast", x=1, y=2,
                        height=90, ground_z=100)
            args.update(kwargs)
            with self.assertRaises(pcm.PcmError):
                pcm.build_element_points(**args)
        with self.assertRaises(pcm.PcmError):
            pcm.build_element_points("R", "R", "result", 1, 2, 90, 100)
        with self.assertRaises(pcm.PcmError):
            pcm.assign_ids([], 0)


@unittest.skipUnless(HAS_POWERSHELL, "Windows PowerShell/.NET DataSet host unavailable")
class TestPcmSqlAuthEnv(unittest.TestCase):
    """PCM .NET 宿主的 SQL 认证：与 mup_sql 同口径，口令只进子进程环境。"""

    def test_env_includes_auth_without_ambient_environment(self):
        secret = "{{SECRET_g7hd2k1m}}"
        with tempfile.TemporaryDirectory() as tmp:
            pwd_file = Path(tmp) / "pass.txt"
            pwd_file.write_text(secret + "\n", encoding="utf-8-sig")
            with mock.patch.dict(os.environ, {
                    "MUP_SQL_USER": "sa", "MUP_SQL_PASSWORD_FILE": str(pwd_file),
                    "AMBIENT_SECRET": "should-not-leak"}, clear=False):
                env = pcm._pcm_env()
        self.assertEqual(env.get("MUP_SQL_USER"), "sa")
        self.assertEqual(env.get("SQLCMDPASSWORD"), secret)
        self.assertNotIn("AMBIENT_SECRET", env)

    def test_env_integrated_when_auth_unset(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("MUP_SQL_USER", None)
            os.environ.pop("MUP_SQL_PASSWORD_FILE", None)
            env = pcm._pcm_env()
        self.assertNotIn("MUP_SQL_USER", env)
        self.assertNotIn("SQLCMDPASSWORD", env)

    def test_invalid_auth_pair_fails_closed(self):
        with mock.patch.dict(os.environ, {"MUP_SQL_USER": "sa"}, clear=False):
            os.environ.pop("MUP_SQL_PASSWORD_FILE", None)
            with self.assertRaises(pcm.PcmError) as ctx:
                pcm._pcm_env()
        self.assertEqual(ctx.exception.code, mw.ImportCode.DB_GUARD)
        self.assertNotIn("sa", str(ctx.exception))


class TestPowerShellIntegration(unittest.TestCase):
    def test_mast_gold_blob_is_byte_exact(self):
        if GOLD_M1 is None or not GOLD_M1.is_file():
            self.skipTest("production M1 gold blob unavailable")
        eid = "56535ecb-5526-4da8-94d0-23c73afa782e"
        elem = pcm.ElementPcm(eid, "M1", "mast", pcm.build_element_points(
            eid, "M1", "mast", 38561055, 3163552, 90, 1322.07726791352))
        blob = pcm.serialize(pcm.assign_ids([elem], 1157))[eid]
        self.assertEqual(len(blob), 19503)
        self.assertEqual(blob, GOLD_M1.read_bytes())

    def test_turbine_key_pool_is_byte_exact_and_deserializes_to_11_columns(self):
        """Production reuses one [string] instance per distinct key value."""
        gold = base64.b64decode("".join(GOLD_W1.read_text(encoding="ascii").split()))
        eid = "51d28796-d28d-4f32-830a-c94a9deffa16"
        elem = pcm.ElementPcm(eid, "W1", "turbine", pcm.build_element_points(
            eid, "W1", "turbine", 38556424, 3163553, 90, 1307.38773702327))
        blob = pcm.serialize(pcm.assign_ids([elem], 1091))[eid]
        self.assertEqual(len(gold), 20984)
        self.assertEqual(blob, gold)
        self.assertEqual(blob.count(b"VirtualProfile"), 1)
        rows = pcm.read_rows_from_bytes({eid: blob})[eid]
        self.assertEqual(len(rows), 11)
        self.assertTrue(all(len(row) == len(pcm.COLUMN_NAMES) for row in rows))
        self.assertEqual([row["key"] for row in rows],
                         ["MainPoint"] + ["VirtualProfile"] * 10)
        self.assertEqual([row["idPoint"] for row in rows],
                         [str(cid) for cid in range(1091, 1102)])
        self.assertEqual([row["labelPoint"] for row in rows],
                         ["W1"] + [f"W1#{h}" for h in range(20, 201, 20)])
        self.assertTrue(all(row["subKey"] == "" and row["posres"] == "-1"
                            and row["HZCoordType"] == "1" for row in rows))

    def test_serialize_read_back_all_fields_and_chinese_labels(self):
        mast_label = "中文 塔#1"
        turbine_label = "中文 风机#1"
        mast = pcm.ElementPcm("mast-1", mast_label, "mast", pcm.build_element_points(
            "mast-1", mast_label, "mast", 38561055, 3163552, 90, 1322.07726791352))
        turbine = pcm.ElementPcm("turbine-1", turbine_label, "turbine",
                                 pcm.build_element_points(
            "turbine-1", turbine_label, "turbine", 38556424, 3163552,
            90, 1397.38773702327))
        elems = pcm.assign_ids([mast, turbine], 100)
        blobs = pcm.serialize(elems)
        rows = pcm.read_rows_from_bytes(blobs)
        self.assertEqual({k: len(v) for k, v in rows.items()},
                         {"mast-1": 1, "turbine-1": 11})
        self.assertEqual(rows["mast-1"][0]["labelPoint"], mast_label)
        self.assertEqual(rows["turbine-1"][0]["labelPoint"], turbine_label)
        self.assertEqual(rows["turbine-1"][1]["labelPoint"], turbine_label + "#20")
        for row in rows["mast-1"] + rows["turbine-1"]:
            self.assertEqual(row["subKey"], "")
            self.assertEqual(row["posres"], "-1")
            self.assertEqual(row["HZCoordType"], "1")
            self.assertAlmostEqual(float(row["ZPoint"]),
                                   (1322.07726791352 if row["elementId"] == "mast-1"
                                    else 1397.38773702327) + float(row["HPoint"]))
        self.assertEqual(rows["mast-1"][0]["XPoint"], "38561055")
        self.assertEqual(rows["turbine-1"][0]["ZPoint"], "1487.38773702327")

    def test_missing_powershell_fails_closed(self):
        points = pcm.assign_ids([pcm.ElementPcm(
            "m", "M", "mast",
            pcm.build_element_points("m", "M", "mast", 1, 2, 90, 0))], 1)[0].points
        with mock.patch.object(pcm.shutil, "which", return_value=None):
            with self.assertRaises(pcm.PcmError) as ctx:
                pcm.serialize([pcm.ElementPcm("m", "M", "mast", points)])
        self.assertEqual(ctx.exception.code, mw.ImportCode.UNSUPPORTED)

    def test_next_computation_id_uses_pcm_and_cpm_max(self):
        with mock.patch.object(pcm, "read_max_computation_id", return_value=9) as reader, \
                mock.patch.object(mw, "_query_rows", return_value=[["8"]]):
            self.assertEqual(pcm.next_computation_id("x_verify"), 10)
        reader.assert_called_once_with("x_verify")
        with mock.patch.object(pcm, "read_max_computation_id", return_value=0), \
                mock.patch.object(mw, "_query_rows", side_effect=RuntimeError("db down")):
            with self.assertRaises(pcm.PcmError):
                pcm.next_computation_id("x_verify")

    def test_read_max_computation_id_parses_single_max_line(self):
        with mock.patch.object(pcm, "_run_powershell", return_value="MAX|1586\n") as run:
            self.assertEqual(pcm.read_max_computation_id("x_verify"), 1586)
        args = run.call_args[0][0]
        self.assertEqual(args[:1], ["maxid"])
        self.assertIn("-Server", args)
        self.assertIn("x_verify", args)
        # 锁等待上限的 owner 在 Python（mup_sql.LOCK_TIMEOUT_MS），宿主脚本不许自存字面量。
        self.assertEqual(args[args.index("-LockTimeoutMs") + 1],
                         str(mup_sql.LOCK_TIMEOUT_MS))

    def test_read_max_computation_id_fails_closed_on_bad_output(self):
        with mock.patch.object(pcm, "_run_powershell", return_value="MAX|abc\n"):
            with self.assertRaises(pcm.PcmError) as ctx:
                pcm.read_max_computation_id("x_verify")
        self.assertEqual(ctx.exception.code, mw.ImportCode.VERIFY)
        with mock.patch.object(pcm, "_run_powershell", return_value="no output\n"):
            with self.assertRaises(pcm.PcmError) as ctx:
                pcm.read_max_computation_id("x_verify")
        self.assertEqual(ctx.exception.code, mw.ImportCode.VERIFY)
        with mock.patch.object(pcm, "_run_powershell") as run:
            with self.assertRaises(pcm.PcmError) as ctx:
                pcm.read_max_computation_id("bad;db")
        self.assertEqual(ctx.exception.code, mw.ImportCode.DB_GUARD)
        run.assert_not_called()

    def test_strict_read_forwards_lock_timeout(self):
        with mock.patch.object(pcm, "_run_powershell", return_value="") as run:
            self.assertEqual(pcm.read_pcm("x_verify"), [])
        args = run.call_args[0][0]
        self.assertEqual(args[:1], ["read"])
        self.assertEqual(args[args.index("-LockTimeoutMs") + 1],
                         str(mup_sql.LOCK_TIMEOUT_MS))

    def test_timeout_message_names_blocking_cause_and_host_tail(self):
        timed_out = pcm.subprocess.TimeoutExpired(
            cmd=["powershell", "mup_pcm.ps1"], timeout=600,
            output=b"", stderr="maxid: 已扫描 400 个元素，当前最大 ComputationId=1600\n"
                               .encode("utf-8"))
        with mock.patch.object(pcm, "_powershell", return_value="powershell"), \
                mock.patch.object(pcm.subprocess, "run", side_effect=timed_out):
            with self.assertRaises(pcm.PcmError) as ctx:
                pcm.read_max_computation_id("x_verify")
        message = str(ctx.exception)
        self.assertIn("600 秒", message)
        self.assertIn("MUPSmartClient", message)
        self.assertIn("sp_who2", message)
        self.assertIn("已扫描 400", message)
        self.assertEqual(ctx.exception.code, mw.ImportCode.UNSUPPORTED)

    def test_lock_timeout_hint_names_mup_client(self):
        failed = mock.Mock(returncode=1, stdout=b"",
                           stderr=b"mup_pcm.ps1 read: Lock request time out period exceeded.\n")
        with mock.patch.object(pcm, "_powershell", return_value="powershell"), \
                mock.patch.object(pcm.subprocess, "run", return_value=failed):
            with self.assertRaises(pcm.PcmError) as ctx:
                pcm.read_max_computation_id("x_verify")
        message = str(ctx.exception)
        self.assertIn("Lock request time out", message)
        self.assertIn("MUPSmartClient", message)
        self.assertIn("sp_who2", message)


def _plan_queries():
    return iter([
        [["site-1", "test"]],
        [["case-1"]],
        [["cfg-1"]],
        [],
        [["wtg-1"]],
    ])


def _pcm_plan_queries():
    # build_plan resolves the site/case/config and existing labels before
    # next_computation_id asks PowerShell for the current PCM key map.
    return iter([
        [["site-1", "test"]],
        [["case-1"]],
        [["cfg-1"]],
        [],
        [["wtg-1"]],
    ])


class TestElementImportIntegration(unittest.TestCase):
    def test_parse_ground_elevation(self):
        self.assertEqual(el.parse_ground_elevation(" M1 =164.5 "), (("M1", 164.5), None))
        self.assertIsNotNone(el.parse_ground_elevation("M1")[1])
        self.assertIsNotNone(el.parse_ground_elevation("M1=nan")[1])

    def test_pcm_requires_ground_and_rejects_result(self):
        specs = [el.ElementSpec(kind="mast", label="M1", x=1, y=2, z=90)]
        res = el.build_plan(specs, "x_verify", site="test", pcm=True)
        self.assertFalse(res.ok)
        self.assertEqual(res.code, mw.ImportCode.PRECONDITION)
        self.assertIn("--ground-elevation", res.message)
        res2 = el.build_plan(
            [el.ElementSpec(kind="result", label="R1", x=1, y=2, z=90)],
            "x_verify", site="test", pcm=True,
            ground_elevations={"R1": 100}, allow_unverified_result=True,
            pcm_id_start=1)
        self.assertFalse(res2.ok)
        self.assertEqual(res2.code, mw.ImportCode.PRECONDITION)
        self.assertIn("结果点", res2.message)

    def test_pcm_rejects_zero_placeholder_virtual_profiles(self):
        specs = [el.ElementSpec(kind="turbine", label="W1", x=1, y=2, z=90)]
        res = el.build_plan(specs, "x_verify", site="test", pcm=True,
                            ground_elevations={"W1": 100}, pcm_id_start=1,
                            vp_hmin=0.0, vp_hmax=0.0, vp_step=0.0)
        self.assertFalse(res.ok)
        self.assertEqual(res.code, mw.ImportCode.INPUT)
        self.assertIn("0/0/0", res.message)

    def test_pcm_id_start_must_exceed_current_global_max(self):
        specs = [el.ElementSpec(kind="mast", label="M1", x=1, y=2, z=90)]
        with mock.patch.object(mw, "_query_rows",
                              side_effect=lambda db, sql: next(_pcm_plan_queries())), \
                mock.patch.object(el.mup_pcm, "next_computation_id", return_value=1587) as reader:
            rejected = el.build_plan(specs, "x_verify", site="test", pcm=True,
                                     ground_elevations={"M1": 100}, pcm_id_start=1586)
            self.assertFalse(rejected.ok)
            self.assertEqual(rejected.code, mw.ImportCode.INPUT)
            self.assertIn("--allow-id-overlap", rejected.message)
            self.assertEqual(reader.call_count, 1)
        with mock.patch.object(mw, "_query_rows",
                              side_effect=lambda db, sql: next(_pcm_plan_queries())), \
                mock.patch.object(el.mup_pcm, "next_computation_id", return_value=1587), \
                mock.patch.object(el.mup_pcm, "serialize",
                                  side_effect=lambda elems: {e.element_id: b"x" for e in elems}):
            allowed = el.build_plan(specs, "x_verify", site="test", pcm=True,
                                    ground_elevations={"M1": 100},
                                    pcm_id_start=1586, allow_id_overlap=True)
        self.assertTrue(allowed.ok, allowed.message)
        self.assertEqual(allowed.data["plan_obj"].elements[0]["pcm_id_range"], [1586, 1586])

    def test_ground_elevation_labels_must_be_unique_and_in_batch(self):
        mast = el.ElementSpec(kind="mast", label="M1", x=1, y=2, z=90)
        unknown = el.build_plan([mast], "x_verify", site="test",
                                ground_elevations={"OTHER": 100})
        self.assertFalse(unknown.ok)
        self.assertEqual(unknown.code, mw.ImportCode.INPUT)
        self.assertIn("本次元素外", unknown.message)
        duplicate = [mast, el.ElementSpec(kind="mast", label="M1", x=3, y=4, z=90)]
        ambiguous = el.build_plan(duplicate, "x_verify", site="test",
                                  ground_elevations={"M1": 100})
        self.assertFalse(ambiguous.ok)
        self.assertEqual(ambiguous.code, mw.ImportCode.INPUT)
        self.assertTrue(any("不唯一" in issue.message for issue in ambiguous.issues))

    @unittest.skipUnless(HAS_POWERSHELL, "PowerShell needed to serialize PCM")
    def test_plan_sql_and_dry_run_summary(self):
        specs = [
            el.ElementSpec(kind="mast", label="中文塔", x=1, y=2, z=90),
            el.ElementSpec(kind="turbine", label="中文风机", x=3, y=4, z=100, wtg="WT"),
        ]
        with mock.patch.object(mw, "_query_rows", side_effect=lambda db, sql: next(_pcm_plan_queries())), \
                mock.patch.object(el.mup_pcm, "next_computation_id", return_value=1):
            result = el.run(
                specs, "MUPLocalDb_pcm_verify", site="test", pcm=True,
                ground_elevations={"中文塔": 164.0, "中文风机": 170.0},
                pcm_id_start=1600,
                out_dir=Path(tempfile.gettempdir()) / "mup_pcm_plan_test")
        self.assertTrue(result.ok, result.message)
        plan = result.data["plan"]
        sql = (Path(result.data["out_dir"]) / "apply.sql").read_text(encoding="utf-8")
        pcm_inserts = [line for line in sql.splitlines()
                       if line.startswith("INSERT INTO dbo.Elements ")]
        self.assertEqual(len(pcm_inserts), 2)
        self.assertTrue(all("PersistentComputationModel" in line and "0x" in line
                            for line in pcm_inserts))
        self.assertTrue(sql.isascii())
        self.assertIn("PersistentComputationModel", sql)
        summary = result.data["pcm_summary"]
        self.assertEqual([r["pcm_points"] for r in summary], [1, 11])
        self.assertEqual([r["pcm_id_range"] for r in summary],
                         [[1600, 1600], [1601, 1611]])
        self.assertTrue(all(r["ground_z_source"] == "--ground-elevation" for r in summary))
        dumped = json.dumps(plan, ensure_ascii=False)
        self.assertNotIn("0x", dumped)  # no full blob in dry-run payload
        self.assertIn("中文塔", dumped)

    def test_pcm_writeback_mismatch_is_verify(self):
        plan = el.ElementPlan(
            site_id="s", site_name="t", case_id="c", config_id="cfg",
            config_name="CaseElementConfiguration",
            elements=[{"id": "e1", "kind": "mast", "label": "M1", "x": 1, "y": 2,
                       "z": 90, "discriminator": el.DISC_MAST,
                       "vp_id": None, "vp": None, "pcm_points": 1,
                       "pcm_id_range": [10, 10]}])
        # 列 1 = Label 库内判等 0/1（P0-5 同族收口后裸 Label 列已换成 0/1 列）
        rows = [["e1", "1", el.DISC_MAST, "0", "s", "1", "2", "90",
                 "1", "-1", "1", "0", "-1e+18", "-1e+18", "-1e+18"]]
        with mock.patch.object(mw, "_query_rows", return_value=rows), \
                mock.patch.object(pcm, "read_key_map", return_value={"e1": [11]}):
            res = el._verify("x_verify", plan)
        self.assertFalse(res.ok)
        self.assertEqual(res.code, mw.ImportCode.VERIFY)
        self.assertIn("PCM 写后校验不一致", res.message)


if __name__ == "__main__":
    unittest.main()
