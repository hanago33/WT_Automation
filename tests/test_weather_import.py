# encoding: utf-8
"""mup_weather_import 纯函数测试（不写库、不起 C# 宿主）。"""
import os
import re
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import mup_weather_import as w
import mup_tim_convert


class TestWeatherImportUnit(unittest.TestCase):
    def test_apply_ok_whitelist(self):
        self.assertTrue(w.apply_ok("MUPLocalDb_verify"))
        self.assertTrue(w.apply_ok("MUPLocalDb_test"))
        self.assertTrue(w.apply_ok("x_sandbox"))
        self.assertFalse(w.apply_ok("MUPLocalDb"))
        self.assertFalse(w.apply_ok("master"))

    def test_mast_spec_validate(self):
        ok = w.MastSpec(name="副本", latitude=46.3, longitude=129.7, elevation=101, height=125)
        self.assertEqual(ok.validate(), [])
        bad = w.MastSpec(name="", latitude=91, longitude=181, elevation=0, height=0, access_level=9)
        codes = [i.code for i in bad.validate()]
        self.assertEqual(len(codes), 5)
        self.assertTrue(all(c == w.ImportCode.INPUT for c in codes))

    def test_parse_stat_table(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "TI.txt"
            p.write_text("2\n1 " + " ".join(["0.1"] * 16) + "\n2 " + " ".join(["0.2"] * 16) + "\n", encoding="utf-8")
            rows = w._parse_stat_table(p)
            self.assertEqual(len(rows), 32)
            self.assertEqual(rows[0], ("1", "0", "0.1"))
            self.assertEqual(rows[1], ("1", "22.5", "0.1"))
            self.assertEqual(rows[16], ("2", "0", "0.2"))

    def test_parse_stat_table_accepts_gbk_source(self):
        # 中文 Windows 导出的 TI/TISD 表可能是 GBK；旧实现严格按 UTF-8-sig 读会抛错
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "TI.txt"
            p.write_bytes(("湍流强度表\n2\n1 " + " ".join(["0.1"] * 16)
                           + "\n2 " + " ".join(["0.2"] * 16) + "\n").encode("gb18030"))
            rows = w._parse_stat_table(p)
            self.assertEqual(len(rows), 32)
            self.assertEqual(rows[0], ("1", "0", "0.1"))

    def test_sql_literal_escapes_quotes(self):
        self.assertEqual(w._sql_literal("a'b"), "N'a''b'")
        self.assertEqual(w._sql_literal(None), "NULL")

    def test_tim_must_be_internal_format(self):
        with tempfile.TemporaryDirectory() as tmp:
            tim = Path(tmp) / "x.tim"
            tim.write_text("Created by Windographer\n", encoding="utf-8")
            spec = w.MastSpec(name="x", latitude=0, longitude=0, elevation=0, height=10)
            files = w.SourceFiles(tim=tim)
            res = w.run(spec, files, "MUPLocalDb_verify", apply=False,
                        out_dir=Path(tmp) / "out")
            self.assertFalse(res.ok)
            self.assertEqual(res.code, w.ImportCode.INPUT)




class TestWeatherGuards(unittest.TestCase):
    """门禁 / 写后校验（P1-A、P1-B、P2-A、P2-B）——全程不连库、不写 Vault。"""

    def _plan(self, blobs=None, tim_bytes=None, rel=""):
        from datetime import datetime
        spec = w.MastSpec(name="x", latitude=0, longitude=0, elevation=0, height=10)
        return w.WritePlan(
            spec, "c", "h", "s", "f", "t", "tsd", "ts", "fi",
            blobs or w.MatrixBlobs(), None, tim_bytes, "owner",
            datetime(2023, 1, 1), datetime(2023, 1, 2), "", "", rel)

    def test_is_prod_db_case_insensitive(self):
        for name in ("MUPLocalDb", "muplocaldb", " Muplocaldb ", "MUPLOCALDB"):
            self.assertTrue(w.is_prod_db(name), name)
        for name in ("MUPLocalDb_verify", "MUPLocalDb_test", "MUPLocalDb_sandbox", "master"):
            self.assertFalse(w.is_prod_db(name), name)

    def test_resolve_vault_root_never_falls_back_to_prod(self):
        with self.assertRaises(RuntimeError):
            w._resolve_vault_root(None)
        with tempfile.TemporaryDirectory() as tmp:
            backend = w._resolve_vault_root(tmp)
            self.assertEqual(backend.kind, "local")
            self.assertEqual(backend.root, Path(tmp).resolve())

    def test_apply_plan_rejects_lowercase_prod_db(self):
        res = w.apply_plan("muplocaldb", self._plan())
        self.assertFalse(res.ok)
        self.assertEqual(res.code, w.ImportCode.DB_GUARD)

    def test_apply_plan_rejects_non_whitelisted_copy_db(self):
        res = w.apply_plan("SomeOtherDb", self._plan())
        self.assertFalse(res.ok)
        self.assertEqual(res.code, w.ImportCode.DB_GUARD)

    def test_danger_write_prod_actually_releases_guard(self):
        ok = w.ImportResult(True, w.ImportCode.OK, "ok")
        with unittest.mock.patch.object(w, "_run_sql", return_value=(True, "", "")), \
                unittest.mock.patch.object(w, "_verify", return_value=ok):
            res = w.apply_plan("muplocaldb", self._plan(), allow_prod=True)
        self.assertTrue(res.ok, res.message)

    def test_danger_write_prod_off_still_rejects(self):
        res = w.apply_plan("MUPLocalDb", self._plan())
        self.assertFalse(res.ok)
        self.assertEqual(res.code, w.ImportCode.DB_GUARD)

    def test_copy_db_cannot_pair_prod_vault(self):
        with tempfile.TemporaryDirectory() as tmp:
            res = w.apply_plan(
                "MUPLocalDb_verify",
                self._plan(w.MatrixBlobs(turb=b"zz"), b"tim", "DATAFILES/X.tim"),
                Path(tmp), prod_vault_root=Path(tmp))
        self.assertFalse(res.ok)
        self.assertEqual(res.code, w.ImportCode.DB_GUARD)
        self.assertIn("生产 vault", res.message)

    def test_apply_without_vault_root_fails_closed_before_compute(self):
        with tempfile.TemporaryDirectory() as tmp:
            tim = Path(tmp) / "x.tim"
            tim.write_bytes(b"VERSION2.0\n*630822816000000000;44$1;92$1;\n")
            spec = w.MastSpec(name="x", latitude=46.3, longitude=129.7, elevation=101, height=125)
            res = w.run(spec, w.SourceFiles(tim=tim), "MUPLocalDb_verify", apply=True,
                        out_dir=Path(tmp) / "out")
        self.assertFalse(res.ok)
        self.assertEqual(res.code, w.ImportCode.DB_GUARD)
        self.assertIn("--vault-root", res.message)

    def test_verify_catches_missing_files_row(self):
        plan = self._plan(w.MatrixBlobs(turb=b"abcd"), b"timdata", "DATAFILES/X.tim")
        row = ["1", "1", "1", "0", "0", "0", "0", "0", "4", "0", "0"]
        with unittest.mock.patch.object(w, "_query_rows", return_value=[row]):
            res = w._verify("MUPLocalDb_verify", plan)
        self.assertFalse(res.ok)
        self.assertEqual(res.code, w.ImportCode.VERIFY)
        self.assertIn("files", res.message)

    def test_verify_catches_missing_stability_row(self):
        plan = self._plan(w.MatrixBlobs(freq=b"12", percentages=b"3"))
        row = ["1", "1", "0", "0", "0", "0", "0", "0", "0", "0", "2"]
        with unittest.mock.patch.object(w, "_query_rows", return_value=[row]):
            res = w._verify("MUPLocalDb_verify", plan)
        self.assertFalse(res.ok)
        self.assertIn("stability", res.message)

    def test_verify_catches_missing_vault_file(self):
        plan = self._plan(w.MatrixBlobs(turb=b"abcd"), b"timdata", "DATAFILES/X.tim")
        row = ["1", "1", "1", "0", "0", "0", "1", "1", "4", "0", "0"]
        with tempfile.TemporaryDirectory() as tmp, \
                unittest.mock.patch.object(w, "_query_rows", return_value=[row]):
            res = w._verify("MUPLocalDb_verify", plan, Path(tmp))
        self.assertFalse(res.ok)
        self.assertIn("vault 文件缺失", res.message)

    def test_verify_passes_with_vault_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            plan = self._plan(w.MatrixBlobs(turb=b"abcd"), b"timdata", "DATAFILES/X.tim")
            target = Path(tmp) / plan.vault_rel_path
            target.parent.mkdir(parents=True)
            target.write_bytes(b"timdata")
            row = ["1", "1", "1", "0", "0", "0", "1", "1", "4", "0", "0"]
            with unittest.mock.patch.object(w, "_query_rows", return_value=[row]):
                res = w._verify("MUPLocalDb_verify", plan, Path(tmp))
        self.assertTrue(res.ok, res.message)
        self.assertTrue(res.data["vault"]["checked"])


class TestWeatherPlanSql(unittest.TestCase):
    def test_description_empty_writes_empty_string_not_null(self):
        spec = w.MastSpec(name="x", latitude=46.3, longitude=129.7, elevation=101, height=125)
        blobs = w.MatrixBlobs(turb=b"abcd")
        with unittest.mock.patch.object(w, "_query_rows", return_value=[]), \
                unittest.mock.patch.object(w, "_pick_owner", return_value=("owner", "")):
            res = w.build_plan(spec, w.SourceFiles(), blobs, "MUPLocalDb_verify")
        self.assertTrue(res.ok, res.message)
        sql = res.data["plan_obj"].sql
        self.assertIn("N''" + ",", sql)


class TestVariableWidthReadChannel(unittest.TestCase):
    """P1-A 的归属边界：sqlcmd 的 `-W` 与 `-y` 互斥，读变长列必须换通道。

    这一族断言直接钉住 argv —— 旧实现同时给 `-h -1 -W` 和变长值，sqlcmd 按默认
    256 个显示字符裁剪并在 rc=0 下返回：长值（生产 NSParameters_kl_cmu 108 字符）
    静默变成 64 字符，写后校验还报 [OK]。只在调用方断言「读到几段」抓不住这个回归，
    因为裁剪发生在参数层。
    """

    @staticmethod
    def _capture_run():
        seen = {}

        class FakeProc:
            returncode = 0
            stdout = b""
            stderr = b""

        def fake_run(command, **kwargs):
            seen["command"] = list(command)
            seen["kwargs"] = kwargs
            return FakeProc()

        return fake_run, seen

    def test_default_channel_uses_w_and_has_no_width_flag(self):
        fake_run, seen = self._capture_run()
        with unittest.mock.patch.object(w.subprocess, "run", side_effect=fake_run):
            ok, _out, _err = w._run_sql("MUPLocalDb_verify", "SELECT 1;")
        self.assertTrue(ok)
        self.assertIn("-W", seen["command"])
        self.assertNotIn("-y", seen["command"])

    def test_var_width_channel_uses_y_and_never_w(self):
        # 互斥是根因：带 -y 时再给 -W 会让 -y 失效，值又被裁回 256 字符。
        fake_run, seen = self._capture_run()
        with unittest.mock.patch.object(w.subprocess, "run", side_effect=fake_run):
            w._run_sql("MUPLocalDb_verify", "SELECT 1;", var_width=912)
        self.assertIn("-y", seen["command"])
        self.assertEqual(seen["command"][seen["command"].index("-y") + 1], "912")
        self.assertNotIn("-W", seen["command"])

    def test_read_sized_rows_carries_the_width_to_the_channel(self):
        fake_run, seen = self._capture_run()
        with unittest.mock.patch.object(w.subprocess, "run", side_effect=fake_run):
            w.read_sized_rows("MUPLocalDb_verify", "SELECT 1;", var_width=4008)
        self.assertIn("-y", seen["command"])
        self.assertEqual(seen["command"][seen["command"].index("-y") + 1], "4008")
        self.assertNotIn("-W", seen["command"])

    def test_var_column_width_sizes_the_hex_channel(self):
        # hex 每字节两个显示字符 + 余量；宽度只影响填充，正确性由完整性断言保证。
        with unittest.mock.patch.object(w, "_query_rows", return_value=[["452"]]):
            self.assertEqual(w.var_column_width("MUPLocalDb_verify", "SELECT 1;"), 912)
        with unittest.mock.patch.object(w, "_query_rows", return_value=[["1"]]):
            self.assertEqual(w.var_column_width("MUPLocalDb_verify", "SELECT 1;"),
                             w.VAR_READ_MIN_WIDTH)

    def test_var_column_width_refuses_over_the_sqlcmd_cap(self):
        # 超过 -y 上限时主动抛错（调用方 fail-closed），而不是让 sqlcmd 静默裁剪。
        with unittest.mock.patch.object(w, "_query_rows", return_value=[["4000"]]):
            with self.assertRaises(RuntimeError) as ctx:
                w.var_column_width("MUPLocalDb_verify", "SELECT 1;")
        self.assertIn("上限", str(ctx.exception))

    def test_var_column_width_does_not_guess_a_missing_probe_result(self):
        for rows in ([], [[]], [["  "]], [["abc"]], [["-3"]]):
            with unittest.mock.patch.object(w, "_query_rows", return_value=rows):
                with self.assertRaises(RuntimeError):
                    w.var_column_width("MUPLocalDb_verify", "SELECT 1;")

    def test_hex_length_reason_catches_truncation_before_decoding(self):
        # 生产 dbo.Parameters 的 NSParameters_kl_cmu 真值：108 个字符 / 10 段，
        # nvarchar 的 DATALENGTH = 216 字节 ⇒ hex 通道需要 432 个显示字符；
        # 旧通道按 256 个字符裁剪，解码只剩 6 段，这里必须在解码前抓住。
        value = ("0.02022549|0.01315743|0.01472236|0.01825944|0.02210621|0.02653888|"
                 "0.0298916|0.03274137|0.03031528|0.01277354")
        self.assertEqual(len(value), 108)
        self.assertEqual(len(value.split("|")), 10)
        data_length = len(value.encode("utf-16-le"))
        full = value.encode("utf-16-le").hex().upper()
        self.assertEqual(len(full), 2 * data_length)
        self.assertIsNone(w.hex_length_reason(full, str(data_length)))
        reason = w.hex_length_reason(full[:256], str(data_length))
        self.assertIsNotNone(reason)
        self.assertIn("裁剪", reason)
        self.assertIn("2×DATALENGTH=432", reason)
        # 按残缺值解码只剩 64 个字符 / 6 段——正是 P1-A 报告里的观测值；
        # 断言的作用就是不让这种残值走到解码这一步。
        clipped = bytes.fromhex(full[:256]).decode("utf-16-le")
        self.assertEqual(len(clipped), 64)
        self.assertEqual(len(clipped.split("|")), 6)

    def test_hex_length_reason_shapes(self):
        self.assertIsNone(w.hex_length_reason("", "0"))      # 零长度列
        self.assertIsNone(w.hex_length_reason("zz", "-1"))   # NULL 哨兵
        self.assertIn("奇数", w.hex_length_reason("ABC", "1"))
        self.assertIn("不是整数", w.hex_length_reason("AB", None))
        self.assertIn("负数", w.hex_length_reason("AB", "-7"))
        # 长度自洽但不是 hex（库里手写的文本值）：这里只判完整性，保留原样由调用方决定。
        self.assertIsNone(w.hex_length_reason("zz", "1"))


class TestSqlTextSharedBatchB(unittest.TestCase):
    """批次B：共享 _sql_text/_sql_text_eq 上收 mw（全体接口公共模块）+ 五面接入。

    钉三件事：中文名 hex 形状、ASCII 维持 N'...'（计划形状零变化）、四份旧本地
    实现委托后逐字节一致。
    """

    def test_shared_sql_text_semantics(self):
        self.assertEqual(w._sql_text(None), "NULL")
        self.assertEqual(w._sql_text("a'b"), "N'a''b'")   # ASCII：_sql_literal 形状不变
        want = "CONVERT(nvarchar(max), 0x%s)" % "样例站".encode("utf-16-le").hex().upper()
        self.assertEqual(w._sql_text("样例站"), want)

    def test_shared_sql_text_eq_shape(self):
        lit = w._sql_text("样例站")
        self.assertEqual(w._sql_text_eq("Name", "样例站"),
                         "CASE WHEN Name = %s OR (Name IS NULL AND %s IS NULL) "
                         "THEN 1 ELSE 0 END" % (lit, lit))
        # None → 双向 IS NULL
        self.assertIn("Name IS NULL AND NULL IS NULL", w._sql_text_eq("Name", None))

    def test_name_or_id_selector_where(self):
        # 中文选择器：只有 Name 分支（hex），不带 Id 分支
        self.assertEqual(w._sql_name_or_id("Name", "Id", "样例站"),
                         "Name=" + w._sql_text("样例站"))
        # GUID/ASCII 选择器：与旧实现 `Name=N'..' OR Id=N'..'` 逐字节一致
        guid = "06ab7ec2-2623-4df3-abe9-225bd9efc7e1"
        self.assertEqual(w._sql_name_or_id("Name", "Id", guid),
                         "Name=N'%s' OR Id=N'%s'" % (guid, guid))
        self.assertEqual(w._sql_name_or_id("Name", "Id", "DEMO"),
                         "Name=N'DEMO' OR Id=N'DEMO'")

    def test_thin_wrappers_delegate_byte_identical(self):
        import mup_element_import, mup_project_import, mup_site_import, mup_synthesis_import
        for value in (None, "ASCII'name", "样例站", "综合6"):
            for mod in (mup_site_import, mup_project_import,
                        mup_synthesis_import, mup_element_import):
                self.assertEqual(mod._sql_text(value), w._sql_text(value), (mod.__name__, value))
        self.assertEqual(mup_site_import._sql_text_eq("Name", "样例站"),
                         w._sql_text_eq("Name", "样例站"))

    def test_chinese_climatology_name_uses_hex_in_dedupe_and_plan(self):
        spec = w.MastSpec(name="样例气象", description="中文描述", latitude=46.3,
                          longitude=129.7, elevation=101, height=125)
        hex_lit = "CONVERT(nvarchar(max), 0x%s)" % "样例气象".encode("utf-16-le").hex().upper()
        hex_desc = "CONVERT(nvarchar(max), 0x%s)" % "中文描述".encode("utf-16-le").hex().upper()
        with unittest.mock.patch.object(w, "_query_rows", return_value=[]) as query, \
                unittest.mock.patch.object(w, "_pick_owner", return_value=("owner-1", "")):
            res = w.build_plan(spec, w.SourceFiles(), w.MatrixBlobs(turb=b"ab"),
                               "MUPLocalDb_zh_verify")
        self.assertTrue(res.ok, res.message)
        # 读侧同名查重 WHERE 走 hex（N'中文' 会在 GBK stdin 通道被改写，恒不命中）
        dedupe_sql = query.call_args_list[0].args[1]
        self.assertIn("WHERE Name=" + hex_lit, dedupe_sql)
        # 写侧 Climatologies.Name/Summary_Description 同口径
        plan = res.data["plan_obj"]
        self.assertIn("INSERT INTO dbo.Climatologies", plan.sql)
        self.assertIn("," + hex_lit + "," + hex_desc + ",", plan.sql)
        # rollback 只碰 GUID，不含文本字面量
        self.assertNotIn("CONVERT(nvarchar", plan.rollback_sql)

    def test_ascii_climatology_name_keeps_n_literal_shape(self):
        spec = w.MastSpec(name="M1", latitude=46.3, longitude=129.7,
                          elevation=101, height=125)
        with unittest.mock.patch.object(w, "_query_rows", return_value=[]) as query, \
                unittest.mock.patch.object(w, "_pick_owner", return_value=("owner-1", "")):
            res = w.build_plan(spec, w.SourceFiles(), w.MatrixBlobs(turb=b"ab"),
                               "MUPLocalDb_zh_verify")
        self.assertTrue(res.ok, res.message)
        dedupe_sql = query.call_args_list[0].args[1]
        self.assertIn("WHERE Name=N'M1'", dedupe_sql)
        self.assertNotIn("CONVERT(nvarchar", dedupe_sql)
        self.assertIn("N'M1'", res.data["plan_obj"].sql)

    def test_resolve_internal_tim_uses_hex_for_chinese_name(self):
        with unittest.mock.patch.object(w, "_query_rows", return_value=[]) as query:
            self.assertIsNone(w.resolve_internal_tim("MUPLocalDb_zh_verify", "样例气象",
                                                     Path("Z:/nowhere")))
        sql = query.call_args_list[0].args[1]
        self.assertIn("WHERE c.Name=CONVERT(nvarchar(max), 0x%s)"
                      % "样例气象".encode("utf-16-le").hex().upper(), sql)

    def test_chinese_tim_display_name_uses_hex_in_plan(self):
        # G4 修正后 Files.DisplayName 对齐金样口径 = <TimeSeries Id>.tim（ASCII）；
        # 中文名不再出现在 Files 行，Climatologies.Name 的 hex 口径由上面用例覆盖。
        # 注意 .tim 字节必须是真实内部格式（0x0B 前缀 + BinaryWriter 字符串流）。
        import mup_tim_convert
        with tempfile.TemporaryDirectory() as tmp:
            tim = Path(tmp) / "样例时序.tim"
            tim.write_bytes(mup_tim_convert.render_tim(
                [(630822816000000000, [(44, "1"), (92, "1")])]))
            spec = w.MastSpec(name="x", latitude=0, longitude=0, elevation=0, height=10)
            with unittest.mock.patch.object(w, "_query_rows", return_value=[]), \
                    unittest.mock.patch.object(w, "_pick_owner", return_value=("owner-1", "")):
                res = w.build_plan(spec, w.SourceFiles(tim=tim),
                                   w.MatrixBlobs(turb=b"ab"), "MUPLocalDb_zh_verify")
            self.assertTrue(res.ok, res.message)
            self.assertIn("INSERT INTO dbo.Files", res.data["plan_obj"].sql)
            # 金样口径：DisplayName 与 Path 同名 = <TimeSeries Id>.tim
            plan = res.data["plan_obj"]
            m = re.search(r"N'([0-9a-f-]{36})\.tim'", plan.sql)
            self.assertIsNotNone(m)
            self.assertEqual(m.group(1) + ".tim", plan.ts_id + ".tim")
            self.assertNotIn("样例时序", plan.sql)


class TestMultiHeightWriter(unittest.TestCase):
    """G2 多高度：层位表、每层一套子树、FK 对位、回滚覆盖、单层 SQL 形状不变。"""

    def _spec(self, **kw):
        base = dict(name="塔A", latitude=46.3, longitude=129.7, elevation=101, height=50.0)
        base.update(kw)
        return w.MastSpec(**base)

    @staticmethod
    def _files_with_tim(tmp, records, name="a.tim"):
        p = Path(tmp) / name
        p.write_bytes(mup_tim_convert.render_tim(records))
        return w.SourceFiles(tim=p)

    def test_heights_property_dedups_keeping_order(self):
        spec = self._spec(height=50.0, extra_heights=[100.0, 50.0, 10.0])
        self.assertEqual(spec.heights, [50.0, 100.0, 10.0])

    def test_validate_rejects_nonpositive_extra_height(self):
        spec = self._spec(height=50.0, extra_heights=[0.0, -3])
        issues = spec.validate()
        self.assertEqual([i.code for i in issues].count(w.ImportCode.INPUT), 2)
        self.assertTrue(all("高度必须为正数" in i.message for i in issues))

    def test_multi_plan_one_rowset_per_height(self):
        from datetime import datetime, timedelta
        with tempfile.TemporaryDirectory() as tmp:
            f50 = self._files_with_tim(tmp, [(630822816000000000, [(44, "3.2"), (92, "100")])])
            spec = self._spec(height=50.0, extra_heights=[100.0])
            blobs = {50.0: w.MatrixBlobs(turb=b"t5", tisd=b"d5", freq=b"f5", percentages=b"p5"),
                     100.0: w.MatrixBlobs(turb=b"t10")}
            files = {50.0: f50, 100.0: w.SourceFiles()}
            with unittest.mock.patch.object(w, "_query_rows", return_value=[]), \
                    unittest.mock.patch.object(w, "_pick_owner", return_value=("owner-1", "")):
                res = w.build_plan_multi(spec, files, blobs, "MUPLocalDb_zh_verify")
        self.assertTrue(res.ok, res.message)
        plan = res.data["plan_obj"]
        sql = plan.sql
        self.assertEqual(sql.count("INSERT INTO dbo.Climatologies"), 1)
        self.assertEqual(sql.count("INSERT INTO dbo.ClimatologyHeights"), 2)
        self.assertEqual(sql.count("INSERT INTO dbo.ClimatologyStabilities"), 1)
        self.assertEqual(sql.count("INSERT INTO dbo.ClimatologyFrequenciesContainers"), 1)
        self.assertEqual(sql.count("INSERT INTO dbo.ClimatologyTurbulences"), 2)
        self.assertEqual(sql.count("INSERT INTO dbo.ClimatologyTurbulenceStandardDeviations"), 1)
        self.assertEqual(sql.count("INSERT INTO dbo.ClimatologyTimeSeries"), 1)
        self.assertEqual(sql.count("INSERT INTO dbo.Files"), 1)
        # 子树矩阵对位：turb@50 = b"t5"（0x7435），turb@100 = b"t10"（0x743130）
        hp50 = next(h for h in plan.height_plans if h.height == 50.0)
        hp100 = next(h for h in plan.height_plans if h.height == 100.0)
        self.assertIn("0x7435,NULL," + w._sql_literal(hp50.height_id) + ");", sql)
        self.assertIn("0x743130,NULL," + w._sql_literal(hp100.height_id) + ");", sql)
        self.assertNotIn("0x7435,NULL," + w._sql_literal(hp100.height_id) + ");", sql)
        # CreatedFromTimeSeries=0（矩阵来自 TI/TISD 文件导入，金样 C1831 口径）
        self.assertIn(",0,0x", sql)
        # DisplayName 金样口径
        self.assertEqual(re.search(r"N'([0-9a-f-]{36})\.tim'", sql).group(1) + ".tim",
                         hp50.ts_id + ".tim")
        # period = 各层 .tim 首末并集
        self.assertEqual(plan.period_begin,
                         datetime(1, 1, 1) + timedelta(microseconds=630822816000000000 // 10))
        # 回滚覆盖两层全部行
        self.assertEqual(plan.rollback_sql.count("DELETE FROM dbo.ClimatologyHeights"), 2)
        self.assertEqual(plan.rollback_sql.count("DELETE FROM dbo.Files"), 1)
        self.assertIn(w._sql_literal(plan.climatology_id), plan.rollback_sql)

    def test_multi_plan_fails_closed_when_a_height_has_no_data(self):
        with tempfile.TemporaryDirectory() as tmp:
            spec = self._spec(height=50.0, extra_heights=[100.0])
            blobs = {50.0: w.MatrixBlobs(turb=b"t")}
            files = {50.0: w.SourceFiles()}          # 100 层完全缺条目
            with unittest.mock.patch.object(w, "_query_rows", return_value=[]), \
                    unittest.mock.patch.object(w, "_pick_owner", return_value=("owner-1", "")):
                res = w.build_plan_multi(spec, files, blobs, "MUPLocalDb_zh_verify")
        self.assertFalse(res.ok)
        self.assertEqual(res.code, w.ImportCode.INPUT)
        self.assertIn("100", res.message)

    def test_multi_plan_name_conflict(self):
        spec = self._spec()
        blobs = {50.0: w.MatrixBlobs(turb=b"t")}
        files = {50.0: w.SourceFiles()}
        with unittest.mock.patch.object(w, "_query_rows", return_value=[["exists"]]), \
                unittest.mock.patch.object(w, "_pick_owner", return_value=("owner-1", "")):
            res = w.build_plan_multi(spec, files, blobs, "MUPLocalDb_zh_verify")
        self.assertEqual(res.code, w.ImportCode.CONFLICT)

    def test_apply_plan_multi_writes_all_vault_files(self):
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as vault:
            f50 = self._files_with_tim(tmp, [(630822816000000000, [(44, "1")])], "h50.tim")
            f100 = self._files_with_tim(tmp, [(630822822000000000, [(44, "2")])], "h100.tim")
            spec = self._spec(height=50.0, extra_heights=[100.0])
            blobs = {50.0: w.MatrixBlobs(turb=b"t5"), 100.0: w.MatrixBlobs(turb=b"t10")}
            files = {50.0: f50, 100.0: f100}
            with unittest.mock.patch.object(w, "_query_rows", return_value=[]), \
                    unittest.mock.patch.object(w, "_pick_owner", return_value=("owner-1", "")):
                res = w.build_plan_multi(spec, files, blobs, "MUPLocalDb_zc_test")
            plan = res.data["plan_obj"]
            ok = w.ImportResult(True, w.ImportCode.OK, "ok")
            with unittest.mock.patch.object(w, "_run_sql", return_value=(True, "", "")), \
                    unittest.mock.patch.object(w, "_verify_multi", return_value=ok) as vm:
                applied = w.apply_plan("MUPLocalDb_zc_test", plan, Path(vault))
            self.assertTrue(applied.ok, applied.message)
            vm.assert_called_once()
            written = sorted(Path(p) for p in applied_ok_paths(plan, Path(vault)))
            self.assertEqual(len(written), 2)
            for hp in plan.height_plans:
                target = Path(vault) / hp.vault_rel_path
                self.assertTrue(target.is_file())
                self.assertEqual(target.read_bytes(), hp.tim_bytes)
            # 独立断言 verify 收到的 vault 后端透传正确（本地后端的根就是 vault）
            self.assertEqual(vm.call_args.args[2].kind, "local")
            self.assertEqual(vm.call_args.args[2].root, Path(vault).resolve())

    def test_apply_plan_second_vault_write_failure_rolls_back_first(self):
        # 复审 P3-8：多 vault 部分写失败 → 已写文件回滚、一条 SQL 都不发
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as vault:
            f50 = self._files_with_tim(tmp, [(630822816000000000, [(44, "1")])], "h50.tim")
            f100 = self._files_with_tim(tmp, [(630822822000000000, [(44, "2")])], "h100.tim")
            spec = self._spec(height=50.0, extra_heights=[100.0])
            blobs = {50.0: w.MatrixBlobs(turb=b"t5"), 100.0: w.MatrixBlobs(turb=b"t10")}
            files = {50.0: f50, 100.0: f100}
            with unittest.mock.patch.object(w, "_query_rows", return_value=[]), \
                    unittest.mock.patch.object(w, "_pick_owner", return_value=("owner-1", "")):
                plan = w.build_plan_multi(spec, files, blobs, "MUPLocalDb_zc_test").data["plan_obj"]
            hp100 = next(h for h in plan.height_plans if h.height == 100.0)
            hp50 = next(h for h in plan.height_plans if h.height == 50.0)
            # 第二层落点预置为目录 → write_bytes 抛 OSError（height_plans 按 spec.heights
            # 排序，50 先写成功、100 写失败）
            (Path(vault) / hp100.vault_rel_path).mkdir(parents=True)
            with unittest.mock.patch.object(w, "_run_sql") as run_sql:
                applied = w.apply_plan("MUPLocalDb_zc_test", plan, Path(vault))
        self.assertFalse(applied.ok)
        self.assertEqual(applied.code, w.ImportCode.DB_WRITE)
        self.assertIn("Vault 写入失败", applied.message)
        run_sql.assert_not_called()
        self.assertFalse((Path(vault) / hp50.vault_rel_path).exists())   # 第一个已回滚

    def test_apply_plan_sql_failure_deletes_written_files(self):
        # 复审 P3-8：_run_sql 失败 → 已写 vault 文件全部删除、不进入校验
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as vault:
            f50 = self._files_with_tim(tmp, [(630822816000000000, [(44, "1")])], "h50.tim")
            f100 = self._files_with_tim(tmp, [(630822822000000000, [(44, "2")])], "h100.tim")
            spec = self._spec(height=50.0, extra_heights=[100.0])
            blobs = {50.0: w.MatrixBlobs(turb=b"t5"), 100.0: w.MatrixBlobs(turb=b"t10")}
            files = {50.0: f50, 100.0: f100}
            with unittest.mock.patch.object(w, "_query_rows", return_value=[]), \
                    unittest.mock.patch.object(w, "_pick_owner", return_value=("owner-1", "")):
                plan = w.build_plan_multi(spec, files, blobs, "MUPLocalDb_zc_test").data["plan_obj"]
            with unittest.mock.patch.object(w, "_run_sql", return_value=(False, "", "boom")), \
                    unittest.mock.patch.object(w, "_verify_multi") as vm:
                applied = w.apply_plan("MUPLocalDb_zc_test", plan, Path(vault))
        self.assertFalse(applied.ok)
        self.assertEqual(applied.code, w.ImportCode.DB_WRITE)
        self.assertIn("写库失败", applied.message)
        vm.assert_not_called()
        for hp in plan.height_plans:
            self.assertFalse((Path(vault) / hp.vault_rel_path).exists())

    def test_verify_multi_catches_missing_second_height(self):
        from datetime import datetime
        with tempfile.TemporaryDirectory() as tmp:
            f50 = self._files_with_tim(tmp, [(630822816000000000, [(44, "1")])])
            spec = self._spec(height=50.0, extra_heights=[100.0])
            blobs = {50.0: w.MatrixBlobs(turb=b"t5"), 100.0: w.MatrixBlobs(turb=b"t10")}
            files = {50.0: f50, 100.0: w.SourceFiles()}
            with unittest.mock.patch.object(w, "_query_rows", return_value=[]), \
                    unittest.mock.patch.object(w, "_pick_owner", return_value=("owner-1", "")):
                plan = w.build_plan_multi(spec, files, blobs, "MUPLocalDb_zh_verify").data["plan_obj"]
            # 第二层 height 行缺失：除 climatology 外全部为 0
            names = ["climatology"]
            for _ in plan.height_plans:
                names += ["height", "turbulence", "turbulence_std", "stability",
                          "freq_container", "timeseries", "files"]
            vals = [1] + [0] * (len(names) - 1)
            vals += [0] * (3 * len(plan.height_plans))
            with unittest.mock.patch.object(w, "_query_rows", return_value=[[str(v) for v in vals]]):
                res = w._verify_multi("MUPLocalDb_zh_verify", plan)
        self.assertFalse(res.ok)
        self.assertEqual(res.code, w.ImportCode.VERIFY)
        self.assertIn("h50.height", res.message)

    def test_single_height_run_rejects_manual_tim_with_extra_heights(self):
        with tempfile.TemporaryDirectory() as tmp:
            tim = Path(tmp) / "a.tim"
            tim.write_bytes(mup_tim_convert.render_tim([(630822816000000000, [(44, "1")])]))
            spec = self._spec(height=50.0, extra_heights=[100.0])
            res = w.run(spec, w.SourceFiles(tim=tim), "MUPLocalDb_zh_verify", apply=False,
                        out_dir=Path(tmp) / "out")
        self.assertFalse(res.ok)
        self.assertEqual(res.code, w.ImportCode.INPUT)
        self.assertIn("mast-txt", res.message)


class TestMastTxtOrchestration(unittest.TestCase):
    """--mast-txt 编排（G1）：转换注入、来源冲突、高度对位、XML 高度读取。"""

    XML_2H = """<?xml version="1.0"?>
<XMLSettings>
  <Separator>4</Separator> <HeaderLineNumber>5</HeaderLineNumber> <FirstDataLineNumber>6</FirstDataLineNumber>
  <SelectedEncoding>US-ASCII</SelectedEncoding> <DoesDateAndTimeShareColumn>true</DoesDateAndTimeShareColumn>
  <DefaultHeight>50</DefaultHeight> <DateTimeFormat>yyyy/MM/dd HH:mm</DateTimeFormat>
  <Columns>
    <ColumnsSettings><Header>Date/Time</Header><DataSens>107</DataSens><Height /></ColumnsSettings>
    <ColumnsSettings><Header>Anem_50m_Avg [m/s]</Header><DataSens>44</DataSens><Height>50</Height></ColumnsSettings>
    <ColumnsSettings><Header>Vane_50m_Avg [Deg]</Header><DataSens>92</DataSens><Height>50</Height></ColumnsSettings>
    <ColumnsSettings><Header>Anem_100m_Avg [m/s]</Header><DataSens>44</DataSens><Height>100</Height></ColumnsSettings>
    <ColumnsSettings><Header>_</Header><DataSens>0</DataSens><Height /></ColumnsSettings>
  </Columns>
</XMLSettings>"""

    TXT_2H = ("Created by Windographer\r\n\r\nLatitude = N 46.3\r\n\r\n"
              "Date/Time\tAnem_50m_Avg [m/s]\tVane_50m_Avg [Deg]\tAnem_100m_Avg [m/s]\t\r\n"
              "2023/04/02 00:00\t3.991\t122.6\t5.111\t\r\n"
              "2023/04/02 00:10\t3.532\t113.6\t5.222\t\r\n")

    def _write(self, tmp):
        txt = Path(tmp) / "mast-tim.txt"
        txt.write_text(self.TXT_2H, encoding="ascii", newline="")
        xml = Path(tmp) / "cfg.xml"
        xml.write_text(self.XML_2H, encoding="utf-8")
        return txt, xml

    def test_mast_txt_conflicts_with_tim(self):
        with tempfile.TemporaryDirectory() as tmp:
            txt, xml = self._write(tmp)
            spec = w.MastSpec(name="x", latitude=0, longitude=0, elevation=0, height=50)
            res = w.run(spec, w.SourceFiles(tim=Path(tmp) / "a.tim"), "MUPLocalDb_zh_verify",
                        apply=False, out_dir=Path(tmp) / "out",
                        mast_txt=str(txt), config_xml=str(xml))
        self.assertEqual(res.code, w.ImportCode.INPUT)
        self.assertIn("冲突", res.message)

    def test_mast_txt_xml_height_set_must_match_heights(self):
        with tempfile.TemporaryDirectory() as tmp:
            txt, xml = self._write(tmp)
            spec = w.MastSpec(name="x", latitude=0, longitude=0, elevation=0, height=50,
                              extra_heights=[80.0])   # XML 组是 50/100 → 不一致
            res = w.run(spec, w.SourceFiles(), "MUPLocalDb_zh_verify", apply=False,
                        out_dir=Path(tmp) / "out", mast_txt=str(txt), config_xml=str(xml))
        self.assertEqual(res.code, w.ImportCode.INPUT)
        self.assertIn("不一致", res.message)

    def test_mast_txt_height_count_mismatch_without_xml(self):
        with tempfile.TemporaryDirectory() as tmp:
            txt, _xml = self._write(tmp)
            spec = w.MastSpec(name="x", latitude=0, longitude=0, elevation=0, height=50)
            # 无 XML：组高度来自表头记号（50/100 两个），给 1 个 --height → 数量不一致
            res = w.run(spec, w.SourceFiles(), "MUPLocalDb_zh_verify", apply=False,
                        out_dir=Path(tmp) / "out", mast_txt=str(txt))
        self.assertEqual(res.code, w.ImportCode.INPUT)
        self.assertIn("数量不一致", res.message)

    def test_mast_txt_converts_then_fails_closed_on_vault_guard(self):
        with tempfile.TemporaryDirectory() as tmp:
            txt, xml = self._write(tmp)
            spec = w.MastSpec(name="x", latitude=0, longitude=0, elevation=0, height=50,
                              extra_heights=[100.0])
            res = w.run(spec, w.SourceFiles(), "MUPLocalDb_zh_verify", apply=True,
                        out_dir=Path(tmp) / "out", mast_txt=str(txt), config_xml=str(xml))
        self.assertFalse(res.ok)
        self.assertEqual(res.code, w.ImportCode.DB_GUARD)
        self.assertIn("--vault-root", res.message)

    def test_mast_txt_unknown_column_fails_closed_end_to_end(self):
        # 复审 P1-1 端到端回归：认不出的列（Sig=风速标准差，无 DataSens 证据）
        # 不得被静默跳过或写错物理含义，必须在转换阶段就 fail-closed。
        with tempfile.TemporaryDirectory() as tmp:
            txt = Path(tmp) / "mast-tim.txt"
            txt.write_bytes(("Created by Windographer\r\n\r\nLatitude = N 46.3\r\n\r\n"
                             "Date/Time\tAnem_50m_Avg [m/s]\tSig_50m_Avg []\t\r\n"
                             "2023/04/02 00:00\t3.991\t0.42\t\r\n").encode("ascii"))
            spec = w.MastSpec(name="x", latitude=0, longitude=0, elevation=0, height=50)
            res = w.run(spec, w.SourceFiles(), "MUPLocalDb_zh_verify", apply=False,
                        out_dir=Path(tmp) / "out", mast_txt=str(txt))
        self.assertFalse(res.ok)
        self.assertEqual(res.code, w.ImportCode.INPUT)
        self.assertIn("Sig_50m_Avg", res.message)
        self.assertIn("mast-txt 转换失败", res.message)

    def test_mast_txt_temp_column_is_ignored_not_written_as_direction(self):
        """无 XML：温度列按「忽略(0)」处理并告警，绝不写成风向 92（端到端）。

        本机没有可读副本库，所以用 spy 包住真实 convert 取报告，再用 mock 在矩阵
        计算处截停——只验证转换层的列映射，不写任何库。
        """
        real_convert = mup_tim_convert.convert
        seen = {}

        def _spy(*args, **kwargs):
            report = real_convert(*args, **kwargs)
            seen.update(report)
            return report

        with tempfile.TemporaryDirectory() as tmp:
            txt = Path(tmp) / "mast-tim.txt"
            txt.write_bytes(("Created by Windographer\r\n\r\nLatitude = N 46.3\r\n\r\n"
                             "Date/Time\tAnem_50m_Avg [m/s]\tTemp_50m_Avg [Deg C]\t\r\n"
                             "2023/04/02 00:00\t3.991\t-12.3\t\r\n").encode("ascii"))
            spec = w.MastSpec(name="x", latitude=0, longitude=0, elevation=0, height=50)
            with unittest.mock.patch.object(mup_tim_convert, "convert", _spy), \
                    unittest.mock.patch.object(
                        w, "compute_matrices_multi",
                        return_value=w.ImportResult(False, w.ImportCode.COMPUTE, "stop-here")):
                res = w.run(spec, w.SourceFiles(), "MUPLocalDb_zh_verify", apply=False,
                            out_dir=Path(tmp) / "out", mast_txt=str(txt))
        self.assertEqual(res.code, w.ImportCode.COMPUTE)      # 已越过转换，被 mock 截停
        self.assertEqual([c["data_sens"] for c in seen["columns"]], [44])
        self.assertEqual([c["family"] for c in seen["ignored_columns"]], ["温度"])
        self.assertTrue(any("Temp_50m_Avg" in text and "忽略" in text
                            for text in seen["warnings"]), seen["warnings"])

    def test_multi_height_rejects_tim_from(self):
        # 复审 P2-1：多高度分支对 --tim-from 与 --tim 同口径显式拒绝，不得静默丢弃
        with tempfile.TemporaryDirectory() as tmp:
            spec = w.MastSpec(name="x", latitude=0, longitude=0, elevation=0, height=50,
                              extra_heights=[100.0])
            res = w.run(spec, w.SourceFiles(), "MUPLocalDb_zh_verify", apply=False,
                        out_dir=Path(tmp) / "out", tim_from="C1831")
        self.assertFalse(res.ok)
        self.assertEqual(res.code, w.ImportCode.INPUT)
        self.assertIn("--tim-from", res.message)

    def test_mast_txt_passes_encoding_and_date_format_to_convert(self):
        # 复审 P2-2：--encoding/--date-format 必须透传给 mup_tim_convert.convert
        with tempfile.TemporaryDirectory() as tmp:
            spec = w.MastSpec(name="x", latitude=0, longitude=0, elevation=0, height=50)
            fake = unittest.mock.Mock(side_effect=mup_tim_convert.ConvertError("stop-here"))
            with unittest.mock.patch.object(mup_tim_convert, "convert", fake):
                res = w.run(spec, w.SourceFiles(), "MUPLocalDb_zh_verify", apply=False,
                            out_dir=Path(tmp) / "out", mast_txt="whatever-tim.txt",
                            encoding="gb18030", date_format="%d/%m/%Y %H:%M")
        self.assertEqual(res.code, w.ImportCode.INPUT)   # 走到转换即被 mock 截停
        self.assertIn("mast-txt 转换失败", res.message)
        self.assertEqual(fake.call_args.kwargs.get("encoding"), "gb18030")
        self.assertEqual(fake.call_args.kwargs.get("date_format"), "%d/%m/%Y %H:%M")

    def test_encoding_requires_mast_txt(self):
        # 复审 P2-2 同课（P2-1 的静默丢弃反例）：显式参数不允许被静默忽略
        with tempfile.TemporaryDirectory() as tmp:
            spec = w.MastSpec(name="x", latitude=0, longitude=0, elevation=0, height=50)
            res = w.run(spec, w.SourceFiles(), "MUPLocalDb_zh_verify", apply=False,
                        out_dir=Path(tmp) / "out", encoding="gb18030")
        self.assertEqual(res.code, w.ImportCode.INPUT)
        self.assertIn("--mast-txt", res.message)

    def test_heights_from_config_xml_reads_column_heights_then_default(self):
        with tempfile.TemporaryDirectory() as tmp:
            _txt, xml = self._write(tmp)
            self.assertEqual(w.heights_from_config_xml(xml), [50.0, 100.0])
            default_only = Path(tmp) / "default.xml"
            default_only.write_text(self.XML_2H.replace("<Height>50</Height>", "<Height />")
                                    .replace("<Height>100</Height>", "<Height />"), encoding="utf-8")
            self.assertEqual(w.heights_from_config_xml(default_only), [50.0])


class TestWeatherFreqOfflineIntegration(unittest.TestCase):
    def test_scripts_no_forbidden_symbols(self):
        """断言两个 PS 脚本字符串中不再出现 FillStatisticsFromTimeSeries / ImportTimeSeriesAsync / IN_TIM。"""
        for name, script in [("PS_SCRIPT", w.PS_SCRIPT), ("PS_SCRIPT_MULTI", w.PS_SCRIPT_MULTI)]:
            for forbidden in ["FillStatisticsFromTimeSeries", "ImportTimeSeriesAsync", "IN_TIM"]:
                self.assertNotIn(forbidden, script, f"{forbidden} 不应出现在 {name} 中")

    def test_extract_wind_series_valid(self):
        records = [
            (638000000000000000, [(w.DATASENS_WIND_SPEED, "12.34"), (w.DATASENS_WIND_DIRECTION, "180.5")]),
            (638000006000000000, [(w.DATASENS_WIND_SPEED, "5.67"), (w.DATASENS_WIND_DIRECTION, "90.0")]),
        ]
        speeds, dirs = w.extract_wind_series(records)
        self.assertEqual(speeds, [12.34, 5.67])
        self.assertEqual(dirs, [180.5, 90.0])

    def test_extract_wind_series_missing_channel_fail_closed(self):
        records = [
            (638000000000000000, [(w.DATASENS_WIND_SPEED, "12.34")]),
        ]
        with self.assertRaises(ValueError) as ctx:
            w.extract_wind_series(records)
        self.assertIn("记录 #0", str(ctx.exception))
        self.assertIn(str(w.DATASENS_WIND_DIRECTION), str(ctx.exception))

        records2 = [
            (638000000000000000, [(w.DATASENS_WIND_SPEED, "12.34"), (w.DATASENS_WIND_DIRECTION, "180.0")]),
            (638000006000000000, [(w.DATASENS_WIND_DIRECTION, "180.0")]),
        ]
        with self.assertRaises(ValueError) as ctx2:
            w.extract_wind_series(records2)
        self.assertIn("记录 #1", str(ctx2.exception))
        self.assertIn(str(w.DATASENS_WIND_SPEED), str(ctx2.exception))

    def test_extract_wind_series_duplicate_channel_fail_closed(self):
        """复审 F2：同一记录内重复 44/92 通道必须 fail-closed，不得静默取末值。"""
        records = [
            (638000000000000000, [
                (w.DATASENS_WIND_SPEED, "10.0"),
                (w.DATASENS_WIND_SPEED, "99.0"),
                (w.DATASENS_WIND_DIRECTION, "180.0"),
            ]),
        ]
        with self.assertRaises(ValueError) as ctx:
            w.extract_wind_series(records)
        self.assertIn("记录 #0", str(ctx.exception))
        self.assertIn("重复", str(ctx.exception))
        self.assertIn(str(w.DATASENS_WIND_SPEED), str(ctx.exception))

        # delta 复核 D1：风向 92 分支必须独立锁住（变异 MB：只留 44 时本断言变红）
        records_dir = [
            (638000000000000000, [
                (w.DATASENS_WIND_SPEED, "10.0"),
                (w.DATASENS_WIND_DIRECTION, "180.0"),
                (w.DATASENS_WIND_DIRECTION, "270.0"),
            ]),
        ]
        with self.assertRaises(ValueError) as ctx_dir:
            w.extract_wind_series(records_dir)
        self.assertIn("记录 #0", str(ctx_dir.exception))
        self.assertIn(str(w.DATASENS_WIND_DIRECTION), str(ctx_dir.exception))

        # 非 44/92 的其它通道重复不影响风速/风向提取（本函数不解释它们）
        records_other = [
            (638000000000000000, [
                (44, "10.0"),
                (99, "1.0"),
                (99, "2.0"),
                (92, "180.0"),
            ]),
        ]
        speeds, dirs = w.extract_wind_series(records_other)
        self.assertEqual(speeds, [10.0])
        self.assertEqual(dirs, [180.0])

    def test_extract_wind_series_empty_and_nan_fail_closed(self):
        # 空风速
        records_empty_spd = [(638000000000000000, [(w.DATASENS_WIND_SPEED, "  "), (w.DATASENS_WIND_DIRECTION, "180.0")])]
        with self.assertRaises(ValueError) as ctx:
            w.extract_wind_series(records_empty_spd)
        self.assertIn("记录 #0", str(ctx.exception))
        self.assertIn("空值", str(ctx.exception))

        # 空风向
        records_empty_dir = [(638000000000000000, [(w.DATASENS_WIND_SPEED, "10.0"), (w.DATASENS_WIND_DIRECTION, "")])]
        with self.assertRaises(ValueError) as ctx:
            w.extract_wind_series(records_empty_dir)
        self.assertIn("记录 #0", str(ctx.exception))
        self.assertIn("空值", str(ctx.exception))

        # NaN / 非数值
        records_nan = [(638000000000000000, [(w.DATASENS_WIND_SPEED, "NaN"), (w.DATASENS_WIND_DIRECTION, "180.0")])]
        with self.assertRaises(ValueError) as ctx:
            w.extract_wind_series(records_nan)
        self.assertIn("记录 #0", str(ctx.exception))

    def test_single_height_monkeypatch_offline_freq(self):
        """单高度路径：monkeypatch 替换序列化，验证 freq.bin/pct.bin 映射与 tim_count。"""
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp) / "work"
            tim_file = Path(tmp) / "input.tim"
            records = [
                (638000000000000000 + i * 6000000000, [(w.DATASENS_WIND_SPEED, "8.5"), (w.DATASENS_WIND_DIRECTION, "120.0")])
                for i in range(7)
            ]
            tim_file.write_bytes(mup_tim_convert.render_tim(records))

            spec = w.MastSpec(name="SingleMast", latitude=45.0, longitude=120.0, elevation=50.0, height=70.0)
            files = w.SourceFiles(tim=tim_file)

            fake_freq_data = b"MOCK_SINGLE_FREQ_BYTES_123"
            fake_pct_data = b"MOCK_SINGLE_PCT_BYTES_456"

            def fake_serialize(res, out_dir, **kwargs):
                fp = Path(out_dir) / "freq.bin"
                pp = Path(out_dir) / "pct.bin"
                fp.write_bytes(fake_freq_data)
                pp.write_bytes(fake_pct_data)
                return fp, pp

            with unittest.mock.patch.object(w, "serialize_offline_frequency", side_effect=fake_serialize):
                res = w.compute_matrices(spec, files, work)

            self.assertTrue(res.ok, res.message)
            self.assertEqual(res.data.get("tim_count"), 7)
            self.assertEqual(res.data.get("freq_len"), len(fake_freq_data))
            self.assertEqual(res.data.get("percentages_len"), len(fake_pct_data))
            self.assertEqual(res.data.get("kv", {}).get("FREQ_STATUS"), "OK")
            self.assertEqual(res.data.get("kv", {}).get("TIM_COUNT"), "7")
            self.assertEqual((work / "artifacts" / "freq.bin").read_bytes(), fake_freq_data)
            self.assertEqual((work / "artifacts" / "pct.bin").read_bytes(), fake_pct_data)

    def test_multi_height_monkeypatch_offline_freq(self):
        """多高度路径：monkeypatch 替换序列化，验证多层 freq_i.bin/pct_i.bin 映射与 tim_count。"""
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp) / "work"
            tim_50 = Path(tmp) / "h50.tim"
            tim_100 = Path(tmp) / "h100.tim"
            rec50 = [
                (638000000000000000 + i * 6000000000, [(w.DATASENS_WIND_SPEED, "6.0"), (w.DATASENS_WIND_DIRECTION, "90.0")])
                for i in range(3)
            ]
            rec100 = [
                (638000000000000000 + i * 6000000000, [(w.DATASENS_WIND_SPEED, "12.0"), (w.DATASENS_WIND_DIRECTION, "270.0")])
                for i in range(4)
            ]
            tim_50.write_bytes(mup_tim_convert.render_tim(rec50))
            tim_100.write_bytes(mup_tim_convert.render_tim(rec100))

            spec = w.MastSpec(name="MultiMast", latitude=45.0, longitude=120.0, elevation=50.0, height=50.0, extra_heights=[100.0])
            files_by_h = {
                50.0: w.SourceFiles(tim=tim_50),
                100.0: w.SourceFiles(tim=tim_100),
            }

            def fake_serialize(res, out_dir, **kwargs):
                fp = Path(out_dir) / "freq.bin"
                pp = Path(out_dir) / "pct.bin"
                fp.write_bytes(b"MOCK_MULTI_FREQ_" + str(res.speeds_number).encode())
                pp.write_bytes(b"MOCK_MULTI_PCT_" + str(res.total_count).encode())
                return fp, pp

            with unittest.mock.patch.object(w, "serialize_offline_frequency", side_effect=fake_serialize):
                res = w.compute_matrices_multi(spec, files_by_h, work)

            self.assertTrue(res.ok, res.message)
            blobs_by_h = res.data["blob_objects"]
            self.assertEqual(blobs_by_h[50.0].tim_count, 3)
            self.assertEqual(blobs_by_h[100.0].tim_count, 4)
            self.assertEqual(res.data["kv"]["TIM_COUNT_0"], "3")
            self.assertEqual(res.data["kv"]["TIM_COUNT_1"], "4")
            self.assertEqual(res.data["kv"]["FREQ_STATUS_0"], "OK")
            self.assertEqual(res.data["kv"]["FREQ_STATUS_1"], "OK")

            art = work / "artifacts"
            self.assertTrue((art / "freq_0.bin").is_file())
            self.assertTrue((art / "freq_1.bin").is_file())
            self.assertTrue((art / "pct_0.bin").is_file())
            self.assertTrue((art / "pct_1.bin").is_file())

    def test_skip_csharp_host_when_no_ti_tisd(self):
        """无 TI/TISD 时跳过 PowerShell C# 宿主，不启动任何子进程。"""
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp) / "work"
            tim_file = Path(tmp) / "sample.tim"
            records = [
                (638000000000000000, [(w.DATASENS_WIND_SPEED, "10.0"), (w.DATASENS_WIND_DIRECTION, "180.0")])
            ]
            tim_file.write_bytes(mup_tim_convert.render_tim(records))
            spec = w.MastSpec(name="PureTimMast", latitude=45.0, longitude=120.0, elevation=50.0, height=80.0)
            files = w.SourceFiles(tim=tim_file)

            def fake_serialize(res, out_dir, **kwargs):
                fp = Path(out_dir) / "freq.bin"
                pp = Path(out_dir) / "pct.bin"
                fp.write_bytes(b"FREQ")
                pp.write_bytes(b"PCT")
                return fp, pp

            with unittest.mock.patch.object(w, "serialize_offline_frequency", side_effect=fake_serialize), \
                 unittest.mock.patch("subprocess.run", side_effect=AssertionError("C# 宿主不应被调用")):
                # 单高度调用
                res_single = w.compute_matrices(spec, files, work / "single")
                self.assertTrue(res_single.ok)

                # 多高度调用
                res_multi = w.compute_matrices_multi(spec, {80.0: files}, work / "multi")
                self.assertTrue(res_multi.ok)

    def test_offline_freq_failure_warning_semantics(self):
        """离线计算/序列化异常 → 产生警告，不把异常吞成成功，保留 fail 状态。"""
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp) / "work"
            bad_tim = Path(tmp) / "bad.tim"
            # 记录缺失通道 92
            records = [(638000000000000000, [(w.DATASENS_WIND_SPEED, "10.0")])]
            bad_tim.write_bytes(mup_tim_convert.render_tim(records))

            spec = w.MastSpec(name="BadMast", latitude=45.0, longitude=120.0, elevation=50.0, height=60.0)
            files = w.SourceFiles(tim=bad_tim)

            # 单高度
            res = w.compute_matrices(spec, files, work / "single")
            self.assertTrue(res.ok)
            self.assertIn("freq: 记录 #0 缺失通道", res.data["warnings"][0])
            self.assertEqual(res.data["kv"]["FREQ_STATUS"], "FAIL")
            self.assertEqual(res.data["freq_len"], 0)

            # 多高度
            res_multi = w.compute_matrices_multi(spec, {60.0: files}, work / "multi")
            self.assertTrue(res_multi.ok)
            self.assertIn("freq@60: 记录 #0 缺失通道", res_multi.data["warnings"][0])
            self.assertEqual(res_multi.data["kv"]["FREQ_STATUS_0"], "FAIL")
            blobs_multi = res_multi.data["blob_objects"][60.0]
            self.assertIsNone(blobs_multi.freq)

    def test_over_bin_speed_warning_semantics(self):
        """IL 复核 2026-11-08：speed > speed_max_bin(60) 触发告警（输出含 raw-count 行），≤60 不触发。"""
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp) / "work"
            # >60：60.5 应触发告警
            tim_over = Path(tmp) / "over.tim"
            records_over = [
                (638000000000000000, [(w.DATASENS_WIND_SPEED, "60.5"), (w.DATASENS_WIND_DIRECTION, "180.0")]),
                (638000006000000000, [(w.DATASENS_WIND_SPEED, "10.0"), (w.DATASENS_WIND_DIRECTION, "90.0")]),
            ]
            tim_over.write_bytes(mup_tim_convert.render_tim(records_over))
            # 恰 60.0：严格 > 不含边界，不应触发告警
            tim_edge = Path(tmp) / "edge.tim"
            records_edge = [
                (638000000000000000, [(w.DATASENS_WIND_SPEED, "60.0"), (w.DATASENS_WIND_DIRECTION, "180.0")]),
                (638000006000000000, [(w.DATASENS_WIND_SPEED, "10.0"), (w.DATASENS_WIND_DIRECTION, "90.0")]),
            ]
            tim_edge.write_bytes(mup_tim_convert.render_tim(records_edge))
            spec = w.MastSpec(name="CapMast", latitude=45.0, longitude=120.0, elevation=50.0, height=60.0)

            def fake_serialize(res, out_dir, **kwargs):
                fp = Path(out_dir) / "freq.bin"
                pp = Path(out_dir) / "pct.bin"
                fp.write_bytes(b"FREQ")
                pp.write_bytes(b"PCT")
                return fp, pp

            with unittest.mock.patch.object(w, "serialize_offline_frequency", side_effect=fake_serialize):
                res = w.compute_matrices(spec, w.SourceFiles(tim=tim_over), work / "single")
                res_multi = w.compute_matrices_multi(spec, {60.0: w.SourceFiles(tim=tim_over)}, work / "multi")
                res_edge = w.compute_matrices(spec, w.SourceFiles(tim=tim_edge), work / "edge")

            self.assertTrue(res.ok, res.message)
            warns = [m for m in res.data["warnings"] if "超过 60 m/s 输出上限" in m]
            self.assertTrue(warns, res.data["warnings"])
            self.assertIn("其行以原始计数输出", warns[0])
            self.assertTrue(res_multi.ok, res_multi.message)
            self.assertTrue(any("freq@60: 1 个样本风速超过 60 m/s 输出上限" in m
                                for m in res_multi.data["warnings"]),
                            res_multi.data["warnings"])
            # 恰 60.0（≤上限）不触发告警
            self.assertTrue(res_edge.ok, res_edge.message)
            self.assertFalse(any("输出上限" in m for m in res_edge.data["warnings"]),
                             res_edge.data["warnings"])

    def test_offline_freq_failure_fails_build_plan(self):
        """当风频失败且无 TI/TISD 时，build_plan fail-closed 报错没有任何矩阵可写。"""
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp) / "work"
            bad_tim = Path(tmp) / "bad.tim"
            records = [(638000000000000000, [(w.DATASENS_WIND_SPEED, "10.0")])]
            bad_tim.write_bytes(mup_tim_convert.render_tim(records))

            spec = w.MastSpec(name="BadMast", latitude=45.0, longitude=120.0, elevation=50.0, height=60.0)
            files = w.SourceFiles(tim=bad_tim)
            res = w.compute_matrices(spec, files, work)
            blobs = w.MatrixBlobs(
                freq=None, percentages=None, turb=None, tisd=None,
                tim_count=res.data["tim_count"], warnings=res.data["warnings"]
            )
            planned = w.build_plan(spec, files, blobs, "MUPLocalDb_test", owner_id="test_owner")
            self.assertFalse(planned.ok)
            self.assertEqual(planned.code, w.ImportCode.COMPUTE)
            self.assertIn("没有任何矩阵可写", planned.message)

    def test_real_tim_end_to_end_multi_gold_byte_exact(self):
        """真实 C1831 .tim 端到端 compute_matrices_multi：产出字节与金样 0 差异。"""
        import base64
        import mup_paths
        fixtures_dir = Path(__file__).resolve().parent / "fixtures"
        c1831_freq_b64 = fixtures_dir / "c1831_freq.bin.b64"
        c1831_pct_b64 = fixtures_dir / "c1831_pct.bin.b64"
        if not c1831_freq_b64.is_file() or not c1831_pct_b64.is_file():
            self.skipTest("金样 fixture 不存在，跳过真实端到端比对")

        gold_freq = base64.b64decode(c1831_freq_b64.read_text(encoding="ascii"))
        gold_pct = base64.b64decode(c1831_pct_b64.read_text(encoding="ascii"))

        root = mup_paths.vault_root()
        if not root:
            self.skipTest("无法定位 MUP Vault 根路径")
        c1831_tim = Path(root) / "DATAFILES" / "TIMESERIES" / "2082c7d4-d9a6-455d-a737-60179bebe320.tim"
        if not c1831_tim.is_file():
            self.skipTest(f"C1831 真实 .tim 文件缺失: {c1831_tim}")

        spec = w.MastSpec(name="RealC1831Mast", latitude=46.337733, longitude=129.723439,
                          elevation=101.0, height=125.0)
        files_by_h = {125.0: w.SourceFiles(tim=c1831_tim)}

        with tempfile.TemporaryDirectory() as tmp:
            res = w.compute_matrices_multi(spec, files_by_h, Path(tmp))
            self.assertTrue(res.ok, res.message)
            blobs = res.data["blob_objects"][125.0]

            self.assertEqual(blobs.tim_count, 60335)
            self.assertEqual(len(blobs.freq), len(gold_freq))
            self.assertEqual(len(blobs.percentages), len(gold_pct))
            self.assertEqual(blobs.freq, gold_freq, "C1831 freq.bin 字节内容不一致！")
            self.assertEqual(blobs.percentages, gold_pct, "C1831 pct.bin 字节内容不一致！")


class TestStatMatrixSelfCheck(unittest.TestCase):
    """矩阵自检按数值比，不按文本（内网 2026-11-26「矩阵自检未通过」）。"""

    @staticmethod
    def _stat_line(speed, text_value):
        return "%s %s" % (speed, " ".join([text_value] * 16))

    def test_compare_ignores_text_formatting_and_row_order(self):
        want = [("1", "0", "0.4500"), ("1", "22.5", "4.6E-1")]
        got = [("1", "22.5", "0.46"), ("1", "0", "0.45")]
        match, detail = w._compare_stat_rows(got, want)
        self.assertTrue(match, detail)
        self.assertEqual(detail, {"rows": 2, "expected": 2})

    def test_compare_allows_float_noise_but_reports_real_diff(self):
        want = [("1", "0", "0.45")]
        match, _detail = w._compare_stat_rows([("1", "0", "0.4500000012")], want)
        self.assertTrue(match)
        match, detail = w._compare_stat_rows([("1", "0", "0.46")], want)
        self.assertFalse(match)
        self.assertEqual(detail["value_diffs"], 1)
        self.assertEqual(detail["first_value_diff"]["want"], 0.45)

    def test_direction_360_equals_0_and_reports_missing_extra(self):
        match, _detail = w._compare_stat_rows([("1", "360", "0.4")], [("1", "0", "0.4")])
        self.assertTrue(match)
        match, detail = w._compare_stat_rows(
            [("1", "0", "0.4"), ("2", "0", "0.4")],
            [("1", "0", "0.4"), ("1", "22.5", "0.4")])
        self.assertFalse(match)
        self.assertEqual(detail["missing_pairs"], [{"speed": 1.0, "direction": 22.5}])
        self.assertEqual(detail["extra_pairs"], [{"speed": 2.0, "direction": 0.0}])

    def test_self_check_accepts_formatting_differences(self):
        with tempfile.TemporaryDirectory() as tmp:
            artifacts = Path(tmp)
            got_lines = ["%s\t%g\t0.45" % ("1", k * 22.5) for k in range(16)]
            (artifacts / "turb_rows.tsv").write_text(
                "\n".join(got_lines) + "\n", encoding="utf-8-sig")
            ti = Path(tmp) / "TI.txt"
            ti.write_text("25\n" + self._stat_line("1", "0.4500") + "\n",
                          encoding="utf-8")
            res = w.self_check(artifacts, w.SourceFiles(ti=ti))
        self.assertTrue(res.ok, res.message)

    def test_parse_stat_table_skips_header_and_count_lines(self):
        header = "Speed " + " ".join("dir%d" % k for k in range(16))
        with tempfile.TemporaryDirectory() as tmp:
            ti = Path(tmp) / "TI.txt"
            ti.write_text("25\n" + header + "\n" + self._stat_line("1", "0.45") + "\n",
                          encoding="utf-8")
            rows = w._parse_stat_table(ti)
        self.assertEqual(len(rows), 16)
        self.assertEqual(rows[0], ("1", "0", "0.45"))

    def test_failure_message_names_first_mismatch(self):
        msg = w._self_check_message([{
            "height": 50.0, "matrix": "turb", "match": False,
            "rows": 400, "expected": 400, "value_diffs": 1,
            "first_value_diff": {"speed": 1.0, "direction": 22.5,
                                 "got": 0.4600000012, "want": 0.46}}])
        self.assertIn("TI 矩阵 @50 m", msg)
        self.assertIn("speed=1", msg)
        self.assertIn("0.46", msg)

    def test_missing_tsv_message_says_host_produced_nothing(self):
        msg = w._self_check_message([{"matrix": "tisd", "match": False,
                                       "error": "rows_tsv_missing"}])
        self.assertIn("TISD 矩阵", msg)
        self.assertIn("TSV 缺失", msg)


def applied_ok_paths(plan, vault_root):
    return [vault_root / hp.vault_rel_path for hp in plan.height_plans
            if (vault_root / hp.vault_rel_path).is_file()]


class TestWeatherRunSqlAuthChannel(unittest.TestCase):
    """P1-2: weather _run_sql 认证通道与配置缺失时的返回行为（fake subprocess，不连库）。"""

    def _setup_auth(self, monkeypatch_or_tmp, user="sa", pwd="TestP@ss1"):
        """把密码写入临时文件，返回 (pwd_file_path, password)。"""
        import tempfile as _tf
        tmpdir = _tf.mkdtemp()
        pwd_file = Path(tmpdir) / "sql_pass.txt"
        pwd_file.write_text(pwd + "\n", encoding="utf-8")
        return pwd_file, pwd

    def test_run_sql_argv_contains_user_not_password(self):
        """设置 MUP_SQL_USER + 密码文件后，argv 含 -U <user>，不含密码。"""
        with tempfile.TemporaryDirectory() as tmp:
            pwd_file = Path(tmp) / "pw.txt"
            pwd = "SuperSecretPwd!"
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
            }), unittest.mock.patch.object(w.subprocess, "run", side_effect=fake_run):
                ok, _out, _err = w._run_sql("MUPLocalDb_verify", "SELECT 1")

            self.assertTrue(ok)
            cmd = seen["command"]
            self.assertIn("-U", cmd)
            self.assertEqual(cmd[cmd.index("-U") + 1], "sa")
            self.assertNotIn(pwd, cmd)

    def test_run_sql_env_contains_sqlcmdpassword(self):
        """设置认证后，subprocess env["SQLCMDPASSWORD"] 等于密码文件首行。"""
        with tempfile.TemporaryDirectory() as tmp:
            pwd_file = Path(tmp) / "pw.txt"
            pwd = "EnvPwd@2026"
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
            }), unittest.mock.patch.object(w.subprocess, "run", side_effect=fake_run):
                w._run_sql("MUPLocalDb_verify", "SELECT 1")

            self.assertIsNotNone(seen.get("env"))
            self.assertEqual(seen["env"].get("SQLCMDPASSWORD"), pwd)

    def test_run_sql_returns_failure_when_user_set_but_no_password_file(self):
        """MUP_SQL_USER 设置、MUP_SQL_PASSWORD_FILE 未设 → 返回 (False, "", reason)，不抛异常。"""
        env_patch = {"MUP_SQL_USER": "sa"}
        # 确保密码文件不存在
        env_no_pwd = {k: v for k, v in os.environ.items() if k != "MUP_SQL_PASSWORD_FILE"}
        env_no_pwd.update(env_patch)
        with unittest.mock.patch.dict(os.environ, {"MUP_SQL_USER": "sa"}, clear=False):
            # delenv 等效：临时把 PASSWORD_FILE 从环境中移除
            os.environ.pop("MUP_SQL_PASSWORD_FILE", None)
            ok, out, err = w._run_sql("MUPLocalDb_verify", "SELECT 1")

        self.assertFalse(ok)
        self.assertEqual(out, "")
        self.assertNotEqual(err, "")  # 有可诊断原因

    def test_run_weather_guard_mupdb_hard_reject(self):
        """设置 MUP_PROD_DBS=MUPDB 后，weather apply 路径对 MUPDB 硬拒。"""
        import mup_sql
        with unittest.mock.patch.dict(os.environ, {"MUP_PROD_DBS": "MUPDB"}):
            self.assertTrue(mup_sql.is_prod_db("MUPDB"))
            # run() apply=True 时对生产库硬拒
            spec = w.MastSpec(name="x", latitude=0, longitude=0, elevation=0, height=10)
            res = w.run(spec, w.SourceFiles(), "MUPDB", apply=True)
        self.assertFalse(res.ok)
        self.assertEqual(res.code, w.ImportCode.DB_GUARD)
        self.assertIn("拒绝写生产库", res.message)

    def test_run_weather_verify_db_allowed(self):
        """MUPDB_intranet_verify 放行（不实际写入，只验证门禁分支）。"""
        import mup_sql
        with unittest.mock.patch.dict(os.environ, {"MUP_PROD_DBS": "MUPDB"}):
            self.assertFalse(mup_sql.is_prod_db("MUPDB_intranet_verify"))
            self.assertTrue(w.apply_ok("MUPDB_intranet_verify"))


class TestWeatherOwnerLogin(unittest.TestCase):
    """测试 weather parser 与 build_plan 透传 --owner-login 到 _pick_owner。"""

    def test_weather_parser_accepts_owner_login(self):
        parser = w._build_parser()
        args = parser.parse_args(["--db", "MUPLocalDb_x_verify", "--name", "W1", "--lat", "30.0",
                                  "--lon", "120.0", "--owner-login", "operator_w"])
        self.assertEqual(args.owner_login, "operator_w")

    def test_weather_build_plan_passes_owner_login_to_pick_owner(self):
        spec = w.MastSpec(name="M1", latitude=30.0, longitude=120.0, elevation=0.0,
                          height=100.0, owner_login="operator_w")
        files = w.SourceFiles(tim=None, ti=None, tisd=None)
        blobs = w.MatrixBlobs(freq=b"1", percentages=b"1", turb=b"1", tisd=b"1", tim_count=1, warnings=[])
        with unittest.mock.patch.object(w, "_query_rows", return_value=[]), \
                unittest.mock.patch.object(w, "_pick_owner", return_value=("owner-w", "")) as mock_pick:
            res = w.build_plan(spec, files, blobs, "MUPLocalDb_x_verify")
        self.assertTrue(res.ok, res.message)
        mock_pick.assert_called_once_with("MUPLocalDb_x_verify", None, login="operator_w")


if __name__ == "__main__":
    unittest.main()
