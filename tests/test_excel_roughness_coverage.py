# encoding: utf-8
"""粗糙度挂载层覆盖站点计算域（2026-12-03）的输入期预检契约。

背景：内网 2026-12-02 综合4 的失败是「挂载的粗糙度层不覆盖计算区域」
（MUP GUI 同样显示该区域没有粗糙度）→ 引擎 `surf not available locally`，
随后 `TransferTurbulence` 找不到 Y 值。本预检把同一件事搬到输入期，
用与预览②相同的计算域（Router=1.2·√2·R+2000）和 FootprintJSON 外框判定。

全程假 reader：不连库、不读真实 tif、不起进程。
结论口径（**unknown 绝不当成已覆盖**）：
  · 已知层并集 0% 覆盖 → error（必然白算）；
  · 部分覆盖 / 缺范围 / 缺计算域 → warning；
  · 完全覆盖 → 不产生任何消息。
"""
import json
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import mup_excel_build as eb  # noqa: E402
import mup_environment_plan as mep  # noqa: E402
import mup_terrain_import as mti  # noqa: E402

SITE = "站点A"
CENTER_X = 40528000.0
CENTER_Y = 4966060.0
RADIUS = 7372.911
EPSG = 4528

# 站点 (40528000, 4966060) / R=7372.911 的计算域（无绘图行时为 中心±Router）：
#   W120.170175 E120.538795 S44.698219 N44.960530
COVER_ALL = (120.0, 44.6, 120.7, 45.0)
COVER_WEST_HALF = (120.0, 44.6, 120.35, 45.0)
COVER_EAST_HALF = (120.35, 44.6, 120.7, 45.0)
FAR_AWAY = (100.0, 40.0, 101.0, 41.0)


def _polygon(box):
    west, south, east, north = box
    return json.dumps({"type": "Polygon", "coordinates": [[
        [west, south], [east, south], [east, north], [west, north],
        [west, south]]]})


def _site_row(**overrides):
    row = {"name": SITE, "_row": 2,
           "center-x": CENTER_X, "center-y": CENTER_Y,
           "radius": RADIUS, "epsg": EPSG}
    row.update(overrides)
    return row


def _geodata_row(row, selector, footprint_json=None, **extra):
    out = {"_row": row, "site": SITE, "geodata": selector}
    out.update(extra)
    return out


def _catalog_row(entry_id, title, footprint_json, ogc="s-1", file_id=""):
    return [entry_id, title, ogc, file_id, footprint_json]


def _reader(*, catalog=None, site_geometry=None):
    """按 SQL 路由的假读通道：GeoData 目录 / Sites 几何 / 其余探针。

    site_geometry: [CenterX, CenterY, Radius, Projection]（既有站点兜底）。
    """
    catalog = catalog or []

    def _query(db, sql):
        if "FROM dbo.GeoData" in sql:
            return [list(row) for row in catalog]
        if "FROM dbo.Sites" in sql:
            return [list(site_geometry)] if site_geometry is not None else []
        return [["1"]]

    return _query


def _tables(roughness=None, site=None, mapping=None):
    tables = {"site": site if site is not None else [_site_row()]}
    if roughness is not None:
        tables["roughness"] = roughness
    if mapping is not None:
        tables["mapping"] = mapping
    return tables


def _validate(tables, reader):
    errors, warnings = eb.validate_tables(
        tables, [Path(".")], query_rows=reader, db="MUPLocalDb_verify")
    return errors, warnings


def _coverage_messages(messages):
    return [message for message in messages
            if "粗糙度" in message and ("覆盖" in message or "surf" in message)]


class RoughnessCoverageTest(unittest.TestCase):
    def test_covering_geodata_layer_produces_no_message(self):
        reader = _reader(catalog=[_catalog_row("G1", "覆盖层", _polygon(COVER_ALL))])
        errors, warnings = _validate(
            _tables(roughness=[_geodata_row(2, "G1")]), reader)
        self.assertEqual(errors, [], errors)
        self.assertEqual(_coverage_messages(warnings), [], warnings)

    def test_layer_outside_domain_is_error_with_engine_consequence(self):
        reader = _reader(catalog=[_catalog_row("G1", "远处层", _polygon(FAR_AWAY))])
        errors, warnings = _validate(
            _tables(roughness=[_geodata_row(2, "G1")]), reader)
        messages = _coverage_messages(errors)
        self.assertEqual(len(messages), 1, errors)
        self.assertIn("不覆盖", messages[0])
        self.assertIn("surf not available locally", messages[0])
        self.assertIn("TransferTurbulence", messages[0])
        self.assertIn("远处层", messages[0])
        # 错误里带计算域经纬度，便于核对 EPSG 是否用错
        self.assertIn("120.1", messages[0])

    def test_two_layers_union_covers_domain(self):
        reader = _reader(catalog=[
            _catalog_row("W", "西半幅", _polygon(COVER_WEST_HALF)),
            _catalog_row("E", "东半幅", _polygon(COVER_EAST_HALF)),
        ])
        errors, warnings = _validate(_tables(roughness=[
            _geodata_row(2, "W"),
            _geodata_row(3, "E", stack=True),
        ]), reader)
        self.assertEqual(errors, [], errors)
        self.assertEqual(_coverage_messages(warnings), [], warnings)

    def test_partial_coverage_is_warning_with_ratio(self):
        reader = _reader(catalog=[
            _catalog_row("W", "西半幅", _polygon(COVER_WEST_HALF))])
        errors, warnings = _validate(
            _tables(roughness=[_geodata_row(2, "W")]), reader)
        self.assertEqual(_coverage_messages(errors), [], errors)
        messages = _coverage_messages(warnings)
        self.assertEqual(len(messages), 1, warnings)
        self.assertIn("只覆盖", messages[0])
        self.assertIn("surf not available locally", messages[0])
        self.assertRegex(messages[0], r"\d+%")

    def test_entry_without_footprint_is_unknown_warning_not_error(self):
        reader = _reader(catalog=[_catalog_row("G1", "无范围层", "")])
        errors, warnings = _validate(
            _tables(roughness=[_geodata_row(2, "G1")]), reader)
        self.assertEqual(errors, [], errors)
        messages = _coverage_messages(warnings)
        self.assertEqual(len(messages), 1, warnings)
        self.assertIn("无法核实", messages[0])
        self.assertIn("FootprintJSON", messages[0])

    def test_source_mode_has_no_queryable_footprint(self):
        """只有内置 OGC 源：预览②也不声称覆盖 → 不产生覆盖消息（不冒充不覆盖）。"""
        reader = _reader()
        errors, warnings = _validate(
            _tables(roughness=[{"_row": 2, "site": SITE,
                                "source": "ESA10m_2020"}]), reader)
        self.assertEqual(errors, [], errors)
        self.assertEqual(_coverage_messages(warnings), [], warnings)

    def test_offline_validation_skips_coverage(self):
        """无读通道（离线 dry-run）时整段跳过，不产生伪覆盖结论。"""
        errors, warnings = eb.validate_tables(
            _tables(roughness=[_geodata_row(2, "G1")]), [Path(".")],
            query_rows=None, db=None)
        self.assertEqual(errors, [], errors)
        self.assertEqual(_coverage_messages(warnings), [], warnings)

    def test_missing_site_geometry_is_unknown_not_covered(self):
        reader = _reader(catalog=[_catalog_row("G1", "层", _polygon(COVER_ALL))])
        errors, warnings = _validate(_tables(
            site=[{"name": SITE, "_row": 2}],
            roughness=[_geodata_row(2, "G1")],
        ), reader)
        self.assertEqual(errors, [], errors)
        messages = _coverage_messages(warnings)
        self.assertEqual(len(messages), 1, warnings)
        self.assertIn("未核实", messages[0])
        self.assertIn("不会默认通过", messages[0])

    def test_site_projection_read_failure_is_unknown_warning(self):
        """库内 Sites 读取失败：只 warning（读不到 ≠ 不覆盖），不误拦链。"""
        def _query(db, sql):
            if "FROM dbo.GeoData" in sql:
                return [[*_catalog_row("G1", "层", _polygon(COVER_ALL))]]
            if "FROM dbo.Sites" in sql:
                raise RuntimeError("network unreachable")
            return [["1"]]
        errors, warnings = _validate(_tables(
            site=[{"name": SITE, "_row": 2}],
            roughness=[_geodata_row(2, "G1")],
        ), _query)
        self.assertEqual(errors, [], errors)
        messages = _coverage_messages(warnings)
        self.assertEqual(len(messages), 1, warnings)
        self.assertIn("读取失败", messages[0])

    def test_existing_site_projection_is_used_when_workbook_lacks_epsg(self):
        """site 页只写名字：用库内 Sites.Projection WKT 反算计算域（既有站点重跑）。

        远处条目 → 仍是 error，证明 WKT 兜底真的参与了判定，不是永远 unknown。
        """
        wkt = mti.build_prefixed_gk_wkt(EPSG)
        reader = _reader(
            catalog=[_catalog_row("G1", "远处层", _polygon(FAR_AWAY))],
            site_geometry=[CENTER_X, CENTER_Y, RADIUS, wkt])
        errors, warnings = _validate(_tables(
            site=[{"name": SITE, "_row": 2}],
            roughness=[_geodata_row(2, "G1")],
        ), reader)
        messages = _coverage_messages(errors)
        self.assertEqual(len(messages), 1, errors)
        self.assertIn("不覆盖", messages[0])

    def test_mapping_rect_narrows_the_checked_domain(self):
        """有绘图行时按真实绘图框判（与预览②一致），不用外圆方形。

        绘图框 W120.2906 E120.4176 S44.7843 N44.8747；覆盖它的条目在
        「外圆方形」口径下会因西南/西北角越界被判 outside——这正是误报来源。
        """
        mapping = [{"_row": 2, "site": SITE,
                    "nw-x": CENTER_X - 5000, "nw-y": CENTER_Y - 5000,
                    "se-x": CENTER_X + 5000, "se-y": CENTER_Y + 5000}]
        reader = _reader(catalog=[
            _catalog_row("G1", "绘图框层", _polygon((120.2, 44.7, 120.5, 44.96)))])
        errors, warnings = _validate(_tables(
            roughness=[_geodata_row(2, "G1")], mapping=mapping), reader)
        self.assertEqual(errors, [], errors)
        self.assertEqual(_coverage_messages(warnings), [], warnings)

    def test_tif_layer_uses_local_raster_bounds(self):
        """tif 行的范围来自文件 GeoKeys（与预览②同一个 local_raster_bounds）。"""
        import tempfile
        handle = tempfile.NamedTemporaryFile(suffix=".tif", delete=False)
        handle.close()
        self.addCleanup(lambda: Path(handle.name).unlink(missing_ok=True))
        reader = _reader()
        with mock.patch.object(
                mep, "local_raster_bounds",
                return_value={"west": COVER_ALL[0], "south": COVER_ALL[1],
                              "east": COVER_ALL[2], "north": COVER_ALL[3]}):
            errors, warnings = _validate(_tables(roughness=[{
                "_row": 2, "site": SITE, "tif": handle.name,
                "target-epsg": EPSG, "info-type": "roughvalue",
            }]), reader)
        self.assertEqual(errors, [], errors)
        self.assertEqual(_coverage_messages(warnings), [], warnings)

    def test_tif_that_cannot_be_read_is_unknown_warning(self):
        import tempfile
        handle = tempfile.NamedTemporaryFile(suffix=".tif", delete=False)
        handle.close()
        self.addCleanup(lambda: Path(handle.name).unlink(missing_ok=True))
        reader = _reader()
        with mock.patch.object(mep, "local_raster_bounds",
                               return_value=None):
            errors, warnings = _validate(_tables(roughness=[{
                "_row": 2, "site": SITE, "tif": handle.name,
                "target-epsg": EPSG, "info-type": "roughvalue",
            }]), reader)
        self.assertEqual(errors, [], errors)
        messages = _coverage_messages(warnings)
        self.assertEqual(len(messages), 1, warnings)
        self.assertIn("无法核实", messages[0])


class GeodataRoughnessIndexPreflightTest(unittest.TestCase):
    """文件型 geodata + 默认 Index 必须有对照表：dry-run 就要拦下。

    写者对 geodata=文件型 没有官方 ini 自动配对；此前工作簿校验只查 tif 模式，
    内网 2026-12-08 出现 dry-run 通过、apply 才 EXIT_INPUT。
    """

    def _catalog_index_error(self, row, catalog):
        reader = _reader(catalog=catalog)
        errors, _warnings = _validate(_tables(roughness=[row]), reader)
        return [e for e in errors if "文件型粗糙度" in e]

    def test_file_entry_without_index_is_error(self):
        row = _geodata_row(2, "G1")
        messages = self._catalog_index_error(row, [
            _catalog_row("G1", "ESA_WorldCover_N36E117", None,
                         ogc="", file_id="f-1")])
        self.assertEqual(len(messages), 1, messages)
        self.assertIn("index-file", messages[0])
        self.assertIn("ESA2020.txt", messages[0])

    def test_ogc_entry_without_index_uses_official_pairing(self):
        row = _geodata_row(2, "G1")
        messages = self._catalog_index_error(row, [
            _catalog_row("G1", "ESA10m_2020", None, ogc="s-1", file_id="")])
        self.assertEqual(messages, [])

    def test_file_entry_with_explicit_index_or_direct_values_passes(self):
        catalog = [_catalog_row("G1", "ESA_WorldCover", None,
                                ogc="", file_id="f-1")]
        with_index = _geodata_row(2, "G1", **{"index-file": "ESA2020.txt"})
        self.assertEqual(self._catalog_index_error(with_index, catalog), [])
        direct = _geodata_row(2, "G1", **{"info-type": "roughvalue"})
        self.assertEqual(self._catalog_index_error(direct, catalog), [])

    def test_offline_catalog_does_not_guess(self):
        """库不可达（catalog=None）时不凭猜测拦；写者 apply 仍 fail-closed。"""
        errors, _warnings = _validate(
            _tables(roughness=[_geodata_row(2, "G1")]), _reader(catalog=[]))
        self.assertEqual([e for e in errors if "文件型粗糙度" in e], [])


class GeodataCatalogFootprintTest(unittest.TestCase):
    def test_catalog_carries_sanitized_footprint_column(self):
        sql = eb._geodata_catalog_sql(eb.GEODATA_NATURE_ROUGHNESS)
        self.assertIn("FootprintJSON", sql)
        self.assertIn("N'|'", sql)

    def test_old_four_column_rows_still_parse(self):
        """旧假读通道/旧列形状只吐 4 列时补空列，footprint 按 unknown 处理。"""
        catalog = eb.geodata_catalog(
            lambda db, sql: [["G1", "TITLE", "S1", "F1"]],
            "MUPLocalDb_verify", eb.GEODATA_NATURE_ROUGHNESS)
        self.assertEqual(catalog[0]["footprint_json"], "")


if __name__ == "__main__":
    unittest.main()