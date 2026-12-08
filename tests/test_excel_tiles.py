# encoding: utf-8
"""分幅（tile）解析与校验：只进 Excel/报告，不落库、不挂载。

范围（用户裁定 2026-11-16）：「所以说现在 Excel 里面加选分幅的解析和校验就行，
等到内网读了库，按名字分类后，再选择就行。」本文件因此只测三件事：
  1. 名字 → 西南角 → 覆盖格子（纯函数，无 IO / 无 DB / 无 pyproj）；
  2. validate_tables 的分幅行内判据（error / warning 两档，unknown 不默认通过）；
  3. build_argv / run_chain 的**显式延期**：tiles 不产生 flag，只有 tiles 的 terrain
     行不产出调用，但清单必须进报告 tile_plan（失败路径也要带）。

四条限制（与 _dispatch 报告同口径）：
  · 分幅名形状与角点约定来自**用户口述，仓内零证据**；西南角是 inference，
    未经厂商确认（本文件只钉住「当前实现按这个约定」，不声称它是事实）；
  · 覆盖判定只在用户填了 area-latlon 时成立，没填 = unknown（**不是**通过）；
  · 本轮不挂载：粗糙度写者无文件型通路（File_Id=NULL），地形写者需要真实文件路径
    而分幅名此刻还没有路径；
  · 不做「按计算区域自动挑选分幅」，也不读内网库——那是下一层。
"""
from __future__ import annotations

import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import openpyxl  # noqa: E402

import mup_excel_build as eb  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
SAMPLE = ROOT / "samples" / "e2e_fullchain_sample.xlsx"

# 只关心分幅相关报文（工作簿里别的基础校验噪声不参与断言）。
_TILE_TOKENS = ("分幅", "tiles", "tile-deg", "area-latlon")


def _tile_messages(messages) -> list[str]:
    return [message for message in messages
            if any(token in message for token in _TILE_TOKENS)]


def _row(sheet: str, **values) -> list:
    """按 SHEET_COLUMNS 顺序造一行（键里的下划线归一成连字符）。"""
    header = list(eb.SHEET_COLUMNS[sheet])
    row = [None] * len(header)
    for key, value in values.items():
        row[header.index(key.replace("_", "-"))] = value
    return row


def _row_dict(sheet: str, **values) -> dict:
    """build_argv 吃的行字典（_row 是 Excel 行列表，形状不同）。"""
    header = list(eb.SHEET_COLUMNS[sheet])
    row = {column: None for column in header}
    row["_row"] = 2
    for key, value in values.items():
        row[key.replace("_", "-")] = value
    return row


def _book(sheets: dict) -> Path:
    """写临时工作簿：表头取当前 schema，每行按位置填。"""
    book = openpyxl.Workbook()
    book.remove(book.active)
    for sheet, rows in sheets.items():
        ws = book.create_sheet(title=sheet)
        ws.append(list(eb.SHEET_COLUMNS[sheet]))
        for row in rows:
            ws.append(row)
    handle = tempfile.NamedTemporaryFile(suffix=".xlsx", delete=False)
    book.save(handle.name)
    book.close()
    return Path(handle.name)


def _fake_rows(count: int = 1):
    """只读探针桩：任何 SELECT COUNT(*) 都返回同一个数（不连库）。"""
    def _query_rows(db, sql):
        return [[str(count)]]
    return _query_rows


def _ok_runner(script, command, work_dir):
    """接口桩：dry-run 不落盘、不写库。"""
    return {"exit_code": 0, "ok": True, "message": "{} ok".format(script),
            "code": "ok", "data": {}}


class _WorkbookCase(unittest.TestCase):
    """临时工作簿的清理与解析/校验捷径。"""

    def _book(self, sheets: dict) -> Path:
        path = _book(sheets)
        self.addCleanup(lambda: path.unlink(missing_ok=True))
        return path

    def _tables(self, sheets: dict):
        path = self._book(sheets)
        tables, warnings, base_dirs = eb.parse_workbook(path)
        return tables, warnings, base_dirs

    def _validate(self, sheets: dict, assume_curtailment_enabled: bool = False):
        tables, _, base_dirs = self._tables(sheets)
        return eb.validate_tables(
            tables, base_dirs, query_rows=None, db=None,
            assume_curtailment_enabled=assume_curtailment_enabled)


# --- 1. 解析 -----------------------------------------------------------------

class TestSplitTileList(unittest.TestCase):
    def test_english_chinese_comma_and_semicolon_mixed(self):
        self.assertEqual(eb._split_tile_list("N24E099,N24E100"),
                         ["N24E099", "N24E100"])
        self.assertEqual(eb._split_tile_list("N24E099，N24E100"),
                         ["N24E099", "N24E100"])
        self.assertEqual(eb._split_tile_list("N24E099;N24E100"),
                         ["N24E099", "N24E100"])
        self.assertEqual(eb._split_tile_list(" N24E099 ，N24E100； N24E101 ,N24E102 "),
                         ["N24E099", "N24E100", "N24E101", "N24E102"])

    def test_empty_items_are_dropped(self):
        self.assertEqual(eb._split_tile_list("N24E099,,N24E100,"),
                         ["N24E099", "N24E100"])
        self.assertEqual(eb._split_tile_list("；N24E099；；"), ["N24E099"])

    def test_separators_only_yields_empty_list(self):
        for text in (",", ";;", " ， ; ", "，"):
            with self.subTest(text=text):
                self.assertEqual(eb._split_tile_list(text), [])
        self.assertEqual(eb._split_tile_list(None), [])
        self.assertEqual(eb._split_tile_list("   "), [])

    def test_case_is_preserved(self):
        """不做大小写归一：内网按名检索时大小写可能有意区分。"""
        self.assertEqual(eb._split_tile_list("N24E099,n24e099,bogus_x"),
                         ["N24E099", "n24e099", "bogus_x"])


class TestParseTileName(unittest.TestCase):
    def test_compact_roughness_family(self):
        self.assertEqual(eb.parse_tile_name("N24E099"), (24.0, 99.0))
        self.assertEqual(eb.parse_tile_name("S24W099"), (-24.0, -99.0))
        self.assertEqual(eb.parse_tile_name("n24e099"), (24.0, 99.0))

    def test_underscore_terrain_family(self):
        self.assertEqual(eb.parse_tile_name("n25_e085_nasadem"), (25.0, 85.0))
        self.assertEqual(eb.parse_tile_name("n30_e105_nasadem"), (30.0, 105.0))
        self.assertEqual(eb.parse_tile_name("n35_e100_nasadem"), (35.0, 100.0))
        # 后缀可省、可多段；大小写不敏感。
        self.assertEqual(eb.parse_tile_name("n25_e085"), (25.0, 85.0))
        self.assertEqual(eb.parse_tile_name("S05_W100_SRTM_GL1"), (-5.0, -100.0))

    def test_unknown_shapes_return_none(self):
        for name in ("foo.tif", "N24", "N24E099.tif", "",
                     "N240E990", "24N099E", "n25_e0855"):
            with self.subTest(name=name):
                self.assertIsNone(eb.parse_tile_name(name))

    def test_underscoreless_name_is_the_compact_family(self):
        """n25e085 与 N25E085 同形（compact 族）；缺省边长仍由 sheet 口径决定。"""
        self.assertEqual(eb.parse_tile_name("n25e085"), (25.0, 85.0))

    def test_bbox_is_south_west_corner_half_open(self):
        """N24E099 + 3° ⇒ 纬度 [24,27)、经度 [99,102)（inference，见模块头）。"""
        self.assertEqual(eb.tile_bbox(24, 99, 3), (24.0, 99.0, 27.0, 102.0))
        self.assertEqual(eb.tile_bbox(-24, -99, 3), (-24.0, -99.0, -21.0, -96.0))


class TestTilesCoverArea(unittest.TestCase):
    def test_single_tile_covers_its_own_bbox(self):
        result = eb.tiles_cover_area([(24, 99)], 3, (24, 99, 27, 102))
        self.assertTrue(result["covered"])
        self.assertEqual(result["missing"], [])
        self.assertEqual(result["tiles_parsed"], 1)

    def test_two_tiles_side_by_side_cover_two_cells(self):
        result = eb.tiles_cover_area([(24, 99), (24, 102)], 3, (24, 99, 27, 105))
        self.assertTrue(result["covered"])
        self.assertEqual(result["missing"], [])

    def test_missing_cell_is_reported_by_south_west_corner(self):
        result = eb.tiles_cover_area([(24, 99)], 3, (24, 99, 27, 105))
        self.assertFalse(result["covered"])
        self.assertEqual(result["missing"], [(24.0, 102.0)])

    def test_area_on_tile_boundary_does_not_ask_for_extra_cell(self):
        """area 的上/右边界正好落在分幅边界：eps 让闭边界不多要一格。"""
        result = eb.tiles_cover_area([(24, 99)], 3, (24, 99, 27, 102))
        self.assertTrue(result["covered"], result)
        # 跨过边界 1e-6 才要下一格。
        beyond = eb.tiles_cover_area([(24, 99)], 3, (24, 99, 27 + 1e-6, 102))
        self.assertEqual(beyond["missing"], [(27.0, 99.0)])

    def test_southern_and_western_hemispheres(self):
        result = eb.tiles_cover_area([(-24, -99)], 3, (-24, -99, -21, -96))
        self.assertTrue(result["covered"])
        missing = eb.tiles_cover_area([(-24, -99)], 3, (-27, -99, -21, -96))
        self.assertEqual(missing["missing"], [(-27.0, -99.0)])

    def test_five_degree_terrain_grid(self):
        result = eb.tiles_cover_area([(25, 85), (25, 90)], 5, (25, 85, 30, 95))
        self.assertTrue(result["covered"], result)


class TestTileReading(unittest.TestCase):
    """三态覆盖判定（校验与 tile_plan 共用的读数）。"""

    def test_unknown_without_area(self):
        reading = eb._tile_reading({"tiles": "N24E099"}, 3)
        self.assertEqual(reading["coverage"], "unknown")
        self.assertIsNone(reading["area"])

    def test_covered_when_all_names_parse(self):
        reading = eb._tile_reading(
            {"tiles": "N24E099", "area-latlon": "24,99,27,102"}, 3)
        self.assertEqual(reading["coverage"], "covered")

    def test_not_covered_when_gap_and_all_names_parse(self):
        reading = eb._tile_reading(
            {"tiles": "N24E099", "area-latlon": "24,99,27,105"}, 3)
        self.assertEqual(reading["coverage"], "not_covered")
        self.assertEqual(reading["missing"], [(24.0, 102.0)])

    def test_unparsed_name_prevents_definitive_verdict(self):
        """有推不出范围的名字 ⇒ 空格不构成结论（unknown），但 missing 仍如实列出。"""
        reading = eb._tile_reading(
            {"tiles": "N24E099;bogus", "area-latlon": "24,99,27,105"}, 3)
        self.assertEqual(reading["coverage"], "unknown")
        self.assertEqual(reading["unparsed"], ["bogus"])
        self.assertEqual(reading["missing"], [(24.0, 102.0)])

    def test_invalid_tile_deg_is_unknown(self):
        reading = eb._tile_reading(
            {"tiles": "N24E099", "tile-deg": 0, "area-latlon": "24,99,27,102"}, 3)
        self.assertIsNone(reading["tile_deg"])
        self.assertEqual(reading["coverage"], "unknown")

    def test_sheet_default_degree_is_used(self):
        self.assertEqual(eb._tile_reading({"tiles": "N24E099"}, 3)["tile_deg"], 3)
        self.assertEqual(eb._tile_reading({"tiles": "n25_e085"}, 5)["tile_deg"], 5)


# --- 2. 校验 -----------------------------------------------------------------

class TestTileValidationErrors(_WorkbookCase):
    """表里每个 error 档一个用例（roughness 行带 source，site 由单一站点缺省）。"""

    def _rough(self, **values):
        values.setdefault("source", "ESA10m_2020")
        return {"site": [["E2E站"]], "roughness": [_row("roughness", **values)]}

    def test_separators_only_is_error(self):
        errors, warnings = self._validate(self._rough(tiles=",;;，"))
        self.assertTrue(any("只有分隔符，没有任何分幅名" in e for e in errors), errors)

    def test_path_or_inner_whitespace_is_error(self):
        for tiles in ("N24E099/N24E100", "N24E099\\N24E100", "N24 E099"):
            with self.subTest(tiles=tiles):
                errors, _ = self._validate(self._rough(tiles=tiles))
                self.assertTrue(any("不能是路径或含空白" in e for e in errors), errors)

    def test_case_insensitive_duplicate_is_error(self):
        errors, _ = self._validate(self._rough(tiles="N24E099,n24e099"))
        hits = [e for e in errors if "归一化后重复" in e]
        self.assertEqual(len(hits), 1, errors)
        self.assertIn("N24E099", hits[0])

    def test_tile_deg_non_positive_is_error(self):
        errors, _ = self._validate(self._rough(tiles="N24E099", tile_deg=0))
        self.assertTrue(any("tile-deg」必须是正数" in e for e in errors), errors)

    def test_area_latlon_not_four_numbers_is_error(self):
        for area in ("24,99,27", "a,b,c,d", "24;99;27;102;105"):
            with self.subTest(area=area):
                errors, _ = self._validate(self._rough(tiles="N24E099",
                                                       area_latlon=area))
                self.assertTrue(any("解析不出 4 个数值" in e for e in errors), errors)
                self.assertTrue(any("23.5,98.5,27.5,102.5" in e for e in errors),
                                "报错必须给正确形状示例")

    def test_area_latlon_reversed_bounds_is_error(self):
        errors, _ = self._validate(self._rough(tiles="N24E099",
                                               area_latlon="27,99,24,102"))
        self.assertTrue(any("minLat<maxLat" in e for e in errors), errors)

    def test_area_latlon_out_of_range_is_error(self):
        errors, _ = self._validate(self._rough(tiles="N24E099",
                                               area_latlon="24,99,120,102"))
        self.assertTrue(any("越界" in e for e in errors), errors)

    def test_uncovered_area_is_error_with_missing_cells(self):
        errors, _ = self._validate(self._rough(tiles="N24E099",
                                               area_latlon="24,99,27,105"))
        hits = [e for e in errors if "不覆盖 area-latlon" in e]
        self.assertEqual(len(hits), 1, errors)
        self.assertIn("缺 1 个格子", hits[0])
        self.assertIn("(24,102)", hits[0])

    def test_missing_cell_list_is_capped_at_eight(self):
        # 1 幅 3° 分幅 vs 5°x5° 的 area：缺 24 格，只列 8 个 + 总数。
        errors, _ = self._validate(self._rough(tiles="N24E099",
                                               area_latlon="24,99,39,114"))
        hits = [e for e in errors if "不覆盖 area-latlon" in e]
        self.assertEqual(len(hits), 1, errors)
        self.assertIn("…共 24 个", hits[0])
        self.assertEqual(hits[0].count("("), 8, hits[0])

    def test_terrain_source_conflict_is_error(self):
        sheets = {"site": [["E2E站"]],
                  "terrain": [_row("terrain", site="E2E站",
                                   mount_stream="NASADEM30m",
                                   tiles="n25_e085_nasadem")]}
        errors, _ = self._validate(sheets)
        self.assertTrue(any("必须四选一" in e for e in errors), errors)

    def test_terrain_geodata_conflicts_with_other_sources(self):
        for extra in ({"mount_stream": "NASADEM30m"},
                      {"tiles": "n25_e085_nasadem"}):
            sheets = {"site": [["E2E站"]],
                      "terrain": [_row("terrain", site="E2E站",
                                       geodata="TILE_A", **extra)]}
            errors, _ = self._validate(sheets)
            self.assertTrue(any("必须四选一" in e for e in errors), (extra, errors))

    def test_terrain_without_any_source_is_error(self):
        errors, _ = self._validate({"site": [["E2E站"]],
                                    "terrain": [_row("terrain", site="E2E站")]})
        self.assertTrue(any("缺地形来源" in e for e in errors), errors)

    def test_terrain_geodata_only_row_passes(self):
        errors, _warnings = self._validate(
            {"site": [["E2E站"]],
             "terrain": [_row("terrain", site="E2E站", geodata="TILE_A")]})
        self.assertEqual(errors, [], errors)

    def test_covered_area_passes_clean(self):
        errors, warnings = self._validate(self._rough(
            tiles="N24E099;N24E102", area_latlon="24,99,27,105"))
        self.assertEqual(errors, [], errors)
        self.assertEqual(_tile_messages(warnings), [], warnings)


class TestTileValidationWarnings(_WorkbookCase):
    def _rough(self, **values):
        values.setdefault("source", "ESA10m_2020")
        return {"site": [["E2E站"]], "roughness": [_row("roughness", **values)]}

    def test_unknown_shape_warns_instead_of_rejecting(self):
        """内网可能有别的命名族：形状未知只告警，硬拒会误杀合法清单。"""
        errors, warnings = self._validate(self._rough(tiles="foo.tif"))
        self.assertEqual(errors, [], errors)
        self.assertTrue(any("形状未知，无法从名字推断覆盖范围" in w for w in warnings),
                        warnings)

    def test_tiles_without_area_is_unknown_not_pass(self):
        errors, warnings = self._validate(self._rough(tiles="N24E099"))
        self.assertEqual(errors, [], errors)
        self.assertTrue(any("未填 area-latlon，分幅覆盖判定为 unknown" in w
                            for w in warnings), warnings)

    def test_partial_unparsed_names_make_coverage_incomplete(self):
        errors, warnings = self._validate(self._rough(
            tiles="N24E099;bogus", area_latlon="24,99,27,102"))
        self.assertEqual(errors, [], errors)
        self.assertTrue(any("有 1/2 个分幅名无法推断范围，覆盖判定不完整" in w
                            for w in warnings), warnings)

    def test_area_without_tiles_warns(self):
        errors, warnings = self._validate(self._rough(area_latlon="24,99,27,102"))
        self.assertEqual(errors, [], errors)
        self.assertTrue(any("填了 area-latlon 但没有分幅清单" in w for w in warnings),
                        warnings)

    def test_tile_deg_without_tiles_is_ignored(self):
        """没声明分幅时 tile-deg 本轮不生效，不拿它拦用户（判据表：忽略，不报错）。"""
        errors, warnings = self._validate(self._rough(tile_deg=0))
        self.assertEqual(errors, [], errors)
        self.assertEqual(_tile_messages(warnings), [], warnings)

    def test_terrain_tiles_only_is_deferred_with_warning(self):
        sheets = {"site": [["E2E站"]],
                  "terrain": [_row("terrain", site="E2E站",
                                   tiles="n25_e085_nasadem")]}
        errors, warnings = self._validate(sheets)
        self.assertEqual(errors, [], errors)
        self.assertTrue(any("只声明了分幅，本轮不挂载" in w for w in warnings), warnings)

    def test_tiles_only_terrain_does_not_need_site_default(self):
        """多站点工作簿里只有分幅的 terrain 行不该被「site 无法缺省」拦死。"""
        sheets = {"site": [["站A"], ["站B"]],
                  "terrain": [_row("terrain", tiles="n25_e085_nasadem")]}
        errors, warnings = self._validate(sheets)
        self.assertFalse(any("缺 site 列且 site sheet 不是恰好一个站点" in e
                             for e in errors), errors)


class TestTileColumnsRegistered(unittest.TestCase):
    def test_both_sheets_carry_same_tile_columns_in_order(self):
        for name, columns in (("roughness", eb.ROUGHNESS_COLUMNS),
                              ("terrain", eb.TERRAIN_COLUMNS)):
            with self.subTest(sheet=name):
                keys = list(columns)
                tile_at = keys.index("tiles")
                self.assertEqual(keys[tile_at:tile_at + 3],
                                 ["tiles", "tile-deg", "area-latlon"])
                self.assertEqual(columns["tiles"]["type"], "str")
                self.assertEqual(columns["tile-deg"]["type"], "int")
                self.assertEqual(columns["area-latlon"]["type"], "str")

    def test_tile_deg_default_note_is_per_sheet(self):
        self.assertIn("留空=3", eb.ROUGHNESS_COLUMNS["tile-deg"]["note"])
        self.assertIn("留空=5", eb.TERRAIN_COLUMNS["tile-deg"]["note"])

    def test_sample_workbook_has_tile_headers_with_empty_values(self):
        book = openpyxl.load_workbook(SAMPLE, read_only=True, data_only=True)
        try:
            for sheet in ("roughness", "terrain"):
                rows = list(book[sheet].iter_rows(values_only=True))
                headers = [eb._norm_header(cell) for cell in rows[0]]
                self.assertIn("tiles", headers, sheet)
                for row in rows[1:]:
                    padded = list(row) + [None] * (len(headers) - len(row))
                    for column in ("tiles", "tile-deg", "area-latlon"):
                        self.assertIsNone(padded[headers.index(column)], (sheet, column))
        finally:
            book.close()


# --- 3. argv / 报告 -----------------------------------------------------------

class TestTileBuildArgv(unittest.TestCase):
    def _argv(self, sheet, row):
        return eb.build_argv(sheet, [row], "MUPLocalDb_x_verify", False, "E2E站",
                             [Path(".")], None, None)

    def test_terrain_tiles_only_produces_no_call(self):
        row = _row_dict("terrain", site="E2E站", tiles="n25_e085_nasadem",
                        tile_deg=5, area_latlon="25,85,30,90")
        self.assertEqual(self._argv("terrain", row), [])

    def test_terrain_mount_stream_row_is_unaffected(self):
        row = _row_dict("terrain", site="E2E站", mount_stream="NASADEM30m")
        calls = self._argv("terrain", row)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][:2], ["--mount-stream", "NASADEM30m"])

    def test_terrain_geodata_row_uses_mount_geodata(self):
        row = _row_dict("terrain", site="E2E站", geodata="TILE_A",
                        file_order_index=1, stack=True)
        calls = self._argv("terrain", row)
        self.assertEqual(len(calls), 1)
        argv = calls[0]
        self.assertEqual(argv[:2], ["--mount-geodata", "TILE_A"])
        self.assertIn("--file-order-index", argv)
        self.assertIn("--stack", argv)
        self.assertNotIn("--mount-stream", argv)

    def test_terrain_tif_row_is_unaffected(self):
        row = _row_dict("terrain", site="E2E站", tif="a.tif")
        calls = self._argv("terrain", row)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][0], "--tif")
        self.assertEqual(calls[0][1], str(Path("a.tif").resolve()))

    def test_roughness_tiles_produce_no_flag(self):
        row = _row_dict("roughness", site="E2E站", source="ESA10m_2020",
                        tiles="N24E099;N24E102", tile_deg=3,
                        area_latlon="24,99,27,105")
        calls = self._argv("roughness", row)
        self.assertEqual(len(calls), 1)
        argv = calls[0]
        self.assertEqual(argv, ["--site", "E2E站", "--source", "ESA10m_2020"])
        for token in argv:
            self.assertNotIn("tile", token.lower())
            self.assertNotIn("area-latlon", token)

    def test_roughness_geodata_and_stack_flags(self):
        row = _row_dict("roughness", site="E2E站", geodata="ROUGH_TILE_1",
                        stack=True, file_order_index=1)
        argv = self._argv("roughness", row)[0]
        self.assertIn("--geodata", argv)
        self.assertNotIn("--source", argv)
        self.assertIn("--stack", argv)
        self.assertIn("--file-order-index", argv)

    def test_build_tile_plan_shape(self):
        tables = {
            "roughness": [{"_row": 2, "site": None, "tiles": "N24E099;N24E102",
                           "tile-deg": None, "area-latlon": "24,99,27,105"}],
            "terrain": [{"_row": 3, "site": "E2E站", "tiles": "n25_e085_nasadem",
                         "tile-deg": 5, "area-latlon": None}],
        }
        plan = eb.build_tile_plan(tables, default_site="E2E站")
        self.assertEqual(plan["roughness"], [{
            "sheet": "roughness", "row": 2, "site": "E2E站",
            "tiles": ["N24E099", "N24E102"], "tile_deg": 3,
            "area_latlon": [24.0, 99.0, 27.0, 105.0],
            "coverage": "covered", "missing": [], "missing_count": 0, "unparsed": [],
        }])
        self.assertEqual(plan["terrain"][0]["coverage"], "unknown")
        self.assertEqual(plan["terrain"][0]["tiles"], ["n25_e085_nasadem"])
        self.assertEqual(plan["terrain"][0]["tile_deg"], 5)
        self.assertIsNone(plan["terrain"][0]["area_latlon"])

    def test_rows_without_tiles_stay_out_of_plan(self):
        tables = {"roughness": [{"_row": 2, "tiles": None}],
                  "terrain": [{"_row": 3, "tiles": "  "}]}
        self.assertEqual(eb.build_tile_plan(tables), {"roughness": [], "terrain": []})

    def test_missing_is_truncated_with_total_count(self):
        """全球 area 按 3° 切是 7200 格，给 1 幅后仍缺 7199；报告只留前 N 个 + 总数。"""
        tables = {"roughness": [{"_row": 2, "tiles": "N24E099",
                                 "area-latlon": "-90,-180,90,180"}]}
        entry = eb.build_tile_plan(tables)["roughness"][0]
        self.assertEqual(entry["coverage"], "not_covered")
        self.assertEqual(entry["missing_count"], 7199)
        self.assertEqual(len(entry["missing"]), eb.TILE_MISSING_LIMIT)
        # 截断只影响清单长度，不影响覆盖结论与总数。
        self.assertLess(eb.TILE_MISSING_LIMIT, entry["missing_count"])

    def test_missing_not_truncated_when_under_limit(self):
        tables = {"roughness": [{"_row": 2, "tiles": "N24E099",
                                 "area-latlon": "24,99,27,105"}]}
        entry = eb.build_tile_plan(tables)["roughness"][0]
        self.assertEqual(entry["missing"], [[24.0, 102.0]])
        self.assertEqual(entry["missing_count"], 1)


class TestTilePlanInRunChain(_WorkbookCase):
    """run_chain 的 tile_plan 三态 + 失败路径也带 tile_plan（fake query_rows，不连库）。"""

    def _run(self, sheets: dict) -> dict:
        path = self._book(sheets)
        out_dir = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: shutil.rmtree(out_dir, ignore_errors=True))
        return eb.run_chain(path, "MUPLocalDb_x_verify", apply=False,
                            out_dir=out_dir, query_rows=_fake_rows(1),
                            runner=_ok_runner)

    def _sheets(self, **roughness):
        values = {"source": "ESA10m_2020"}
        values.update(roughness)
        return {"site": [["E2E站"]], "roughness": [_row("roughness", **values)]}

    def test_covered(self):
        report = self._run(self._sheets(
            tiles="N24E099;N24E102", area_latlon="24,99,27,105"))
        self.assertTrue(report["ok"], report["errors"])
        entry = report["tile_plan"]["roughness"][0]
        self.assertEqual(entry["coverage"], "covered")
        self.assertEqual(entry["tiles"], ["N24E099", "N24E102"])
        self.assertEqual(entry["tile_deg"], 3)
        self.assertEqual(entry["area_latlon"], [24.0, 99.0, 27.0, 105.0])
        self.assertEqual(entry["site"], "E2E站")
        self.assertEqual(report["tile_plan"]["terrain"], [])

    def test_unknown_is_not_covered(self):
        report = self._run(self._sheets(tiles="N24E099"))
        self.assertTrue(report["ok"], report["errors"])
        entry = report["tile_plan"]["roughness"][0]
        self.assertEqual(entry["coverage"], "unknown")
        self.assertIsNone(entry["area_latlon"])
        self.assertTrue(any("分幅覆盖判定为 unknown" in w for w in report["warnings"]),
                        report["warnings"])

    def test_not_covered_fails_closed_but_still_reports_plan(self):
        """校验失败（fail-closed）也要带 tile_plan：用户靠它确认分幅被读到了。"""
        report = self._run(self._sheets(tiles="N24E099",
                                        area_latlon="24,99,27,105"))
        self.assertFalse(report["ok"])
        self.assertTrue(any("不覆盖 area-latlon" in e for e in report["errors"]),
                        report["errors"])
        entry = report["tile_plan"]["roughness"][0]
        self.assertEqual(entry["coverage"], "not_covered")
        self.assertEqual(entry["missing"], [[24.0, 102.0]])
        self.assertEqual(entry["missing_count"], 1)

    def test_terrain_tiles_only_is_deferred_but_reported(self):
        sheets = {"site": [["E2E站"]],
                  "terrain": [_row("terrain", site="E2E站",
                                   tiles="n25_e085_nasadem")]}
        report = self._run(sheets)
        self.assertTrue(report["ok"], report["errors"])
        terrain_step = [step for step in report["steps"]
                        if step["sheet"] == "terrain"][0]
        self.assertEqual(terrain_step["calls"], [], terrain_step)
        self.assertIn("只声明了分幅", terrain_step.get("deferred", ""), terrain_step)
        entry = report["tile_plan"]["terrain"][0]
        self.assertEqual(entry["tiles"], ["n25_e085_nasadem"])
        self.assertEqual(entry["tile_deg"], 5)
        self.assertEqual(entry["coverage"], "unknown")
        self.assertTrue(any("只声明了分幅，本轮不挂载" in w for w in report["warnings"]),
                        report["warnings"])

    def test_unparsed_names_keep_coverage_unknown(self):
        report = self._run(self._sheets(tiles="N24E099;bogus",
                                        area_latlon="24,99,27,105"))
        self.assertTrue(report["ok"], report["errors"])
        entry = report["tile_plan"]["roughness"][0]
        self.assertEqual(entry["coverage"], "unknown")
        self.assertEqual(entry["unparsed"], ["bogus"])
        self.assertTrue(any("覆盖判定不完整" in w for w in report["warnings"]),
                        report["warnings"])


def _geodata_query(catalog, unreachable=False):
    """假 query_rows：只认 dbo.GeoData 查询，其余 SQL 一律回一个计数。"""
    import re
    calls = []

    def _query_rows(db, sql):
        if "dbo.GeoData" in sql:
            if unreachable:
                raise RuntimeError("Login failed for user 'mup': Password=secret")
            match = re.search(r"Nature\s*=\s*(\d+)", sql)
            nature = int(match.group(1)) if match else 0
            calls.append(nature)
            return [list(row) for row in catalog.get(nature, [])]
        return [["1"]]

    _query_rows.calls = calls
    return _query_rows


class TestGeodataSelectorValidation(unittest.TestCase):
    """geodata 列的资料库校验（2026-11-23）。

    口径与 mup_environment_library.resolve_entry 同源：按 Id 精确匹配，
    匹配不到再按 Title；多义 / 无可挂载来源 / 库里没有 → 硬错误；
    离线（无 query_rows 或无 db）→ 整段跳过，dry-run 仍可用。
    """

    def _tables(self, terrain=None, roughness=None):
        tables = {"site": [{"name": "E2E站", "_row": 2}]}
        if terrain is not None:
            tables["terrain"] = terrain
        if roughness is not None:
            tables["roughness"] = roughness
        return tables

    def _validate(self, tables, query_rows, db="MUPLocalDb_x_verify"):
        errors, warnings = eb.validate_tables(tables, [], query_rows=query_rows, db=db)
        return errors, warnings

    def _geodata_errors(self, errors):
        return [message for message in errors if "geodata" in message]

    def test_hit_by_title_or_id_passes(self):
        catalog = {1: [("G1", "实测地形", "", "F1"), ("G2", "在线地形", "S1", "")]}
        rows = [{"_row": 2, "site": "E2E站", "geodata": "实测地形"},
                {"_row": 3, "site": "E2E站", "geodata": "g2"}]
        errors, _warnings = self._validate(
            self._tables(terrain=rows), _geodata_query(catalog))
        self.assertEqual(self._geodata_errors(errors), [])

    def test_missing_entry_is_hard_error(self):
        catalog = {1: [("G1", "实测地形", "", "F1")]}
        rows = [{"_row": 2, "site": "E2E站", "geodata": "不存在的条目"}]
        errors, _warnings = self._validate(
            self._tables(terrain=rows), _geodata_query(catalog))
        messages = self._geodata_errors(errors)
        self.assertEqual(len(messages), 1, errors)
        self.assertIn("资料库没有该条目", messages[0])
        self.assertIn("请先扫描/导入", messages[0])

    def test_entry_without_source_is_hard_error(self):
        catalog = {1: [("G1", "空条目", "", "")]}
        rows = [{"_row": 2, "site": "E2E站", "geodata": "空条目"}]
        errors, _warnings = self._validate(
            self._tables(terrain=rows), _geodata_query(catalog))
        messages = self._geodata_errors(errors)
        self.assertEqual(len(messages), 1, errors)
        self.assertIn("OGCStream_Id", messages[0])
        self.assertIn("File_Id", messages[0])

    def test_ambiguous_title_is_hard_error(self):
        catalog = {1: [("G1", "同名", "", "F1"), ("G2", "同名", "", "F2")]}
        rows = [{"_row": 2, "site": "E2E站", "geodata": "同名"}]
        errors, _warnings = self._validate(
            self._tables(terrain=rows), _geodata_query(catalog))
        messages = self._geodata_errors(errors)
        self.assertEqual(len(messages), 1, errors)
        self.assertIn("同名条目", messages[0])
        self.assertIn("GeoData.Id", messages[0])

    def test_offline_skips_validation(self):
        rows = [{"_row": 2, "site": "E2E站", "geodata": "库里没有也行"}]
        errors, _warnings = self._validate(self._tables(terrain=rows), None)
        self.assertEqual(self._geodata_errors(errors), [])
        errors, _warnings = self._validate(
            self._tables(terrain=rows), _geodata_query({}), db=None)
        self.assertEqual(self._geodata_errors(errors), [])

    def test_unreachable_db_warns_but_does_not_block(self):
        rows = [{"_row": 2, "site": "E2E站", "geodata": "任意条目"}]
        errors, warnings = self._validate(
            self._tables(terrain=rows), _geodata_query({}, unreachable=True))
        self.assertEqual(self._geodata_errors(errors), [])
        self.assertTrue(any("资料库校验跳过" in w for w in warnings), warnings)
        # 提示里不能带凭据
        self.assertFalse(any("secret" in w for w in warnings), warnings)

    def test_one_query_per_sheet_and_nature(self):
        catalog = {1: [("G1", "实测地形", "", "F1")],
                   2: [("R1", "实测粗糙度", "", "F2")]}
        query = _geodata_query(catalog)
        terrain = [{"_row": 2, "site": "E2E站", "geodata": "实测地形"},
                   {"_row": 3, "site": "E2E站", "geodata": "G1"}]
        roughness = [{"_row": 2, "site": "E2E站", "geodata": "实测粗糙度",
                      "index-file": "ESA2020.txt"},
                     {"_row": 3, "site": "E2E站", "geodata": "R1",
                      "index-file": "ESA2020.txt"}]
        errors, _warnings = self._validate(
            self._tables(terrain=terrain, roughness=roughness), query)
        self.assertEqual(self._geodata_errors(errors), [])
        # 每个 sheet 只查一次（N+1 会变成 4 次）
        self.assertEqual(sorted(query.calls), [1, 2])

    def test_roughness_uses_nature_two(self):
        catalog = {2: [("R1", "实测粗糙度", "", "F2")]}
        rows = [{"_row": 2, "site": "E2E站", "geodata": "实测粗糙度",
                 "index-file": "ESA2020.txt"}]
        query = _geodata_query(catalog)
        errors, _warnings = self._validate(self._tables(roughness=rows), query)
        self.assertEqual(self._geodata_errors(errors), [])
        self.assertEqual(query.calls, [2])

    def _run_chain(self, sheets, query_rows):
        path = _book(sheets)
        self.addCleanup(lambda: path.unlink(missing_ok=True))
        out_dir = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: shutil.rmtree(out_dir, ignore_errors=True))
        return eb.run_chain(path, "MUPLocalDb_x_verify", apply=False,
                            out_dir=out_dir, query_rows=query_rows,
                            runner=_ok_runner)

    def test_run_chain_fails_when_geodata_entry_missing(self):
        """run_chain 的真实校验通道：geodata 查不到 → fail-closed（不调任何接口）。"""
        report = self._run_chain(
            {"site": [["E2E站"]],
             "terrain": [_row("terrain", site="E2E站", geodata="TILE_A")]},
            _geodata_query({1: [("G1", "别的条目", "", "F1")]}))
        self.assertFalse(report["ok"])
        self.assertTrue(
            any("geodata" in message and "资料库没有该条目" in message
                for message in report["errors"]), report["errors"])

    def test_run_chain_accepts_registered_geodata_entry(self):
        report = self._run_chain(
            {"site": [["E2E站"]],
             "terrain": [_row("terrain", site="E2E站", geodata="TILE_A")]},
            _geodata_query({1: [("G1", "TILE_A", "", "F1")]}))
        self.assertTrue(report["ok"], report["errors"])


class TestStackAndExclusiveColumns(unittest.TestCase):
    """同一站点的第 2+ 行挂载必须 stack=true；mount-stream/geodata 与 tif 专属列互斥。

    stack 这条是 W2 真副本库实测补出来的：第二层挂载不置 stack 时，链要到
    写库阶段才以 name_exists 失败（EnvironmentData 撞名），用户在写库日志里
    看不到「这行少填了一个 stack」。
    """

    def _validate(self, terrain=None, roughness=None, sites=("E2E站",)):
        tables = {"site": [{"name": name, "_row": index + 2}
                           for index, name in enumerate(sites)]}
        if terrain is not None:
            tables["terrain"] = terrain
        if roughness is not None:
            tables["roughness"] = roughness
        errors, warnings = eb.validate_tables(
            tables, [Path(tempfile.gettempdir())], query_rows=None, db=None)
        return errors, warnings

    def _stack_errors(self, errors):
        return [message for message in errors if "stack=true" in message]

    def test_second_terrain_mount_without_stack_is_error(self):
        terrain = [
            {"_row": 2, "site": "E2E站", "mount-stream": "NASADEM30m"},
            {"_row": 3, "site": "E2E站", "geodata": "TILE_A"},
        ]
        errors, _warnings = self._validate(terrain=terrain)
        messages = self._stack_errors(errors)
        self.assertEqual(len(messages), 1, errors)
        self.assertIn("第 2 行", messages[0])
        self.assertIn("E2E站", messages[0])
        self.assertIn("name_exists", messages[0])

    def test_second_terrain_mount_with_stack_passes(self):
        terrain = [
            {"_row": 2, "site": "E2E站", "mount-stream": "NASADEM30m"},
            {"_row": 3, "site": "E2E站", "geodata": "TILE_A", "stack": True},
        ]
        errors, _warnings = self._validate(terrain=terrain)
        self.assertEqual(self._stack_errors(errors), [])

    def test_second_roughness_mount_without_stack_is_error(self):
        roughness = [
            {"_row": 2, "site": "E2E站", "source": "ESA10m_2020"},
            {"_row": 3, "site": "E2E站", "geodata": "ROUGH_1"},
        ]
        errors, _warnings = self._validate(roughness=roughness)
        self.assertEqual(len(self._stack_errors(errors)), 1, errors)

    def test_mounts_of_different_sites_need_no_stack(self):
        terrain = [
            {"_row": 2, "site": "E2E站", "mount-stream": "NASADEM30m"},
            {"_row": 3, "site": "别站", "geodata": "TILE_A"},
        ]
        errors, _warnings = self._validate(terrain=terrain,
                                           sites=("E2E站", "别站"))
        self.assertEqual(self._stack_errors(errors), [])

    def test_tiles_only_row_does_not_count_as_mount(self):
        """只声明分幅的行本轮不挂载，不该把「第 2 行」计数顶起来。"""
        terrain = [
            {"_row": 2, "site": "E2E站", "mount-stream": "NASADEM30m"},
            {"_row": 3, "site": "E2E站", "tiles": "N24E099"},
            {"_row": 4, "site": "E2E站", "geodata": "TILE_A", "stack": True},
        ]
        errors, _warnings = self._validate(terrain=terrain)
        self.assertEqual(self._stack_errors(errors), [])

    def test_mount_stream_with_mount_site_is_error(self):
        terrain = [{"_row": 2, "site": "E2E站", "mount-stream": "NASADEM30m",
                    "mount-site": True}]
        errors, _warnings = self._validate(terrain=terrain)
        self.assertTrue(any("mount-site" in message for message in errors), errors)

    def test_geodata_with_wkt_file_is_error(self):
        terrain = [{"_row": 2, "site": "E2E站", "geodata": "TILE_A",
                    "wkt-file": "site.wkt"}]
        errors, _warnings = self._validate(terrain=terrain)
        self.assertTrue(any("wkt-file" in message for message in errors), errors)

    def test_tif_mode_still_allows_mount_site(self):
        """tif 模式带 mount-site 是正路（建站点骨架 + 挂载），不能被新判据误伤。"""
        terrain = [{"_row": 2, "site": "E2E站", "tif": "terrain.tif",
                    "mount-site": True}]
        errors, _warnings = self._validate(terrain=terrain)
        self.assertFalse(any("mount-site" in message for message in errors), errors)


if __name__ == "__main__":
    unittest.main()
