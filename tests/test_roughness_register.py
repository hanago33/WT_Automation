# encoding: utf-8
"""mup_roughness_import 资料库登记写者（--register-file）单元测试。

不连库、不写生产库、不起 GUI：SQL 走假库（按 SQL 片段路由），
vault 落在系统临时目录。字段口径取自 2026-11-23 的 IL 反编译 +
生产库只读取证（见 _dispatch/wave-2026-11-23/w1_evidence.md）。
"""
import contextlib
import hashlib
import os
import struct
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import mup_roughness_import as r  # noqa: E402
import mup_weather_import as mw  # noqa: E402

OWNER = "d651cea5-267d-4575-944f-b47afc2128db"
VERIFY_DB = "MUPLocalDb_roughness_register_verify"
TIE = (43544111.17029979, 5153911.16993208)


def _write_tif(path: Path, width=8, height=8, sx=30.0, sy=30.0, tie=TIE,
               projected_epsg=4531, user_defined=False) -> Path:
    """合成最小 GeoTIFF（float32、单条带、GeoKeys 齐）。"""
    if user_defined:
        geokeys = [
            (1024, 0, 1, 1), (1025, 0, 1, 2), (2048, 0, 1, 4326), (2056, 0, 1, 7030),
            (3072, 0, 1, 32767), (3075, 0, 1, 1), (3076, 0, 1, 9001),
            (3080, 0, 1, 129), (3082, 34736, 1, 0), (3092, 34736, 1, 1),
        ]
        doubles = [43500000.0, 1.0]
    else:
        geokeys = [
            (1024, 0, 1, 1), (2048, 0, 1, 4490), (2056, 0, 1, 1024),
            (3072, 0, 1, projected_epsg or 4531), (3075, 0, 1, 1), (3076, 0, 1, 9001),
            (3080, 0, 1, 129), (3082, 34736, 1, 0), (3092, 34736, 1, 1),
        ]
        doubles = [43500000.0, 1.0]

    pixel = b"\x00\x00\x00\x00" * width * height
    entries = []
    ext = b""

    def add(tag, typ, values):
        nonlocal ext
        if typ == 3:
            raw = struct.pack("<HH", values[0], 0) if len(values) == 1 else None
            data = b"" if raw else struct.pack("<%dH" % len(values), *values)
        elif typ == 4:
            raw = struct.pack("<I", values[0]) if len(values) == 1 else None
            data = b"" if raw else struct.pack("<%dI" % len(values), *values)
        elif typ == 12:
            data = struct.pack("<%dd" % len(values), *values)
            raw = None
        elif typ == 2:
            data = values.encode("ascii") + b"\x00"
            raw = None
        else:
            raise ValueError(typ)
        entries.append([tag, typ, len(values), raw, data])

    add(256, 3, [width])
    add(257, 3, [height])
    add(258, 3, [32])
    add(259, 3, [1])
    add(262, 3, [1])
    add(273, 4, [0])
    add(277, 3, [1])
    add(278, 3, [height])
    add(279, 4, [len(pixel)])
    add(339, 3, [3])
    add(33550, 12, [sx, sy, 1.0])
    add(33922, 12, [0.0, 0.0, 0.0, tie[0], tie[1], 0.0])
    gk = [1, 1, 0, len(geokeys)]
    for kid, loc, cnt, val in geokeys:
        gk += [kid, loc, cnt, val]
    add(34735, 3, gk)
    add(34736, 12, doubles)
    add(42113, 2, "-32767")

    ifd_offset = 8
    ifd_size = 2 + 12 * len(entries) + 4
    pos = ifd_offset + ifd_size
    for e in entries:
        if e[3] is None:
            e[3] = struct.pack("<I", pos)
            pos += len(e[4])
            ext += e[4]
    entries[5][3] = struct.pack("<I", pos)

    out = bytearray()
    out += b"II" + struct.pack("<H", 42) + struct.pack("<I", ifd_offset)
    out += struct.pack("<H", len(entries))
    for e in entries:
        out += struct.pack("<HHI", e[0], e[1], e[2]) + (e[3] if e[3] is not None else b"\x00" * 4)
    out += struct.pack("<I", 0) + ext + pixel
    path.write_bytes(bytes(out))
    return path


def fake_db(rows_by_marker):
    """按 SQL 片段路由的假 _query_rows；命中不了就报错（不静默回空列表）。"""
    def _fake(db, sql, timeout=120, var_width=None):
        for marker, out in rows_by_marker.items():
            if marker in sql:
                return out(sql) if callable(out) else out
        raise AssertionError("假库没有为这段 SQL 准备数据:\n" + sql)
    return _fake


EMPTY_ROWS = {
    "FROM dbo.Files WHERE Path": [],
    "FROM dbo.GeoData WHERE Title": [],
}


@contextlib.contextmanager
def patched_db(rows=None):
    """假库 + 固定 OwnerId（登记路径只查这两处）。"""
    rows = EMPTY_ROWS if rows is None else rows
    with mock.patch.object(mw, "_query_rows", side_effect=fake_db(rows)), \
            mock.patch.object(mw, "_pick_owner", return_value=(OWNER, "")):
        yield


def _rows_ok(plan):
    """写后校验用的「金样」读回行。"""
    size = str(plan.size_bytes)
    counts = [["1", "1", "1", "16", "1", size, "1", "1", "1", "1", "1"]]
    files = [["0", size, "NULL", "NULL", "NULL", "NULL", r.DISC_FILE_ROUGHNESS]
             + ["NULL"] * 11]
    geodata = [[str(plan.file_extension), str(r.NATURE_ROUGHNESS), "0.0", "0.0",
                str(plan.epsg), r.DISC_GEODATA_FILE, plan.file_id, "NULL",
                str(plan.spec.access_level), plan.footprint, plan.owner_id,
                plan.owner_id]]
    return {
        "ISNULL((SELECT DATALENGTH(Hash)": counts,
        "SELECT RemoteStatus, Size, TimeStampStr": files,
        "SELECT FileExtension, Nature, Longitude": geodata,
    }


class RegisterTestBase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)
        self.tif = _write_tif(self.tmp / "rough1.tif")
        self.vault = self.tmp / "vault"
        self.vault.mkdir()

    def spec(self, **kw):
        base = dict(file_path=self.tif)
        base.update(kw)
        return r.RegisterSpec(**base)

    def build(self, spec=None, db=VERIFY_DB, rows=None):
        """假库下生成登记计划。"""
        with patched_db(rows):
            return r.build_register_plan(spec or self.spec(), db)


class TestRegisterSpecValidation(RegisterTestBase):
    def test_unknown_suffix_rejected(self):
        other = self.tmp / "rough.txt"
        other.write_bytes(b"x")
        issues = self.spec(file_path=other).validate()
        self.assertTrue(issues)
        self.assertIn("扩展名", issues[0].message)

    def test_allowed_but_non_geotiff_suffix_rejected_fail_closed(self):
        """XYZ/MAP/SHP/CHM 在 MUP 允许集里，但本写者没有其 footprint 口径 → 拒绝。"""
        other = self.tmp / "rough.xyz"
        other.write_bytes(b"x")
        issues = self.spec(file_path=other).validate()
        self.assertTrue(issues)
        self.assertIn("GeoTIFF", issues[0].message)

    def test_missing_file_rejected(self):
        issues = self.spec(file_path=self.tmp / "nope.tif").validate()
        self.assertTrue(issues)
        self.assertIn("不存在", issues[0].message)

    def test_bad_access_level_rejected(self):
        issues = self.spec(access_level=7).validate()
        self.assertTrue(issues)
        self.assertIn("访问级别", issues[0].message)

    def test_tif_suffix_accepted(self):
        self.assertEqual(self.spec().validate(), [])


class TestRegisterPlan(RegisterTestBase):
    def test_plan_has_two_rows_with_evidence_shaped_values(self):
        out = self.build()
        self.assertTrue(out.ok, out.message)
        plan = out.data["plan"]
        sql = out.data["plan_obj"].sql
        self.assertEqual(sql.count("INSERT INTO"), 2)
        self.assertIn("INSERT INTO dbo.Files", sql)
        self.assertIn("INSERT INTO dbo.GeoData", sql)
        # 判别值
        self.assertIn("N'MTDFileRoughness'", sql)
        self.assertIn("N'MTDGeoDataFile'", sql)
        # vault 相对路径
        self.assertEqual(plan["vault_rel_path"], "DATAFILES" + chr(92) + "ROUGHNESS"
                         + chr(92) + "rough1.tif")
        self.assertIn("DATAFILES\\ROUGHNESS\\rough1.tif", sql)
        # Nature=2 / FileExtension=TIF(5) / Size / Longitude=Latitude=0
        self.assertIn(",%d,%d,0.0,0.0," % (plan["size_bytes"], r.NATURE_ROUGHNESS), sql)
        self.assertEqual(plan["nature"], 2)
        self.assertEqual(plan["file_extension"], r.FILE_EXTENSION_TIF)
        # Hash 是 16 字节 MD5（0x + 32 hex）
        self.assertIn("0x" + plan["md5"], sql)
        self.assertEqual(len(plan["md5"]), 32)
        # 默认标题取文件名去扩展名
        self.assertEqual(plan["title"], "rough1")
        # Epsg 与 FootprintJSON
        self.assertEqual(plan["epsg"], 4531)
        self.assertTrue(plan["footprint_len"] > 0)
        # 单事务
        self.assertIn("BEGIN TRANSACTION", sql)
        self.assertIn("COMMIT", sql)

    def test_plan_does_not_mount(self):
        """登记只写两行；挂载是另一条路（--geodata）。"""
        out = self.build()
        sql = out.data["plan_obj"].sql
        self.assertNotIn("dbo.EnvironmentData", sql)
        self.assertNotIn("dbo.DataSource", sql)
        self.assertNotIn("dbo.Case_EnvironmentDatas", sql)

    def test_explicit_title_and_description(self):
        out = self.build(self.spec(title="分幅A", description="说明"))
        self.assertTrue(out.ok, out.message)
        plan = out.data["plan"]
        self.assertEqual(plan["title"], "分幅A")
        self.assertEqual(plan["description"], "说明")

    def test_tiff_suffix_maps_to_extension_6(self):
        tiff = _write_tif(self.tmp / "rough2.tiff")
        out = self.build(self.spec(file_path=tiff))
        self.assertTrue(out.ok, out.message)
        self.assertEqual(out.data["plan"]["file_extension"], r.FILE_EXTENSION_TIFF)

    def test_epsg_mismatch_rejected(self):
        tif = _write_tif(self.tmp / "other.tif", projected_epsg=4548)
        out = self.build(self.spec(file_path=tif, target_epsg=4531))
        self.assertFalse(out.ok)
        self.assertEqual(out.code, r.ImportCode.INPUT)
        self.assertIn("不一致", out.message)

    def test_conflict_files_path_rejected(self):
        out = self.build(rows={
            "FROM dbo.Files WHERE Path": [["existing-file-id"]],
            "FROM dbo.GeoData WHERE Title": [],
        })
        self.assertFalse(out.ok)
        self.assertEqual(out.code, r.ImportCode.CONFLICT)
        self.assertIn("Files.Path", out.message)

    def test_conflict_geodata_title_rejected(self):
        out = self.build(rows={
            "FROM dbo.Files WHERE Path": [],
            "FROM dbo.GeoData WHERE Title": [["existing-geodata-id"]],
        })
        self.assertFalse(out.ok)
        self.assertEqual(out.code, r.ImportCode.CONFLICT)
        self.assertIn("GeoData.Title", out.message)

    def test_rollback_script_deletes_child_before_parent(self):
        out = self.build()
        rb = out.data["plan_obj"].rollback_sql
        self.assertEqual(rb.count("DELETE FROM dbo.GeoData"), 1)
        self.assertEqual(rb.count("DELETE FROM dbo.Files"), 1)
        self.assertLess(rb.index("DELETE FROM dbo.GeoData"), rb.index("DELETE FROM dbo.Files"))
        self.assertIn("BEGIN TRANSACTION", rb)
        self.assertIn("COMMIT", rb)


class TestRegisterGuards(RegisterTestBase):
    def test_apply_refuses_prod_db(self):
        out = self.build()
        plan = out.data["plan_obj"]
        self.assertEqual(
            r.apply_register_plan("MUPLocalDb", plan, self.vault).code,
            r.ImportCode.DB_GUARD)
        self.assertEqual(
            r.apply_register_plan("muplocaldb", plan, self.vault).code,
            r.ImportCode.DB_GUARD)

    def test_apply_refuses_non_whitelisted_db(self):
        out = self.build()
        plan = out.data["plan_obj"]
        self.assertEqual(
            r.apply_register_plan("randomdb", plan, self.vault).code,
            r.ImportCode.DB_GUARD)

    def test_run_refuses_prod_db_with_apply(self):
        with patched_db():
            out = r.run_register(self.spec(), "MUPLocalDb", apply=True,
                                 vault_root=self.vault)
        self.assertEqual(out.code, r.ImportCode.DB_GUARD)

    def test_run_register_allow_prod_bypasses_copy_whitelist(self):
        """显式 --danger-write-prod 下，生产库不再被第二道副本白名单误拦。

        回归（2026-11-25 内网）：DEFAULT_PROD_DBS 补 MUPDB 后，run_register 的
        `if apply and not apply_ok(db)` 没有 is_prod_db 豁免 → 授权后仍被拒。
        """
        stub = mw.ImportResult(False, mw.ImportCode.INPUT, "stub-after-guard")
        with mock.patch.object(r, "build_register_plan", return_value=stub):
            out = r.run_register(self.spec(), "MUPDB", apply=True,
                                 allow_prod=True, vault_root=self.vault)
        self.assertEqual(out.code, mw.ImportCode.INPUT)
        self.assertEqual(out.message, "stub-after-guard")

    def test_run_adopt_allow_prod_bypasses_copy_whitelist(self):
        """收养编排的同一道白名单缺口（run_adopt）。"""
        stub = mw.ImportResult(False, mw.ImportCode.INPUT, "stub-after-guard")
        with mock.patch.object(r, "build_adopt_plan", return_value=stub):
            out = r.run_adopt(self.spec(), "MUPDB", apply=True,
                              allow_prod=True, vault_root=self.vault)
        self.assertEqual(out.code, mw.ImportCode.INPUT)
        self.assertEqual(out.message, "stub-after-guard")

    def test_register_plan_vault_check_failure_is_structured(self):
        """FTP 存在性检查失败 → 结构化 DB_WRITE，不得裸抛 VaultError。

        与 terrain apply_plan 同一处缺陷形状（2026-11-25 内网）。
        """
        class _BoomBackend:
            kind = "ftp"

            def exists(self, rel):
                raise r.mvw.VaultWriteError("FTP 存在性检查失败：<连接被拒>")

            def uri_for(self, rel):
                return "ftp://user@host/" + str(rel)

        plan = mock.Mock(copy_file=True, vault_rel_path="DATAFILES\\ROUGHNESS\\a.tif")
        # backend 由调用方传入（own_backend=False），_BoomBackend 不提供 close，
        # 若计划外误调关闭会直接报错。
        res = r.apply_register_plan("MUPDB", plan, vault_backend=_BoomBackend(),
                                    allow_prod=True)
        self.assertFalse(res.ok)
        self.assertEqual(res.code, r.ImportCode.DB_WRITE)
        self.assertIn("Vault 检查失败", res.message)
        self.assertIn("连接被拒", res.message)

    def test_run_requires_explicit_vault_root(self):
        with patched_db():
            out = r.run_register(self.spec(), VERIFY_DB, apply=False, vault_root=None)
        self.assertFalse(out.ok)
        self.assertEqual(out.code, r.ImportCode.DB_GUARD)
        self.assertIn("--vault-root", out.message)

    def test_run_dry_run_writes_artifacts_only(self):
        with patched_db():
            out = r.run_register(self.spec(), VERIFY_DB, apply=False,
                                 vault_root=self.vault, out_dir=self.tmp / "out")
        self.assertTrue(out.ok, out.message)
        self.assertTrue((self.tmp / "out" / "plan.json").is_file())
        self.assertTrue((self.tmp / "out" / "apply.sql").is_file())
        self.assertTrue((self.tmp / "out" / "rollback.sql").is_file())
        # dry-run 不写 vault
        self.assertFalse((self.vault / r.ROUGHNESS_REL).exists())

    def test_vault_target_conflict_rejected(self):
        out = self.build()
        plan = out.data["plan_obj"]
        target = self.vault / plan.vault_rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"existing")
        res = r.apply_register_plan(VERIFY_DB, plan, self.vault)
        self.assertEqual(res.code, r.ImportCode.CONFLICT)
        # 冲突时不动原文件
        self.assertEqual(target.read_bytes(), b"existing")


class TestRegisterVerify(RegisterTestBase):
    def _plan(self):
        out = self.build()
        self.assertTrue(out.ok, out.message)
        return out.data["plan_obj"]

    def _copy_to_vault(self, plan):
        target = self.vault / plan.vault_rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(self.tif.read_bytes())
        return target

    def test_verify_passes_when_vault_file_copied(self):
        plan = self._plan()
        self._copy_to_vault(plan)
        with mock.patch.object(mw, "_query_rows", side_effect=fake_db(_rows_ok(plan))):
            out = r._verify_register(VERIFY_DB, plan, self.vault)
        self.assertTrue(out.ok, out.data)

    def test_verify_fails_when_vault_file_missing(self):
        plan = self._plan()
        with mock.patch.object(mw, "_query_rows", side_effect=fake_db(_rows_ok(plan))):
            out = r._verify_register(VERIFY_DB, plan, self.vault)
        self.assertFalse(out.ok)
        self.assertEqual(out.code, r.ImportCode.VERIFY)
        self.assertIn("vault", out.message)

    def test_verify_catches_wrong_nature(self):
        plan = self._plan()
        rows = _rows_ok(plan)
        row = list(rows["SELECT FileExtension, Nature, Longitude"][0])
        row[1] = "1"          # Nature 写成地形
        rows["SELECT FileExtension, Nature, Longitude"] = [row]
        self._copy_to_vault(plan)
        with mock.patch.object(mw, "_query_rows", side_effect=fake_db(rows)):
            out = r._verify_register(VERIFY_DB, plan, self.vault)
        self.assertFalse(out.ok)
        self.assertIn("geodata_ext_nature", str(out.data["checks"]))

    def test_verify_catches_wrong_discriminator(self):
        plan = self._plan()
        rows = _rows_ok(plan)
        row = list(rows["SELECT RemoteStatus, Size, TimeStampStr"][0])
        row[6] = "MTDFileOrography"
        rows["SELECT RemoteStatus, Size, TimeStampStr"] = [row]
        self._copy_to_vault(plan)
        with mock.patch.object(mw, "_query_rows", side_effect=fake_db(rows)):
            out = r._verify_register(VERIFY_DB, plan, self.vault)
        self.assertFalse(out.ok)
        self.assertIn("files_disc", str(out.data["checks"]))

    def test_verify_catches_wrong_hash(self):
        plan = self._plan()
        rows = _rows_ok(plan)
        rows["ISNULL((SELECT DATALENGTH(Hash)"] = [
            ["1", "1", "1", "16", "0", str(plan.size_bytes), "1", "1", "1", "1", "1"]]
        with mock.patch.object(mw, "_query_rows", side_effect=fake_db(rows)):
            out = r._verify_register(VERIFY_DB, plan, self.vault)
        self.assertFalse(out.ok)
        self.assertEqual(out.code, r.ImportCode.VERIFY)

    def test_verify_uses_chunked_md5_without_whole_file_read(self):
        """P2-B：写后校验只分块 hash vault 文件，不再 read_bytes 整读；MD5 口径不变。"""
        calls: list[Path] = []
        real_read_bytes = Path.read_bytes

        def counting_read_bytes(self):
            calls.append(Path(self))
            return real_read_bytes(self)

        with mock.patch.object(Path, "read_bytes", counting_read_bytes):
            plan = self._plan()
        self.assertEqual(calls, [self.tif])          # 计划阶段整读一次
        target = self._copy_to_vault(plan)
        digest = hashlib.md5(target.read_bytes()).digest()
        self.assertEqual(digest, plan.md5)

        calls.clear()
        with mock.patch.object(mw, "_query_rows", side_effect=fake_db(_rows_ok(plan))), \
                mock.patch.object(Path, "read_bytes", counting_read_bytes):
            out = r._verify_register(VERIFY_DB, plan, self.vault)
        self.assertTrue(out.ok, out.data)
        self.assertNotIn(target, calls)
        self.assertEqual(len(plan.md5), 16)
        self.assertEqual(r.SQL_NULL_SENTINEL, "NULL")


class TestRegisterCli(RegisterTestBase):
    def test_cli_register_dry_run(self):
        out = self.tmp / "out"
        with patched_db():
            code = r.main([
                "--register-file", str(self.tif),
                "--db", VERIFY_DB,
                "--vault-root", str(self.vault),
                "--out-dir", str(out),
                "--json",
            ])
        self.assertEqual(code, 0)
        self.assertTrue((out / "plan.json").is_file())

    def test_cli_register_without_vault_root_fails(self):
        with patched_db():
            code = r.main([
                "--register-file", str(self.tif),
                "--db", VERIFY_DB,
                "--out-dir", str(self.tmp / "out2"),
            ])
        self.assertEqual(code, 4)      # DB_GUARD

    def test_cli_mount_still_requires_site(self):
        code = r.main([
            "--source", "rough:WC10_2020",
            "--db", VERIFY_DB,
        ])
        self.assertNotEqual(code, 0)



class TestTifMode(RegisterTestBase):
    """--tif：项目本地粗糙度 tif 一步「登记进副本 vault + 挂载」（W15-A）。

    登记与挂载各自已有独立测试；这里钉的是合并编排的契约：
      · mount_spec.geodata 必须取登记结果的 geodata_id；
      · 一份 out_dir/rollback.sql = 挂载回滚 + 登记回滚（逆序）；
      · 挂载失败 → 撤登记 DB 行；vault 文件归外部 journal 或本调用撤；
      · dry-run 不做挂载（新条目还不在库里）。
    """

    def mount_spec(self, **kw):
        base = dict(site="DEMO", source="", geodata="",
                    info_type=r.VALUE_INFORMATION["roughvalue"])
        base.update(kw)
        return r.RoughnessSpec(**base)

    def test_dry_run_reports_mount_pending(self):
        registered = mw.ImportResult(True, mw.ImportCode.OK, "dry-run 完成", data={
            "plan": {"geodata_id": "G-NEW", "title": "rough1"},
            "vault": {"write_root": "V"}})
        with mock.patch.object(r, "run_register", return_value=registered) as reg, \
                mock.patch.object(r, "run") as mount:
            out = r.run_tif_mount(self.spec(), self.mount_spec(), VERIFY_DB,
                                  apply=False, vault_root=self.vault,
                                  out_dir=self.tmp / "tif_out")
        self.assertTrue(out.ok, out.message)
        self.assertTrue(out.data["mount_pending"])
        self.assertEqual(out.data["plan"]["geodata_id"], "G-NEW")
        self.assertEqual(out.data["register_plan"], out.data["plan"])
        self.assertTrue(out.data["mount_out_dir"].endswith("mount"))
        self.assertEqual(mount.call_count, 0)
        self.assertFalse(reg.call_args.kwargs["apply"])

    def test_register_failure_stops_before_mount(self):
        failed = mw.ImportResult(False, mw.ImportCode.CONFLICT, "Files.Path 已存在")
        with mock.patch.object(r, "run_register", return_value=failed), \
                mock.patch.object(r, "run") as mount:
            out = r.run_tif_mount(self.spec(), self.mount_spec(), VERIFY_DB,
                                  apply=True, vault_root=self.vault,
                                  out_dir=self.tmp / "tif_out")
        self.assertFalse(out.ok)
        self.assertEqual(out.code, mw.ImportCode.CONFLICT)
        self.assertEqual(mount.call_count, 0)

    def test_register_without_geodata_id_is_verify_failure(self):
        registered = mw.ImportResult(True, mw.ImportCode.OK, "ok",
                                     data={"plan": {"title": "rough1"}})
        with mock.patch.object(r, "run_register", return_value=registered), \
                mock.patch.object(r, "run") as mount:
            out = r.run_tif_mount(self.spec(), self.mount_spec(), VERIFY_DB,
                                  apply=True, vault_root=self.vault,
                                  out_dir=self.tmp / "tif_out")
        self.assertFalse(out.ok)
        self.assertEqual(out.code, mw.ImportCode.VERIFY)
        self.assertIn("geodata_id", out.message)
        self.assertEqual(mount.call_count, 0)

    def test_apply_registers_then_mounts_new_geodata(self):
        """登记真实落地（假库写 SQL）：vault 文件复制 → 挂载用新 geodata_id。"""
        mount_rb = "-- mount rollback\nDELETE FROM dbo.Case_EnvironmentDatas;"
        calls: list = []

        def fake_mount(spec, db, apply=False, allow_prod=False, out_dir=None):
            calls.append({"spec": spec, "apply": apply})
            path = Path(out_dir) / "rollback.sql"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(mount_rb, encoding="utf-8")
            return mw.ImportResult(True, mw.ImportCode.OK, "写入并校验通过",
                                   data={"plan": {"rollback_sql": mount_rb,
                                                  "env_id": "E1"}})

        with patched_db(), \
                mock.patch.object(mw, "_run_sql", return_value=(True, "", "")), \
                mock.patch.object(r, "_verify_register",
                                  return_value=mw.ImportResult(
                                      True, mw.ImportCode.OK, "ok",
                                      data={"checks": {}})), \
                mock.patch.object(r, "run", side_effect=fake_mount):
            out = r.run_tif_mount(self.spec(), self.mount_spec(), VERIFY_DB,
                                  apply=True, vault_root=self.vault,
                                  out_dir=self.tmp / "tif_out")
        self.assertTrue(out.ok, out.message)
        vault_file = Path(out.data["vault_file"])
        self.assertTrue(vault_file.is_file())
        self.assertEqual(vault_file.read_bytes(), self.tif.read_bytes())
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["spec"].geodata,
                         out.data["register"]["geodata_id"])
        self.assertTrue(calls[0]["apply"])
        register_rb = (self.tmp / "tif_out" / "register" / "rollback.sql") \
            .read_text(encoding="utf-8").strip()
        combined = (self.tmp / "tif_out" / "rollback.sql") \
            .read_text(encoding="utf-8")
        self.assertEqual(combined, mount_rb + "\n" + register_rb)
        self.assertEqual(out.data["plan"]["rollback_sql"], combined)
        self.assertTrue((self.tmp / "tif_out" / "register" / "plan.json").is_file())

    def test_registration_conflict_does_not_mount(self):
        """登记冲突（同路径已存在）→ fail-closed，不进入挂载。"""
        rows = {"FROM dbo.Files WHERE Path": [["existing-file-id"]],
                "FROM dbo.GeoData WHERE Title": []}
        with patched_db(rows), mock.patch.object(r, "run") as mount:
            out = r.run_tif_mount(self.spec(), self.mount_spec(), VERIFY_DB,
                                  apply=True, vault_root=self.vault,
                                  out_dir=self.tmp / "tif_out")
        self.assertFalse(out.ok)
        self.assertEqual(out.code, mw.ImportCode.CONFLICT)
        self.assertEqual(mount.call_count, 0)

    def _vault_file(self):
        target = self.vault / "DATAFILES" / "ROUGHNESS" / "rough1.tif"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(self.tif.read_bytes())
        return target

    def _fake_register(self, vault_file, register_rb):
        def fake(spec, db, apply=False, allow_prod=False, out_dir=None,
                 vault_root=None, file_journal=None, on_existing="fail"):
            path = Path(out_dir) / "rollback.sql"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(register_rb, encoding="utf-8")
            return mw.ImportResult(True, mw.ImportCode.OK, "写入并校验通过", data={
                "plan": {"geodata_id": "G-NEW",
                         "vault_rel_path": "DATAFILES" + chr(92) + "ROUGHNESS"
                                         + chr(92) + "rough1.tif"},
                "vault_file": str(vault_file)})
        return fake

    def test_mount_failure_rolls_back_registration_and_removes_file(self):
        register_rb = ("-- register rollback\nDELETE FROM dbo.GeoData WHERE Id='g';\n"
                       "DELETE FROM dbo.Files WHERE Id='f';")
        mount_rb = "-- mount rollback\nDELETE FROM dbo.Case_EnvironmentDatas;"
        vault_file = self._vault_file()
        seen = {}

        def fake_mount(spec, db, apply=False, allow_prod=False, out_dir=None):
            path = Path(out_dir) / "rollback.sql"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(mount_rb, encoding="utf-8")
            return mw.ImportResult(False, mw.ImportCode.DB_WRITE, "boom")

        def fake_rollback(db, sql):
            seen["db"] = db
            seen["sql"] = sql
            return {"executed": True, "ok": True, "stdout": "", "stderr": "",
                    "skipped": ""}

        with mock.patch.object(r, "run_register",
                               side_effect=self._fake_register(vault_file,
                                                               register_rb)), \
                mock.patch.object(r, "run", side_effect=fake_mount), \
                mock.patch.object(mw, "_rollback_db", side_effect=fake_rollback):
            out = r.run_tif_mount(self.spec(), self.mount_spec(), VERIFY_DB,
                                  apply=True, vault_root=self.vault,
                                  out_dir=self.tmp / "tif_out")
        self.assertFalse(out.ok)
        self.assertEqual(out.code, mw.ImportCode.DB_WRITE)
        self.assertIn("登记已回滚", out.message)
        self.assertIn("已撤", out.message)
        self.assertEqual(seen["sql"], register_rb)
        self.assertFalse(vault_file.exists())
        self.assertEqual(out.data["file_cleanup"]["removed"], str(vault_file))
        combined = (self.tmp / "tif_out" / "rollback.sql") \
            .read_text(encoding="utf-8")
        self.assertEqual(combined, mount_rb + "\n" + register_rb)
        self.assertEqual(out.data["plan"]["rollback_sql"], combined)

    def test_mount_failure_with_journal_leaves_file_to_orchestrator(self):
        register_rb = "-- register rollback\nDELETE FROM dbo.GeoData WHERE Id='g';"
        vault_file = self._vault_file()
        journal = str(self.tmp / "journal.json")
        captured = {}

        def fake_mount(spec, db, apply=False, allow_prod=False, out_dir=None):
            return mw.ImportResult(False, mw.ImportCode.DB_WRITE, "boom")

        fake_reg = self._fake_register(vault_file, register_rb)

        def recording_register(spec, db, apply=False, allow_prod=False,
                               out_dir=None, vault_root=None, file_journal=None,
                               on_existing="fail"):
            captured["file_journal"] = file_journal
            return fake_reg(spec, db, apply=apply, allow_prod=allow_prod,
                            out_dir=out_dir, vault_root=vault_root,
                            file_journal=file_journal, on_existing=on_existing)

        with mock.patch.object(r, "run_register",
                               side_effect=recording_register), \
                mock.patch.object(r, "run", side_effect=fake_mount), \
                mock.patch.object(mw, "_rollback_db",
                                  return_value={"executed": True, "ok": True}):
            out = r.run_tif_mount(self.spec(), self.mount_spec(), VERIFY_DB,
                                  apply=True, vault_root=self.vault,
                                  out_dir=self.tmp / "tif_out",
                                  file_journal=journal)
        self.assertFalse(out.ok)
        self.assertEqual(captured["file_journal"], journal)
        # 外部 journal 是文件撤销面的 owner：本调用不得删文件
        self.assertTrue(vault_file.is_file())
        self.assertNotIn("file_cleanup", out.data)
        self.assertIn("journal", out.message)

    def test_mount_failure_keeps_file_when_registration_rollback_fails(self):
        """登记行没撤掉时保留 vault 文件：删了会留下指向缺失文件的坏条目。"""
        register_rb = "-- register rollback\nDELETE FROM dbo.GeoData WHERE Id='g';"
        vault_file = self._vault_file()

        def fake_mount(spec, db, apply=False, allow_prod=False, out_dir=None):
            return mw.ImportResult(False, mw.ImportCode.DB_WRITE, "boom")

        with mock.patch.object(r, "run_register",
                               side_effect=self._fake_register(vault_file,
                                                               register_rb)), \
                mock.patch.object(r, "run", side_effect=fake_mount), \
                mock.patch.object(mw, "_rollback_db",
                                  return_value={"executed": True, "ok": False,
                                                "stdout": "", "stderr": "denied",
                                                "skipped": ""}):
            out = r.run_tif_mount(self.spec(), self.mount_spec(), VERIFY_DB,
                                  apply=True, vault_root=self.vault,
                                  out_dir=self.tmp / "tif_out")
        self.assertFalse(out.ok)
        self.assertTrue(vault_file.is_file())
        self.assertEqual(out.data["file_cleanup"]["kept"], str(vault_file))
        self.assertIn("登记回滚未成功", out.message)
        # 回滚失败也要留合并回滚脚本，编排器/人工可重试
        combined = (self.tmp / "tif_out" / "rollback.sql") \
            .read_text(encoding="utf-8")
        self.assertIn(register_rb.splitlines()[-1], combined)


class TestTifCli(RegisterTestBase):
    """--tif 的 CLI 入口：必填项、互斥、默认值与产物。"""

    def test_cli_tif_requires_site(self):
        self.assertEqual(r.main(["--tif", str(self.tif), "--db", VERIFY_DB,
                                 "--vault-root", str(self.vault)]), 2)

    def test_cli_tif_requires_vault_root(self):
        self.assertEqual(r.main(["--tif", str(self.tif), "--site", "DEMO",
                                 "--db", VERIFY_DB]), 2)

    def test_cli_tif_conflicts_with_other_sources(self):
        for flag, value in (("--source", "rough:WC10_2020"),
                            ("--geodata", "G1"),
                            ("--register-file", str(self.tif)),
                            ("--adopt-vault-file", str(self.tif))):
            code = r.main(["--tif", str(self.tif), flag, value, "--site", "DEMO",
                           "--vault-root", str(self.vault), "--db", VERIFY_DB])
            self.assertEqual(code, 2, flag)

    def test_cli_tif_forwards_specs_and_defaults(self):
        captured = {}

        def fake(register_spec, mount_spec, db, **kw):
            captured.update(reg=register_spec, mount=mount_spec, kw=kw)
            return mw.ImportResult(True, mw.ImportCode.OK, "dry-run", data={})

        with mock.patch.object(r, "run_tif_mount", side_effect=fake):
            code = r.main(["--tif", str(self.tif), "--site", "DEMO",
                           "--vault-root", str(self.vault), "--db", VERIFY_DB,
                           "--file-journal", str(self.tmp / "j.json"),
                           "--file-order-index", "1", "--stack", "--json"])
        self.assertEqual(code, 0)
        self.assertEqual(captured["reg"].file_path, self.tif)
        self.assertEqual(captured["mount"].site, "DEMO")
        self.assertEqual(captured["mount"].info_type,
                         r.VALUE_INFORMATION["roughvalue"])
        self.assertEqual(captured["mount"].file_order_index, 1)
        self.assertTrue(captured["mount"].stack)
        self.assertEqual(captured["kw"]["file_journal"], str(self.tmp / "j.json"))
        self.assertEqual(captured["kw"]["vault_root"], str(self.vault))

    def test_cli_tif_dry_run_writes_register_artifacts(self):
        out = self.tmp / "tif_cli_out"
        with patched_db():
            code = r.main(["--tif", str(self.tif), "--site", "DEMO",
                           "--vault-root", str(self.vault), "--db", VERIFY_DB,
                           "--out-dir", str(out), "--json"])
        self.assertEqual(code, 0)
        self.assertTrue((out / "register" / "plan.json").is_file())
        self.assertTrue((out / "register" / "apply.sql").is_file())
        self.assertTrue((out / "register" / "rollback.sql").is_file())
        # dry-run 不复制 vault 文件
        self.assertFalse((self.vault / r.ROUGHNESS_REL / self.tif.name).exists())

    def test_all_modes_accept_owner_login(self):
        """多账号库：每个模式都必须接受 --owner-login（等价 MUP_OWNER_LOGIN）。"""
        parser = r._build_parser()
        for mode_args in (["--source", "rough:WC10_2020", "--site", "DEMO"],
                          ["--geodata", "G1", "--site", "DEMO"],
                          ["--register-file", str(self.tif)],
                          ["--adopt-vault-file", str(self.tif)],
                          ["--tif", str(self.tif), "--site", "DEMO"]):
            args = parser.parse_args(mode_args + ["--db", VERIFY_DB,
                                                  "--owner-login", "operator_r"])
            self.assertEqual(args.owner_login, "operator_r", mode_args)

    def test_cli_tif_owner_login_reaches_pick_owner(self):
        out = self.tmp / "tif_owner_out"
        with mock.patch.object(mw, "_query_rows", side_effect=fake_db(EMPTY_ROWS)), \
                mock.patch.object(mw, "_pick_owner", return_value=(OWNER, "")) as pick:
            code = r.main(["--tif", str(self.tif), "--site", "DEMO",
                           "--vault-root", str(self.vault), "--db", VERIFY_DB,
                           "--owner-login", "operator_r",
                           "--out-dir", str(out), "--json"])
        self.assertEqual(code, 0)
        self.assertTrue(any(
            call.kwargs.get("login") == "operator_r" for call in pick.call_args_list),
            pick.call_args_list)
        self.assertFalse((self.vault / r.ROUGHNESS_REL / self.tif.name).exists())

    def test_all_modes_accept_file_journal_flag(self):
        """编排器给 roughness 每一行都追加 --file-journal ⇒ 所有模式都必须接受。"""
        parser = r._build_parser()
        for mode_args in (["--source", "rough:WC10_2020", "--site", "DEMO"],
                          ["--geodata", "G1", "--site", "DEMO"],
                          ["--register-file", str(self.tif)],
                          ["--adopt-vault-file", str(self.tif)],
                          ["--tif", str(self.tif), "--site", "DEMO"]):
            args = parser.parse_args(mode_args + ["--db", VERIFY_DB,
                                                  "--file-journal", "j.json"])
            self.assertEqual(args.file_journal, "j.json", mode_args)


class TestAdoptMode(RegisterTestBase):
    """采用模式（--adopt-vault-file）：文件已在 vault 里 ⇒ 只登记，不复制、不删。"""

    def _vault_tile(self, subdir="", name="tile1.tif"):
        """在 vault 里造一个分幅文件（可选子目录），返回绝对路径。"""
        rel = Path("DATAFILES") / "ROUGHNESS"
        if subdir:
            rel = rel / subdir
        target = self.vault / rel / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(self.tif.read_bytes())
        return target

    def _adopt_plan(self, path=None, db=VERIFY_DB):
        path = path or self._vault_tile()
        with patched_db():
            out = r.build_adopt_plan(r.RegisterSpec(file_path=path), db, self.vault)
        self.assertTrue(out.ok, out.message)
        return out.data["plan_obj"]

    # --- 计划 ---------------------------------------------------------------
    def test_adopt_keeps_current_vault_relative_path(self):
        """采用模式保留文件**当前**的 vault 相对路径（含子目录）。"""
        path = self._vault_tile(subdir="分幅组A")
        plan = self._adopt_plan(path)
        self.assertEqual(plan.vault_rel_path,
                         "DATAFILES" + chr(92) + "ROUGHNESS" + chr(92)
                         + "分幅组A" + chr(92) + "tile1.tif")
        self.assertEqual(plan.mode, "adopt")
        self.assertFalse(plan.copy_file)

    def test_adopt_plan_fields_match_register_shape(self):
        """两行口径与 --register-file 一致：判别值/Hash/Size/RemoteStatus/…"""
        path = self._vault_tile()
        plan = self._adopt_plan(path)
        sql = plan.sql
        self.assertEqual(sql.count("INSERT INTO"), 2)
        self.assertIn("N'MTDFileRoughness'", sql)
        self.assertIn("N'MTDGeoDataFile'", sql)
        self.assertIn("0x" + plan.md5.hex().upper(), sql)
        self.assertEqual(plan.size_bytes, path.stat().st_size)
        self.assertIn(",0,0x", sql)          # RemoteStatus=0
        self.assertIn("DATAFILES", sql)
        self.assertEqual(plan.to_dict()["nature"], r.NATURE_ROUGHNESS)

    def test_adopt_nested_subdir_warns_flat_parse_path(self):
        """P1-3：保留子目录 → 告警「MUP 解析路径是扁平口径、未经 GUI 验收」。"""
        path = self._vault_tile(subdir="分幅组A")
        with patched_db():
            out = r.build_adopt_plan(r.RegisterSpec(file_path=path), VERIFY_DB,
                                     self.vault)
        self.assertTrue(out.ok, out.message)
        warnings = out.data.get("warnings") or []
        self.assertTrue(any("扁平口径" in w and "子目录" in w for w in warnings),
                        warnings)

    def test_adopt_flat_file_has_no_nested_warning(self):
        r"""平坦目录（DATAFILES\ROUGHNESS\x.tif）不触发嵌套告警。"""
        path = self._vault_tile()
        with patched_db():
            out = r.build_adopt_plan(r.RegisterSpec(file_path=path), VERIFY_DB,
                                     self.vault)
        self.assertTrue(out.ok, out.message)
        warnings = out.data.get("warnings") or []
        self.assertFalse(any("子目录" in w for w in warnings), warnings)

    def test_adopt_out_of_vault_rejected(self):
        """越界拒绝：待采用文件不在 --vault-root 内。"""
        outside = self.tmp / "outside.tif"
        outside.write_bytes(self.tif.read_bytes())
        with patched_db():
            out = r.build_adopt_plan(r.RegisterSpec(file_path=outside), VERIFY_DB,
                                      self.vault)
        self.assertFalse(out.ok)
        self.assertEqual(out.code, r.ImportCode.INPUT)
        self.assertIn("越界", out.message)

    def test_adopt_missing_file_rejected(self):
        with patched_db():
            out = r.build_adopt_plan(
                r.RegisterSpec(file_path=self.vault / "DATAFILES" / "ROUGHNESS" / "no.tif"),
                VERIFY_DB, self.vault)
        self.assertFalse(out.ok)
        self.assertEqual(out.code, r.ImportCode.INPUT)
        self.assertIn("不存在", out.message)

    def test_adopt_conflict_path_rejected(self):
        path = self._vault_tile()
        with patched_db(rows={"FROM dbo.Files WHERE Path": [["x"]],
                              "FROM dbo.GeoData WHERE Title": []}):
            out = r.build_adopt_plan(r.RegisterSpec(file_path=path), VERIFY_DB, self.vault)
        self.assertFalse(out.ok)
        self.assertEqual(out.code, r.ImportCode.CONFLICT)

    def test_adopt_conflict_title_rejected(self):
        path = self._vault_tile()
        with patched_db(rows={"FROM dbo.Files WHERE Path": [],
                              "FROM dbo.GeoData WHERE Title": [["x"]]}):
            out = r.build_adopt_plan(r.RegisterSpec(file_path=path), VERIFY_DB, self.vault)
        self.assertFalse(out.ok)
        self.assertEqual(out.code, r.ImportCode.CONFLICT)

    # --- 落地 ---------------------------------------------------------------
    def test_adopt_never_copies_the_file(self):
        """采用模式：apply 全程不调用 shutil.copyfile。"""
        path = self._vault_tile()
        plan = self._adopt_plan(path)
        with mock.patch.object(r.shutil, "copyfile") as copier, \
                mock.patch.object(mw, "_run_sql", return_value=(True, "", "")), \
                mock.patch.object(mw, "_query_rows", side_effect=fake_db(_rows_ok(plan))):
            out = r.apply_register_plan(VERIFY_DB, plan, self.vault)
        self.assertTrue(out.ok, out.message)
        self.assertEqual(copier.call_count, 0)
        # 原文件字节没变
        self.assertEqual(path.read_bytes(), self.tif.read_bytes())

    def test_adopt_never_writes_file_journal(self):
        path = self._vault_tile()
        plan = self._adopt_plan(path)
        with mock.patch.object(r.mup_file_journal, "as_journal") as as_journal, \
                mock.patch.object(mw, "_run_sql", return_value=(True, "", "")), \
                mock.patch.object(mw, "_query_rows", side_effect=fake_db(_rows_ok(plan))):
            out = r.apply_register_plan(VERIFY_DB, plan, self.vault)
        self.assertTrue(out.ok, out.message)
        self.assertEqual(as_journal.call_count, 0)

    def test_adopt_write_failure_keeps_original_file(self):
        """写库失败：撤库行，**绝不**删原文件。"""
        path = self._vault_tile()
        plan = self._adopt_plan(path)
        with mock.patch.object(r.shutil, "copyfile") as copier, \
                mock.patch.object(mw, "_run_sql", return_value=(False, "", "boom")), \
                mock.patch.object(mw, "_rollback_db", return_value={"executed": True,
                                                                    "ok": True,
                                                                    "stdout": "",
                                                                    "stderr": "",
                                                                    "skipped": ""}):
            out = r.apply_register_plan(VERIFY_DB, plan, self.vault)
        self.assertFalse(out.ok)
        self.assertEqual(out.code, r.ImportCode.DB_WRITE)
        self.assertEqual(copier.call_count, 0)
        self.assertTrue(path.is_file())
        self.assertEqual(path.read_bytes(), self.tif.read_bytes())

    def test_adopt_verify_failure_keeps_original_file(self):
        """写后校验失败：撤库行，**绝不**删原文件。"""
        path = self._vault_tile()
        plan = self._adopt_plan(path)
        rows = _rows_ok(plan)
        rows["ISNULL((SELECT DATALENGTH(Hash)"] = [
            ["1", "1", "1", "16", "0", str(plan.size_bytes), "1", "1", "1", "1", "1"]]
        with mock.patch.object(r.shutil, "copyfile") as copier, \
                mock.patch.object(mw, "_run_sql", return_value=(True, "", "")), \
                mock.patch.object(mw, "_rollback_db", return_value={"executed": True,
                                                                    "ok": True,
                                                                    "stdout": "",
                                                                    "stderr": "",
                                                                    "skipped": ""}), \
                mock.patch.object(mw, "_query_rows", side_effect=fake_db(rows)):
            out = r.apply_register_plan(VERIFY_DB, plan, self.vault)
        self.assertFalse(out.ok)
        self.assertEqual(out.code, r.ImportCode.VERIFY)
        self.assertEqual(copier.call_count, 0)
        self.assertTrue(path.is_file())
        self.assertEqual(path.read_bytes(), self.tif.read_bytes())

    def test_adopt_rollback_sql_only_deletes_the_two_rows(self):
        """rollback 只删两行（库行），不含任何文件删除。"""
        path = self._vault_tile()
        plan = self._adopt_plan(path)
        rb = plan.rollback_sql
        self.assertEqual(rb.count("DELETE FROM dbo.GeoData"), 1)
        self.assertEqual(rb.count("DELETE FROM dbo.Files"), 1)
        self.assertEqual(rb.count("DELETE"), 2)
        # 文件删除相关的关键字一个都不该出现
        for token in ("unlink", "remove", "shutil", "os.remove", "DELETE_FILE"):
            self.assertNotIn(token, rb)

    def test_adopt_apply_refuses_prod_db(self):
        plan = self._adopt_plan()
        self.assertEqual(
            r.apply_register_plan("MUPLocalDb", plan, self.vault).code,
            r.ImportCode.DB_GUARD)
        self.assertEqual(
            r.apply_register_plan("randomdb", plan, self.vault).code,
            r.ImportCode.DB_GUARD)

    # --- 编排 / CLI ---------------------------------------------------------
    def test_run_adopt_dry_run_keeps_vault_untouched(self):
        path = self._vault_tile()
        before = path.read_bytes()
        with patched_db():
            out = r.run_adopt(r.RegisterSpec(file_path=path), VERIFY_DB, apply=False,
                              vault_root=self.vault, out_dir=self.tmp / "out")
        self.assertTrue(out.ok, out.message)
        self.assertTrue((self.tmp / "out" / "plan.json").is_file())
        self.assertTrue((self.tmp / "out" / "apply.sql").is_file())
        self.assertTrue((self.tmp / "out" / "rollback.sql").is_file())
        self.assertEqual(path.read_bytes(), before)
        # 计划里没有多出第二个文件
        self.assertEqual(len(list((self.vault / "DATAFILES" / "ROUGHNESS").rglob("*.tif"))), 1)

    def test_run_adopt_degrades_copy_guard_to_warning(self):
        """P2-12：copy_vault_guard 拒绝时 adopt 仍成功，但 payload 留痕告警。"""
        path = self._vault_tile()
        refused = mw.ImportResult(False, mw.ImportCode.DB_GUARD, "副本库不得配对生产 vault")
        with patched_db(), mock.patch.object(mw, "copy_vault_guard", return_value=refused):
            out = r.run_adopt(r.RegisterSpec(file_path=path), VERIFY_DB, apply=False,
                              vault_root=self.vault, out_dir=self.tmp / "out_guard")
        self.assertTrue(out.ok, out.message)
        warnings = out.data.get("warnings") or []
        self.assertTrue(any("只读登记" in w and "复制守卫" in w for w in warnings),
                        warnings)
        self.assertTrue(any("不得配对生产 vault" in w for w in warnings), warnings)

    def test_run_register_still_refuses_copy_guard(self):
        """P2-12：复制/登记模式（run_register）仍**硬拒**，不降级。"""
        refused = mw.ImportResult(False, mw.ImportCode.DB_GUARD, "副本库不得配对生产 vault")
        with patched_db(), mock.patch.object(mw, "copy_vault_guard", return_value=refused):
            out = r.run_register(self.spec(), VERIFY_DB, apply=False,
                                 vault_root=self.vault, out_dir=self.tmp / "out_reg")
        self.assertFalse(out.ok)
        self.assertEqual(out.code, mw.ImportCode.DB_GUARD)
        self.assertIn("不得配对生产 vault", out.message)

    def test_run_adopt_requires_vault_root(self):
        path = self._vault_tile()
        with patched_db():
            out = r.run_adopt(r.RegisterSpec(file_path=path), VERIFY_DB, apply=False,
                              vault_root=None)
        self.assertFalse(out.ok)
        self.assertEqual(out.code, r.ImportCode.DB_GUARD)

    def test_cli_adopt_dry_run(self):
        path = self._vault_tile(subdir="组1")
        out = self.tmp / "cli_out"
        with patched_db():
            code = r.main([
                "--adopt-vault-file", str(path),
                "--db", VERIFY_DB,
                "--vault-root", str(self.vault),
                "--out-dir", str(out),
                "--json",
            ])
        self.assertEqual(code, 0)
        self.assertTrue((out / "plan.json").is_file())
        import json as _json
        payload = _json.loads((out / "plan.json").read_text(encoding="utf-8"))
        self.assertEqual(payload["plan"]["mode"], "adopt")
        self.assertFalse(payload["plan"]["copy_file"])
        self.assertIn("组1", payload["plan"]["vault_rel_path"])

    def test_cli_register_and_adopt_are_mutually_exclusive(self):
        code = r.main([
            "--register-file", str(self.tif),
            "--adopt-vault-file", str(self._vault_tile()),
            "--db", VERIFY_DB,
            "--vault-root", str(self.vault),
        ])
        self.assertEqual(code, 2)

    def test_cli_adopt_out_of_vault_rejected(self):
        outside = self.tmp / "outside.tif"
        outside.write_bytes(self.tif.read_bytes())
        with patched_db():
            code = r.main([
                "--adopt-vault-file", str(outside),
                "--db", VERIFY_DB,
                "--vault-root", str(self.vault),
                "--out-dir", str(self.tmp / "o2"),
            ])
        self.assertEqual(code, 2)      # INPUT


if __name__ == "__main__":
    unittest.main()
