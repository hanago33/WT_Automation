# encoding: utf-8
"""mup_synthesis_import 纯函数测试（不写库）。

副本库 e2e（apply→verify→rollback）见 99_synthesis/2026-11-04-synthesis-datalayer-zcode.md；
库结构 fail-closed 校验依赖真实 sys.columns，不在离线测试内模拟。

侧审 S-P2-4 整改：build_plan/_clone_literals/_verify/run 守卫/apply_plan 回滚在此补齐，
用带查询匹配的假读通道驱动完整计划/校验管道（不触库）。
P1-A 之后有两条读通道：定宽读 `_rows`、变长读 `_var_width`+`_sized_rows`，
测试统一由 ReadChannels 接管（见该类的期望行构造 `_sized_row`）。
2026-11-06 minor-fixes ③：克隆路径的文本落库与同名查重统一走 `_sql_text`
（`CONVERT(nvarchar(max), 0x<UTF-16LE hex>)`），中文综合名/「场区 1」在 GBK 控制台下
不再静默乱码落库。代码页安全性的现场证据（真库 GBK e2e）见
99_synthesis/2026-11-06-minor-fixes-*.md，本文件守的是「脚本纯 ASCII」这条不变式。
"""
import json
import os
import sys
import tempfile
import contextlib
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import mup_weather_import as mw
import mup_synthesis_import as si
import mup_excel_build as eb

DB_OK = "MUPLocalDb_site_verify"
SITE_ID = "11111111-1111-1111-1111-111111111111"
CASE_ID = "22222222-2222-2222-2222-222222222222"
CFG_ID = "33333333-3333-3333-3333-333333333333"
SRC_A = "aaaaaaaa-0000-0000-0000-000000000001"
SRC_CO = "aaaaaaaa-0000-0000-0000-000000000002"
SRC_CC = "aaaaaaaa-0000-0000-0000-000000000003"
SRC_LP = "aaaaaaaa-0000-0000-0000-000000000004"
EWR_GUID = "56535ECB-1111-2222-3333-444444444444"
# 「场区 1」的 UTF-16LE hex（CONVERT(varbinary)→style 2 文本通道），手工固定防自证
FIELD_NAME_HEX = "3A573A5320003100"


def _fake_rows(expectations):
    """expectations: list of (needle, rows/callable)；按首次命中消费一次，未命中即失败。"""
    def fake(db, sql, timeout=600):
        s = " ".join(sql.split())
        for i, (needle, rows) in enumerate(expectations):
            if needle in s:
                del expectations[i]
                return rows(s) if callable(rows) else rows
        raise AssertionError("未预期的查询: " + s[:300])
    return fake


def _verify_ignore_dir_rows(expected_ids):
    return [[i] for i in expected_ids]


def _append_ignore_dir_rules(rules, expected_ids=None):
    """Keep legacy verify fakes working with the new exact-set read."""
    rules.append(("SELECT CFD_Id FROM dbo.WRAAnalysis_ExtremeWindIgnoredDirections",
                  _verify_ignore_dir_rows(expected_ids or [])))
    return rules


def _add_ignore_dir_rule(exp, expected_ids=None):
    """Append the ignored-direction read to an already-built expectation list."""
    exp = list(exp)
    exp.append(("SELECT CFD_Id FROM dbo.WRAAnalysis_ExtremeWindIgnoredDirections WHERE",
                _verify_ignore_dir_rows(expected_ids or [])))
    return exp


def _add_source_ignore_dir_rule(exp, ignored_ids=None):
    """Clone build reads the source ignored rows before deciding what to copy."""
    exp = list(exp)
    exp.append(("FROM dbo.WRAAnalysis_ExtremeWindIgnoredDirections d LEFT JOIN",
                [[i, "1"] for i in (ignored_ids or [])]))
    return exp


def _schema_batch_rows(pairs=None):
    """合并的 sys.columns 读：[[表, 列, 类型]]；列类型不参与校验（只比列名）。"""
    pairs = si.CLONE_SCHEMA_TABLES if pairs is None else pairs
    return [[table, col, "nvarchar"] for table, schema in pairs for col in schema]


def _hex_of(text: str) -> str:
    """UTF-16LE hex（与 sqlcmd style 2 输出同形）；期望值由测试自己算，不借被测解码器。"""
    return text.encode("utf-16-le").hex().upper()


def _hex_lit(text: str) -> str:
    """`_sql_text` 对非 ASCII 文本的落库形状（与 `_sql_text` 同式，但这里是测试自己写的）。"""
    return "CONVERT(nvarchar(max), 0x%s)" % _hex_of(text)


def _hex_payload(literal: str) -> str:
    """取回 `CONVERT(nvarchar(max), 0x..)` 里的文本（测试自己解，不借被测代码）。"""
    head = "CONVERT(nvarchar(max), 0x"
    assert literal.startswith(head), literal
    return bytes.fromhex(literal[len(head):].rstrip(")")).decode("utf-16-le")


def _split_top(text):
    """按顶层 ', ' 切列——`CONVERT(nvarchar(max), 0x..)` 里的逗号不能当分隔符。

    与 tests/test_synthesis_import_seed.py 的同名 helper 一致（两份测试各自独立可读，
    不跨模块 import 测试私有函数）。
    """
    parts, depth, buf = [], 0, ""
    i = 0
    while i < len(text):
        ch = text[i]
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        if ch == "," and depth == 0 and text[i + 1:i + 2] == " ":
            parts.append(buf)
            buf = ""
            i += 2
            continue
        buf += ch
        i += 1
    parts.append(buf)
    return parts


def _insert_rows(sql, table):
    """取某表全部 INSERT 的 {列: SQL 字面量}（与 seed 测试的 insert_of 同口径）。"""
    rows = []
    for stmt in sql.splitlines():
        if not stmt.startswith("INSERT INTO dbo." + table + " "):
            continue
        names = _split_top(stmt[stmt.index("(") + 1:stmt.index(") VALUES")])
        vals = _split_top(stmt[stmt.index("VALUES (") + len("VALUES ("):stmt.rindex(");")])
        rows.append(dict(zip(names, vals)))
    return rows


def _sized_row(schema, values):
    """按 `_clone_literals` 的列序造一行：每个 t 列后面紧跟它的 DATALENGTH。

    DATALENGTH 取自「文本的 UTF-16LE 字节数」，不是从 hex token 反推 ⇒ 想造截断负例
    只要把长度值改大（库里 216 字节、通道只回读 128），断言才会真的抓得住。
    """
    row = []
    for name, kind in schema.items():
        value = values[name]
        if kind != "t":
            row.append("NULL" if value is None else str(value))
            continue
        if value is None:
            row.extend(["NULL", "-1"])
        else:
            encoded = str(value).encode("utf-16-le")
            row.extend([encoded.hex().upper(), str(len(encoded))])
    return row


def _wtt_sized_row(identifier=None, is_rews="0", version="V1", name="Turbine",
                   library="WTLIB", cert="CERT", design="DES", power="POW",
                   thrust="THR", turbulence="-100.0", id="WT-1"):
    """`_read_wtt_rows` 的 12-token 行：Version/Name 的 hex 后面紧跟 DATALENGTH。"""
    if identifier is None:
        identifier = id
    def encoded(value):
        if value is None:
            return ["NULL", "-1"]
        raw = str(value).encode("utf-16-le")
        return [raw.hex().upper(), str(len(raw))]
    return ([identifier, is_rews] + encoded(version) + encoded(name) +
            [library, cert, design, power, thrust, turbulence])


def _wtt_plain_row(values):
    """整行前适配：旧实现的 10-token 裸文本查询用这个形状。"""
    return [str(values.get(k) if values.get(k) is not None else "NULL")
            for k in ("id", "is_rews", "version", "name", "library",
                      "cert", "design", "power", "thrust", "turbulence")]


def _wtt_rows(values_list):
    """同一份源行按读 SQL 的形态回 12-token hex 或 10-token 裸文本。

    这样一条负例能同时打到整改前的 `_rows` 路径与整改后的 `_sized_rows` 路径，
    反证时不会先因列数不同而失去语义区分力。
    """
    defaults = dict(id="WT-1", is_rews="0", version="V1", name="Turbine-1",
                    library="WTLIB-1", cert="CERT-1", design="DES-1",
                    power="POW-1", thrust="THR-1", turbulence="-100.0")
    values = [dict(defaults, **v) for v in values_list]

    def rows(sql):
        if "CONVERT(varbinary(max), Version)" in sql:
            return [_wtt_sized_row(**v) for v in values]
        return [_wtt_plain_row(v) for v in values]
    return rows


def build_seed_plan():
    """给 _verify_seed 的 SQL 形状断言造最小化 seed plan（不触库）。"""
    return si.WritePlan(
        spec=si.SynthesisSpec(site="DEMO", seed=True,
                              reference_climatology="testMESO"),
        db=DB_OK, site_id=SITE_ID, site_name="DEMO", case_id=CASE_ID,
        case_name="WT", analysis_id="A", computation_object_id="CO",
        climato_config_id="CC", name="综合6", synthesis_number=6,
        clone_from_name="", clone_from_id="", element_count=1, cpm_count=1,
        cpm_insert_count=1, cfd_count=1, temporal=False,
        clear_extreme_wind_reference=False,
        overrides={"height": 80.0, "reference_param_wake": {}},
        sql="", rollback_sql="", mode="seed", key_source_id=SRC_A,
        surface_zone_ids=[], surface_count=0, wt_type_count=1,
        wt_type_library_id="WT", reference_element_id="EL-M1",
        configuration_id=CFG_ID)


def _default_wtt_values():
    return [{}, dict(id="WT-2", name="Turbine-2", library="WTLIB-2",
                     cert="CERT-2", design="DES-2", power="POW-2", thrust="THR-2")]


def _wtt_guard_rules():
    """4 个子对象存在性计数（P2-4 守卫）；needle 按假库的 SQL 片段命中。"""
    return [
        ("SELECT COUNT(*) FROM dbo.WTTypeCertification WHERE Id=", [["1"]]),
        ("SELECT COUNT(*) FROM dbo.WTTypeDesign WHERE Id=", [["1"]]),
        ("SELECT COUNT(*) FROM dbo.WTTypeCurveCollection WHERE Id=", [["1"]]),
        ("SELECT COUNT(*) FROM dbo.WTTypeCurveCollection WHERE Id=", [["1"]]),
    ]


def _probe_result(complete_count=0, cfd_total=0, ok=True, message=""):
    """只读结果登记探针的返回形状（mup_weather_import.ImportResult，不连库）。"""
    return mw.ImportResult(
        ok, mw.ImportCode.OK if ok else mw.ImportCode.DB_GUARD, message,
        data={"case_id": CASE_ID, "cfd_total": cfd_total,
              "complete_count": complete_count, "per_cfd": {}})


class ReadChannels:
    """接管两条读通道：普通定宽读 `_rows` + P1-A 的变长定宽读 `_sized_rows`/`_var_width`。

    `probe`：结果登记探针的替身（默认「本 fake 库的 CFD 全齐套」）。探针是只读
    SELECT，走 mup_cfd_import 自己的通道而不是 `si._rows`，所以这里单独接管；
    负例显式传 `_probe_result(...)`，正面用例保持默认完整。
    """

    def __init__(self, expectations, probe=None):
        self.fake = _fake_rows(expectations)
        self.probes: list[str] = []
        self.widths: list[int] = []
        self.sized_sqls: list[str] = []
        self.reads: list[str] = []      # 定宽通道看过的 SQL（代码页安全性要断言查重语句）
        self.cfd_total = 0
        self.probe = probe
        self.probe_calls: list[tuple[str, str]] = []

    def _rows(self, db, sql, timeout=600):
        self.reads.append(sql)
        rows = self.fake(db, sql)
        if "JOIN dbo.CFD cfd ON" in " ".join(sql.split()):
            self.cfd_total = len(rows or [])
        return rows

    def _probe_cfd(self, db, case_id):
        self.probe_calls.append((db, case_id))
        if callable(self.probe):
            return self.probe(db, case_id)
        if self.probe is not None:
            return self.probe
        return _probe_result(self.cfd_total, self.cfd_total)

    def _sized(self, db, sql, width, timeout=600):
        # 没有宽度就不许走变长通道：这正是 P1-A 的失效形态（默认 -W 按 256 字符裁）。
        self.widths.append(width)
        self.sized_sqls.append(sql)
        return self.fake(db, sql)

    def _width(self, db, probe_sql, timeout=120):
        self.probes.append(probe_sql)
        return 8000

    def __enter__(self):
        self._patches = [
            mock.patch.object(si, "_rows", side_effect=self._rows),
            mock.patch.object(si, "_sized_rows", side_effect=self._sized),
            mock.patch.object(si, "_var_width", side_effect=self._width),
            mock.patch.object(si, "_probe_cfd_results", side_effect=self._probe_cfd),
        ]
        for patcher in self._patches:
            patcher.start()
        return self

    def __exit__(self, *exc):
        for patcher in self._patches:
            patcher.stop()
        return False


class TestSynthesisImportUnit(unittest.TestCase):
    def test_apply_ok_whitelist(self):
        self.assertTrue(si.apply_ok("MUPLocalDb_site_verify"))
        self.assertTrue(si.apply_ok("x_test"))
        self.assertTrue(si.apply_ok("x_sandbox"))
        self.assertFalse(si.apply_ok("MUPLocalDb"))
        self.assertFalse(si.apply_ok("master"))

    def test_spec_validate(self):
        ok = si.SynthesisSpec(site="DEMO")
        self.assertEqual(ok.validate(), [])
        bad = si.SynthesisSpec(site="", stability=-1, density=-1, altitude=-1,
                               sector_step=-1, height=-1)
        self.assertEqual(len(bad.validate()), 6)  # site + 5 个负值

    def test_form_defaults_match_parameters_table(self):
        """三态默认：未指定时为 None（克隆继承源值，seed 用表单默认）。"""
        s = si.SynthesisSpec(site="DEMO")
        self.assertIsNone(s.density)
        self.assertIsNone(s.altitude)
        self.assertIsNone(s.sector_step)
        self.assertIsNone(s.use_turbulence)
        self.assertIsNone(s.compute_profiles)
        self.assertIsNone(s.compute_wake)
        self.assertIsNone(s.compute_curtailment)
        self.assertIsNone(s.compute_temporal)
        self.assertIsNone(s.compute_iec)          # 表单外字段沿用克隆源
        self.assertIsNone(s.compute_extreme_wind)
        self.assertFalse(s.clear_extreme_wind_reference)

    def test_lit_pure_vs_or_null(self):
        """S-P2-2：_lit 不再折叠字面 'NULL'；sqlcmd 渲染文本走 _lit_or_null。"""
        self.assertEqual(si._lit(None), "NULL")
        self.assertEqual(si._lit("NULL"), "N'NULL'")     # 名称/描述恰为 'NULL' 时保留文本
        self.assertEqual(si._lit("abc"), "N'abc'")
        self.assertEqual(si._lit("a'b"), "N'a''b'")
        self.assertEqual(si._lit_or_null(None), "NULL")
        self.assertEqual(si._lit_or_null("NULL"), "NULL")
        self.assertEqual(si._lit_or_null(" null "), "NULL")
        self.assertEqual(si._lit_or_null("a|b"), "N'a|b'")

    def test_num_formatting(self):
        self.assertEqual(si._num(1.255), "1.255")
        self.assertEqual(si._num(22.5), "22.5")
        self.assertEqual(si._num(0.0), "0.0")
        self.assertEqual(si._num(6), "6")
        self.assertEqual(si._num(True), "1")
        self.assertEqual(si._num(None), "NULL")

    def test_column_contracts_complete(self):
        """克隆/写入涉及的表必须有列契约，且主键/外键列在契约内（含 EWR 两列）。"""
        required = {
            "ComputationObject": ["Id", "Discriminator", "Parent_Id"],
            "WRAAnalysis": ["Id", "Name", "SynthesisNumber", "ReferenceClimatology_Id",
                            "ComputationObject_Id", "ExtremeWindReference_Id",
                            "ExtremeWindReferencePointId"],
            "WRAAnalysisParameters": ["Id", "WRAAnalysis_Id",
                                      "Climatology_ReferenceAirDensity",
                                      "Global_SectorStep", "Global_ComputeWake"],
            "WRAAnalysisElements": ["Id", "Discriminator", "Element_Id",
                                    "WindTurbineType_Id", "WRAAnalysis_Id",
                                    "SurfaceZone_Id"],
            "WRAAnalysisComputationPointConfidenceMethod": ["Id", "ComputationId",
                                                            "WRAAnalysisElement_Id"],
            "WRAAnalysisClimatologyConfiguration": ["Id", "ComputationId", "Element_Id",
                                                    "Climatology_Id", "SelectedHeight",
                                                    "UseTurbulence"],
            "WROutputs": ["Id", "ExecutionStatus", "WRAnalysis_Id"],
            "WRAWTType": ["Id", "WRAAnalysis_Id", "Certification_Id", "Design_Id",
                          "PowerCurves_Id", "ThrustCurves_Id"],
        }
        tables = {"ComputationObject": si.T_COMPUTATION_OBJECT,
                  "WRAAnalysis": si.T_WRA_ANALYSIS,
                  "WRAAnalysisParameters": si.T_PARAMETERS,
                  "WRAAnalysisElements": si.T_ELEMENTS,
                  "WRAAnalysisComputationPointConfidenceMethod": si.T_CPM,
                  "WRAAnalysisClimatologyConfiguration": si.T_CLIMATO_CONFIG,
                  "WROutputs": si.T_OUTPUTS,
                  "WRAWTType": si.T_WRAWTYPE}
        for table, cols in required.items():
            for col in cols:
                self.assertIn(col, tables[table], f"{table}.{col} 缺契约")
        # 类型类合法；自由文本列必须走 hex 通道（'t'）
        for schema in tables.values():
            for kind in schema.values():
                self.assertIn(kind, ("s", "n", "t"))
        self.assertEqual(si.T_WRA_ANALYSIS["Name"], "t")
        self.assertEqual(si.T_WRA_ANALYSIS["Description"], "t")
        self.assertEqual(si.T_LARGE_PARK["LargeParkParameters_Name"], "t")

    def test_link_tables_shape(self):
        self.assertEqual(set(si.T_LINK_CFD), {"WRAAnalysis_Id", "CFD_Id"})
        self.assertEqual(set(si.T_LINK_CLIMATO),
                         {"WRAAnalysis_Id", "WRAAnalysisClimatologyConfiguration_Id"})
        self.assertEqual(si.T_LINK_CLIMATO, si.T_LINK_TEMPORAL)

    def test_parser_defaults(self):
        p = si._build_parser()
        args = p.parse_args(["--site", "DEMO", "--db", "MUPLocalDb_site_verify"])
        self.assertEqual(args.configuration, "CaseElementConfiguration")
        self.assertIsNone(args.density)
        self.assertIsNone(args.sector_step)
        self.assertIsNone(args.use_turbulence)
        self.assertIsNone(args.compute_temporal)
        self.assertIsNone(args.compute_iec)
        self.assertFalse(args.clear_extreme_wind_reference)

    def test_danger_write_prod_flag_is_real(self):
        """S-P2-1 的反向修订：开关恢复，但必须是真开关（默认关，显式开）。

        历史 S-P2-1 删掉过一个“只改报文、永不生效”的假开关；现在 run/apply_plan
        把它一路传到 _run_sql（见 tests/test_prod_write_opt_in.py），这里守住 CLI 面。
        """
        p = si._build_parser()
        args = p.parse_args(["--site", "x", "--db", "y"])
        self.assertFalse(args.danger_write_prod)
        args = p.parse_args(["--site", "x", "--db", "y", "--danger-write-prod"])
        self.assertTrue(args.danger_write_prod)


class TestCloneLiterals(unittest.TestCase):
    LP_SCHEMA = {"Id": "s", "LargeParkParameters_Name": "t"}
    TN_SCHEMA = {"Name": "t", "Id": "s"}

    @contextlib.contextmanager
    def channel(self, rows):
        """把定宽/变长两条读缝都接到同一份行数据（P1-A 后 t 列走 _sized_rows）。"""
        def same(db, sql, *args, **kwargs):
            return rows
        with mock.patch.object(si, "_rows", side_effect=same), \
                mock.patch.object(si, "_sized_rows", side_effect=same), \
                mock.patch.object(si, "_var_width", return_value=8000):
            yield

    def test_text_columns_via_hex_channel(self):
        """S-P2-3：'t' 列走 hex 通道，'|' 与引号不再错位/破坏。"""
        rows = [_sized_row(self.LP_SCHEMA,
                           {"Id": SRC_LP, "LargeParkParameters_Name": "场区 1"})]
        self.assertEqual(rows[0], [SRC_LP, FIELD_NAME_HEX, "8"])   # 期望值自己算，防自证
        with self.channel(rows):
            out = si._clone_literals(DB_OK, "WRAAnalysisLargeParkConfiguration",
                                     self.LP_SCHEMA, f"Id=N'{SRC_LP}'", {})
        self.assertEqual(out["Id"], f"N'{SRC_LP}'")
        # ③：解码回来的真文本再写回，必须与控制台代码页无关（非 ASCII ⇒ hex CONVERT）
        self.assertEqual(out["LargeParkParameters_Name"], _hex_lit("场区 1"))
        self.assertTrue(out["LargeParkParameters_Name"].isascii(),
                        "非 ASCII 文本还按 N'…' 直写，GBK 控制台会落库成乱码")

    def test_ascii_text_column_stays_plain_literal(self):
        """③不改 ASCII 形状：纯 ASCII 仍写 N'…'，避免给既有对账制造噪音。"""
        rows = [_sized_row(self.LP_SCHEMA,
                           {"Id": SRC_LP, "LargeParkParameters_Name": "Park 1"})]
        with self.channel(rows):
            out = si._clone_literals(DB_OK, "T", self.LP_SCHEMA, f"Id=N'{SRC_LP}'", {})
        self.assertEqual(out["LargeParkParameters_Name"], "N'Park 1'")

    def test_text_columns_null_via_hex_channel(self):
        rows = [_sized_row(self.TN_SCHEMA, {"Name": None, "Id": SRC_LP})]
        self.assertEqual(rows[0], ["NULL", "-1", SRC_LP])
        with self.channel(rows):
            out = si._clone_literals(DB_OK, "T", self.TN_SCHEMA, f"Id=N'{SRC_LP}'", {})
        self.assertEqual(out["Name"], "NULL")

    def test_pipe_misalignment_fails_closed(self):
        """S-P2-3：token 数 ≠ 列数+长度列数（文本含 '|'）必须 fail-closed，不得静默错位。"""
        rows = [["a|b", "2", "c", "d"]]     # 2 列 schema ⇒ 期望 3 token，实得 4
        with self.channel(rows):
            with self.assertRaises(LookupError) as ctx:
                si._clone_literals(DB_OK, "T", self.TN_SCHEMA, f"Id=N'{SRC_LP}'", {})
        self.assertIn("fail-closed", str(ctx.exception))

    def test_long_text_is_read_whole_and_not_truncated(self):
        """P1-A 正例：>64 字符（旧通道被裁到 256 个 hex 字符 = 64 个 UTF-16 字符）读全。"""
        long_text = "综" * 145
        schema = {"Name": "t", "Id": "s"}
        row = _sized_row(schema, {"Name": long_text, "Id": SRC_LP})
        self.assertGreater(len(row[0]), 256, "用例本身要能触发旧通道的裁剪长度")
        with self.channel([row]) as _ctx:
            out = si._clone_literals(DB_OK, "T", schema, f"Id=N'{SRC_LP}'", {})
        # ③之后写回形状是 hex：值仍然必须一字不差（读全 + 写回都与代码页无关）
        self.assertEqual(out["Name"], _hex_lit(long_text))
        self.assertTrue(out["Name"].isascii())
        self.assertEqual(_hex_payload(out["Name"]), long_text)
        self.assertEqual(len(_hex_payload(out["Name"])), 145)

    def test_width_probe_is_asked_before_reading_variable_columns(self):
        """P1-A：读变长列前必须先探宽度（否则默认 -W 通道按 256 字符裁）。"""
        seen = {}
        schema = {"Name": "t", "Id": "s"}
        row = _sized_row(schema, {"Name": "abc", "Id": SRC_LP})

        def width(db, probe_sql, timeout=120):
            seen["probe"] = probe_sql
            return 8000

        def sized(db, sql, width_value, timeout=600):
            seen["sql"] = sql
            seen["width"] = width_value
            return [row]

        with mock.patch.object(si, "_var_width", side_effect=width), \
                mock.patch.object(si, "_sized_rows", side_effect=sized):
            si._clone_literals(DB_OK, "T", schema, f"Id=N'{SRC_LP}'", {})
        self.assertIn("DATALENGTH(Name)", seen["probe"])
        read = " ".join(seen["sql"].split())
        self.assertIn("FROM dbo.T WHERE", read)
        self.assertIn("CONVERT(varbinary(max), Name), 2) END", read)
        # 读 SQL 自己也要带回 DATALENGTH：完整性断言不能依赖「宽度够就行」的假设
        self.assertIn("CASE WHEN Name IS NULL THEN -1 ELSE DATALENGTH(Name) END", read)
        self.assertIn(", Id FROM", read)
        self.assertGreaterEqual(seen["width"], 512)

    def test_truncated_hex_vs_datalength_fails_closed(self):
        """P1-A 负例：库里 216 字节、通道只回读 128 字节 ⇒ 解码前就停，不按残缺值克隆。"""
        schema = {"Name": "t", "Id": "s"}
        row = _sized_row(schema, {"Name": "x" * 64, "Id": SRC_LP})
        row[1] = str(108)      # DATALENGTH 报 108 字节（真值），hex 只有 64*2=128 字符
        row[0] = row[0][:128]  # 模拟 -W 通道把 hex 裁到 256 显示字符内
        with self.channel([row]):
            with self.assertRaises(LookupError) as ctx:
                si._clone_literals(DB_OK, "T", schema, f"Id=N'{SRC_LP}'", {})
        self.assertIn("定宽读取不完整", str(ctx.exception))
        self.assertIn("2×DATALENGTH", str(ctx.exception))

    def test_odd_length_hex_fails_closed(self):
        schema = {"Name": "t", "Id": "s"}
        with self.channel([["ABC", "1", SRC_LP]]):
            with self.assertRaises(LookupError) as ctx:
                si._clone_literals(DB_OK, "T", schema, f"Id=N'{SRC_LP}'", {})
        self.assertIn("奇数", str(ctx.exception))

    def test_column_over_the_y_limit_stops_instead_of_guessing(self):
        """P1-A：单列超过 sqlcmd -y 上限时 var_column_width 抛错，必须一路 fail-closed。"""
        schema = {"Name": "t", "Id": "s"}
        with mock.patch.object(si, "_var_width",
                               side_effect=RuntimeError("超过 sqlcmd -y 上限 8000")):
            literals, res = si._clone_literals_result(DB_OK, "T", schema,
                                                      f"Id=N'{SRC_LP}'", {})
        self.assertIsNone(literals)
        self.assertFalse(res.ok)
        self.assertEqual(res.code, mw.ImportCode.DB_GUARD)
        self.assertIn("未写库", res.message)
        self.assertEqual(res.exit_code(), 4)

    def test_extreme_wind_reference_clone_value(self):
        """S-P1-1：克隆行的 EWR 列原样带出（含 NOT NULL 形态）。"""
        schema = {"Id": "s", "ExtremeWindReference_Id": "s",
                  "ExtremeWindReferencePointId": "n"}
        rows = [[SRC_A, EWR_GUID, "1157"]]
        with mock.patch.object(si, "_rows", return_value=rows):
            out = si._clone_literals(DB_OK, "WRAAnalysis", schema,
                                     f"Id=N'{SRC_A}'", {})
        self.assertEqual(out["ExtremeWindReference_Id"], f"N'{EWR_GUID}'")
        self.assertEqual(out["ExtremeWindReferencePointId"], "1157")


def _mock_parameters_row():
    vals = {c: "0.0" for c in si.T_PARAMETERS}
    vals["Climatology_ReferenceAirDensity"] = "1.225"
    vals["Climatology_ReferenceAirDensityAltitude"] = "0.0"
    vals["Global_SectorStep"] = "22.5"
    vals["Wake_AlphaMax"] = "0.075"
    vals["SpeedReductionModel"] = "3"
    vals["Weibull_MethodMapping"] = "1"
    # E1/E2（2026-11-18）：源行必须是库内合法形态——副本库 7/7 综合这两列
    # 分别为 ≥1 与 0/1；全 0 夹具会先撞 build_plan 的语义守卫。
    vals["Global_ParallelCore"] = "4"
    vals["Global_ComputeIec"] = "1"
    # 2026-12-04：Weibull 拟合点数 0 是非法值（内网实测单独即可让综合失败）；
    # 全 0 夹具必须先给库内合法形态，否则会先撞 build_plan 的语义守卫。
    vals["Weibull_MethodPoints"] = "3"
    # 2026-12-03：引擎方向网格只对 1° 自洽（mup_direction_grid），源行按库内合法形态给 1。
    vals["MatrixDimensions_DirectionMaxValue"] = "360"
    vals["MatrixDimensions_DirectionStep"] = "1"
    return [vals[c] for c in si.T_PARAMETERS]


class TestExtremeWindIgnoreDirs(unittest.TestCase):
    """P1-5：方向解析与 22.5° 标签 → CFD.Direction 的解析（纯函数，不触库）。"""

    def test_parse_accepts_separators_integers_and_dedupes_in_input_order(self):
        issues = []
        got = si._parse_ignore_dirs("22;22.0,45,22.5", issues)
        self.assertEqual(got, [22.0, 45.0, 22.5])
        self.assertEqual(issues, [])

    def test_parse_accepts_zero_and_three_sixty(self):
        issues = []
        self.assertEqual(si._parse_ignore_dirs("0,360", issues), [0.0, 360.0])
        self.assertEqual(issues, [])

    def test_parse_rejects_out_of_range_and_non_numeric_with_raw_value(self):
        issues = []
        got = si._parse_ignore_dirs(["361,-1,abc,nan,inf"], issues)
        self.assertEqual(got, [])
        self.assertEqual(len(issues), 5)
        joined = " ".join(i.message for i in issues)
        for raw in ("'361'", "'-1'", "'abc'", "'nan'", "'inf'"):
            self.assertIn(raw, joined)
        self.assertTrue(all(i.code == mw.ImportCode.INPUT for i in issues))

    def test_resolve_maps_half_step_labels_to_integer_directions(self):
        rows = [["CFO1", "22", "2"], ["CFO2", "45", "2"], ["CFO3", "337", "2"]]
        self.assertEqual(si._resolve_ignore_dirs([22.5, 45, 337.5], rows),
                         ["CFO1", "CFO2", "CFO3"])
        # 22 与 22.5 命中同一行：按 CFD_Id 去重，不重复写复合主键
        self.assertEqual(si._resolve_ignore_dirs([22, 22.5], rows), ["CFO1"])

    def test_resolve_rejects_no_match_and_lists_available_directions(self):
        rows = [["CFO1", "22", "2"], ["CFO2", "45", "2"]]
        with self.assertRaises(LookupError) as ctx:
            si._resolve_ignore_dirs([90], rows)
        message = str(ctx.exception)
        self.assertIn("命中 0 个候选", message)
        self.assertIn("可用方向: 22, 45", message)
        self.assertIn("未写库", message)

    def test_resolve_rejects_multiple_candidates(self):
        rows = [["CFO1", "22", "2"], ["CFO1B", "22", "2"]]
        with self.assertRaises(LookupError) as ctx:
            si._resolve_ignore_dirs([22.5], rows)
        self.assertIn("命中 2 个候选", str(ctx.exception))

    def test_resolve_rejects_non_half_fraction_without_floor_guessing(self):
        """22.6 不是 GUI 扇区标签，也不等于库内整数方向：不能 floor 成 22。"""
        rows = [["CFO1", "22", "2"]]
        with self.assertRaises(LookupError) as ctx:
            si._resolve_ignore_dirs([22.6], rows)
        self.assertIn("22.6", str(ctx.exception))
        self.assertIn("不是库内整数方向", str(ctx.exception))

    def test_is_integral_accepts_plain_int_on_any_python(self):
        """int.is_integer() 是 3.12+ 才有的；3.11（启动器实际环境）会 AttributeError。

        回归点：`--extreme-wind-ignore-dirs 90` 传进来是 int，旧代码裸调
        `direction.is_integer()` 会在 3.11 直接崩，而不是给出「命中 0 个候选」。
        """
        self.assertTrue(si._is_integral(90))
        self.assertTrue(si._is_integral(90.0))
        self.assertFalse(si._is_integral(22.5))
        self.assertFalse(si._is_integral("90"))
        # bool 是 int 子类，但不是「方向」语义
        self.assertFalse(si._is_integral(True))
        self.assertEqual(si._format_direction(90), "90")
        self.assertEqual(si._format_direction(22.5), "22.5")

    def test_spec_validate_parses_cli_style_string(self):
        spec = si.SynthesisSpec(site="DEMO", clone_from="综合1",
                                extreme_wind_ignore_dirs="22.5;45")
        self.assertEqual(spec.validate(), [])
        self.assertEqual(spec.extreme_wind_ignore_dirs, [22.5, 45.0])

    def test_spec_validate_reports_illegal_direction_as_input_issue(self):
        spec = si.SynthesisSpec(site="DEMO", clone_from="综合1",
                                extreme_wind_ignore_dirs="north")
        issues = spec.validate()
        self.assertTrue(any(i.code == mw.ImportCode.INPUT and "'north'" in i.message
                            for i in issues))

    def test_cli_parser_accepts_semicolon_list(self):
        args = si._build_parser().parse_args(
            ["--site", "DEMO", "--db", DB_OK,
             "--extreme-wind-ignore-dirs", "22.5;45"])
        self.assertEqual(args.extreme_wind_ignore_dirs, "22.5;45")

    def test_ignore_statements_are_ascii_and_pairwise(self):
        inserts, delete = si._ignore_dir_statements("N'A'", ["CFO1", "CFO2"])
        self.assertEqual(len(inserts), 2)
        self.assertTrue(all(s.isascii() for s in inserts + [delete]))
        self.assertIn("VALUES (N'A', N'CFO1')", inserts[0])
        self.assertEqual(
            delete,
            "DELETE FROM dbo.WRAAnalysis_ExtremeWindIgnoredDirections "
            "WHERE WRAAnalysis_Id=N'A';")


class TestBuildPlan(unittest.TestCase):
    def _expectations(self, ewr_token=EWR_GUID, wtt_values=None,
                      extra_rules=None, one_wtt=False, cfd_rows=None,
                      cpm_rows=None, source_zone_rows=None, param_row=None,
                      elements_rows=None, dup_rows=None, reuse_lookup=None):
        exp = [
            ("WHERE t.name IN (", _schema_batch_rows()),
            ("FROM dbo.Sites WHERE Id=", [[SITE_ID, "DEMO"]]),
            ("FROM dbo.Cases WHERE Parent_Id=", [[CASE_ID, "WT"]]),
            ("FROM dbo.Configurations WHERE Case_Id=", [[CFG_ID, "CaseElementConfiguration"]]),
            ("FROM dbo.Configuration_Element WHERE ConfigurationId=", [["2"]]),
            # _analyses_of_case 被调两次（克隆源选择 + 编号基线）
            ("ORDER BY a.SynthesisNumber", [[SRC_A, "综合1", "1", SRC_CO, "2"]]),
            ("ORDER BY a.SynthesisNumber", [[SRC_A, "综合1", "1", SRC_CO, "2"]]),
            # skip 沿用时 `_existing_analysis_named` 会再列一次该 Case 的综合
            ("ORDER BY a.SynthesisNumber", reuse_lookup or []),
            ("AND NOT EXISTS", [["0"]]),
            ("JOIN dbo.CFD cfd ON",
             [["CFO1", "22", "2"], ["CFO2", "45", "2"], ["CFO3", "67", "2"]]
             if cfd_rows is None else cfd_rows),
            ("OR a.SynthesisNumber=", [["0"]] if dup_rows is None else dup_rows),
            ("FROM dbo.WRAAnalysis WHERE Id=",
             [_sized_row(si.T_WRA_ANALYSIS,
                         {"Id": SRC_A, "Description": None, "Name": "综合1",
                          "SynthesisNumber": "1", "ExtremeWindReferencePointId": "1157",
                          "ExtremeWindReference_Id": ewr_token,
                          "ReferenceClimatology_Id": SRC_CC,
                          "ComputationObject_Id": SRC_CO})]),
            ("SELECT Wake_AlphaMax, SpeedReductionModel, Weibull_MethodMapping",
             [["0.075", "3", "1"]]),
            ("FROM dbo.WRAAnalysis_ClimatologyConfiguration l JOIN dbo.WRAAnalysis a",
             [[SRC_CC, "1"]]),
            ("FROM dbo.WRAAnalysisClimatologyConfiguration WHERE Id=",
             [[SRC_CC, "5", "0", "80.0", "0.1", "CLIM-1", "EL-1"]]),
            ("FROM dbo.WRAAnalysisClimatologyConfiguration WHERE Id=",
             [[SRC_CC, "5", "0", "80.0", "0.1", "CLIM-1", "EL-1"]]),
            ("FROM dbo.WRAAnalysisLargeParkConfiguration WHERE WRAAnalysis_Id=",
             [[SRC_LP]]),
            ("FROM dbo.WRAAnalysisLargeParkConfiguration WHERE Id=",
             [_sized_row(si.T_LARGE_PARK,
                         {"Id": SRC_LP, "LargeParkParameters_HMean": "100",
                          "LargeParkParameters_DMean": "100", "LargeParkParameters_Z0": "0.05",
                          "LargeParkParameters_HStart": "0", "LargeParkParameters_Ibl1": "0.05",
                          "LargeParkParameters_Ibl2": "0.3", "LargeParkThrustCurve_Id": "THR-1",
                          "WRAAnalysis_Id": SRC_A,
                          "LargeParkParameters_Name": "场区 1"})]),
            ("SELECT Id, Discriminator, Element_Id, WindTurbineType_Id, SurfaceZone_Id",
              (elements_rows if elements_rows is not None else
               ([["E1", "MTDWRAAnalysisElementsTurbine", "EL-1", "WT-1", "NULL"]]
                if one_wtt else
                [["E1", "MTDWRAAnalysisElementsTurbine", "EL-1", "WT-1", "NULL"],
                 ["E2", "MTDWRAAnalysisElementsTurbine", "EL-2", "WT-2", "NULL"]]))),
            ("FROM dbo.WRAWTType WHERE WRAAnalysis_Id=",
             _wtt_rows(_default_wtt_values() if wtt_values is None else wtt_values)),
            ("FROM dbo.WRAAnalysisComputationPointConfidenceMethod",
              (cpm_rows if cpm_rows is not None else
               ([["CP1", "1157", "0", "NULL", "E1", "0"]] if one_wtt else
                [["CP1", "1157", "0", "NULL", "E1", "0"],
                 ["CP2", "1158", "0", "NULL", "E2", "0"]]))),
            ("SELECT Id FROM dbo.WRAAnalysisWeightingZone WHERE WRAAnalysis_Id=",
             [] if source_zone_rows is None else source_zone_rows),
            ("FROM dbo.WRAAnalysisParameters WHERE WRAAnalysis_Id=",
             [param_row if param_row is not None else _mock_parameters_row()]),
        ] + _wtt_guard_rules() * (2 if wtt_values is None else len(wtt_values)) + list(extra_rules or [])
        return _add_source_ignore_dir_rule(exp)

    def _build_plan(self, clear_ewr=False, wtt_values=None, extra_rules=None,
                    one_wtt=False, param_row=None, elements_rows=None, **spec_kwargs):
        spec = si.SynthesisSpec(site="DEMO", clone_from="综合1",
                                clear_extreme_wind_reference=clear_ewr, **spec_kwargs)
        with ReadChannels(self._expectations(wtt_values=wtt_values,
                                             extra_rules=extra_rules, one_wtt=one_wtt,
                                             param_row=param_row,
                                             elements_rows=elements_rows)):
            result = si.build_plan(spec, DB_OK)
        self.assertTrue(result.ok, result.message)
        return result.data["plan_obj"]

    def _try_build_plan(self, cfd_rows=None, extra_rules=None, probe=None,
                        param_row=None, elements_rows=None, dup_rows=None,
                        reuse_lookup=None, on_existing="fail", **spec_kwargs):
        """负例用：不预设 result.ok，由调用方断言失败码/消息。"""
        spec = si.SynthesisSpec(site="DEMO", clone_from="综合1", **spec_kwargs)
        with ReadChannels(self._expectations(cfd_rows=cfd_rows,
                                             extra_rules=extra_rules,
                                             param_row=param_row,
                                             elements_rows=elements_rows,
                                             dup_rows=dup_rows,
                                             reuse_lookup=reuse_lookup),
                          probe=probe):
            return si.build_plan(spec, DB_OK, on_existing=on_existing)

    def _plan_and_channels(self, wtt_values=None, extra_rules=None,
                           one_wtt=False, **spec_kwargs):
        """跑完整克隆计划并留下读通道，供代码页断言查重/校验语句形状。"""
        spec = si.SynthesisSpec(site="DEMO", clone_from="综合1", **spec_kwargs)
        channels = ReadChannels(self._expectations(wtt_values=wtt_values,
                                                   extra_rules=extra_rules,
                                                   one_wtt=one_wtt))
        with channels:
            result = si.build_plan(spec, DB_OK)
        self.assertTrue(result.ok, result.message)
        return result.data["plan_obj"], channels

    @staticmethod
    def _wra_insert_mapping(sql: str) -> dict:
        stmt = [ln for ln in sql.splitlines()
                if ln.startswith("INSERT INTO dbo.WRAAnalysis ")][0]
        names = _split_top(stmt[stmt.index("(") + 1:stmt.index(") VALUES")])
        vals = _split_top(stmt[stmt.index("VALUES (") + len("VALUES ("):stmt.rindex(");")])
        return dict(zip(names, vals))

    def test_build_plan_clones_extreme_wind_reference_by_default(self):
        """S-P1-1：默认克隆 EWR 列（非空金样形态）。"""
        plan = self._build_plan(clear_ewr=False)
        mapping = self._wra_insert_mapping(plan.sql)
        self.assertEqual(mapping["ExtremeWindReference_Id"], f"N'{EWR_GUID}'")
        self.assertEqual(mapping["ExtremeWindReferencePointId"], "1157")
        self.assertEqual(mapping["Name"], _hex_lit("综合2"))
        self.assertFalse(plan.clear_extreme_wind_reference)
        # hex 通道：大型风电场配置名称解码回中文
        lp_stmt = [ln for ln in plan.sql.splitlines()
                   if ln.startswith("INSERT INTO dbo.WRAAnalysisLargeParkConfiguration")][0]
        self.assertIn(_hex_lit("场区 1"), lp_stmt)
        self.assertNotIn("N'场区 1'", lp_stmt)

    # --- 2026-11-24（综合细节波）：--wohler-exponent ---------------------------

    def test_wohler_exponent_touches_only_element_snapshot_cert(self):
        """只改「风机元素」挂的快照认证行；绘图元素快照保持源值（生产 综合4 形状）。"""
        plan = self._build_plan(
            wohler_exponent=4,
            elements_rows=[
                ["E1", "MTDWRAAnalysisWTConfiguration", "EL-1", "WT-1", "NULL"],
                ["E2", "MTDWRAAnalysisMappingConfiguration", "EL-2", "WT-2", "NULL"]])
        self.assertEqual(len(plan.wohler_cert_ids), 1)
        updates = [line for line in plan.sql.splitlines()
                   if line.startswith("UPDATE dbo.WTTypeCertification")]
        self.assertEqual(len(updates), 1)
        self.assertIn("WohlerExponent=4", updates[0])
        wtt_rows = _insert_rows(plan.sql, "WRAWTType")
        self.assertEqual(len(wtt_rows), 2)
        element_cert = wtt_rows[0]["Certification_Id"]     # WT-1 = 风机元素
        mapping_cert = wtt_rows[1]["Certification_Id"]     # WT-2 = 绘图元素
        self.assertIn(plan.wohler_cert_ids[0], updates[0])
        self.assertIn(element_cert, updates[0])
        self.assertNotIn(mapping_cert, updates[0])
        # 计划冻结的 Id 就是回读校验用的 Id（防止 UPDATE 静默落空）
        self.assertEqual(plan.wohler_cert_ids[0].strip("N'"), element_cert.strip("N'"))

    def test_wohler_exponent_no_element_snapshot_is_fail_closed(self):
        """克隆源只有绘图元素时没有可改的认证行 ⇒ INPUT，一个字节都不写。"""
        result = self._try_build_plan(
            wohler_exponent=10,
            elements_rows=[
                ["E1", "MTDWRAAnalysisMappingConfiguration", "EL-1", "WT-1", "NULL"]])
        self.assertFalse(result.ok)
        self.assertEqual(result.code, mw.ImportCode.INPUT)
        self.assertIn("--wohler-exponent", result.message)
        self.assertIn("fail-closed", result.message)

    def test_wohler_exponent_nonpositive_rejected_before_db(self):
        spec = si.SynthesisSpec(site="DEMO", clone_from="综合1", wohler_exponent=0)
        issues = spec.validate()
        self.assertTrue(any("--wohler-exponent" in issue.message for issue in issues))

    def test_verify_wohler_exponent_reads_back_planned_cert_ids(self):
        """写后校验：冻结的认证行必须全部等于目标值；没指定时不出这项检查。"""
        plan = build_seed_plan()
        plan.wohler_cert_ids = ["C1", "C2"]
        plan.spec.wohler_exponent = 4.0
        with mock.patch.object(si, "_rows", return_value=[["2"]]) as fake:
            self.assertTrue(si._verify_wohler_exponent(DB_OK, plan))
        sql = fake.call_args[0][1]
        self.assertIn("WohlerExponent IS NOT NULL", sql)
        self.assertIn("N'C1'", sql)
        self.assertIn("N'C2'", sql)
        with mock.patch.object(si, "_rows", return_value=[["1"]]):
            self.assertFalse(si._verify_wohler_exponent(DB_OK, plan))
        plan.wohler_cert_ids = []
        self.assertIsNone(si._verify_wohler_exponent(DB_OK, plan))

    def test_build_plan_clear_extreme_wind_reference_switch(self):
        """P3-F：清空开关必须成对 (_Id=NULL, PointId=0)。

        过去只清 _Id 而 PointId 仍克隆 1157，造出生产从未观测的「半清空」行形状
        （生产 5 行只有 (NULL,0)×2 与 (非空,1157)×3）。
        """
        plan = self._build_plan(clear_ewr=True)
        mapping = self._wra_insert_mapping(plan.sql)
        self.assertEqual(mapping["ExtremeWindReference_Id"], "NULL")
        self.assertEqual(mapping["ExtremeWindReferencePointId"], "0")
        self.assertTrue(plan.clear_extreme_wind_reference)

    def test_build_plan_null_ewr_clone_stays_null(self):
        """S-P1-1：克隆源该列为 NULL 时默认仍写 NULL（两种形态都可克隆）。"""
        exp = self._expectations(ewr_token="NULL")
        with ReadChannels(exp):
            result = si.build_plan(si.SynthesisSpec(site="DEMO", clone_from="综合1"), DB_OK)
        self.assertTrue(result.ok, result.message)
        mapping = self._wra_insert_mapping(result.data["plan_obj"].sql)
        self.assertEqual(mapping["ExtremeWindReference_Id"], "NULL")
        self.assertEqual(mapping["ExtremeWindReferencePointId"], "1157")

    # --- P1-5 极风忽略方向（clone 路径） -------------------------------------

    @staticmethod
    def _source_ignore_rules(rows):
        return [("FROM dbo.WRAAnalysis_ExtremeWindIgnoredDirections d LEFT JOIN", rows)]

    def test_build_plan_writes_ignore_rows_after_parameters(self):
        """seed/clone 同序：参数行之后逐行写忽略行；回滚首条按分析删。"""
        plan = self._build_plan(compute_extreme_wind=1,
                                extreme_wind_ignore_dirs="22.5,45")
        self.assertEqual(plan.extreme_wind_ignore_cfd_ids, ["CFO1", "CFO2"])
        self.assertEqual(plan.spec.extreme_wind_ignore_dirs, [22.5, 45.0])
        lines = plan.sql.splitlines()
        param_at = next(i for i, ln in enumerate(lines)
                        if ln.startswith("INSERT INTO dbo.WRAAnalysisParameters "))
        ignore_at = [i for i, ln in enumerate(lines)
                     if ln.startswith(
                         "INSERT INTO dbo.WRAAnalysis_ExtremeWindIgnoredDirections ")]
        self.assertEqual(len(ignore_at), 2)
        self.assertTrue(all(i > param_at for i in ignore_at))
        self.assertIn("N'CFO1'", lines[ignore_at[0]])
        self.assertIn("N'CFO2'", lines[ignore_at[1]])
        self.assertIn("DELETE FROM dbo.WRAAnalysis_ExtremeWindIgnoredDirections "
                      "WHERE WRAAnalysis_Id=", plan.rollback_sql.splitlines()[1])

    def test_build_plan_ignore_dirs_require_enabled_extreme_wind(self):
        result = self._try_build_plan(extreme_wind_ignore_dirs="22.5")
        self.assertFalse(result.ok)
        self.assertEqual(result.code, mw.ImportCode.INPUT)
        self.assertIn("Global_ComputeExtremeWind=0", result.message)
        self.assertIn("未写库", result.message)

    def test_build_plan_ignore_dir_unmatched_fails_closed(self):
        result = self._try_build_plan(compute_extreme_wind=1,
                                      extreme_wind_ignore_dirs="90")
        self.assertFalse(result.ok)
        self.assertEqual(result.code, mw.ImportCode.INPUT)
        self.assertIn("命中 0 个候选", result.message)
        self.assertIn("可用方向: 22, 45, 67", result.message)

    def test_build_plan_ignore_dir_multiple_candidates_fails_closed(self):
        result = self._try_build_plan(
            compute_extreme_wind=1, extreme_wind_ignore_dirs="22.5",
            cfd_rows=[["CFO1", "22", "2"], ["CFO1B", "22", "2"]])
        self.assertFalse(result.ok)
        self.assertEqual(result.code, mw.ImportCode.INPUT)
        self.assertIn("命中 2 个候选", result.message)

    def test_build_plan_ignore_dir_requires_explicit_half_step_label(self):
        """45.5 之类不是 GUI 扇区标签，也不等于库内整数方向：拒绝而非 floor。"""
        result = self._try_build_plan(compute_extreme_wind=1,
                                      extreme_wind_ignore_dirs="45.5")
        self.assertFalse(result.ok)
        self.assertEqual(result.code, mw.ImportCode.INPUT)
        self.assertIn("不是库内整数方向", result.message)

    def test_build_plan_copies_source_ignore_rows_and_merges_user_dirs(self):
        plan = self._build_plan(
            compute_extreme_wind=1, extreme_wind_ignore_dirs="67.5",
            extra_rules=self._source_ignore_rules([["CFO1", "1"]]))
        self.assertEqual(plan.extreme_wind_ignore_cfd_ids, ["CFO1", "CFO3"])
        ignore_lines = [ln for ln in plan.sql.splitlines()
                        if ln.startswith(
                            "INSERT INTO dbo.WRAAnalysis_ExtremeWindIgnoredDirections ")]
        self.assertEqual(len(ignore_lines), 2)

    def test_build_plan_pure_copies_source_ignore_rows_without_user_dirs(self):
        plan = self._build_plan(
            compute_extreme_wind=1,
            extra_rules=self._source_ignore_rules([["CFO1", "1"]]))
        self.assertEqual(plan.extreme_wind_ignore_cfd_ids, ["CFO1"])
        self.assertEqual(plan.spec.extreme_wind_ignore_dirs, [])
        ignore_lines = [ln for ln in plan.sql.splitlines()
                        if ln.startswith(
                            "INSERT INTO dbo.WRAAnalysis_ExtremeWindIgnoredDirections ")]
        self.assertEqual(len(ignore_lines), 1)

    def test_build_plan_source_ignore_rows_require_target_switch(self):
        result = self._try_build_plan(
            extra_rules=self._source_ignore_rules([["CFO1", "1"]]))
        self.assertFalse(result.ok)
        self.assertEqual(result.code, mw.ImportCode.INPUT)
        self.assertIn("源对象自相矛盾", result.message)

    def test_build_plan_source_ignore_row_outside_source_links_fails_closed(self):
        result = self._try_build_plan(
            extra_rules=self._source_ignore_rules([["CFO9", "0"]]))
        self.assertFalse(result.ok)
        self.assertEqual(result.code, mw.ImportCode.INPUT)
        self.assertIn("未关联 CFD", result.message)

    def test_build_plan_source_ignore_rows_duplicate_fails_closed(self):
        result = self._try_build_plan(
            extra_rules=self._source_ignore_rules([["CFO1", "1"], ["CFO1", "1"]]))
        self.assertFalse(result.ok)
        self.assertEqual(result.code, mw.ImportCode.INPUT)
        self.assertIn("重复 CFD_Id", result.message)

    def test_build_plan_source_ignore_row_outside_target_cfd_set_fails_closed(self):
        """源行在源综合里合法，但不在目标要复制的 CFD 关联集合（如 --stability 过滤）。"""
        result = self._try_build_plan(
            compute_extreme_wind=1,
            extra_rules=self._source_ignore_rules([["CFO9", "1"]]))
        self.assertFalse(result.ok)
        self.assertEqual(result.code, mw.ImportCode.INPUT)
        self.assertIn("不在目标综合的 CFD 关联集合内", result.message)

    def test_build_plan_overrides_new_synthesis_parameters(self):
        """测试 21 个新增标量参数在克隆路径上被正确覆盖到 WRAAnalysisParameters。"""
        plan = self._build_plan(
            # 2026-11-24：绘图计算开关=1 要求克隆源有绘图元素 + 非空默认机型，
            # 故本用例的源元素快照补一行绘图（挂 WT-1 快照）。
            elements_rows=[
                ["E1", "MTDWRAAnalysisElementsTurbine", "EL-1", "WT-1", "NULL"],
                ["E2", "MTDWRAAnalysisElementsTurbine", "EL-2", "WT-2", "NULL"],
                ["E3", "MTDWRAAnalysisMappingConfiguration", "EL-3", "WT-1", "NULL"],
            ],
            parallel_core=3,
            wake_mapping_computation=1,
            wake_large_park_computation=1,
            strong_wind_threshold=12.0,
            rews_rotor_segments=16,
            extreme_wind_type=1,
            extreme_wind_speed=45.0,
            extreme_wind_speed_100_years=55.0,
            # 2026-12-04（内网第 14 步取证）：IEC 湍流方法=1（每台风机算 σ）必须同时
            # 打开时序综合，否则 build_plan 的新守卫会拒；源对象按库内合法形态带一条
            # 时序链接行（生产带 temporal=1 的综合都有链接行）。
            compute_temporal=1,
            iec_turbulence_method=1,
            iec_alpha_sigma=0.25,
            iec_turbulence_curtailment_coeff=0.08,
            turbulence_max_coeff=6.0,
            turbulence_min_coeff=0.15,
            turbulence_power_density_threshold=1.8,
            matrix_dir_max=360.0,
            matrix_dir_step=1.0,
            matrix_speed_max=70.0,
            matrix_speed_min=0.2,
            matrix_speed_step=0.2,
            weibull_method_mapping=1,
            weibull_method_points=2,
            extra_rules=[("FROM dbo.WRAAnalysis_TemporalClimatology WHERE WRAAnalysis_Id=",
                          [[SRC_CC]])],
        )
        p_stmt = [ln for ln in plan.sql.splitlines()
                  if ln.startswith("INSERT INTO dbo.WRAAnalysisParameters ")][0]
        names = _split_top(p_stmt[p_stmt.index("(") + 1:p_stmt.index(") VALUES")])
        vals = _split_top(p_stmt[p_stmt.index("VALUES (") + len("VALUES ("):p_stmt.rindex(");")])
        m = dict(zip(names, vals))
        self.assertEqual(m["Global_ParallelCore"], "3")
        self.assertEqual(m["Wake_MappingComputation"], "1")
        self.assertEqual(m["Wake_LargeParkComputation"], "1")
        self.assertEqual(m["Global_StrongWindThreshold"], "12.0")
        self.assertEqual(m["Global_RewsRotorSegments"], "16")
        self.assertEqual(m["ExtremeWind_Type"], "1")
        self.assertEqual(m["ExtremeWind_ReferenceSpeed"], "45.0")
        self.assertEqual(m["ExtremeWind_ReferenceSpeed100Years"], "55.0")
        self.assertEqual(m["IEC_IECTurbulenceMethod"], "1")
        self.assertEqual(m["Global_ComputeTemporalSynthesis"], "1")
        self.assertEqual(m["IEC_DefaultAlphaSigma"], "0.25")
        self.assertEqual(m["IEC_TurbulenceCoefficientUnderCurtailment"], "0.08")
        self.assertEqual(m["Turbulence_MaxTurbulenceThresholdCoefficient"], "6.0")
        self.assertEqual(m["Turbulence_MinTurbulenceThresholdCoefficient"], "0.15")
        self.assertEqual(m["Turbulence_TurbulenceThresholdForPowerDensity"], "1.8")
        self.assertEqual(m["MatrixDimensions_DirectionMaxValue"], "360.0")
        self.assertEqual(m["MatrixDimensions_DirectionStep"], "1.0")
        self.assertEqual(m["MatrixDimensions_SpeedMaxValue"], "70.0")
        self.assertEqual(m["MatrixDimensions_SpeedMinValue"], "0.2")
        self.assertEqual(m["MatrixDimensions_SpeedStep"], "0.2")
        self.assertEqual(m["Weibull_MethodMapping"], "1")
        self.assertEqual(m["Weibull_MethodPoints"], "2")

    def test_clone_switch_one_without_drawing_is_input(self):
        """源开关=1 但源元素快照没有绘图元素：复制过去只会是坏形状，fail-closed。"""
        result = self._try_build_plan(wake_mapping_computation=1)
        self.assertFalse(result.ok)
        self.assertEqual(result.code, mw.ImportCode.INPUT)
        self.assertIn("没有绘图元素", result.message)
        self.assertIn("fail-closed", result.message)

    def test_clone_switch_one_with_null_drawing_type_is_input(self):
        result = self._try_build_plan(
            wake_mapping_computation=1,
            elements_rows=[
                ["E1", "MTDWRAAnalysisElementsTurbine", "EL-1", "WT-1", "NULL"],
                ["E2", "MTDWRAAnalysisElementsTurbine", "EL-2", "WT-2", "NULL"],
                ["E3", "MTDWRAAnalysisMappingConfiguration", "EL-3", "NULL", "NULL"],
            ])
        self.assertFalse(result.ok)
        self.assertEqual(result.code, mw.ImportCode.INPUT)
        self.assertIn("没有默认机型", result.message)

    def test_clone_null_drawing_type_with_switch_off_warns_and_keeps_null(self):
        result = self._try_build_plan(
            elements_rows=[
                ["E1", "MTDWRAAnalysisElementsTurbine", "EL-1", "WT-1", "NULL"],
                ["E2", "MTDWRAAnalysisElementsTurbine", "EL-2", "WT-2", "NULL"],
                ["E3", "MTDWRAAnalysisMappingConfiguration", "EL-3", "NULL", "NULL"],
            ])
        self.assertTrue(result.ok, result.message)
        msgs = [w["message"] for w in result.data["warnings"]]
        self.assertTrue(any("没有默认机型" in m for m in msgs), msgs)
        el_lines = [ln for ln in result.data["plan_obj"].sql.splitlines()
                    if ln.startswith("INSERT INTO dbo.WRAAnalysisElements ")]
        drawing = [ln for ln in el_lines if "MTDWRAAnalysisMappingConfiguration" in ln][0]
        # 精确断言：绘图行的 WindTurbineType_Id 仍为 SQL NULL
        names = _split_top(drawing[drawing.index("(") + 1:drawing.index(") VALUES")])
        vals = _split_top(drawing[drawing.index("VALUES (") + len("VALUES ("):
                                  drawing.rindex(");")])
        self.assertEqual(dict(zip(names, vals))["WindTurbineType_Id"], "NULL")

    def test_build_plan_never_writes_half_cleared_extreme_wind_shape(self):
        """P3-F 形状锁：两列只能是 (NULL,0) 或 (非空,非0)，不许出现 (NULL,1157)。"""
        for clear in (False, True):
            mapping = self._wra_insert_mapping(self._build_plan(clear_ewr=clear).sql)
            ref_is_null = mapping["ExtremeWindReference_Id"] == "NULL"
            point_is_zero = mapping["ExtremeWindReferencePointId"] == "0"
            self.assertEqual(ref_is_null, point_is_zero,
                             "半清空形状: %r" % (mapping,))

    def test_sqlcmd_derived_null_tokens_stay_null(self):
        """S-P2-2 联动：sqlcmd 'NULL' token 进 INSERT 必须还原 NULL 关键字
        （SurfaceZone_Id/Zone_Id），且任何位置不得把 NULL 文本写成 N'NULL' 字符串。"""
        plan = self._build_plan()
        self.assertNotIn("N'NULL'", plan.sql)
        el_stmt = [ln for ln in plan.sql.splitlines()
                   if ln.startswith("INSERT INTO dbo.WRAAnalysisElements")][0]
        names = el_stmt[el_stmt.index("(") + 1:el_stmt.index(") VALUES")].split(", ")
        vals = el_stmt[el_stmt.index("VALUES (") + len("VALUES ("):el_stmt.rindex(");")].split(", ")
        mapping = dict(zip(names, vals))
        self.assertEqual(mapping["SurfaceZone_Id"], "NULL")
        cpm_stmt = [ln for ln in plan.sql.splitlines()
                    if ln.startswith("INSERT INTO dbo.WRAAnalysisComputationPointConfidenceMethod")][0]
        names = cpm_stmt[cpm_stmt.index("(") + 1:cpm_stmt.index(") VALUES")].split(", ")
        vals = cpm_stmt[cpm_stmt.index("VALUES (") + len("VALUES ("):cpm_stmt.rindex(");")].split(", ")
        mapping = dict(zip(names, vals))
        self.assertEqual(mapping["Zone_Id"], "NULL")

    def test_build_plan_reads_text_columns_through_the_sized_channel(self):
        """P1-A 管道级：整条 build_plan 必须用「先探宽度、再定宽读」的通道取 t 列。"""
        channels = ReadChannels(self._expectations())
        with channels:
            result = si.build_plan(si.SynthesisSpec(site="DEMO", clone_from="综合1"), DB_OK)
        self.assertTrue(result.ok, result.message)
        self.assertTrue(channels.probes, "没有做过 DATALENGTH 宽度探测")
        self.assertTrue(all("DATALENGTH(" in p for p in channels.probes), channels.probes)
        self.assertTrue(channels.widths and all(w >= 512 for w in channels.widths),
                        channels.widths)
        # WRAAnalysis（Description+Name）与 LargePark（Name）两处克隆读取都走定宽通道
        joined = " ".join(" ".join(s) for s in [channels.sized_sqls])
        self.assertIn("FROM dbo.WRAAnalysis WHERE", joined)
        self.assertIn("FROM dbo.WRAAnalysisLargeParkConfiguration WHERE", joined)
        # P2-1：WRAWTType 的 Name/Version 也必须先探测 DATALENGTH，再走 _sized_rows。
        self.assertIn("FROM dbo.WRAWTType WHERE", joined)
        self.assertTrue(any("DATALENGTH(Version)" in p and "DATALENGTH(Name)" in p
                            for p in channels.probes), channels.probes)
        self.assertTrue(all("FROM dbo.WRAWTType WHERE" not in r for r in channels.reads
                            if "SELECT Id, IsRews" in r), channels.reads)

    def test_build_plan_turns_clone_read_failure_into_fail_closed_result(self):
        """P1-A：读不出克隆源时不能抛异常穿出 main()，要返回「未写库」的明确负载。"""
        exp = self._expectations()
        channels = ReadChannels(exp)
        with channels:
            with mock.patch.object(si, "_var_width",
                                   side_effect=RuntimeError("超过 sqlcmd -y 上限 8000")):
                result = si.build_plan(si.SynthesisSpec(site="DEMO", clone_from="综合1"), DB_OK)
        self.assertFalse(result.ok)
        self.assertEqual(result.code, mw.ImportCode.DB_GUARD)
        self.assertIn("未写库", result.message)
        self.assertEqual(result.exit_code(), 4)
        self.assertNotIn("plan_obj", result.data)

    # --- ③ sqlcmd stdin 代码页：克隆路径与 --seed 同口径（2026-11-06）-----------------

    def test_clone_script_is_pure_ascii_for_chinese_name_and_description(self):
        """默认名 `综合{N}` / 中文描述 / 克隆源「场区 1」⇒ 整条写脚本必须纯 ASCII。

        失效边界（2026-11-05 seed 报告 §5.1，本机 CP=936 实测）：`mw._run_sql` 按 UTF-8
        字节喂 stdin，sqlcmd 却按**控制台代码页**解释，`N'综合6'` 落库成 `缁煎悎6`
        （UNICODE 32513 / DATALENGTH 8）。hex CONVERT 形式是纯 ASCII，与代码页无关，
        所以「脚本能按 ASCII 编码」就是这一类乱码的充分防线。
        """
        plan = self._build_plan(name="综合场景 6", description="尾流 试点·中文描述")
        self.assertTrue(plan.sql.isascii(), "写脚本里仍有非 ASCII 字节")
        plan.sql.encode("ascii")           # 抛错即回归
        self.assertTrue(plan.rollback_sql.isascii())
        mapping = self._wra_insert_mapping(plan.sql)
        self.assertEqual(mapping["Name"], _hex_lit("综合场景 6"))
        self.assertEqual(mapping["Description"], _hex_lit("尾流 试点·中文描述"))
        self.assertEqual(_hex_payload(mapping["Name"]), "综合场景 6")
        self.assertEqual(_hex_payload(mapping["Description"]), "尾流 试点·中文描述")
        # 克隆源的场区名同样不能再以 N'…' 出现在脚本里
        self.assertNotIn("N'场区 1'", plan.sql)
        self.assertNotIn("N'综合场景 6'", plan.sql)

    def test_clone_default_generated_name_is_ascii_safe_too(self):
        """不给 --name 时默认 `综合2` 也是非 ASCII：这条才是 GUI 复跑最常走的路径。"""
        plan = self._build_plan()
        mapping = self._wra_insert_mapping(plan.sql)
        self.assertEqual(_hex_payload(mapping["Name"]), "综合2")
        self.assertTrue(plan.sql.isascii())

    def test_clone_dup_check_and_insert_use_the_same_literal(self):
        """同名查重必须与写值同一种编码：按 N'…' 查会在 GBK 下查不到真行（放过重名）。"""
        _plan, channels = self._plan_and_channels(name="综合场景 6")
        joined = "\n".join(channels.reads)
        self.assertIn(" AND (a.Name=" + _hex_lit("综合场景 6"), joined)
        self.assertNotIn(" AND (a.Name=N'综合场景 6'", joined)
        self.assertIn("OR a.SynthesisNumber=", joined)

    def test_clone_on_existing_skip_reuses_named_analysis(self):
        """--on-existing skip：显式同名的综合已存在时沿用（不克隆），重跑不停链。"""
        result = self._try_build_plan(
            name="综合1", on_existing="skip", dup_rows=[["1"]],
            reuse_lookup=[[SRC_A, "综合1", "1", SRC_CO, "2"]])
        self.assertTrue(result.ok, result.message)
        self.assertEqual(result.code, mw.ImportCode.SKIPPED)
        self.assertEqual(result.exit_code(), 0)
        self.assertEqual(result.data["analysis_id"], SRC_A)
        self.assertEqual(result.data["computation_object_id"], SRC_CO)
        # skip 回执必须带名称：编排器按名称把导出行绑到本链实际综合号。
        self.assertEqual(result.data["name"], "综合1")
        self.assertNotIn("plan_obj", result.data)

    def test_clone_dup_with_fail_policy_still_conflicts(self):
        result = self._try_build_plan(name="综合1", dup_rows=[["1"]])
        self.assertFalse(result.ok)
        self.assertEqual(result.code, mw.ImportCode.CONFLICT)
        self.assertIn("fail-closed", result.message)

    def test_clone_on_existing_skip_needs_an_explicit_unique_name(self):
        """skip 不替用户猜名字：没给 --name 或同名不唯一时仍 fail-closed。"""
        result = self._try_build_plan(on_existing="skip", dup_rows=[["1"]])
        self.assertFalse(result.ok)
        self.assertEqual(result.code, mw.ImportCode.CONFLICT)

    def test_build_plan_generates_wroutputs_initial_row(self):
        """修复 2026-11-08 UI 载入卡死：WROutputs 初始写入 ExecutionStatus=0 (Ready)。"""
        plan = self._build_plan()
        self.assertIn("INSERT INTO dbo.WROutputs (Id, ExecutionStatus, Date, Hour_Start, Global_Duration, Computation_Duration, ErrorCode, WRAnalysis_Id) VALUES (", plan.sql)
        self.assertIn(", 0, NULL, NULL, NULL, NULL, NULL, N'", plan.sql)
        self.assertIn(f"DELETE FROM dbo.WROutputs WHERE WRAnalysis_Id=N'{plan.analysis_id}';", plan.rollback_sql)

    def test_build_plan_clones_wttype_subtree_and_remaps_elements(self):
        """修复 2026-11-08 综合对象不可见：深拷贝克隆源机型快照与子树，元素外键重定向。"""
        plan = self._build_plan()
        self.assertEqual(plan.wt_type_count, 2)
        # 包含机型子树拷贝
        self.assertIn("INSERT INTO dbo.WTTypeCertification", plan.sql)
        self.assertIn("INSERT INTO dbo.WTTypeDesign", plan.sql)
        self.assertIn("INSERT INTO dbo.WTTypeCurveCollection", plan.sql)
        self.assertIn("INSERT INTO dbo.WTTypeCurve", plan.sql)
        self.assertIn("INSERT INTO dbo.WRAWTType", plan.sql)
        # 元素外键集合必须恰好等于新 WRAWTType.Id 集合（写 NULL 或沿用旧 id 都会失败）。
        def insert_rows(table):
            for stmt in plan.sql.splitlines():
                if stmt.startswith("INSERT INTO dbo." + table + " "):
                    names = stmt[stmt.index("(") + 1:stmt.index(") VALUES")].split(", ")
                    vals = _split_top(stmt[stmt.index("VALUES (") + len("VALUES ("):
                                           stmt.rindex(");")])
                    yield dict(zip(names, vals))
        wt_ids = {r["Id"] for r in insert_rows("WRAWTType")}
        element_wt_ids = {r["WindTurbineType_Id"]
                          for r in insert_rows("WRAAnalysisElements")}
        self.assertEqual(len(wt_ids), 2)
        self.assertEqual(element_wt_ids, wt_ids)
        self.assertNotIn("N'WT-1'", element_wt_ids)
        self.assertNotIn("N'WT-2'", element_wt_ids)
        # 回滚包含 WRAWTType 与子树删除
        self.assertIn(f"DELETE FROM dbo.WRAWTType WHERE WRAAnalysis_Id=N'{plan.analysis_id}';", plan.rollback_sql)
        self.assertIn("DELETE FROM dbo.WTTypeCurveCollection WHERE Id IN (", plan.rollback_sql)

    # --- P2：源行 NULL / 定宽 / 子树完整性 ----------------------------------------

    def test_build_plan_reads_wtt_long_text_whole_via_sized_channel(self):
        """P2-1：>256 字符的 Version/Name 必须读全，不能生成被 -W 截断的字面量。"""
        long_version = "V" * 300
        long_name = "N" * 300
        values = [dict(id="WT-1", version=long_version, name=long_name,
                       library="WTLIB-1", cert="CERT-1", design="DES-1",
                       power="POW-1", thrust="THR-1")]
        exp = self._expectations(wtt_values=values, one_wtt=True)
        channels = ReadChannels(exp)
        with channels:
            result = si.build_plan(si.SynthesisSpec(site="DEMO", clone_from="综合1"), DB_OK)
        self.assertTrue(result.ok, result.message)
        wtt_sql = next(s for s in channels.sized_sqls
                       if "FROM dbo.WRAWTType WHERE" in s)
        self.assertIn("CONVERT(varbinary(max), Version)", wtt_sql)
        self.assertIn("CONVERT(varbinary(max), Name)", wtt_sql)
        self.assertTrue(any("DATALENGTH(Version)" in p for p in channels.probes))
        wtt_insert = [ln for ln in result.data["plan_obj"].sql.splitlines()
                      if ln.startswith("INSERT INTO dbo.WRAWTType ")][0]
        self.assertIn("N'%s'" % long_version, wtt_insert)
        self.assertIn("N'%s'" % long_name, wtt_insert)
        self.assertNotIn("N'%s'" % long_version[:256], wtt_insert)
        self.assertNotIn("N'%s'" % long_name[:256], wtt_insert)

    def test_build_plan_restores_null_wtt_text_tokens_as_sql_null(self):
        """P2-2：Version/Name/库 id 为 NULL 时不写 'NULL' 字符串。"""
        values = [dict(id="WT-1", version=None, name=None,
                       library="NULL", cert="CERT-1", design="DES-1",
                       power="POW-1", thrust="THR-1")]
        plan = self._build_plan(wtt_values=values, one_wtt=True)
        stmt = [ln for ln in plan.sql.splitlines()
                if ln.startswith("INSERT INTO dbo.WRAWTType ")][0]
        names = stmt[stmt.index("(") + 1:stmt.index(") VALUES")].split(", ")
        vals = _split_top(stmt[stmt.index("VALUES (") + len("VALUES ("):stmt.rindex(");")])
        row = dict(zip(names, vals))
        self.assertEqual(row["Version"], "NULL")
        self.assertEqual(row["Name"], "NULL")
        self.assertEqual(row["WindTurbineTypeId"], "NULL")
        self.assertNotIn("N'NULL'", stmt)

    def test_build_plan_keeps_null_is_rews_as_sql_null(self):
        """P2-3：nullable bit 的 'NULL' token 不得触发 int('NULL')，保持 SQL NULL。"""
        values = [dict(id="WT-1", is_rews="NULL")]
        plan = self._build_plan(wtt_values=values, one_wtt=True)
        stmt = [ln for ln in plan.sql.splitlines()
                if ln.startswith("INSERT INTO dbo.WRAWTType ")][0]
        names = stmt[stmt.index("(") + 1:stmt.index(") VALUES")].split(", ")
        vals = _split_top(stmt[stmt.index("VALUES (") + len("VALUES ("):stmt.rindex(");")])
        self.assertEqual(dict(zip(names, vals))["IsRews"], "NULL")

    def test_build_plan_rejects_null_subtree_id_as_input(self):
        """P2-4：NULL 子树引用给 INPUT，且报文说明源快照不完整/未写库。"""
        values = [dict(id="WT-1", cert="NULL")]
        spec = si.SynthesisSpec(site="DEMO", clone_from="综合1")
        with ReadChannels(self._expectations(wtt_values=values, one_wtt=True)):
            result = si.build_plan(spec, DB_OK)
        self.assertFalse(result.ok)
        self.assertEqual(result.code, mw.ImportCode.INPUT)
        self.assertEqual(result.exit_code(), 2)
        self.assertIn("源快照不完整", result.message)
        self.assertIn("未写库", result.message)
        self.assertNotIn("plan_obj", result.data)

    def test_build_plan_rejects_missing_subtree_row_as_precondition(self):
        """P2-4：子树引用非 NULL 但目标行不存在 ⇒ PRECONDITION（exit 7）。"""
        values = [dict(id="WT-1")]
        rule = ("SELECT COUNT(*) FROM dbo.WTTypeCertification WHERE Id=", [["0"]])
        expectations = self._expectations(wtt_values=values, one_wtt=True,
                                          extra_rules=[rule] + _wtt_guard_rules()[1:])
        expectations = [r for r in expectations
                        if r[0] != "SELECT COUNT(*) FROM dbo.WTTypeCertification WHERE Id="]
        expectations.append(rule)
        spec = si.SynthesisSpec(site="DEMO", clone_from="综合1")
        with ReadChannels(expectations):
            result = si.build_plan(spec, DB_OK)
        self.assertFalse(result.ok)
        self.assertEqual(result.code, mw.ImportCode.PRECONDITION)
        self.assertEqual(result.exit_code(), 7)
        self.assertIn("源快照不完整", result.message)
        self.assertIn("WTTypeCertification", result.message)


class TestCfdResultGate(unittest.TestCase):
    """2026-11-16 门禁硬化：CFD 对象存在 ≠ CFD 算完了。

    负向金样 `202608_Test`/WT：16 个 DASCFDObject、每个 CFDResultFiles=0、
    MAX(ExecutionStatus)=0；正向金样生产 `MUPLocalDb` DEMO/WT：16 个对象、每个 9 行、
    ExecutionStatus=2。本类只驱动假探针，不连库、不启动 MUP。
    """

    def setUp(self):
        self.builder = TestBuildPlan()

    def _build(self, probe, **spec_kwargs):
        return self.builder._try_build_plan(probe=probe, **spec_kwargs)

    def test_objects_without_result_files_are_precondition(self):
        res = self._build(_probe_result(complete_count=0, cfd_total=0))
        self.assertFalse(res.ok)
        self.assertEqual(res.code, mw.ImportCode.PRECONDITION)
        self.assertEqual(res.exit_code(), 7)
        self.assertIn("3 个 CFD 对象均无结果文件", res.message)
        self.assertIn("先在 MUP 里算完 CFD", res.message)

    def test_probe_unknown_is_precondition_not_zero(self):
        res = self._build(_probe_result(ok=False,
                                        message="Login failed for user 'x'"))
        self.assertFalse(res.ok)
        self.assertEqual(res.code, mw.ImportCode.PRECONDITION)
        self.assertIn("无法确认 CFD 结果状态", res.message)
        self.assertIn("Login failed", res.message)

    def test_partial_completion_passes_with_note(self):
        res = self._build(_probe_result(complete_count=2, cfd_total=16))
        self.assertTrue(res.ok, res.message)
        self.assertEqual(res.data["plan"]["notes"],
                         ["16 个 CFD 对象中仅 2 个有完整结果族，其余未算完"])

    def test_all_complete_passes_without_note(self):
        res = self._build(_probe_result(complete_count=3, cfd_total=3))
        self.assertTrue(res.ok, res.message)
        self.assertEqual(res.data["plan"]["notes"], [])

    def test_allow_no_cfd_result_escape_hatch_passes_with_note(self):
        res = self._build(_probe_result(complete_count=0, cfd_total=0),
                          allow_no_cfd_result=True)
        self.assertTrue(res.ok, res.message)
        self.assertIn("已显式豁免：工况无完整 CFD 结果", res.data["plan"]["notes"][0])

    def test_allow_no_cfd_result_note_states_the_runtime_consequence(self):
        """豁免仍然放行，但输出必须点名「运行期发送/计算会失败（仅占位用途）」。"""
        res = self._build(_probe_result(complete_count=0, cfd_total=0),
                          allow_no_cfd_result=True)
        self.assertTrue(res.ok, res.message)
        joined = "\n".join(str(n) for n in res.data["plan"]["notes"])
        self.assertIn("已按 --allow-no-cfd-result 豁免", joined)
        self.assertIn("运行期发送/计算将失败（仅占位用途）", joined)

    def test_allow_hatch_does_not_mask_unknown(self):
        """逃生口只跳过「至少一个完整结果」；探针读不到仍 fail-closed。"""
        res = self._build(_probe_result(ok=False, message="sqlcmd 超时"),
                          allow_no_cfd_result=True)
        self.assertFalse(res.ok)
        self.assertEqual(res.code, mw.ImportCode.PRECONDITION)
        self.assertIn("无法确认 CFD 结果状态", res.message)

    def test_probe_wired_with_case_guid(self):
        """证明门禁真的调了探针（而不是被测试替身顺手关掉）。"""
        channels = ReadChannels(self.builder._expectations())
        with channels:
            res = si.build_plan(si.SynthesisSpec(site="DEMO", clone_from="综合1"), DB_OK)
        self.assertTrue(res.ok, res.message)
        self.assertEqual(channels.probe_calls, [(DB_OK, CASE_ID)])

    def test_parser_accepts_allow_no_cfd_result(self):
        args = si._build_parser().parse_args(
            ["--site", "DEMO", "--db", DB_OK, "--allow-no-cfd-result"])
        self.assertTrue(args.allow_no_cfd_result)
        default = si._build_parser().parse_args(["--site", "DEMO", "--db", DB_OK])
        self.assertFalse(default.allow_no_cfd_result)
        self.assertFalse(si.SynthesisSpec(site="DEMO").allow_no_cfd_result)


class TestSynthesisCfdResultExcelWiring(unittest.TestCase):
    """Excel 列 allow-no-cfd-result：schema 声明 + true/false 透传成 CLI flag。"""

    @staticmethod
    def _argv(value):
        row = {"site": "DEMO", "name": "综合豁免", "allow-no-cfd-result": value}
        return eb.build_argv("synthesis", [row], "MUPLocalDb_x_verify", False,
                             None, [], None, None)[0]

    def test_column_declared_as_bool_in_schema(self):
        """2026-11-19：等待列（wait-cfd-*）按「新列只追加在末尾」的约定排在它之后，
        原「必须是最后一列」的位置断言随之失效；列名与 bool 类型才是长期契约，
        改判「仍在 schema 中且类型不变」。"""
        self.assertIn("allow-no-cfd-result", eb.SYNTHESIS_COLUMNS)
        self.assertEqual(eb.SYNTHESIS_COLUMNS["allow-no-cfd-result"]["type"], "bool")

    def test_true_forwards_flag_and_false_or_blank_does_not(self):
        self.assertIn("--allow-no-cfd-result", self._argv(True))
        self.assertNotIn("--allow-no-cfd-result", self._argv(False))
        self.assertNotIn("--allow-no-cfd-result", self._argv(None))


class TestParameterSemanticsGuard(unittest.TestCase):
    """E1/E2（2026-11-18 发送前置核查）：ParallelCore≥1、ComputeIec∈{0,1} 的守卫。

    MUP 把这两列原样消费（TaskRessources.NumberOfCores / getMemoryEstimation），
    写者从克隆源静默继承 0/NULL 会把「未定性值」带进新综合，因此 build_plan 必须
    fail-closed，且写后校验要盯住两列。
    """

    # ---- 纯函数 ----

    def test_parallel_core_zero_is_rejected_with_flag_hint(self):
        res = si._guard_parameter_semantics(
            {"Global_ParallelCore": "0", "Global_ComputeIec": "1"}, "克隆源")
        self.assertIsNotNone(res)
        self.assertEqual(res.code, mw.ImportCode.PRECONDITION)
        self.assertIn("--parallel-core", res.message)
        self.assertIn("未写库", res.message)

    def test_parallel_core_null_or_missing_is_rejected(self):
        for literals in ({"Global_ParallelCore": "NULL", "Global_ComputeIec": "1"},
                         {"Global_ComputeIec": "1"},
                         {"Global_ParallelCore": "", "Global_ComputeIec": "1"}):
            res = si._guard_parameter_semantics(literals, "克隆源")
            self.assertIsNotNone(res, literals)
            self.assertEqual(res.code, mw.ImportCode.PRECONDITION, literals)

    def test_compute_iec_null_is_rejected_with_flag_hint(self):
        res = si._guard_parameter_semantics(
            {"Global_ParallelCore": "4", "Global_ComputeIec": "NULL"}, "克隆源")
        self.assertIsNotNone(res)
        self.assertEqual(res.code, mw.ImportCode.PRECONDITION)
        self.assertIn("--compute-iec", res.message)

    def test_legal_values_pass(self):
        good = {"MatrixDimensions_DirectionMaxValue": "360",
                "MatrixDimensions_DirectionStep": "1"}
        self.assertIsNone(si._guard_parameter_semantics(
            dict(good, Global_ParallelCore="4", Global_ComputeIec="1"), "克隆源"))
        self.assertIsNone(si._guard_parameter_semantics(
            dict(good, Global_ParallelCore="1", Global_ComputeIec="0"), "克隆源"))
        # '4.0' 形态（sqlcmd 数值渲染）按 4 解析，不能误伤
        self.assertIsNone(si._guard_parameter_semantics(
            dict(good, Global_ParallelCore="4.0", Global_ComputeIec="1.0"), "克隆源"))

    # ---- IEC 湍流方法 × 时序综合（2026-12-04，内网第 14 步取证）----
    # 方法=1 的 GUI 语义是「在每一台风机上计算湍流强度的标准偏差」，GUI 自带提示
    # 「必须计算时间序列综合」；内网模板样例值 1 + 默认时序列 0 即失败组合。

    def test_iec_method_point_without_temporal_is_rejected_with_flag_hint(self):
        res = si._guard_parameter_semantics(
            {"Global_ParallelCore": "4", "Global_ComputeIec": "1",
             "IEC_IECTurbulenceMethod": "1",
             "Global_ComputeTemporalSynthesis": "0"}, "克隆源")
        self.assertIsNotNone(res)
        self.assertEqual(res.code, mw.ImportCode.PRECONDITION)
        self.assertIn("IEC_IECTurbulenceMethod=1", res.message)
        self.assertIn("时间序列综合", res.message)
        self.assertIn("--compute-temporal", res.message)
        self.assertIn("未写库", res.message)

    def test_iec_method_point_with_null_or_false_temporal_is_rejected(self):
        for raw in ("NULL", "", "0", "False", "0.0"):
            res = si._guard_parameter_semantics(
                {"Global_ParallelCore": "4", "Global_ComputeIec": "1",
                 "IEC_IECTurbulenceMethod": "1",
                 "Global_ComputeTemporalSynthesis": raw}, "克隆源")
            self.assertIsNotNone(res, raw)
            self.assertEqual(res.code, mw.ImportCode.PRECONDITION, raw)

    def test_iec_method_point_passes_with_temporal_on_or_iec_off(self):
        grid = {"MatrixDimensions_DirectionMaxValue": "360",
                "MatrixDimensions_DirectionStep": "1"}
        # 时序综合打开：每台风机 σ 有来源
        self.assertIsNone(si._guard_parameter_semantics(
            dict(grid, Global_ParallelCore="4", Global_ComputeIec="1",
                 IEC_IECTurbulenceMethod="1",
                 Global_ComputeTemporalSynthesis="1"), "克隆源"))
        # IEC 计算关闭时方法不参与（引擎忽略 IEC 参照），不拦
        self.assertIsNone(si._guard_parameter_semantics(
            dict(grid, Global_ParallelCore="4", Global_ComputeIec="0",
                 IEC_IECTurbulenceMethod="1",
                 Global_ComputeTemporalSynthesis="0"), "克隆源"))

    def test_iec_method_mast_or_null_is_not_gated(self):
        grid = {"MatrixDimensions_DirectionMaxValue": "360",
                "MatrixDimensions_DirectionStep": "1"}
        for raw in ("0", "NULL", ""):
            self.assertIsNone(si._guard_parameter_semantics(
                dict(grid, Global_ParallelCore="4", Global_ComputeIec="1",
                     IEC_IECTurbulenceMethod=raw,
                     Global_ComputeTemporalSynthesis="0"), "克隆源"), raw)

    # ---- Weibull 拟合点数（2026-12-04 内网：0 个拟合点单独即可让综合失败）----

    def test_weibull_points_zero_or_negative_is_rejected(self):
        for raw in ("0", "0.0", "-1"):
            res = si._guard_parameter_semantics(
                {"Global_ParallelCore": "4", "Global_ComputeIec": "1",
                 "Weibull_MethodPoints": raw}, "克隆源")
            self.assertIsNotNone(res, raw)
            self.assertEqual(res.code, mw.ImportCode.PRECONDITION, raw)
            self.assertIn("Weibull_MethodPoints", res.message)
            self.assertIn("--weibull-method-points", res.message)

    def test_weibull_points_null_or_missing_is_inherited(self):
        """NULL/缺列 = 未指定，交给写者继承；不能把「未知」当 0 拦。"""
        grid = {"MatrixDimensions_DirectionMaxValue": "360",
                "MatrixDimensions_DirectionStep": "1"}
        self.assertIsNone(si._guard_parameter_semantics(
            dict(grid, Global_ParallelCore="4", Global_ComputeIec="1",
                 Weibull_MethodPoints="NULL"), "克隆源"))
        self.assertIsNone(si._guard_parameter_semantics(
            dict(grid, Global_ParallelCore="4", Global_ComputeIec="1"), "克隆源"))
        self.assertIsNone(si._guard_parameter_semantics(
            dict(grid, Global_ParallelCore="4", Global_ComputeIec="1",
                 Weibull_MethodPoints="3"), "克隆源"))
        self.assertIsNone(si._guard_parameter_semantics(
            dict(grid, Global_ParallelCore="4", Global_ComputeIec="1",
                 Weibull_MethodPoints="3.0"), "克隆源"))

    # ---- clone 计划级（真实经过守卫，不 mock 掉） ----

    def test_clone_source_zero_parallel_core_fails_closed_without_sql(self):
        row = _mock_parameters_row()
        row[list(si.T_PARAMETERS).index("Global_ParallelCore")] = "0"
        result = TestBuildPlan()._try_build_plan(param_row=row)
        self.assertFalse(result.ok)
        self.assertEqual(result.code, mw.ImportCode.PRECONDITION)
        self.assertIn("--parallel-core", result.message)
        self.assertNotIn("plan_obj", result.data or {})

    def test_clone_source_null_iec_fails_closed(self):
        row = _mock_parameters_row()
        row[list(si.T_PARAMETERS).index("Global_ComputeIec")] = "NULL"
        result = TestBuildPlan()._try_build_plan(param_row=row)
        self.assertFalse(result.ok)
        self.assertEqual(result.code, mw.ImportCode.PRECONDITION)
        self.assertIn("--compute-iec", result.message)
        self.assertNotIn("plan_obj", result.data or {})

    def test_clone_iec_method_point_without_temporal_fails_closed(self):
        """2026-12-04（内网第 14 步取证）：显式 --iec-turbulence-method 1 而克隆源
        时序综合=0（夹具默认全 0.0）⇒ 每台风机 σ 没有来源，写库前拒。"""
        result = TestBuildPlan()._try_build_plan(iec_turbulence_method=1)
        self.assertFalse(result.ok)
        self.assertEqual(result.code, mw.ImportCode.PRECONDITION)
        self.assertIn("IEC_IECTurbulenceMethod=1", result.message)
        self.assertIn("--compute-temporal", result.message)
        self.assertNotIn("plan_obj", result.data or {})

    def test_clone_iec_method_point_with_iec_off_passes(self):
        """IEC 计算关闭时方法不参与（引擎忽略 IEC 参照），不拦。"""
        plan = TestBuildPlan()._build_plan(iec_turbulence_method=1, compute_iec=0)
        p_stmt = [ln for ln in plan.sql.splitlines()
                  if ln.startswith("INSERT INTO dbo.WRAAnalysisParameters ")][0]
        names = _split_top(p_stmt[p_stmt.index("(") + 1:p_stmt.index(") VALUES")])
        vals = _split_top(p_stmt[p_stmt.index("VALUES (") + len("VALUES ("):p_stmt.rindex(");")])
        m = dict(zip(names, vals))
        self.assertEqual(m["IEC_IECTurbulenceMethod"], "1")
        self.assertEqual(m["Global_ComputeIec"], "0")

    def test_clone_source_weibull_points_zero_fails_closed(self):
        """2026-12-04 内网：克隆源 Weibull_MethodPoints=0（0 个拟合点）不得静默继承。"""
        row = _mock_parameters_row()
        row[list(si.T_PARAMETERS).index("Weibull_MethodPoints")] = "0"
        result = TestBuildPlan()._try_build_plan(param_row=row)
        self.assertFalse(result.ok)
        self.assertEqual(result.code, mw.ImportCode.PRECONDITION)
        self.assertIn("Weibull_MethodPoints=0", result.message)
        self.assertIn("--weibull-method-points", result.message)
        self.assertNotIn("plan_obj", result.data or {})

    def test_clone_explicit_parallel_core_rescues_zero_source(self):
        row = _mock_parameters_row()
        row[list(si.T_PARAMETERS).index("Global_ParallelCore")] = "0"
        plan = TestBuildPlan()._build_plan(param_row=row, parallel_core=2)
        p_stmt = [ln for ln in plan.sql.splitlines()
                  if ln.startswith("INSERT INTO dbo.WRAAnalysisParameters ")][0]
        names = _split_top(p_stmt[p_stmt.index("(") + 1:p_stmt.index(") VALUES")])
        vals = _split_top(p_stmt[p_stmt.index("VALUES (") + len("VALUES ("):p_stmt.rindex(");")])
        m = dict(zip(names, vals))
        self.assertEqual(m["Global_ParallelCore"], "2")
        self.assertEqual(plan.overrides["effective_parallel_core"], 2)

    def test_clone_explicit_compute_iec_rescues_null_source(self):
        row = _mock_parameters_row()
        row[list(si.T_PARAMETERS).index("Global_ComputeIec")] = "NULL"
        plan = TestBuildPlan()._build_plan(param_row=row, compute_iec=0)
        p_stmt = [ln for ln in plan.sql.splitlines()
                  if ln.startswith("INSERT INTO dbo.WRAAnalysisParameters ")][0]
        names = _split_top(p_stmt[p_stmt.index("(") + 1:p_stmt.index(") VALUES")])
        vals = _split_top(p_stmt[p_stmt.index("VALUES (") + len("VALUES ("):p_stmt.rindex(");")])
        m = dict(zip(names, vals))
        self.assertEqual(m["Global_ComputeIec"], "0")
        self.assertEqual(plan.overrides["effective_compute_iec"], 0)


class TestVerify(unittest.TestCase):
    def _verify_expectations(self, plan=None, ew_new=None, ew_src=None,
                             param_row=None):
        ew_new = [["1157", EWR_GUID]] if ew_new is None else ew_new
        ew_src = [["1157", EWR_GUID]] if ew_src is None else ew_src
        plan = plan or TestBuildPlan()._build_plan()
        base_curve_count = 1
        curve_rules = []
        paired_tokens = set()
        for new_collection, source_collection in plan.wtt_copy_pairs:
            needle = ("SELECT COUNT(*) FROM dbo.WTTypeCurve WHERE "
                      "WTTypeCurveCollection_Id=N'" + new_collection + "'")
            paired_tokens.add(new_collection)
            paired_tokens.add(source_collection)
            curve_rules.append((needle, [["1"]]))

        def source_curve_count(sql):
            token = sql[sql.rindex("N'") + 2:-2]
            return [[str(base_curve_count) if token in paired_tokens else "0"]]

        # 每个源集合一条通用规则：按 SQL token 返回与对应新集合相同的行数。
        generic = ("SELECT COUNT(*) FROM dbo.WTTypeCurve WHERE "
                   "WTTypeCurveCollection_Id=N'")
        for _new, source in plan.wtt_copy_pairs:
            curve_rules.append((generic, source_curve_count))
        exp = _append_ignore_dir_rules([
            ("COUNT(*) FROM dbo.ComputationObject WHERE Id=",
             [["1", "1", "1", "1", "1", "2", "2", "3", "1", "0", "1", "2"]]),
            ("SELECT COUNT(*) FROM dbo.WROutputs WHERE WRAnalysis_Id=", [["1"]]),
            ("AND WindTurbineType_Id NOT IN (SELECT Id FROM dbo.WRAWTType", [["0"]]),
            ("EXCEPT SELECT Name, Version, WindTurbineTypeId", [["2", "2", "0", "2", "2", "8"]]),
            ("JOIN dbo.CFD cfd", [["3"]]),
            ("ISNULL(SUM(ComputationId),0), COUNT(DISTINCT ComputationId)",
             [["2315", "2"]]),
            ("ISNULL(SUM(ComputationId),0), COUNT(DISTINCT ComputationId)",
             [["2315", "2"]]),
            ("FROM dbo.WRAAnalysisElements s", [["2"]]),
            # G5：克隆源 Element_Id 悬空扫描（新综合自己的元素引用必须都能解析到 dbo.Elements）
            ("NOT EXISTS (SELECT 1 FROM dbo.Elements el", [["0"]]),
            ("FROM dbo.WRAAnalysisClimatologyConfiguration WHERE Id IN (",
             [[plan.climato_config_id, "0", "80.0", "CLIM-1", "EL-1", "5"]]),
            ("JOIN dbo.WRAAnalysisClimatologyConfiguration c",
             [[plan.climato_source_ids[0] if plan.climato_source_ids else SRC_CC,
               "0", "80.0", "CLIM-1", "EL-1", "5"]]),
            ("AND a.ReferenceClimatology_Id=", [["1"]]),
            ("SELECT Climatology_ReferenceAirDensity",
             [param_row if param_row is not None else
              ["1.225", "0.0", "22.5", "0", "0", "0", "0", "0.075", "3", "1",
               "4", "1"]]),
            ("SELECT ExtremeWindReferencePointId, ExtremeWindReference_Id", ew_new),
            ("SELECT ExtremeWindReferencePointId, ExtremeWindReference_Id", ew_src),
            ("AND a.Id<>", [["0"]]),
        ] + curve_rules, getattr(plan, "extreme_wind_ignore_cfd_ids", []))
        return exp

    def test_verify_sql_rejects_computed_wroutputs_shape(self):
        """P3-4：clone/seed 的 counts SQL 必须把 ErrorCode/Date 也锁成 NULL。"""
        clone_plan = TestBuildPlan()._build_plan()
        seed_plan = build_seed_plan()
        seen: list[str] = []

        def spy(db, sql, timeout=600):
            seen.append(sql)
            return [["0"] * 20]

        with mock.patch.object(si, "_rows", side_effect=spy):
            si._verify(DB_OK, clone_plan)
            si._verify_seed(DB_OK, seed_plan)
        count_sql = [s for s in seen if "FROM dbo.WROutputs WHERE WRAnalysis_Id=" in s]
        self.assertEqual(len(count_sql), 4, count_sql)  # 每路 counts + 独立形状断言
        for sql in count_sql:
            self.assertIn("ExecutionStatus=0 AND ErrorCode IS NULL AND Date IS NULL", sql)

    def test_verify_passes_with_cloned_extreme_wind(self):
        plan = TestBuildPlan()._build_plan()
        with mock.patch.object(si, "_rows",
                               side_effect=_fake_rows(self._verify_expectations(plan))):
            result = si._verify(DB_OK, plan)
        self.assertTrue(result.ok, result.message)
        self.assertTrue(result.data["checks"]["extreme_wind_reference"])

    def test_verify_detects_parallel_core_and_compute_iec_drift(self):
        """E1/E2 写后校验：回读值必须等于计划的有效值，任一列漂移即 VERIFY。"""
        plan = TestBuildPlan()._build_plan()
        base = ["1.225", "0.0", "22.5", "0", "0", "0", "0", "0.075", "3", "1",
                "4", "1"]
        for index, drifted_value in ((10, "2"), (11, "0")):
            drifted = list(base)
            drifted[index] = drifted_value
            exp = self._verify_expectations(plan, param_row=drifted)
            with mock.patch.object(si, "_rows", side_effect=_fake_rows(exp)):
                result = si._verify(DB_OK, plan)
            self.assertFalse(result.ok, "列 %d 漂移未被抓住" % index)
            self.assertEqual(result.code, mw.ImportCode.VERIFY)
            self.assertIn("params", result.data["failed"])

    def test_verify_ignore_dirs_requires_exact_set(self):
        """P1-5：按 (WRAAnalysis_Id, CFD_Id) 集合精确比对：缺、多、重复都失败。"""
        def fake_rows(_db, _sql, timeout=600):
            return [["A"], ["B"]]

        with mock.patch.object(si, "_rows", side_effect=fake_rows):
            self.assertTrue(si._verify_ignore_dirs(DB_OK, "N'X'", ["A", "B"]))
            self.assertFalse(si._verify_ignore_dirs(DB_OK, "N'X'", ["A"]))
            self.assertFalse(si._verify_ignore_dirs(DB_OK, "N'X'", ["A", "C"]))
            self.assertFalse(si._verify_ignore_dirs(DB_OK, "N'X'", ["A", "A"]))
            self.assertFalse(si._verify_ignore_dirs(DB_OK, "N'X'", []))

    def test_verify_passes_with_exact_ignored_direction_set(self):
        plan = TestBuildPlan()._build_plan(compute_extreme_wind=1,
                                           extreme_wind_ignore_dirs="22.5,45")
        with mock.patch.object(si, "_rows",
                               side_effect=_fake_rows(self._verify_expectations(plan))):
            result = si._verify(DB_OK, plan)
        self.assertTrue(result.ok, result.message)
        self.assertTrue(result.data["checks"]["extreme_wind_ignored_directions"])

    def test_verify_detects_ignored_directions_drift(self):
        plan = TestBuildPlan()._build_plan(compute_extreme_wind=1,
                                           extreme_wind_ignore_dirs="22.5,45")
        exp = [(needle, [["EXTRA"]] if needle.startswith(
                    "SELECT CFD_Id FROM dbo.WRAAnalysis_ExtremeWindIgnoredDirections")
                else rows)
               for needle, rows in self._verify_expectations(plan)]
        with mock.patch.object(si, "_rows", side_effect=_fake_rows(exp)):
            result = si._verify(DB_OK, plan)
        self.assertFalse(result.ok)
        self.assertEqual(result.code, mw.ImportCode.VERIFY)
        self.assertIn("extreme_wind_ignored_directions", result.data["failed"])

    def test_verify_detects_extreme_wind_drift(self):
        """S-P1-1：EWR 列漂移必须被抓（此前完全不查）。"""
        plan = TestBuildPlan()._build_plan()
        exp = self._verify_expectations(plan, ew_new=[["1157", EWR_GUID]],
                                        ew_src=[["1157", "NULL"]])
        with mock.patch.object(si, "_rows", side_effect=_fake_rows(exp)):
            result = si._verify(DB_OK, plan)
        self.assertFalse(result.ok)
        self.assertIn("extreme_wind_reference", result.data["failed"])

    def test_verify_extreme_wind_cleared_branch(self):
        """P3-F：清空分支要同时断言两列成对 (_Id=NULL, PointId=0)。"""
        plan = TestBuildPlan()._build_plan(clear_ewr=True)
        exp = self._verify_expectations(plan, ew_new=[["0", "NULL"]],
                                        ew_src=[["1157", EWR_GUID]])
        with mock.patch.object(si, "_rows", side_effect=_fake_rows(exp)):
            result = si._verify(DB_OK, plan)
        self.assertTrue(result.ok, result.message)
        self.assertTrue(result.data["checks"]["extreme_wind_reference"])
        self.assertTrue(result.data["checks"]["extreme_wind_reference_point_zeroed"])

    def test_verify_rejects_half_cleared_extreme_wind_shape(self):
        """P3-F 负例：_Id 清空但 PointId 仍是 1157 ⇒ 校验失败（过去这条没人查）。"""
        plan = TestBuildPlan()._build_plan(clear_ewr=True)
        exp = self._verify_expectations(plan, ew_new=[["1157", "NULL"]],
                                        ew_src=[["1157", EWR_GUID]])
        with mock.patch.object(si, "_rows", side_effect=_fake_rows(exp)):
            result = si._verify(DB_OK, plan)
        self.assertFalse(result.ok)
        self.assertIn("extreme_wind_reference_point_zeroed", result.data["failed"])

    def test_verify_cleared_branch_still_checks_the_id_column(self):
        plan = TestBuildPlan()._build_plan(clear_ewr=True)
        exp = self._verify_expectations(plan, ew_new=[["0", EWR_GUID]],
                                        ew_src=[["1157", EWR_GUID]])
        with mock.patch.object(si, "_rows", side_effect=_fake_rows(exp)):
            result = si._verify(DB_OK, plan)
        self.assertFalse(result.ok)
        self.assertIn("extreme_wind_reference", result.data["failed"])

    def test_verify_compares_name_with_the_codepage_safe_literal(self):
        """③：写后校验查 Name 也要用 hex 字面量。

        两头都用 `N'综合2'` 时，GBK 环境里写进去的是乱码、查的也是同一种乱码，
        「错得一致」照样报 [OK]——这正是克隆路径此前静默落乱码却没人抓到的原因
        （--seed 因为写值走 hex、校验走 hex，第一版才当场暴露）。
        """
        plan = TestBuildPlan()._build_plan(name="综合场景 6")
        fake = _fake_rows(self._verify_expectations(plan))
        seen: list[str] = []

        def spy(db, sql, timeout=600):
            seen.append(sql)
            return fake(db, sql)

        with mock.patch.object(si, "_rows", side_effect=spy):
            si._verify(DB_OK, plan)
        joined = "\n".join(seen)
        self.assertIn("Name=" + _hex_lit("综合场景 6"), joined)
        self.assertNotIn("Name=N'综合场景 6'", joined)
        # 校验通道整体也是 ASCII 安全的：读侧乱码 = 与写值同错 = 校验形同虚设
        self.assertTrue(all(s.isascii() for s in seen),
                        "写后校验语句里仍有非 ASCII 字节：%s" % [s for s in seen if not s.isascii()][:1])

    def test_verify_detects_missing_wroutputs(self):
        """P3-1：旧实现只靠 counts 差分无区分力；新校验必须显式抓 WROutputs 形状。"""
        plan = TestBuildPlan()._build_plan()
        exp = self._verify_expectations(plan)
        # 将 counts 中的 WROutputs (倒数第2项) 改为 0
        exp[0] = ("COUNT(*) FROM dbo.ComputationObject WHERE Id=",
                  [["1", "1", "1", "1", "1", "2", "2", "3", "1", "0", "0", "2"]])
        # 旧 counts 形状（10 项）下也必须靠独立的 WROutputs 断言失败。
        old_shape = ("COUNT(*) FROM dbo.ComputationObject WHERE Id=",
                     [["1", "1", "1", "1", "1", "2", "2", "3", "1", "0"]])
        exp.insert(0, old_shape)
        exp[1] = ("COUNT(*) FROM dbo.ComputationObject WHERE Id=",
                  [["1", "1", "1", "1", "1", "2", "2", "3", "1", "0", "1", "2"]])
        exp[2] = ("SELECT COUNT(*) FROM dbo.WROutputs WHERE WRAnalysis_Id=", [["0"]])
        with mock.patch.object(si, "_rows", side_effect=_fake_rows(exp)):
            result = si._verify(DB_OK, plan)
        self.assertFalse(result.ok)
        checks = result.data["checks"]
        self.assertIn("wroutputs_uncomputed", checks)
        self.assertFalse(checks["wroutputs_uncomputed"])

    def test_verify_rejects_computed_wroutputs_shape(self):
        """P3-4：ExecutionStatus=0 但 ErrorCode/Date 非空也不能算未计算初始行。"""
        plan = TestBuildPlan()._build_plan()
        exp = self._verify_expectations(plan)
        exp[1] = ("SELECT COUNT(*) FROM dbo.WROutputs WHERE WRAnalysis_Id=", [["0"]])
        with mock.patch.object(si, "_rows", side_effect=_fake_rows(exp)):
            result = si._verify(DB_OK, plan)
        self.assertFalse(result.ok)
        self.assertIn("wroutputs_uncomputed", result.data["failed"])

    def test_verify_clone_wtt_values_drift_is_detected(self):
        """P2-2：Name/Version/WindTurbineTypeId 与克隆源不等必须被写后校验抓到。"""
        plan = TestBuildPlan()._build_plan()
        exp = self._verify_expectations(plan)
        exp[3] = ("EXCEPT SELECT Name, Version, WindTurbineTypeId", [["2", "2", "1", "2", "2", "8"]])
        with mock.patch.object(si, "_rows", side_effect=_fake_rows(exp)):
            result = si._verify(DB_OK, plan)
        self.assertFalse(result.ok)
        self.assertIn("wt_type_values_match_source", result.data["failed"])

    def test_verify_clone_wtt_subtree_or_curve_mismatch_is_detected(self):
        """P2-5：缺子树 / 曲线行数与源不一致时，clone verify 也必须失败。"""
        plan = TestBuildPlan()._build_plan()
        exp = self._verify_expectations(plan)
        exp[3] = ("EXCEPT SELECT Name, Version, WindTurbineTypeId", [["2", "2", "0", "1", "1", "4"]])
        with mock.patch.object(si, "_rows", side_effect=_fake_rows(exp)):
            result = si._verify(DB_OK, plan)
        self.assertFalse(result.ok)
        self.assertIn("wt_type_snapshot", result.data["failed"])

        exp = self._verify_expectations(plan)
        new_collection = plan.wtt_copy_pairs[0][0]
        needle = ("SELECT COUNT(*) FROM dbo.WTTypeCurve WHERE "
                  "WTTypeCurveCollection_Id=N'" + new_collection + "'")
        exp = [(n, [["0"]] if n == needle else rows) for n, rows in exp]
        with mock.patch.object(si, "_rows", side_effect=_fake_rows(exp)):
            result = si._verify(DB_OK, plan)
        self.assertFalse(result.ok)
        self.assertIn("wt_curve_count_" + new_collection, result.data["failed"])

    def test_verify_detects_external_wttype_reference(self):
        """元素快照若引用外部综合机型行必须报 elements_wt_internal 失败。"""
        plan = TestBuildPlan()._build_plan()
        exp = self._verify_expectations(plan)
        exp[2] = ("AND WindTurbineType_Id NOT IN (SELECT Id FROM dbo.WRAWTType", [["1"]])
        with mock.patch.object(si, "_rows", side_effect=_fake_rows(exp)):
            result = si._verify(DB_OK, plan)
        self.assertFalse(result.ok)
        self.assertIn("elements_wt_internal", result.data["failed"])


    def test_verify_passes_when_no_dangling_element_reference(self):
        """G5 正例：新综合的元素引用都能解析到 dbo.Elements ⇒ 校验通过。"""
        plan = TestBuildPlan()._build_plan()
        with mock.patch.object(si, "_rows",
                               side_effect=_fake_rows(self._verify_expectations(plan))):
            result = si._verify(DB_OK, plan)
        self.assertTrue(result.ok, result.message)
        self.assertTrue(result.data["checks"]["elements_resolve"])

    def test_verify_rejects_dangling_element_reference(self):
        """G5 负例：克隆源 Element_Id 悬空 ⇒ VERIFY 失败（apply_plan 随即自动回滚）。"""
        plan = TestBuildPlan()._build_plan()
        dangling_needle = "NOT EXISTS (SELECT 1 FROM dbo.Elements el"
        exp = [(needle, [["3"]] if needle.startswith(dangling_needle) else rows)
               for needle, rows in self._verify_expectations(plan)]
        with mock.patch.object(si, "_rows", side_effect=_fake_rows(exp)):
            result = si._verify(DB_OK, plan)
        self.assertFalse(result.ok)
        self.assertEqual(result.code, mw.ImportCode.VERIFY)
        self.assertIn("elements_resolve", result.data["failed"])
        self.assertFalse(result.data["checks"]["elements_resolve"])


class TestRunAndApplyGuards(unittest.TestCase):
    @staticmethod
    def _plan():
        return si.WritePlan(
            spec=si.SynthesisSpec(site="DEMO"), db=DB_OK,
            site_id=SITE_ID, site_name="DEMO", case_id=CASE_ID, case_name="WT",
            analysis_id="A", computation_object_id="CO", climato_config_id="CC",
            name="综合9", synthesis_number=9, clone_from_name="综合1",
            clone_from_id=SRC_A, element_count=2, cpm_count=2, cpm_insert_count=2,
            cfd_count=3, temporal=False, clear_extreme_wind_reference=False,
            overrides={"reference_param_wake": {"Wake_AlphaMax": "0.075",
                                                "SpeedReductionModel": "3",
                                                "Weibull_MethodMapping": "1"}},
            sql="APPLY-SQL", rollback_sql="ROLLBACK-SQL")

    def test_run_refuses_prod_db_before_any_query(self):
        with mock.patch.object(si, "_rows") as rows:
            result = si.run(si.SynthesisSpec(site="DEMO"), "MUPLocalDb", apply=True)
            self.assertFalse(result.ok)
            self.assertEqual(result.code, mw.ImportCode.DB_GUARD)
            rows.assert_not_called()

    def test_run_refuses_prod_db_case_insensitive(self):
        with mock.patch.object(si, "_rows") as rows:
            result = si.run(si.SynthesisSpec(site="DEMO"), "muplocaldb", apply=True)
            self.assertFalse(result.ok)
            self.assertEqual(result.code, mw.ImportCode.DB_GUARD)
            rows.assert_not_called()

    def test_run_refuses_non_whitelist(self):
        with mock.patch.object(si, "_rows") as rows:
            result = si.run(si.SynthesisSpec(site="DEMO"), "MUPLocalDb_copy", apply=True)
            self.assertFalse(result.ok)
            self.assertEqual(result.code, mw.ImportCode.DB_GUARD)
            rows.assert_not_called()

    def test_apply_plan_refuses_prod_db_before_write(self):
        with mock.patch.object(mw, "_run_sql") as rs:
            result = si.apply_plan("MUPLocalDb", self._plan())
            self.assertFalse(result.ok)
            self.assertEqual(result.code, mw.ImportCode.DB_GUARD)
            rs.assert_not_called()

    def test_default_out_dir_is_temp_not_cwd(self):
        """S-P3-1：默认产物目录落 %TEMP%，不再落仓库。"""
        plan_builder = TestBuildPlan()
        with ReadChannels(plan_builder._expectations()):
            result = si.run(si.SynthesisSpec(site="DEMO", clone_from="综合1"), DB_OK,
                            apply=False)
        self.assertTrue(result.ok, result.message)
        out_dir = Path(result.data["out_dir"])
        self.assertIn("mup_synthesis_import", out_dir.name)
        self.assertEqual(out_dir.parent, Path(tempfile.gettempdir()))
        self.assertTrue((out_dir / "plan.json").exists())
        self.assertTrue((out_dir / "rollback.sql").exists())

    def test_apply_plan_auto_rolls_back_on_verify_failure(self):
        """S-P2-5：写后校验失败 → 自动执行 rollback.sql 并写回结果。"""
        failed = mw.ImportResult(False, mw.ImportCode.VERIFY, "写后校验不一致",
                                 data={"failed": ["counts"]})
        with mock.patch.object(mw, "_run_sql",
                               side_effect=[(True, "applied", None), (True, "rb-out", None)]) as rs, \
                mock.patch.object(si, "_verify", return_value=failed):
            result = si.apply_plan(DB_OK, self._plan())
        self.assertFalse(result.ok)
        self.assertEqual(result.code, mw.ImportCode.VERIFY)
        self.assertIn("已自动回滚", result.message)
        self.assertTrue(result.data["rollback"]["ok"])
        rs.assert_any_call(DB_OK, "ROLLBACK-SQL")

    def test_apply_plan_rollback_failure_escalates(self):
        failed = mw.ImportResult(False, mw.ImportCode.VERIFY, "写后校验不一致", data={})
        with mock.patch.object(mw, "_run_sql",
                               side_effect=[(True, "applied", None), (False, "", "boom")]), \
                mock.patch.object(si, "_verify", return_value=failed):
            result = si.apply_plan(DB_OK, self._plan())
        self.assertFalse(result.ok)
        self.assertIn("需人工介入", result.message)
        self.assertFalse(result.data["rollback"]["ok"])


class TestSynthesisPreconditions(unittest.TestCase):
    """P4 错误代数对齐：前置依赖缺失（工况/克隆源/CFD结果）必须返回 PRECONDITION (exit 7)。"""

    @staticmethod
    def _schemas():
        """合并后的 sys.columns 读只回一条结果集（表/列/类型 三列）。"""
        return [_schema_batch_rows()]

    def test_missing_case_is_precondition(self):
        with mock.patch.object(si, "_rows", side_effect=self._schemas() + [
            [[SITE_ID, "DEMO"]],  # Sites
            [],                   # Cases 为空
        ]):
            res = si.build_plan(si.SynthesisSpec(site="DEMO"), DB_OK)
        self.assertFalse(res.ok)
        self.assertEqual(res.code, mw.ImportCode.PRECONDITION)
        self.assertEqual(res.exit_code(), 7)
        self.assertIn("没有工况", res.message)

    def test_multiple_cases_without_case_selector_is_precondition(self):
        with mock.patch.object(si, "_rows", side_effect=self._schemas() + [
            [[SITE_ID, "DEMO"]],
            [["C1", "WT1"], ["C2", "WT2"]],  # 多个 Case
        ]):
            res = si.build_plan(si.SynthesisSpec(site="DEMO"), DB_OK)
        self.assertFalse(res.ok)
        self.assertEqual(res.code, mw.ImportCode.PRECONDITION)
        self.assertEqual(res.exit_code(), 7)
        self.assertIn("--case", res.message)

    def test_missing_clone_source_is_precondition(self):
        with mock.patch.object(si, "_rows", side_effect=self._schemas() + [
            [[SITE_ID, "DEMO"]],
            [[CASE_ID, "WT"]],
            [[CFG_ID, "CaseElementConfiguration"]],
            [["2"]],
            [],  # analyses 为空（无既有综合）
        ]):
            res = si.build_plan(si.SynthesisSpec(site="DEMO"), DB_OK)
        self.assertFalse(res.ok)
        self.assertEqual(res.code, mw.ImportCode.PRECONDITION)
        self.assertEqual(res.exit_code(), 7)
        self.assertIn("没有任何既有综合", res.message)

    def test_missing_cfd_results_is_precondition(self):
        with mock.patch.object(si, "_rows", side_effect=self._schemas() + [
            [[SITE_ID, "DEMO"]],
            [[CASE_ID, "WT"]],
            [[CFG_ID, "CaseElementConfiguration"]],
            [["2"]],
            [[SRC_A, "综合1", "1", SRC_CO, "2"]],  # _pick_clone_source analyses
            [["2"]],                                # both count check
            [],                                     # CFD 结果为空！
        ]):
            res = si.build_plan(si.SynthesisSpec(site="DEMO"), DB_OK)
        self.assertFalse(res.ok)
        self.assertEqual(res.code, mw.ImportCode.PRECONDITION)
        self.assertEqual(res.exit_code(), 7)
        self.assertIn("工况没有 CFD 计算结果", res.message)

    def test_unknown_site_remains_input_error(self):
        with mock.patch.object(si, "_rows", side_effect=self._schemas() + [
            [],  # 站点不存在
        ]):
            res = si.build_plan(si.SynthesisSpec(site="NONEXISTENT"), DB_OK)
        self.assertFalse(res.ok)
        self.assertEqual(res.code, mw.ImportCode.INPUT)
        self.assertEqual(res.exit_code(), 2)


class TestSchemaBatchGuard(unittest.TestCase):
    """A2：sys.columns 合批读（一条 IN 查询）后的 fail-closed 分支。

    合批不能削弱原来的列契约：缺列/多列仍 DB_GUARD，行宽异常也不许 IndexError 穿出。
    """

    def test_missing_column_is_db_guard(self):
        dropped = next(iter(si.T_PARAMETERS))
        rows = [r for r in _schema_batch_rows()
                if not (r[0] == "WRAAnalysisParameters" and r[1] == dropped)]
        with mock.patch.object(si, "_rows", return_value=rows):
            res = si.build_plan(si.SynthesisSpec(site="DEMO"), DB_OK)
        self.assertFalse(res.ok)
        self.assertEqual(res.code, mw.ImportCode.DB_GUARD)
        self.assertIn("表 WRAAnalysisParameters 列与期望不一致", res.message)
        self.assertIn(dropped, res.message)

    def test_extra_column_is_db_guard(self):
        rows = _schema_batch_rows() + [["WRAWTType", "__UNEXPECTED__", "nvarchar"]]
        with mock.patch.object(si, "_rows", return_value=rows):
            res = si.build_plan(si.SynthesisSpec(site="DEMO"), DB_OK)
        self.assertFalse(res.ok)
        self.assertEqual(res.code, mw.ImportCode.DB_GUARD)
        self.assertIn("多出=['__UNEXPECTED__']", res.message)

    def test_malformed_row_width_is_db_guard_not_indexerror(self):
        with mock.patch.object(si, "_rows", return_value=[["WRAAnalysis"]]):
            res = si.build_plan(si.SynthesisSpec(site="DEMO"), DB_OK)
        self.assertFalse(res.ok)
        self.assertEqual(res.code, mw.ImportCode.DB_GUARD)
        self.assertIn("无法读取目标库", res.message)
        self.assertIn("行宽", res.message)


class TestSiteNameResolutionHexFamily(unittest.TestCase):
    """批次B 同族：综合的站点按名解析也必须走 hex。

    中文名直写 N'...' 经 sqlcmd 的 GBK stdin 通道会被改写（CP=936 下按名解析
    必查不到；CP=65001 才碰巧成功），见 mw._sql_name_or_id。
    """

    @staticmethod
    def _hex_of(text):
        return "CONVERT(nvarchar(max), 0x%s)" % text.encode("utf-16-le").hex().upper()

    def test_chinese_site_selector_uses_hex_and_no_id_branch(self):
        captured: list[str] = []

        def fake(db, sql):
            captured.append(sql)
            return []

        with mock.patch.object(si, "_rows", side_effect=fake):
            with self.assertRaises(LookupError):
                si._resolve_site(DB_OK, "样例站")
        sites_sql = next(s for s in captured if "FROM dbo.Sites" in s)
        self.assertIn("Name=" + self._hex_of("样例站"), sites_sql)
        self.assertNotIn(" OR Id=", sites_sql)

    def test_guid_selector_keeps_plain_n_literal_shape(self):
        captured: list[str] = []

        def fake(db, sql):
            captured.append(sql)
            return []

        with mock.patch.object(si, "_rows", side_effect=fake):
            with self.assertRaises(LookupError):
                si._resolve_site(DB_OK, "276b9616-655b-4ec5-a52b-539e01519489")
        sites_sql = next(s for s in captured if "FROM dbo.Sites" in s)
        # ASCII（GUID）选择器：N'...' 字面量形状不变
        self.assertIn("Name=N'276b9616-655b-4ec5-a52b-539e01519489'", sites_sql)
        self.assertNotIn("CONVERT(nvarchar", sites_sql)


if __name__ == "__main__":
    unittest.main()
