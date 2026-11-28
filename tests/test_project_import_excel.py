# encoding: utf-8
"""mup_excel_build（Excel 驱动建站薄编排层）契约测试。

全程 mock：接口调用走注入的 runner，探针读通道走注入的 query_rows——
**不连库、不起子进程、不触 GUI/HASP**。
覆盖：schema 校验 / sheet 缺省 / 枚举违例 / 依赖拦截 / 编排顺序 / 生产库拒绝 /
白名单 / dry-run 不写库（argv 无 --apply）/ dry-run 前置缺对象预期化 / 停链语义 /
N 前缀通道修复 / reserved 列拒收 / project 步（P3-3 板块归属裁定：链头建 Projects 行）/
manifest 复合探针 project_output_rows 接线 / 多站点逐步预检拦截（P2-1）/ 跨线拦截
回归（terrain_mounted=0 时 cfd 步前预检真拦，§7 裁定钉死）。
"""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import mup_excel_build as eb

HEADERS = {sheet: list(cols.keys()) for sheet, cols in eb.SHEET_COLUMNS.items()}


def _write_book(sheets: dict) -> Path:
    """sheets: {sheet: [row, ...]}；sheet 未给 = 该 sheet 不出现在 workbook。"""
    import openpyxl

    book = openpyxl.Workbook()
    book.remove(book.active)
    for sheet, rows in sheets.items():
        ws = book.create_sheet(title=sheet)
        ws.append(HEADERS[sheet])
        for row in rows:
            ws.append(row)
    handle = tempfile.NamedTemporaryFile(suffix=".xlsx", delete=False)
    book.save(handle.name)
    return Path(handle.name)


def _fake_rows(count=1):
    calls = []

    def _query_rows(db, sql):
        calls.append(sql)
        return [[str(count)]]
    _query_rows.calls = calls
    return _query_rows


def _ok_runner(calls: list):
    """记录 (script, argv) 的假接口：永远成功（exit 0 + JSON ok）。"""

    def _runner(script, command, work_dir):
        calls.append((script, list(command)))
        return {"exit_code": 0, "ok": True, "message": "dry-run/写入成功（假）",
                "code": "ok", "issues": [], "data": {}}
    return _runner


def _fail_runner_once(fail_sheet: str, calls: list, message="站点不存在：X"):
    """指定 sheet 的接口返回 PRECONDITION 失败，其余成功。"""

    def _runner(script, command, work_dir):
        calls.append((script, list(command)))
        if fail_sheet in script:
            return {"exit_code": 7, "ok": False, "message": message,
                    "code": "precondition", "issues": [], "data": {}}
        return {"exit_code": 0, "ok": True, "message": "ok（假）",
                "code": "ok", "issues": [], "data": {}}
    return _runner


def _rows_by_marker(mapping, default=1):
    """按 SQL 里的表名/判别值给不同计数（与 readiness 契约测试同款），构造「只缺某块」。"""
    def _query_rows(db, sql):
        for needle, value in mapping.items():
            if needle in sql:
                return [[str(value)]]
        return [[str(default)]]
    return _query_rows


SAMPLE_PROJECT = ["PROJ_P3", "private", 39.9042, 116.4074, False]
SAMPLE_SITE = ["样例站", "描述", "WT", "private", 1.0, 2.0, 3.0, "", None]
SAMPLE_TERRAIN = ["样例站", "NASADEM30m", None, None, None, None, None, None, None,
                  None, None, None, None, None, None]
SAMPLE_WEATHER = ["M1", None, "testMESO", None, None, None, 80.0, 39.9, 116.4, 50.0,
                  "private", None, None]
SAMPLE_ELEMENT_MAST = ["mast", "M1", 1.0, 2.0, 80.0, "样例站", None, None, None, None,
                       None, None, None]
SAMPLE_MAPPING = ["样例站", 1.0, 2.0, 3.0, 4.0, None, None, None, None, 125.0, 100.0,
                  "Map1", None, None, None, None]


def _row(sheet: str, **values) -> list:
    """按 sheet 的表头顺序拼一行（None 填充）。

    键名用 Excel 侧的自然写法（park_name / power_value …）：parse_workbook 的
    _norm_header 会把下划线归一成连字符，这里做同一件事，测试才写得出可读的列名。
    """
    row = [None] * len(HEADERS[sheet])
    for key, value in values.items():
        row[HEADERS[sheet].index(key.replace("_", "-"))] = value
    return row


def _make_wtg(directory: Path) -> str:
    """测试用最小 .wtg（真实存在性是校验的硬约束，fixture 必须落一个真文件）。"""
    path = directory / "fixture.wtg"
    path.write_text('<?xml version="1.0" encoding="UTF-8"?>\n'
                    '<WindTurbineGenerator FormatVersion="1.01" Description="WT (6250 kW)" '
                    'ManufacturerName="CRRC" RotorDiameter="220">\n'
                    '  <PerformanceTable AirDensity="1.225">\n'
                    '    <DataTable>\n'
                    '      <DataPoint WindSpeed="3.0" PowerOutput="0.0" '
                    'ThrustCoEfficient="0.82"/>\n'
                    '    </DataTable>\n'
                    '  </PerformanceTable>\n'
                    '</WindTurbineGenerator>\n', encoding="utf-8")
    return str(path)


def _turbine_row(directory: Path):
    return [_make_wtg(directory), "WT1", "Cp0.429"] + [None] * 17


class TestSchemaValidation(unittest.TestCase):
    def test_missing_required_column_value(self):
        path = _write_book({"site": [["", "描述"]]})
        tables, warnings, _ = eb.parse_workbook(path)
        errors, _ = eb.validate_tables(tables, [path.parent], query_rows=None, db=None)
        self.assertTrue(any("必填列「name」为空" in e for e in errors), errors)

    def test_bad_int_and_float(self):
        path = _write_book({"weather": [["M1", None, None, None, None, None,
                                         "abc", 39.9, 116.4, 50.0, "private", None, None]]})
        tables, _, _ = eb.parse_workbook(path)
        errors, _ = eb.validate_tables(tables, [path.parent], query_rows=None, db=None)
        self.assertTrue(any("不是数值" in e for e in errors), errors)

    def test_missing_sheet_treated_as_empty(self):
        """只有 site sheet 的 workbook：其余板块缺省为空 → 校验零错误。"""
        path = _write_book({"site": [SAMPLE_SITE]})
        tables, warnings, _ = eb.parse_workbook(path)
        for sheet in eb.SHEET_ORDER:
            self.assertIn(sheet, tables)
        self.assertEqual(tables["weather"], [])
        errors, _ = eb.validate_tables(tables, [path.parent], query_rows=None, db=None)
        self.assertEqual(errors, [])

    def test_unknown_sheet_and_column_warn(self):
        import openpyxl

        book = openpyxl.Workbook()
        book.remove(book.active)
        ws = book.create_sheet(title="totally_unknown")
        ws.append(["x"])
        ws2 = book.create_sheet(title="site")
        ws2.append(["name", "acces-level"])  # 拼写笔误列
        ws2.append(["站点", "public"])
        handle = tempfile.NamedTemporaryFile(suffix=".xlsx", delete=False)
        book.save(handle.name)
        tables, warnings, _ = eb.parse_workbook(Path(handle.name))
        self.assertEqual(tables["site"][0]["name"], "站点")
        self.assertTrue(any("未知 sheet" in w for w in warnings), warnings)
        self.assertTrue(any("未知列" in w for w in warnings), warnings)

    def test_reserved_column_rejected(self):
        import openpyxl

        book = openpyxl.Workbook()
        book.remove(book.active)
        ws = book.create_sheet(title="site")
        ws.append(["name", "db", "apply"])
        ws.append(["站点", "MUPLocalDb", "true"])
        handle = tempfile.NamedTemporaryFile(suffix=".xlsx", delete=False)
        book.save(handle.name)
        _, warnings, _ = eb.parse_workbook(Path(handle.name))
        self.assertTrue(any("由命令行控制" in w for w in warnings), warnings)
        self.assertNotIn("db", eb.parse_workbook(Path(handle.name))[0]["site"][0])

    def test_empty_workbook_is_error(self):
        path = _write_book({"site": []})
        tables, _, _ = eb.parse_workbook(path)
        errors, _ = eb.validate_tables(tables, [path.parent], query_rows=None, db=None)
        self.assertTrue(any("没有任何数据行" in e for e in errors), errors)


class TestEnumAndRules(unittest.TestCase):
    def test_site_access_level_enum(self):
        row = list(SAMPLE_SITE)
        row[3] = "banana"
        path = _write_book({"site": [row]})
        tables, _, _ = eb.parse_workbook(path)
        errors, _ = eb.validate_tables(tables, [path.parent], query_rows=None, db=None)
        self.assertTrue(any("不在允许集合" in e for e in errors), errors)

    def test_element_kind_enum(self):
        row = list(SAMPLE_ELEMENT_MAST)
        row[0] = "windmill"
        path = _write_book({"site": [SAMPLE_SITE], "element": [row]})
        tables, _, _ = eb.parse_workbook(path)
        errors, _ = eb.validate_tables(tables, [path.parent], query_rows=None, db=None)
        self.assertTrue(any("kind" in e for e in errors), errors)

    def test_result_point_requires_explicit_flag(self):
        row = list(SAMPLE_ELEMENT_MAST)
        row[0] = "result"
        path = _write_book({"site": [SAMPLE_SITE], "element": [row]})
        tables, _, _ = eb.parse_workbook(path)
        errors, _ = eb.validate_tables(tables, [path.parent], query_rows=None, db=None)
        self.assertTrue(any("allow-unverified-result-point=true" in e for e in errors), errors)

    def test_compute_iec_choices(self):
        base = ["样例站", None, None, None, True, None, None, None, None, None, None,
                None, None, None, None, None, None, 2, None, "testMESO", None, None,
                None, None, None]
        path = _write_book({"site": [SAMPLE_SITE], "synthesis": [base]})
        tables, _, _ = eb.parse_workbook(path)
        errors, _ = eb.validate_tables(tables, [path.parent], query_rows=None, db=None)
        self.assertTrue(any("compute-iec" in e for e in errors), errors)

    def test_terrain_stream_xor_tif(self):
        empty = list(SAMPLE_TERRAIN)
        empty[1] = None
        path = _write_book({"site": [SAMPLE_SITE], "terrain": [empty]})
        tables, _, _ = eb.parse_workbook(path)
        errors, _ = eb.validate_tables(tables, [path.parent], query_rows=None, db=None)
        # 2026-11-16 三选一：mount-stream / tif / tiles；一个都不给仍 fail-closed。
        self.assertTrue(any("缺地形来源" in e for e in errors), errors)

    def test_mapping_requires_complete_set(self):
        row = list(SAMPLE_MAPPING)
        row[3] = None  # se-y 缺
        path = _write_book({"site": [SAMPLE_SITE], "mapping": [row]})
        tables, _, _ = eb.parse_workbook(path)
        errors, _ = eb.validate_tables(tables, [path.parent], query_rows=None, db=None)
        self.assertTrue(any("给全一组" in e for e in errors), errors)

    def test_duplicate_names_blocked(self):
        path = _write_book({"site": [SAMPLE_SITE, SAMPLE_SITE]})
        tables, _, _ = eb.parse_workbook(path)
        errors, _ = eb.validate_tables(tables, [path.parent], query_rows=None, db=None)
        self.assertTrue(any("重复" in e for e in errors), errors)

    def test_weather_needs_source(self):
        row = list(SAMPLE_WEATHER)
        row[2] = None  # tim-from 清掉，tim/ti/tisd 全空
        path = _write_book({"weather": [row]})
        tables, _, _ = eb.parse_workbook(path)
        errors, _ = eb.validate_tables(tables, [path.parent], query_rows=None, db=None)
        self.assertTrue(any("至少提供" in e for e in errors), errors)

    def test_synthesis_seed_requires_reference(self):
        row = ["样例站", None, None, None, True, None] + [None] * 19
        path = _write_book({"site": [SAMPLE_SITE], "synthesis": [row]})
        tables, _, _ = eb.parse_workbook(path)
        errors, _ = eb.validate_tables(tables, [path.parent], query_rows=None, db=None)
        self.assertTrue(any("reference-climatology" in e for e in errors), errors)


class TestDependencyBlocking(unittest.TestCase):
    def test_site_reference_missing_and_probe_missing(self):
        """site 列引用名不在 site sheet 且探针 missing → 依赖拦截。"""
        row = list(SAMPLE_ELEMENT_MAST)
        row[5] = "不存在的站"
        path = _write_book({"site": [SAMPLE_SITE], "element": [row]})
        tables, _, _ = eb.parse_workbook(path)
        errors, warnings = eb.validate_tables(tables, [path.parent],
                                              query_rows=_fake_rows(0), db="X_verify")
        self.assertTrue(any("依赖拦截" in e for e in errors), errors)

    def test_site_reference_preexisting_in_db_passes(self):
        row = list(SAMPLE_ELEMENT_MAST)
        row[5] = "库内已有站"
        path = _write_book({"element": [row]})
        tables, _, _ = eb.parse_workbook(path)
        errors, warnings = eb.validate_tables(tables, [path.parent],
                                              query_rows=_fake_rows(3), db="X_verify")
        self.assertEqual([e for e in errors if "依赖拦截" in e], [])

    def test_site_reference_unknown_probe_warns_only(self):
        def _raise(db, sql):
            raise RuntimeError("sqlcmd not found")
        row = list(SAMPLE_ELEMENT_MAST)
        row[5] = "某站"
        path = _write_book({"element": [row]})
        tables, _, _ = eb.parse_workbook(path)
        errors, warnings = eb.validate_tables(tables, [path.parent],
                                              query_rows=_raise, db="X_verify")
        self.assertEqual(errors, [])
        self.assertTrue(any("无法判定" in w for w in warnings), warnings)


class TestProjectSectionP3R3(unittest.TestCase):
    """P3-3 板块归属裁定：project 步串最前（建 dbo.Projects 行），manifest 复合探针接线。"""

    def test_project_step_is_chain_head_with_import_argv(self):
        calls = []
        path = _write_book({"project": [SAMPLE_PROJECT]})
        report = eb.run_chain(path, "MUPLocalDb_x_verify", apply=False,
                              out_dir=Path(tempfile.mkdtemp()),
                              query_rows=_fake_rows(1), runner=_ok_runner(calls))
        self.assertTrue(report["ok"], report["stopped"])
        self.assertEqual([script for script, _ in calls], ["mup_project_import.py"])
        script, argv = calls[0]
        self.assertIn("--name", argv)
        self.assertEqual(argv[argv.index("--name") + 1], "PROJ_P3")
        self.assertEqual(argv[argv.index("--access-level") + 1], "private")
        self.assertEqual(argv[argv.index("--latitude") + 1], "39.9042")
        self.assertEqual(argv[argv.index("--longitude") + 1], "116.4074")
        self.assertNotIn("--apply", argv)
        self.assertNotIn("--danger-write-prod", argv)
        self.assertEqual(report["steps"][0]["sheet"], "project")

    def test_project_precedes_site_step(self):
        calls = []
        path = _write_book({"project": [SAMPLE_PROJECT], "site": [SAMPLE_SITE]})
        report = eb.run_chain(path, "MUPLocalDb_x_verify", apply=False,
                              out_dir=Path(tempfile.mkdtemp()),
                              query_rows=_fake_rows(1), runner=_ok_runner(calls))
        self.assertTrue(report["ok"], report["stopped"])
        self.assertEqual([script for script, _ in calls],
                         ["mup_project_import.py", "mup_site_import.py"])

    def test_project_lat_lon_out_of_range_is_input_error(self):
        row = list(SAMPLE_PROJECT)
        row[2] = 95.0
        path = _write_book({"project": [row]})
        tables, _, _ = eb.parse_workbook(path)
        errors, _ = eb.validate_tables(tables, [path.parent])
        self.assertTrue(any("latitude 超出" in e for e in errors), errors)

    def test_project_duplicate_name_blocked(self):
        path = _write_book({"project": [SAMPLE_PROJECT, SAMPLE_PROJECT]})
        tables, _, _ = eb.parse_workbook(path)
        errors, _ = eb.validate_tables(tables, [path.parent])
        self.assertTrue(any("重复" in e for e in errors), errors)

    def test_manifest_output_probe_is_composite_of_two_writers(self):
        """裁定落地形状：project.outputProbe=project_output_rows（复合），成员
        project_rows（owner=project，mup_project_import）+ site_case_rows
        （owner=project，mup_site_import）各归其主。"""
        manifest = json.loads(eb.MANIFEST_PATH.read_text(encoding="utf-8"))
        self.assertEqual(manifest["sections"]["project"]["outputProbe"],
                         "project_output_rows")
        members = eb.sr.COMPOSITE_PROBES["project_output_rows"]
        self.assertEqual(members, ["project_rows", "site_case_rows"])
        spec = eb.sr.PROBES["project_rows"]
        self.assertEqual(spec["owner"], "project")
        self.assertEqual(spec["scope"], "global")
        self.assertFalse(spec["gui_only"])
        self.assertTrue(spec["soft"], "缺行非阻断：生产金样 0 Projects 全链可跑 → advisory")
        self.assertIn("dbo.Projects", spec["sql"])
        self.assertIn("mup_project_import", spec["boundary"])

    def test_missing_project_rows_is_advisory_not_blocking(self):
        """裁定核心语义：全新库无 Projects 行不误拦依赖 project 板块的后续板块
        （生产金样 2 Sites + 2 Cases + 0 Projects 全链可跑）。"""
        manifest = json.loads(eb.MANIFEST_PATH.read_text(encoding="utf-8"))
        titles = {key: spec.get("title", key) for key, spec in manifest["sections"].items()}
        blocking, advisories = eb.sr.preflight_sections(
            manifest, ["weather"], "MUPLocalDb_x_verify", "样例站",
            _rows_by_marker({"dbo.Projects": 0}), titles=titles)
        self.assertEqual(blocking, [], "Projects 缺行是 soft 判据，不许拦 weather")
        self.assertIn("project_rows", {item["probe"] for item in advisories})

    def test_sample_workbook_carries_project_sheet(self):
        """样例 Excel 的 project sheet（一行 ASCII 工程名）是裁定落地的交付物。"""
        import openpyxl
        sample = Path(eb.BASE_DIR) / "samples" / "excel_build_sample.xlsx"
        book = openpyxl.load_workbook(sample, read_only=True, data_only=True)
        try:
            self.assertEqual(book.sheetnames[0], "project")
            rows = [list(r) for r in book["project"].iter_rows(values_only=True)
                    if r is not None and any(v is not None for v in r)]
        finally:
            book.close()
        self.assertEqual(rows[0][:5],
                         ["name", "access-level", "latitude", "longitude", "replace"])
        self.assertEqual(rows[1][0], "PROJ_P3")


class TestStepPreflightFailClosed(unittest.TestCase):
    """apply 步前预检的 fail-closed 面：多站点 unknown 真放行（P2-1）与跨线拦截回归。"""

    def test_multi_site_cfd_with_ambiguous_sites_blocked(self):
        """P2-1：双站工作簿、cfd 行 site 不唯一 → 逐站点预检（旧实现坍缩成 None，
        全 site 探针 unknown→advisory→cfd 被真放行）。元素缺块 → 每个站点都拦。"""
        calls = []
        site_a = list(SAMPLE_SITE)
        site_b = list(SAMPLE_SITE)
        site_b[0] = "样例站B"
        cfd_a = dict(zip(HEADERS["cfd"], ["样例站"] + [None] * 25))
        cfd_b = dict(zip(HEADERS["cfd"], ["样例站B"] + [None] * 25))
        path = _write_book({"site": [site_a, site_b],
                            "cfd": [list(cfd_a.values()), list(cfd_b.values())]})
        report = eb.run_chain(path, "MUPLocalDb_x_verify", apply=True,
                              out_dir=Path(tempfile.mkdtemp()),
                              query_rows=_rows_by_marker({"dbo.Elements": 0}),
                              runner=_ok_runner(calls))
        self.assertFalse(report["ok"])
        self.assertIn("cfd", report["stopped"])
        self.assertNotIn("mup_cfd_import.py", [script for script, _ in calls])
        cfd_step = next(s for s in report["steps"] if s["sheet"] == "cfd")
        self.assertEqual(cfd_step["status"], "failed")
        self.assertIn("readyProbe blocking", cfd_step["reason"])

    def test_cfd_blocked_when_terrain_mount_missing_real_manifest(self):
        """跨线拦截回归（钉死 §7 裁定：步级单键预检拦 owner 降级）：真 chain_manifest
        + terrain_mounted=0（三行形缺）+ apply → cfd 步前预检 blocking，
        mup_cfd_import.py 不被调用。"""
        calls = []
        cfd_row = dict(zip(HEADERS["cfd"], ["DEMO"] + [None] * 25))
        path = _write_book({"cfd": [list(cfd_row.values())]})
        report = eb.run_chain(path, "MUPLocalDb_x_verify", apply=True,
                              out_dir=Path(tempfile.mkdtemp()),
                              query_rows=_rows_by_marker({"MTDSiteOrographyData": 0}),
                              runner=_ok_runner(calls))
        self.assertFalse(report["ok"])
        self.assertIn("cfd", report["stopped"])
        self.assertNotIn("mup_cfd_import.py", [script for script, _ in calls])
        cfd_step = next(s for s in report["steps"] if s["sheet"] == "cfd")
        self.assertIn("terrain_mounted", cfd_step["reason"])
        self.assertIn("mup_terrain_import --mount-stream", cfd_step["reason"])
        # 2026-11-19（顺序依赖波 T3）后 terrain 板块的 outputProbe 也是 terrain_mounted
        # （原为全局目录表口径 terrain_geodata_rows）⇒ 同一个缺块从两条线报出来：
        # ① cfd 的 dependsOn=terrain 查地形板块产物；② cfd 自己的 readyProbe 成员。
        # reason 取第一条（dependsOn 那条），两条都在 probes.ready 里逐条报全。
        ready_messages = " ".join(cfd_step["probes"]["ready"])
        self.assertIn("拒绝起跑", ready_messages)

    def test_cfd_allowed_when_terrain_mount_ready(self):
        """正向对照：三行形在库（terrain_mounted ready）→ cfd 步不被预检误拦。"""
        calls = []
        cfd_row = dict(zip(HEADERS["cfd"], ["DEMO"] + [None] * 25))
        path = _write_book({"cfd": [list(cfd_row.values())]})
        report = eb.run_chain(path, "MUPLocalDb_x_verify", apply=True,
                              out_dir=Path(tempfile.mkdtemp()),
                              query_rows=_rows_by_marker({}),  # 全 ready
                              runner=_ok_runner(calls))
        self.assertTrue(report["ok"], report["stopped"])
        self.assertIn("mup_cfd_import.py", [script for script, _ in calls])


class TestOutputProbePerSite(unittest.TestCase):
    """G1（2026-11-06 批次A）：写后探针逐站点核验——多站点不再坍缩 None→unknown→静默 ok。

    读通道按 SQL 文本路由：假库只在探针 SQL 携带**正确编码**（hex）的站点字面量时才回行，
    与 readiness/element 测试同款防倒退法——若实现退回「传 None/乱码名」，要么全 unknown
    要么查询落空，测试即红。全程 mock：runner 注入、query_rows 注入，不连库。
    """

    def _routed_rows(self, routes):
        def _query_rows(db, sql):
            for needle, rows in routes:
                if needle in sql:
                    return rows
            return [["1"]]
        return _query_rows

    def _hex_needle(self, site: str) -> str:
        # 以收尾 `)` 锚定完整 hex 串：「样例站B」的 hex 含「样例站」的 hex 作前缀，
        # 不锚定会把 B 站的探针 SQL 误路由到 A 站的计数。
        return "0x" + site.encode("utf-16-le").hex().upper() + ")"

    def _two_site_book(self) -> Path:
        site_b = list(SAMPLE_SITE)
        site_b[0] = "样例站B"
        return _write_book({"site": [SAMPLE_SITE, site_b]})

    def test_multi_site_post_write_probe_runs_each_site(self):
        """双站点：写后探针对两个 site 各核验一遍（probes.output 带 site 归属），齐备→ok。"""
        calls = []
        path = self._two_site_book()
        rows_fn = self._routed_rows([
            ("FROM dbo.Projects", [["1"]]),
            (self._hex_needle("样例站"), [["1"]]),
            (self._hex_needle("样例站B"), [["1"]]),
        ])
        report = eb.run_chain(path, "MUPLocalDb_x_verify", apply=True,
                              out_dir=Path(tempfile.mkdtemp()),
                              query_rows=rows_fn, runner=_ok_runner(calls))
        self.assertTrue(report["ok"], report["stopped"])
        site_step = next(s for s in report["steps"] if s["sheet"] == "site")
        self.assertEqual(site_step["status"], "ok")
        outputs = site_step["probes"]["output"]
        self.assertEqual(sorted(o["site"] for o in outputs), ["样例站", "样例站B"])
        self.assertTrue(all(o["status"] == "ready" and o["count"] == 1
                            for o in outputs), outputs)

    def test_multi_site_post_write_probe_missing_fails_step(self):
        """双站点：B 站探针 missing → site 步 failed（不再被 unknown→ok 吞掉），停链。"""
        calls = []
        path = self._two_site_book()
        rows_fn = self._routed_rows([
            ("FROM dbo.Projects", [["1"]]),
            (self._hex_needle("样例站"), [["1"]]),
            (self._hex_needle("样例站B"), [["0"]]),
        ])
        report = eb.run_chain(path, "MUPLocalDb_x_verify", apply=True,
                              out_dir=Path(tempfile.mkdtemp()),
                              query_rows=rows_fn, runner=_ok_runner(calls))
        self.assertFalse(report["ok"])
        self.assertIn("site", report["stopped"])
        site_step = next(s for s in report["steps"] if s["sheet"] == "site")
        self.assertEqual(site_step["status"], "failed")
        self.assertIn("写后探针 missing", site_step["reason"])
        self.assertIn("[样例站B]", site_step["reason"])

    def test_multi_site_post_write_unknown_recorded_in_reason(self):
        """双站点：B 站探针读通道异常（unknown）→ 不硬拦但 reason 如实记录，不静默 ok。"""
        calls = []
        path = self._two_site_book()
        rows_fn = self._routed_rows([
            ("FROM dbo.Projects", [["1"]]),
            (self._hex_needle("样例站"), [["1"]]),
            (self._hex_needle("样例站B"), [["not-a-number"]]),
        ])
        report = eb.run_chain(path, "MUPLocalDb_x_verify", apply=True,
                              out_dir=Path(tempfile.mkdtemp()),
                              query_rows=rows_fn, runner=_ok_runner(calls))
        self.assertTrue(report["ok"], report["stopped"])
        site_step = next(s for s in report["steps"] if s["sheet"] == "site")
        self.assertEqual(site_step["status"], "ok")
        self.assertIn("写后探针 unknown", site_step["reason"])
        self.assertIn("[样例站B]", site_step["reason"])

    def test_single_site_post_write_probe_uses_default_site(self):
        """单站点不回归：写后探针仍按 default_site 跑一次，齐备→ok 且 probes 带 site。"""
        calls = []
        path = _write_book({"site": [SAMPLE_SITE]})
        rows_fn = self._routed_rows([
            ("FROM dbo.Projects", [["1"]]),
            (self._hex_needle("样例站"), [["1"]]),
        ])
        report = eb.run_chain(path, "MUPLocalDb_x_verify", apply=True,
                              out_dir=Path(tempfile.mkdtemp()),
                              query_rows=rows_fn, runner=_ok_runner(calls))
        self.assertTrue(report["ok"], report["stopped"])
        site_step = next(s for s in report["steps"] if s["sheet"] == "site")
        self.assertEqual(site_step["status"], "ok")
        outputs = site_step["probes"]["output"]
        self.assertEqual(len(outputs), 1)
        self.assertEqual(outputs[0]["site"], "样例站")
        self.assertEqual(outputs[0]["status"], "ready")

    def test_global_probe_runs_once_not_per_site(self):
        """global 作用域探针（project_rows）与站点无关：写后仍只跑一次，不逐站点重复。"""
        calls = []
        path = _write_book({"project": [SAMPLE_PROJECT]})
        seen = []

        def _rows(db, sql):
            seen.append(sql)
            return [["1"]]
        report = eb.run_chain(path, "MUPLocalDb_x_verify", apply=True,
                              out_dir=Path(tempfile.mkdtemp()),
                              query_rows=_rows, runner=_ok_runner(calls))
        self.assertTrue(report["ok"], report["stopped"])
        projects_sql = [s for s in seen if "FROM dbo.Projects" in s]
        self.assertEqual(len(projects_sql), 1)  # project 板块 readyProbe=none：只有写后探针查它
        project_step = next(s for s in report["steps"] if s["sheet"] == "project")
        self.assertEqual(project_step["status"], "ok")


class TestOrchestration(unittest.TestCase):
    def test_chain_order_and_argv(self):
        """六板块全有数据：调用序 site→terrain→weather→turbine→element→mapping，
        且每条 argv 带 --db 与 --json、无 --apply。"""
        calls = []
        with tempfile.TemporaryDirectory() as tmp:
            turbine = _turbine_row(Path(tmp))
            path = _write_book({"site": [SAMPLE_SITE], "terrain": [SAMPLE_TERRAIN],
                                "weather": [SAMPLE_WEATHER], "turbine": [turbine],
                                "element": [SAMPLE_ELEMENT_MAST],
                                "mapping": [SAMPLE_MAPPING]})
            report = eb.run_chain(path, "MUPLocalDb_x_verify", apply=False,
                                  out_dir=Path(tempfile.mkdtemp()),
                                  query_rows=_fake_rows(1), runner=_ok_runner(calls))
        self.assertTrue(report["ok"], report)
        order = [script for script, _ in calls]
        self.assertEqual(order, ["mup_site_import.py", "mup_terrain_import.py",
                                 "mup_weather_import.py", "mup_turbine_import.py",
                                 "mup_element_import.py", "mup_mapping_import.py"])
        for script, argv in calls:
            self.assertIn("--db", argv)
            self.assertNotIn("--apply", argv)
            self.assertIn("--json", argv)
            self.assertNotIn("--danger-write-prod", argv)
        status = {s["sheet"]: s["status"] for s in report["steps"]}
        self.assertEqual(status["cfd"], "skipped")
        self.assertEqual(status["synthesis"], "skipped")

    def test_apply_failure_stops_chain(self):
        """apply 模式下 weather 失败 → element/mapping 不被调用，报告 stopped。"""
        calls = []
        with tempfile.TemporaryDirectory() as tmp:
            turbine = _turbine_row(Path(tmp))
            path = _write_book({"site": [SAMPLE_SITE], "terrain": [SAMPLE_TERRAIN],
                                "weather": [SAMPLE_WEATHER], "turbine": [turbine]})
            report = eb.run_chain(path, "MUPLocalDb_x_verify", apply=True,
                                  out_dir=Path(tempfile.mkdtemp()),
                                  query_rows=_fake_rows(1),
                                  runner=_fail_runner_once("weather", calls))
        order = [script for script, _ in calls]
        self.assertIn("mup_weather_import.py", order)
        self.assertNotIn("mup_turbine_import.py", order)
        self.assertFalse(report["ok"])
        self.assertIn("weather", report["stopped"])

    def test_dry_run_dependency_failure_is_expected(self):
        """dry-run：terrain 解析不到 site（apply 时由 site sheet 创建）→
        expected-dry-run，整体仍 ok，且后续步骤继续跑完。"""
        calls = []
        path = _write_book({"site": [SAMPLE_SITE], "terrain": [SAMPLE_TERRAIN],
                            "weather": [SAMPLE_WEATHER], "element": [SAMPLE_ELEMENT_MAST]})
        report = eb.run_chain(path, "MUPLocalDb_x_verify", apply=False,
                              out_dir=Path(tempfile.mkdtemp()),
                              query_rows=_fake_rows(1),
                              runner=_fail_runner_once("terrain", calls))
        self.assertTrue(report["ok"], report["stopped"])
        status = {s["sheet"]: s["status"] for s in report["steps"]}
        self.assertEqual(status["terrain"], "expected-dry-run")
        self.assertEqual(status["weather"], "ok")
        self.assertEqual(status["element"], "ok")

    def test_dry_run_genuine_failure_reported(self):
        """dry-run：失败与前置缺对象无关（退出码 3）→ 真失败，整体不 ok。"""
        def _runner(script, command, work_dir):
            return {"exit_code": 3, "ok": False, "message": "C# 宿主执行失败",
                    "code": "compute_failed", "issues": [], "data": {}}
        path = _write_book({"site": [SAMPLE_SITE], "weather": [SAMPLE_WEATHER]})
        report = eb.run_chain(path, "MUPLocalDb_x_verify", apply=False,
                              out_dir=Path(tempfile.mkdtemp()),
                              query_rows=_fake_rows(1), runner=_runner)
        self.assertFalse(report["ok"])
        status = {s["sheet"]: s["status"] for s in report["steps"]}
        self.assertEqual(status["weather"], "failed")

    def test_element_grouping_by_call_params(self):
        """同参数的 mast/turbine 合并一次调用；result（带旗标）另起一次。"""
        calls = []
        mast = list(SAMPLE_ELEMENT_MAST)
        turbine = list(SAMPLE_ELEMENT_MAST)
        turbine[0], turbine[1] = "turbine", "T01"
        result = list(SAMPLE_ELEMENT_MAST)
        result[0], result[1], result[12] = "result", "R01", True
        path = _write_book({"site": [SAMPLE_SITE], "element": [mast, turbine, result]})
        report = eb.run_chain(path, "MUPLocalDb_x_verify", apply=False,
                              out_dir=Path(tempfile.mkdtemp()),
                              query_rows=_fake_rows(1), runner=_ok_runner(calls))
        self.assertTrue(report["ok"])
        element_calls = [argv for script, argv in calls
                         if script == "mup_element_import.py"]
        self.assertEqual(len(element_calls), 2)
        self.assertEqual(element_calls[0].count("--mast"), 1)
        self.assertEqual(element_calls[0].count("--turbine"), 1)
        self.assertEqual(element_calls[1].count("--result"), 1)
        self.assertIn("--allow-unverified-result-point", element_calls[1])
        self.assertNotIn("--allow-unverified-result-point", element_calls[0])

    def test_weather_tim_from_defaults_source_db_to_target(self):
        """--tim-from 未给 source-db 时缺省=目标副本库（不读生产库）。"""
        calls = []
        path = _write_book({"weather": [SAMPLE_WEATHER]})
        eb.run_chain(path, "MUPLocalDb_x_verify", apply=False,
                     out_dir=Path(tempfile.mkdtemp()),
                     query_rows=_fake_rows(1), runner=_ok_runner(calls))
        argv = calls[0][1]
        self.assertIn("--tim-from", argv)
        self.assertIn("MUPLocalDb_x_verify", argv[argv.index("--source-db") + 1])

    def test_cfd_set_column_splits_pairs(self):
        calls = []
        row = dict(zip(HEADERS["cfd"],
                       ["样例站", None, "0,22.5", None, 2] + [None] * 11 +
                       ["kl_nfirst=10;kl_ratiomax=100"] + [None] * 8))
        row["_row"] = 2
        self.assertEqual(row["set"], "kl_nfirst=10;kl_ratiomax=100")
        path = _write_book({"site": [SAMPLE_SITE], "cfd": [list(row.values())[:-1]]})
        eb.run_chain(path, "MUPLocalDb_x_verify", apply=False,
                     out_dir=Path(tempfile.mkdtemp()),
                     query_rows=_fake_rows(1), runner=_ok_runner(calls))
        argv = [argv for script, argv in calls if script == "mup_cfd_import.py"][0]
        self.assertEqual(argv.count("--set"), 2)
        self.assertIn("kl_nfirst=10", argv)
        self.assertIn("kl_ratiomax=100", argv)


class TestGuards(unittest.TestCase):
    def test_prod_db_hard_rejected_even_dry_run(self):
        for apply in (False, True):
            calls = []
            report = eb.run_chain.__globals__  # noqa: F841 - 占位防误删
            exit_code = eb.main(["--excel", "whatever.xlsx",
                                 "--db", "MUPLocalDb", "--apply"] if apply else
                                ["--excel", "whatever.xlsx", "--db", "muplocaldb"])
            self.assertEqual(exit_code, eb.EXIT_INPUT, apply)

    def test_apply_whitelist_suffix_required(self):
        exit_code = eb.main(["--excel", "whatever.xlsx",
                             "--db", "MUPLocalDb_notwhitelisted", "--apply"])
        self.assertEqual(exit_code, eb.EXIT_INPUT)

    def test_missing_excel(self):
        exit_code = eb.main(["--excel", "Z:/no/such/file.xlsx",
                             "--db", "MUPLocalDb_x_verify"])
        self.assertEqual(exit_code, eb.EXIT_INPUT)

    def test_argv_builder_never_emits_danger_flag(self):
        """全部 argv 组装器对任何行组合都不可能产出 --danger-write-prod。"""
        with tempfile.TemporaryDirectory() as tmp:
            rows_by_sheet = {
                "project": [dict(zip(HEADERS["project"], SAMPLE_PROJECT))],
                "site": [dict(zip(HEADERS["site"], SAMPLE_SITE))],
                "terrain": [dict(zip(HEADERS["terrain"], SAMPLE_TERRAIN))],
                "weather": [dict(zip(HEADERS["weather"], SAMPLE_WEATHER))],
                "turbine": [dict(zip(HEADERS["turbine"], _turbine_row(Path(tmp))))],
                "element": [dict(zip(HEADERS["element"], SAMPLE_ELEMENT_MAST))],
                "mapping": [dict(zip(HEADERS["mapping"], SAMPLE_MAPPING))],
            }
            for sheet, rows in rows_by_sheet.items():
                for row in rows:
                    row["_row"] = 2
                argv_sets = eb.build_argv(sheet, rows, "MUPLocalDb_x_verify", True,
                                          "样例站", [Path(".")], None, None)
                for argv in argv_sets:
                    self.assertNotIn("--danger-write-prod", argv)
                    self.assertNotIn("--db", argv)  # --db 由 run_chain 统一追加
                    self.assertNotIn("--apply", argv)


class TestCurtailmentSection(unittest.TestCase):
    """2026-11-10：curtailment sheet（限功率）接进 Excel 编排器。

    一行=一条规则，但接口吃的是**一个 JSON 文件**（--curtailment-json），所以转译是
    「按 analysis 分组 → 每组一份临时 JSON → 一次调用」。全程 mock：runner 是注入的假
    接口（读到临时 JSON 就存档），query_rows 是注入的假读通道——**不连库、不起子进程、
    不触 GUI/HASP**。
    """

    def _fake(self, calls: list, fail: bool = False):
        """假接口：记 argv；--curtailment-json 指到的临时 JSON 当场读出来（步内文件还在）。

        真接口会在 --out-dir 落 rollback.sql；这里同样落一份，免得 apply 步平白多出
        「写了库却没有撤销面」的 gap（那条 gap 的语义与本测试无关）。
        """
        def _runner(script, command, work_dir):
            argv = list(command)
            record = {"script": script, "argv": argv, "work_dir": Path(work_dir)}
            if "--curtailment-json" in argv:
                json_path = Path(argv[argv.index("--curtailment-json") + 1])
                record["json_path"] = json_path
                record["payload"] = json.loads(json_path.read_text(encoding="utf-8"))
            calls.append(record)
            Path(work_dir).mkdir(parents=True, exist_ok=True)
            (Path(work_dir) / "rollback.sql").write_text(
                "SET NOCOUNT ON;\n-- stub rollback\n", encoding="utf-8")
            if fail and "--curtailment-json" in argv:
                return {"exit_code": 3, "ok": False, "message": "写后校验失败（桩）",
                        "code": "verify", "issues": [], "data": {}}
            return {"exit_code": 0, "ok": True, "message": "写入并校验通过（桩）",
                    "code": "ok", "issues": [], "data": {}}
        return _runner

    @staticmethod
    def _curtailment_calls(calls: list) -> list:
        return [call for call in calls if call["script"] == "mup_turbine_import.py"]

    @staticmethod
    def _enabled_synthesis(name: str) -> list:
        """P0-1：这些测试只核 JSON/argv，补一行已启用计算开关的目标综合。"""
        return [_row("synthesis", name=name, seed=True,
                    reference_climatology="M1", compute_curtailment=True)]

    @staticmethod
    def _enabled_syntheses(*names: str) -> list:
        rows: list = []
        for name in names:
            rows.extend(TestCurtailmentSection._enabled_synthesis(name))
        return rows

    def test_same_analysis_rows_merge_into_one_json_and_one_call(self):
        calls: list = []
        rows = [
            _row("curtailment", analysis="综合1", name="风速15以上限功率1000",
                 priority=1, type="wind", mode="power_limit", power_value=1000.0,
                 logic="none", datasense="wind_speed", operator="greater_than",
                 value_min=15.0),
            _row("curtailment", analysis="综合1", name="低风速停机", mode="shutdown",
                 datasense="wind_speed", operator="less_than", value_min=3.0),
        ]
        path = _write_book({"site": [SAMPLE_SITE], "curtailment": rows, "synthesis": self._enabled_synthesis("综合1")})
        report = eb.run_chain(path, "MUPLocalDb_x_verify", apply=True,
                              out_dir=Path(tempfile.mkdtemp()),
                              query_rows=_fake_rows(1),
                              runner=self._fake(calls))
        self.assertTrue(report["ok"], report["stopped"] or report["errors"])
        curtailment_calls = self._curtailment_calls(calls)
        self.assertEqual(len(curtailment_calls), 1, "同一 analysis 的多行只该有一次调用")
        payload = curtailment_calls[0]["payload"]
        self.assertEqual(payload["analysis"], "综合1")
        self.assertEqual(payload["bind_elements"], "all")
        # 规则序 = 行序（优先级缺省由写者按序号算，编排器不替它补第二条判据）
        self.assertEqual([rule["name"] for rule in payload["rules"]],
                         ["风速15以上限功率1000", "低风速停机"])
        self.assertEqual(payload["rules"][0]["priority"], 1)
        self.assertNotIn("priority", payload["rules"][1])
        self.assertEqual(payload["rules"][0]["condition"],
                         {"datasense": "wind_speed", "operator": "greater_than",
                          "value_min": 15.0})
        self.assertEqual(payload["rules"][1]["condition"],
                         {"datasense": "wind_speed", "operator": "less_than",
                          "value_min": 3.0})
        argv = curtailment_calls[0]["argv"]
        # command = [python, <script>, ...argv]（_run_interface 的组装面）
        self.assertTrue(argv[1].endswith("mup_turbine_import.py"), argv[:2])
        self.assertEqual(argv[argv.index("--curtailment-json") + 1],
                         str(curtailment_calls[0]["json_path"]))
        self.assertIn("--apply", argv)
        self.assertIn("--json", argv)
        self.assertEqual(argv[argv.index("--db") + 1], "MUPLocalDb_x_verify")
        # 写后探针按「综合」作用域问（不是站点），报告里带 analysis
        step = next(s for s in report["steps"] if s["sheet"] == "curtailment")
        self.assertEqual(step["status"], "ok")
        self.assertEqual([hit["probe"] for hit in step["probes"]["output"]],
                         ["curtailment_constraint_rows"])
        self.assertEqual(step["probes"]["output"][0]["analysis"], "综合1")
        self.assertEqual(step["probes"]["output"][0]["status"], "ready")

    def test_two_analyses_get_two_calls_and_two_temp_files(self):
        calls: list = []
        rows = [
            _row("curtailment", analysis="综合1", name="A1", mode="shutdown"),
            _row("curtailment", analysis="综合2", name="B1", mode="shutdown"),
            _row("curtailment", analysis="综合1", name="A2", mode="shutdown"),
        ]
        path = _write_book({"site": [SAMPLE_SITE], "curtailment": rows,
                            "synthesis": self._enabled_syntheses("综合1", "综合2")})
        report = eb.run_chain(path, "MUPLocalDb_x_verify", apply=True,
                              out_dir=Path(tempfile.mkdtemp()),
                              query_rows=_fake_rows(1), runner=self._fake(calls))
        self.assertTrue(report["ok"], report["stopped"] or report["errors"])
        curtailment_calls = self._curtailment_calls(calls)
        self.assertEqual(len(curtailment_calls), 2, "两座综合 → 两次调用")
        self.assertEqual([call["payload"]["analysis"] for call in curtailment_calls],
                         ["综合1", "综合2"], "分组序 = analysis 首次出现序")
        # 被别的综合行隔开的同分析行仍并入同一组（规则序=行序），并如实告警
        self.assertEqual([rule["name"] for rule in curtailment_calls[0]["payload"]["rules"]],
                         ["A1", "A2"])
        self.assertTrue([text for text in report["warnings"] if "隔开" in text], report["warnings"])
        paths = [call["json_path"] for call in curtailment_calls]
        self.assertEqual(len({str(item) for item in paths}), 2, "每组一份自己的临时 JSON")
        for item in paths:
            self.assertFalse(item.exists(), "临时 JSON 必须被清理：{}".format(item))
        # 两次调用的写后探针各按自己的综合问一遍
        step = next(s for s in report["steps"] if s["sheet"] == "curtailment")
        self.assertEqual([hit["analysis"] for hit in step["probes"]["output"]],
                         ["综合1", "综合2"])

    def test_temp_json_is_removed_after_the_step(self):
        calls: list = []
        path = _write_book({"site": [SAMPLE_SITE],
                            "curtailment": [_row("curtailment", analysis="综合1",
                                                 name="A1", mode="shutdown")],
                            "synthesis": self._enabled_synthesis("综合1")})
        report = eb.run_chain(path, "MUPLocalDb_x_verify", apply=True,
                              out_dir=Path(tempfile.mkdtemp()),
                              query_rows=_fake_rows(1), runner=self._fake(calls))
        self.assertTrue(report["ok"], report["stopped"] or report["errors"])
        json_path = self._curtailment_calls(calls)[0]["json_path"]
        self.assertFalse(json_path.exists(), "临时 JSON 不在链跑完后继续留在盘上")
        self.assertFalse(json_path.parent.exists(), "临时目录整份清掉（不被 %TEMP% 攒下来）")

    def test_temp_json_is_removed_when_the_step_fails(self):
        """失败/停链路径也必须清（循环体内有 break，清理只能在 finally 里）。"""
        calls: list = []
        path = _write_book({"site": [SAMPLE_SITE],
                            "curtailment": [_row("curtailment", analysis="综合1",
                                                 name="A1", mode="shutdown")],
                            "synthesis": self._enabled_synthesis("综合1")})
        report = eb.run_chain(path, "MUPLocalDb_x_verify", apply=True,
                              out_dir=Path(tempfile.mkdtemp()),
                              query_rows=_fake_rows(1),
                              runner=self._fake(calls, fail=True),
                              sql_runner=lambda db, sql: {"ok": True, "exit_code": 0,
                                                          "message": ""})
        self.assertFalse(report["ok"])
        step = next(s for s in report["steps"] if s["sheet"] == "curtailment")
        self.assertEqual(step["status"], "failed")
        json_path = self._curtailment_calls(calls)[0]["json_path"]
        self.assertFalse(json_path.exists(), "失败路径同样要删临时 JSON")
        self.assertFalse(json_path.parent.exists())

    def test_dry_run_has_no_apply_flag(self):
        calls: list = []
        path = _write_book({"site": [SAMPLE_SITE],
                            "curtailment": [_row("curtailment", analysis="综合1",
                                                 name="A1", mode="shutdown")],
                            "synthesis": self._enabled_synthesis("综合1")})
        eb.run_chain(path, "MUPLocalDb_x_verify", apply=False,
                     out_dir=Path(tempfile.mkdtemp()),
                     query_rows=_fake_rows(1), runner=self._fake(calls))
        argv = self._curtailment_calls(calls)[0]["argv"]
        self.assertNotIn("--apply", argv, "dry-run 不写库")
        self.assertIn("--json", argv)

    def test_empty_sheet_is_recorded_but_is_not_a_core_container(self):
        """空 curtailment sheet：进 empty_sheets（用户看得见），但不是核心容器 ⇒ 不拦。"""
        path = _write_book({"site": [SAMPLE_SITE], "curtailment": [], "synthesis": []})
        tables, _warnings, base_dirs = eb.parse_workbook(path)
        self.assertIn("curtailment", tables.empty_sheets)
        errors, _ = eb.validate_tables(tables, base_dirs, query_rows=None, db=None)
        self.assertEqual(errors, [], errors)

    def test_bind_elements_single_row(self):
        """bind 出现在 payload 的 bind_elements：指定机型、显式 all、留空=all。"""
        # 1. 显式指定机型名
        calls = []
        path = _write_book({"site": [SAMPLE_SITE], "curtailment": [
            _row("curtailment", analysis="综合1", name="R1", bind="WT6250D220-Test", mode="shutdown")
        ], "synthesis": self._enabled_synthesis("综合1")})
        report = eb.run_chain(path, "MUPLocalDb_x_verify", apply=True,
                              out_dir=Path(tempfile.mkdtemp()),
                              query_rows=_fake_rows(1), runner=self._fake(calls))
        self.assertTrue(report["ok"], report["stopped"] or report["errors"])
        payload = self._curtailment_calls(calls)[0]["payload"]
        self.assertEqual(payload["bind_elements"], "WT6250D220-Test")

        # 2. 显式 all
        calls = []
        path = _write_book({"site": [SAMPLE_SITE], "curtailment": [
            _row("curtailment", analysis="综合1", name="R2", bind="all", mode="shutdown")
        ], "synthesis": self._enabled_synthesis("综合1")})
        report = eb.run_chain(path, "MUPLocalDb_x_verify", apply=True,
                              out_dir=Path(tempfile.mkdtemp()),
                              query_rows=_fake_rows(1), runner=self._fake(calls))
        self.assertTrue(report["ok"])
        payload = self._curtailment_calls(calls)[0]["payload"]
        self.assertEqual(payload["bind_elements"], "all")

        # 3. 留空（None）= all
        calls = []
        path = _write_book({"site": [SAMPLE_SITE], "curtailment": [
            _row("curtailment", analysis="综合1", name="R3", mode="shutdown")
        ], "synthesis": self._enabled_synthesis("综合1")})
        report = eb.run_chain(path, "MUPLocalDb_x_verify", apply=True,
                              out_dir=Path(tempfile.mkdtemp()),
                              query_rows=_fake_rows(1), runner=self._fake(calls))
        self.assertTrue(report["ok"])
        payload = self._curtailment_calls(calls)[0]["payload"]
        self.assertEqual(payload["bind_elements"], "all")

    def test_hysteresis_columns_in_condition(self):
        """迟滞三列进 condition：true+数值进入/退出、false 保留、空值省略。"""
        calls = []
        rows = [
            # 规则 1：迟滞全配 (true, enter, exit)
            _row("curtailment", analysis="综合1", name="R_HYST_ON", mode="shutdown",
                 datasense="wind_speed", operator="greater_than", value_min=15.0,
                 hysteresis=True, hysteresis_enter=12.5, hysteresis_exit=10.0),
            # 规则 2：显式 false（false 是显式布尔值，保留不略，enter/exit 为空省略）
            _row("curtailment", analysis="综合1", name="R_HYST_FALSE", mode="shutdown",
                 datasense="wind_speed", operator="greater_than", value_min=20.0,
                 hysteresis=False),
            # 规则 3：迟滞三列均留空（全部省略）
            _row("curtailment", analysis="综合1", name="R_HYST_NONE", mode="shutdown",
                 datasense="wind_speed", operator="less_than", value_min=3.0),
        ]
        path = _write_book({"site": [SAMPLE_SITE], "curtailment": rows,
                            "synthesis": self._enabled_synthesis("综合1")})
        report = eb.run_chain(path, "MUPLocalDb_x_verify", apply=True,
                              out_dir=Path(tempfile.mkdtemp()),
                              query_rows=_fake_rows(1), runner=self._fake(calls))
        self.assertTrue(report["ok"], report["stopped"] or report["errors"])
        payload = self._curtailment_calls(calls)[0]["payload"]
        rules = payload["rules"]
        self.assertEqual(len(rules), 3)

        # 规则 1 断言：三键俱在且类型正确
        c1 = rules[0]["condition"]
        self.assertIs(c1["hysteresis"], True)
        self.assertEqual(c1["hysteresis_enter"], 12.5)
        self.assertEqual(c1["hysteresis_exit"], 10.0)

        # 规则 2 断言：hysteresis=False 显式保留，enter/exit 不在 condition 中
        c2 = rules[1]["condition"]
        self.assertIs(c2["hysteresis"], False)
        self.assertNotIn("hysteresis_enter", c2)
        self.assertNotIn("hysteresis_exit", c2)

        # 规则 3 断言：三键均不在 condition 中
        c3 = rules[2]["condition"]
        self.assertNotIn("hysteresis", c3)
        self.assertNotIn("hysteresis_enter", c3)
        self.assertNotIn("hysteresis_exit", c3)

    def test_multi_row_bind_resolution_and_conflict(self):
        """同组多行时 bind 的取值规则（含冲突 fail-closed）。"""
        # 1. 组内两行机型名一致 -> 成功，bind_elements 为该机型
        calls = []
        rows_ok1 = [
            _row("curtailment", analysis="综合1", name="R1", bind="WT6250D220-Test", mode="shutdown"),
            _row("curtailment", analysis="综合1", name="R2", bind="WT6250D220-Test", mode="shutdown"),
        ]
        path = _write_book({"site": [SAMPLE_SITE], "curtailment": rows_ok1,
                            "synthesis": self._enabled_synthesis("综合1")})
        report = eb.run_chain(path, "MUPLocalDb_x_verify", apply=True,
                              out_dir=Path(tempfile.mkdtemp()),
                              query_rows=_fake_rows(1), runner=self._fake(calls))
        self.assertTrue(report["ok"])
        self.assertEqual(self._curtailment_calls(calls)[0]["payload"]["bind_elements"], "WT6250D220-Test")

        # 2. 首行给机型名，次行留空（继承首行） -> 成功，bind_elements 为该机型
        calls = []
        rows_ok2 = [
            _row("curtailment", analysis="综合1", name="R1", bind="WT6250D220-Test", mode="shutdown"),
            _row("curtailment", analysis="综合1", name="R2", mode="shutdown"),
        ]
        path = _write_book({"site": [SAMPLE_SITE], "curtailment": rows_ok2,
                            "synthesis": self._enabled_synthesis("综合1")})
        report = eb.run_chain(path, "MUPLocalDb_x_verify", apply=True,
                              out_dir=Path(tempfile.mkdtemp()),
                              query_rows=_fake_rows(1), runner=self._fake(calls))
        self.assertTrue(report["ok"])
        self.assertEqual(self._curtailment_calls(calls)[0]["payload"]["bind_elements"], "WT6250D220-Test")

        # 3. 冲突 A：首行给机型 A，次行给机型 B -> fail-closed 拦截
        calls = []
        rows_err_ab = [
            _row("curtailment", analysis="综合1", name="R1", bind="WT6250D220-Test", mode="shutdown"),
            _row("curtailment", analysis="综合1", name="R2", bind="WT_OTHER", mode="shutdown"),
        ]
        path = _write_book({"site": [SAMPLE_SITE], "curtailment": rows_err_ab,
                            "synthesis": self._enabled_synthesis("综合1")})
        report = eb.run_chain(path, "MUPLocalDb_x_verify", apply=True,
                              out_dir=Path(tempfile.mkdtemp()),
                              query_rows=_fake_rows(1), runner=self._fake(calls))
        self.assertFalse(report["ok"])
        self.assertIn("冲突", " ".join(report["errors"]))
        self.assertEqual(len(calls), 0, "冲突时不调接口")
        # 直接调用 curtailment_payloads 也必须抛 BuildError
        with self.assertRaises(eb.BuildError):
            eb.curtailment_payloads([
                {"analysis": "综合1", "name": "R1", "bind": "WT6250D220-Test"},
                {"analysis": "综合1", "name": "R2", "bind": "WT_OTHER"},
            ])

        # 4. 冲突 B：首行给机型 A，次行给 all -> fail-closed 拦截
        calls = []
        rows_err_all = [
            _row("curtailment", analysis="综合1", name="R1", bind="WT6250D220-Test", mode="shutdown"),
            _row("curtailment", analysis="综合1", name="R2", bind="all", mode="shutdown"),
        ]
        path = _write_book({"site": [SAMPLE_SITE], "curtailment": rows_err_all,
                            "synthesis": self._enabled_synthesis("综合1")})
        report = eb.run_chain(path, "MUPLocalDb_x_verify", apply=True,
                              out_dir=Path(tempfile.mkdtemp()),
                              query_rows=_fake_rows(1), runner=self._fake(calls))
        self.assertFalse(report["ok"])
        self.assertIn("冲突", " ".join(report["errors"]))
        with self.assertRaises(eb.BuildError):
            eb.curtailment_payloads([
                {"analysis": "综合1", "name": "R1", "bind": "WT6250D220-Test"},
                {"analysis": "综合1", "name": "R2", "bind": "all"},
            ])

        # 5. 冲突 C：首行留空（默认 all），次行给特定机型 -> fail-closed 拦截
        calls = []
        rows_err_empty_then_specific = [
            _row("curtailment", analysis="综合1", name="R1", mode="shutdown"),
            _row("curtailment", analysis="综合1", name="R2", bind="WT6250D220-Test", mode="shutdown"),
        ]
        path = _write_book({"site": [SAMPLE_SITE], "curtailment": rows_err_empty_then_specific,
                            "synthesis": self._enabled_synthesis("综合1")})
        report = eb.run_chain(path, "MUPLocalDb_x_verify", apply=True,
                              out_dir=Path(tempfile.mkdtemp()),
                              query_rows=_fake_rows(1), runner=self._fake(calls))
        self.assertFalse(report["ok"])
        self.assertIn("冲突", " ".join(report["errors"]))
        with self.assertRaises(eb.BuildError):
            eb.curtailment_payloads([
                {"analysis": "综合1", "name": "R1"},
                {"analysis": "综合1", "name": "R2", "bind": "WT6250D220-Test"},
            ])


    def test_bind_conflict_comparison_is_case_insensitive(self):
        """`bind` 组内一致性按大小写不敏感比较：`all`/`ALL` 与机型大小写混写不误报冲突。"""
        payloads = eb.curtailment_payloads([
            {"analysis": "综合1", "name": "R1", "mode": "shutdown", "bind": "ALL"},
            {"analysis": "综合1", "name": "R2", "mode": "shutdown", "bind": "all"},
        ])
        self.assertEqual(payloads[0]["bind_elements"], "ALL")

        payloads = eb.curtailment_payloads([
            {"analysis": "综合2", "name": "R1", "mode": "shutdown", "bind": "WT6250D220-Test"},
            {"analysis": "综合2", "name": "R2", "mode": "shutdown", "bind": "wt6250d220-test"},
        ])
        self.assertEqual(payloads[0]["bind_elements"], "WT6250D220-Test")


    def test_rule_bind_column_written_per_rule(self):
        """P1-1：rule-bind 非空 → 只写进该条规则的 rules[].bind_elements。"""
        payloads = eb.curtailment_payloads([
            {"analysis": "综合1", "name": "R1", "mode": "shutdown",
             "bind": "WT-A", "rule-bind": "WT-B"},
            {"analysis": "综合1", "name": "R2", "mode": "shutdown",
             "bind": "WT-A", "rule-bind": "all"},
            {"analysis": "综合1", "name": "R3", "mode": "shutdown", "bind": "WT-A"},
        ])
        self.assertEqual(len(payloads), 1)
        payload = payloads[0]
        # 组级 bind 不变：仍是第一行的 bind
        self.assertEqual(payload["bind_elements"], "WT-A")
        rules = payload["rules"]
        self.assertEqual([r["name"] for r in rules], ["R1", "R2", "R3"])
        self.assertEqual(rules[0]["bind_elements"], "WT-B")
        self.assertEqual(rules[1]["bind_elements"], "all")
        # 留空 = 不写该键（写者继承组级 bind_elements），旧工作簿 payload 逐字不变
        self.assertNotIn("bind_elements", rules[2])

    def test_rule_bind_blank_inherits_group_bind(self):
        """rule-bind 全留空：payload 里没有任何 rules[].bind_elements（纯继承）。"""
        payloads = eb.curtailment_payloads([
            {"analysis": "综合1", "name": "R1", "mode": "shutdown", "bind": "WT-A"},
            {"analysis": "综合1", "name": "R2", "mode": "shutdown", "bind": "WT-A",
             "rule-bind": "   "},
        ])
        self.assertEqual(payloads[0]["bind_elements"], "WT-A")
        for rule in payloads[0]["rules"]:
            self.assertNotIn("bind_elements", rule)

    def test_rule_bind_may_differ_but_group_bind_must_agree(self):
        """不同规则可以各绑各的机型；但组级 bind 本身仍必须组内一致。"""
        # 1. 组级 bind 一致 + 各规则 rule-bind 不同 → 通过
        payloads = eb.curtailment_payloads([
            {"analysis": "综合1", "name": "R1", "mode": "shutdown",
             "bind": "WT-A", "rule-bind": "WT-B"},
            {"analysis": "综合1", "name": "R2", "mode": "shutdown",
             "bind": "WT-A", "rule-bind": "WT-C"},
        ])
        self.assertEqual([r["bind_elements"] for r in payloads[0]["rules"]],
                         ["WT-B", "WT-C"])
        self.assertEqual(payloads[0]["bind_elements"], "WT-A")

        # 2. 组级 bind 冲突 → 仍 fail-closed（rule-bind 不能豁免这条）
        with self.assertRaises(eb.BuildError) as ctx:
            eb.curtailment_payloads([
                {"analysis": "综合1", "name": "R1", "mode": "shutdown",
                 "bind": "WT-A", "rule-bind": "WT-B"},
                {"analysis": "综合1", "name": "R2", "mode": "shutdown",
                 "bind": "WT-C", "rule-bind": "WT-B"},
            ])
        self.assertIn("冲突", str(ctx.exception))
        self.assertIn("rule-bind", str(ctx.exception))

        # 3. 只有 rule-bind 有值、组级 bind 全留空 → 组级 bind=all，不误报冲突
        payloads = eb.curtailment_payloads([
            {"analysis": "综合2", "name": "R1", "mode": "shutdown", "rule-bind": "WT-B"},
            {"analysis": "综合2", "name": "R2", "mode": "shutdown", "rule-bind": "WT-C"},
        ])
        self.assertEqual(payloads[0]["bind_elements"], "all")
        self.assertEqual([r["bind_elements"] for r in payloads[0]["rules"]],
                         ["WT-B", "WT-C"])

    def test_rule_bind_column_reaches_payload_through_workbook(self):
        """整链：Excel 的 rule-bind 列 → 临时 JSON payload 的 rules[].bind_elements。"""
        calls = []
        rows = [
            _row("curtailment", analysis="综合1", name="R1", bind="WT-A",
                 rule_bind="WT-B", mode="shutdown"),
            _row("curtailment", analysis="综合1", name="R2", bind="WT-A", mode="shutdown"),
        ]
        path = _write_book({"site": [SAMPLE_SITE], "curtailment": rows,
                            "synthesis": self._enabled_synthesis("综合1")})
        report = eb.run_chain(path, "MUPLocalDb_x_verify", apply=True,
                              out_dir=Path(tempfile.mkdtemp()),
                              query_rows=_fake_rows(1), runner=self._fake(calls))
        self.assertTrue(report["ok"], report["stopped"] or report["errors"])
        payload = self._curtailment_calls(calls)[0]["payload"]
        self.assertEqual(payload["bind_elements"], "WT-A")
        self.assertEqual(payload["rules"][0]["bind_elements"], "WT-B")
        self.assertNotIn("bind_elements", payload["rules"][1])

    def test_rule_bind_conflicting_group_bind_blocks_through_workbook(self):
        """组级 bind 冲突在静态校验阶段就被拦下（不调接口）。"""
        calls = []
        rows = [
            _row("curtailment", analysis="综合1", name="R1", bind="WT-A",
                 rule_bind="WT-B", mode="shutdown"),
            _row("curtailment", analysis="综合1", name="R2", bind="WT-C", mode="shutdown"),
        ]
        path = _write_book({"site": [SAMPLE_SITE], "curtailment": rows,
                            "synthesis": self._enabled_synthesis("综合1")})
        report = eb.run_chain(path, "MUPLocalDb_x_verify", apply=True,
                              out_dir=Path(tempfile.mkdtemp()),
                              query_rows=_fake_rows(1), runner=self._fake(calls))
        self.assertFalse(report["ok"])
        self.assertIn("冲突", " ".join(report["errors"]))
        self.assertEqual(len(calls), 0, "冲突时不调接口")


class TestLargeParkSection(unittest.TestCase):
    """2026-11-10：large-park sheet（大风场）接进 Excel 编排器。

    一行=一座综合；列名与 mup_largepark_import 的同名 flag 逐字对应。该接口 argparse
    **没有 --out-dir**，回滚文本只在 --json 负载的 data.plan.rollback_sql 里——编排器
    把它原文落成 rollback.sql（本类同时钉住这条接线）。全程 mock，不连库。
    """

    ROLLBACK = "SET NOCOUNT ON;\nDELETE FROM dbo.Files WHERE Id=N'x';\n"

    def _fake(self, calls: list):
        def _runner(script, command, work_dir):
            calls.append({"script": script, "argv": list(command),
                          "work_dir": Path(work_dir)})
            Path(work_dir).mkdir(parents=True, exist_ok=True)
            return {"exit_code": 0, "ok": True,
                    "message": "大风场尾流配置导入成功（桩）", "code": "ok",
                    "issues": [], "data": {"plan": {"rollback_sql": self.ROLLBACK}}}
        return _runner

    def _polygon(self) -> Path:
        path = Path(tempfile.mkdtemp()) / "park.geojson"
        path.write_text('{"type": "FeatureCollection", "features": []}', encoding="utf-8")
        return path

    def test_row_maps_to_same_named_flags(self):
        calls: list = []
        polygon = self._polygon()
        rows = [_row("large-park", analysis="综合1", park_name="场区A", h_mean=110.0,
                     d_mean=200.0, z0=0.06, h_start=10.0, ibl1=0.1, ibl2=0.35,
                     thrust_curve="WT6250", polygon_geojson=str(polygon))]
        path = _write_book({"site": [SAMPLE_SITE], "large-park": rows})
        report = eb.run_chain(path, "MUPLocalDb_x_verify", apply=True,
                              out_dir=Path(tempfile.mkdtemp()),
                              query_rows=_fake_rows(1), runner=self._fake(calls))
        self.assertTrue(report["ok"], report["stopped"] or report["errors"])
        step_calls = [call for call in calls
                      if call["script"] == "mup_largepark_import.py"]
        self.assertEqual(len(step_calls), 1)
        argv = step_calls[0]["argv"]

        def value(flag: str) -> str:
            return argv[argv.index(flag) + 1]

        self.assertEqual(value("--analysis"), "综合1")
        self.assertEqual(value("--park-name"), "场区A")
        self.assertEqual(value("--h-mean"), "110.0")
        self.assertEqual(value("--d-mean"), "200.0")
        self.assertEqual(value("--z0"), "0.06")
        self.assertEqual(value("--h-start"), "10.0")
        self.assertEqual(value("--ibl1"), "0.1")
        self.assertEqual(value("--ibl2"), "0.35")
        self.assertEqual(value("--thrust-curve"), "WT6250")
        self.assertEqual(value("--polygon-geojson"), str(polygon))
        self.assertEqual(value("--db"), "MUPLocalDb_x_verify")
        self.assertIn("--apply", argv)
        self.assertIn("--json", argv)
        self.assertNotIn("--out-dir", argv,
                         "该接口没有 --out-dir 形参，塞进去会被 argparse 直接拒收")
        # 回滚面：负载里的 rollback_sql 原文落成 rollback.sql（逐字转发，不拼 SQL）
        entry = next(item for item in report["rollback_plan"]
                     if item["sheet"] == "large-park")
        self.assertTrue(entry["sql_path"], entry)
        self.assertEqual(Path(entry["sql_path"]).read_text(encoding="utf-8"), self.ROLLBACK)
        self.assertEqual(report["rollback_gaps"], [])
        # 写后探针：复合（开关硬判 + 激活后输入硬判），按综合作用域问
        step = next(s for s in report["steps"] if s["sheet"] == "large-park")
        self.assertEqual(step["status"], "ok")
        self.assertEqual([hit["probe"] for hit in step["probes"]["output"]],
                         ["largepark_parameters_rows", "largepark_inputs_rows"])
        self.assertEqual({hit["analysis"] for hit in step["probes"]["output"]}, {"综合1"})

    def test_blank_thrust_curve_and_polygon_omit_their_flags(self):
        calls: list = []
        rows = [_row("large-park", analysis="综合1", park_name="场区A", h_mean=110.0)]
        path = _write_book({"site": [SAMPLE_SITE], "large-park": rows})
        report = eb.run_chain(path, "MUPLocalDb_x_verify", apply=True,
                              out_dir=Path(tempfile.mkdtemp()),
                              query_rows=_fake_rows(1), runner=self._fake(calls))
        self.assertTrue(report["ok"], report["stopped"] or report["errors"])
        argv = [call for call in calls
                if call["script"] == "mup_largepark_import.py"][0]["argv"]
        self.assertNotIn("--thrust-curve", argv,
                         "留空 = 不传该 flag，让写者按综合现有推力曲线解析")
        self.assertNotIn("--polygon-geojson", argv)

    def test_rerun_same_out_dir_overwrites_stale_rollback(self):
        """回归：同一 --out-dir 复跑时必须用**本次**负载里的回滚原文。

        out_dir 默认是 `%TEMP%/mup_excel_build/<Excel stem>`，work_dir 是
        `out_dir/<mode>/large-park-<call_index>`——两次运行会落到同一个目录。旧实现的
        文件面候选先于 payload 分支，于是第二次复跑读到上一次留下的 rollback.sql，
        manifest 记到过期撤销面（实测：第二份是 `-- second`，落盘仍是 `-- first`）。
        """
        out = Path(tempfile.mkdtemp())
        for expected in ("-- first\n", "-- second\n"):
            calls: list = []

            def runner(script, command, work_dir, _expected=expected):
                calls.append({"script": script, "argv": list(command)})
                Path(work_dir).mkdir(parents=True, exist_ok=True)
                return {"exit_code": 0, "ok": True, "message": "桩", "code": "ok",
                        "issues": [], "data": {"plan": {"rollback_sql": _expected}}}

            rows = [_row("large-park", analysis="综合1", park_name="场区A", h_mean=110.0)]
            path = _write_book({"site": [SAMPLE_SITE], "large-park": rows})
            report = eb.run_chain(path, "MUPLocalDb_x_verify", apply=True, out_dir=out,
                                  query_rows=_fake_rows(1), runner=runner)
            self.assertTrue(report["ok"], report["stopped"] or report["errors"])
            entry = next(item for item in report["rollback_plan"]
                         if item["sheet"] == "large-park")
            self.assertEqual(Path(entry["sql_path"]).read_text(encoding="utf-8"), expected)

    def test_stale_rollback_from_a_previous_run_is_not_reused(self):
        """回归：负载不带 rollback_sql 时，上一次运行留下的 rollback.sql 不能算数。

        场景（生产同款）：同一个 --out-dir 跑两次。第一次留下 rollback.sql，第二次
        接口成功但负载里没有撤销面——旧实现会把第一次的文件当成第二次的产物。
        """
        out = Path(tempfile.mkdtemp())
        rows = [_row("large-park", analysis="综合1", park_name="场区A", h_mean=110.0)]

        def first_runner(script, command, work_dir):
            Path(work_dir).mkdir(parents=True, exist_ok=True)
            if script == "mup_largepark_import.py":
                (Path(work_dir) / "rollback.sql").write_text(
                    "-- stale from a previous run\n", encoding="utf-8")
            return {"exit_code": 0, "ok": True, "message": "桩", "code": "ok",
                    "issues": [], "data": {}}

        def second_runner(script, command, work_dir):
            Path(work_dir).mkdir(parents=True, exist_ok=True)
            return {"exit_code": 0, "ok": True, "message": "桩", "code": "ok",
                    "issues": [], "data": {}}

        path = _write_book({"site": [SAMPLE_SITE], "large-park": rows})
        eb.run_chain(path, "MUPLocalDb_x_verify", apply=True, out_dir=out,
                     query_rows=_fake_rows(1), runner=first_runner)
        report = eb.run_chain(_write_book({"site": [SAMPLE_SITE], "large-park": rows}),
                              "MUPLocalDb_x_verify", apply=True, out_dir=out,
                              query_rows=_fake_rows(1), runner=second_runner)
        entry = next(item for item in report["rollback_plan"]
                     if item["sheet"] == "large-park")
        self.assertIsNone(entry["sql_path"], entry)
        self.assertTrue(any("rollback" in gap for gap in report["rollback_gaps"]),
                        report["rollback_gaps"])

    def _workspace(self) -> Path:
        """MUP 用户工作区形状：已存在的 local_<用户>_<GUID> 目录。"""
        path = Path(tempfile.mkdtemp()) / "local_tester_55555555-5555-5555-5555-555555555555"
        path.mkdir()
        return path

    def test_mup_vault_root_is_forwarded_to_largepark_only(self):
        """--mup-vault-root（MUP 用户工作区）只转发给 large-park 的 --vault-root。

        与副本 --vault-root 是两件事：同一次 build_argv 里给齐两个值，weather/terrain
        拿到的必须是副本那一个，且看不到工作区那一个（weather/terrain 的 argv 形状不变）。
        """
        workspace = str(self._workspace())
        copy_vault = str(Path(tempfile.mkdtemp()) / "copy_vault")
        row_values = _row("large-park", analysis="综合1", park_name="场区A", h_mean=110.0)
        park_row = dict(zip(HEADERS["large-park"], row_values))

        argv = eb.build_argv("large-park", [park_row], "MUPLocalDb_x_verify", False,
                             "样例站", [Path(".")], copy_vault, None,
                             mup_vault_root=workspace)[0]
        self.assertEqual(argv[argv.index("--vault-root") + 1], workspace)
        self.assertEqual(argv.count("--vault-root"), 1)
        self.assertNotIn(copy_vault, argv, "副本 vault 不能漏进这一步")

        weather_row = dict(zip(HEADERS["weather"], SAMPLE_WEATHER))
        weather_argv = eb.build_argv("weather", [weather_row], "MUPLocalDb_x_verify", False,
                                     "样例站", [Path(".")], copy_vault, None,
                                     mup_vault_root=workspace)[0]
        self.assertEqual(weather_argv[weather_argv.index("--vault-root") + 1], copy_vault)
        self.assertNotIn(workspace, weather_argv)

        terrain_row = {"tif": str(Path(tempfile.mkdtemp()) / "dem.tif"), "site": "样例站"}
        terrain_argv = eb.build_argv("terrain", [terrain_row], "MUPLocalDb_x_verify", False,
                                     "样例站", [Path(".")], copy_vault, None,
                                     mup_vault_root=workspace)[0]
        self.assertEqual(terrain_argv[terrain_argv.index("--vault-root") + 1], copy_vault)
        self.assertNotIn(workspace, terrain_argv)

        # 接线到 run_chain：值一路穿到真正被调用的 argv（argv 形状其余部分不变）。
        calls: list = []
        path = _write_book({"site": [SAMPLE_SITE], "large-park": [row_values]})
        report = eb.run_chain(path, "MUPLocalDb_x_verify", apply=False,
                              out_dir=Path(tempfile.mkdtemp()),
                              query_rows=_fake_rows(1), runner=self._fake(calls),
                              mup_vault_root=workspace)
        self.assertTrue(report["ok"], report["stopped"] or report["errors"])
        called = [call for call in calls if call["script"] == "mup_largepark_import.py"][0]
        self.assertEqual(called["argv"][called["argv"].index("--vault-root") + 1], workspace)

    def test_largepark_has_no_vault_root_when_the_flag_is_absent(self):
        """不给 --mup-vault-root 就一个字都不加：连副本 --vault-root 也不许隐式转发。"""
        copy_vault = str(Path(tempfile.mkdtemp()) / "copy_vault")
        row_values = _row("large-park", analysis="综合1", park_name="场区A", h_mean=110.0)
        argv = eb.build_argv("large-park", [dict(zip(HEADERS["large-park"], row_values))],
                             "MUPLocalDb_x_verify", False, "样例站", [Path(".")],
                             copy_vault, None)[0]
        self.assertNotIn("--vault-root", argv)

        calls: list = []
        path = _write_book({"site": [SAMPLE_SITE], "large-park": [row_values]})
        report = eb.run_chain(path, "MUPLocalDb_x_verify", apply=False,
                              out_dir=Path(tempfile.mkdtemp()), vault_root=copy_vault,
                              query_rows=_fake_rows(1), runner=self._fake(calls))
        self.assertTrue(report["ok"], report["stopped"] or report["errors"])
        called = [call for call in calls if call["script"] == "mup_largepark_import.py"][0]
        self.assertNotIn("--vault-root", called["argv"])
        self.assertNotIn(copy_vault, called["argv"])

    def test_main_rejects_a_mup_vault_root_that_is_not_a_workspace(self):
        """跑链前 fail-closed：非 local_* 或不存在 → EXIT_INPUT，run_chain 一次都不调。"""
        excel = _write_book({"site": [SAMPLE_SITE]})
        plain = Path(tempfile.mkdtemp()) / "Program Files" / "Meteodyn"
        plain.mkdir(parents=True)
        bogus_values = [str(plain), str(Path(tempfile.mkdtemp()) / "local_gone")]
        for bogus in bogus_values:
            with mock.patch.object(eb, "run_chain") as run_chain:
                code = eb.main(["--excel", str(excel), "--db", "MUPLocalDb_x_verify",
                                "--mup-vault-root", bogus])
            self.assertEqual(code, eb.EXIT_INPUT, bogus)
            run_chain.assert_not_called()

        # 合法工作区照旧往下走（判据不误拒），且转发的是 resolve() 后的绝对路径。
        report = {"ok": True, "mode": "dry-run", "db": "MUPLocalDb_x_verify",
                  "excel": str(excel), "warnings": [], "steps": [], "errors": [],
                  "stopped": None, "rollback_plan": [], "rollback_gaps": []}
        workspace = self._workspace()
        with mock.patch.object(eb, "run_chain", return_value=report) as run_chain:
            code = eb.main(["--excel", str(excel), "--db", "MUPLocalDb_x_verify",
                            "--mup-vault-root", str(workspace)])
        self.assertEqual(code, eb.EXIT_OK)
        self.assertEqual(run_chain.call_args.kwargs["mup_vault_root"],
                         str(workspace.resolve()))

    def test_unknown_polygon_file_fails_before_any_interface_call(self):
        calls: list = []
        rows = [_row("large-park", analysis="综合1", park_name="场区A",
                     polygon_geojson="Z:/no/such/park.geojson")]
        path = _write_book({"site": [SAMPLE_SITE], "large-park": rows})
        report = eb.run_chain(path, "MUPLocalDb_x_verify", apply=False,
                              out_dir=Path(tempfile.mkdtemp()),
                              query_rows=_fake_rows(1), runner=self._fake(calls))
        self.assertFalse(report["ok"])
        self.assertEqual(calls, [], "输入材料缺失是静态错误，接口一次都不该被调")
        self.assertTrue([text for text in report["errors"] if "polygon-geojson" in text],
                        report["errors"])


class TestNewSectionsNeedTheSiteContainer(unittest.TestCase):
    """CONTAINER_CONSUMERS 接线：两张新表按综合名解析，综合挂在站点上 ⇒ 站点容器空
    就按既有 G2 规则 fail-closed，不许 skipped 放行到接口里崩。"""

    def _report(self, sheet: str, rows: list) -> tuple:
        calls: list = []
        path = _write_book({"site": [], sheet: rows})
        report = eb.run_chain(path, "MUPLocalDb_x_verify", apply=False,
                              out_dir=Path(tempfile.mkdtemp()),
                              query_rows=_fake_rows(1), runner=_ok_runner(calls))
        return report, calls

    def test_curtailment_rows_block_when_site_container_is_empty(self):
        report, calls = self._report(
            "curtailment", [_row("curtailment", analysis="综合1", name="A1")])
        self.assertFalse(report["ok"])
        self.assertEqual(calls, [])
        blob = " ".join(report["errors"])
        self.assertIn("核心容器", blob)
        self.assertIn("site", blob)

    def test_largepark_rows_block_when_site_container_is_empty(self):
        report, calls = self._report(
            "large-park", [_row("large-park", analysis="综合1", park_name="场区A")])
        self.assertFalse(report["ok"])
        self.assertEqual(calls, [])
        blob = " ".join(report["errors"])
        self.assertIn("核心容器", blob)
        self.assertIn("site", blob)


class TestNLiteralChannel(unittest.TestCase):
    def test_non_ascii_literal_gets_n_prefix(self):
        sql = "SELECT Id FROM dbo.Sites WHERE Name='样例站';"
        self.assertEqual(eb._n_prefix_literals(sql),
                         "SELECT Id FROM dbo.Sites WHERE Name=N'样例站';")

    def test_ascii_literal_untouched(self):
        sql = "SELECT Id FROM dbo.Sites WHERE Name='DEMO';"
        self.assertEqual(eb._n_prefix_literals(sql), sql)

    def test_existing_n_prefix_not_doubled(self):
        sql = "WHERE Name=N'样例站';"
        self.assertEqual(eb._n_prefix_literals(sql), sql)

    def test_probe_regression_real_channel_shape(self):
        """探针 owner 对非 ASCII 已产 hex 字面量（批次A R1）、ASCII 产 N'…'；
        编排器通道补丁对两种形状都幂等、可退役。

        历史：owner 曾产无 N 前缀字面量 → 编排层 `_n_prefix_literals` 正则兜底；
        P3-1 上游修成 N'…' 后兜底退为双重保险；批次A R1 后非 ASCII 走 hex
        （纯 ASCII SQL，CP936 通道不可改写），兜底对探针 SQL 成为纯 no-op。
        """
        seen_sql = []

        def _raw_owner_channel(db, sql):
            seen_sql.append(sql)
            return [["1"]]

        # owner 通道原样：非 ASCII 走 hex，不再产生任何非 ASCII 引号文本。
        eb.sr.run_probe(_raw_owner_channel, "db", "site_case_rows", "样例站")
        self.assertIn("Name=CONVERT(nvarchar(max), 0x37688B4FD97A)", seen_sql[0])
        self.assertTrue(all(ord(ch) < 128 for ch in seen_sql[0]))
        # 编排器读通道（_n_prefix_literals 包装后）：对 hex 形状是 no-op。
        self.assertEqual(eb._n_prefix_literals(seen_sql[0]), seen_sql[0])
        # ASCII 名保持 N'…' 形状，兜底不重复加前缀。
        seen_sql.clear()
        eb.sr.run_probe(_raw_owner_channel, "db", "site_case_rows", "DEMO")
        self.assertIn("Name=N'DEMO'", seen_sql[0])
        self.assertEqual(eb._n_prefix_literals(seen_sql[0]), seen_sql[0])


if __name__ == "__main__":
    unittest.main()
