# encoding: utf-8
"""mup_environment_library 只读扫描/解析测试（假库 + 临时 vault 目录，不连库、不写库）。"""
import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import mup_environment_library as mel  # noqa: E402
import mup_weather_import as mw  # noqa: E402

DB = "MUPLocalDb_envlib_verify"

# GeoData 扫描 SELECT 的列序（15 列；Description 不读，避免 sqlcmd 默认宽裁剪）：
# Id, Title, Nature, FileName, FileExtension, Epsg, Discriminator, File_Id, OGCStream_Id,
# Files.Path, Files.DisplayName, Files.Discriminator, OgcStream.IdOgcData,
# OgcStream.DisplayName, Size
GEO_ORO_OGC = ["g-oro-ogc", "NASADEM30m", "1", "", "", "0", "MTDGeoDataOGC", "",
               "s-oro-1", "", "", "", "oro:NASADEM", "NASADEM30m", "0"]
GEO_ORO_FILE = ["g-oro-file", "TILE_A", "1", "tile_a.tif", "5", "4531", "MTDGeoDataFile",
                "f-oro-1", "", r"DATAFILES\OROGRAPHY\tile_a.tif", "tile_a.tif",
                "MTDFileOrography", "", "", "123456"]
GEO_ORO_BROKEN = ["g-oro-broken", "BROKEN", "1", "", "", "0", "MTDGeoDataFile", "", "",
                  "", "", "", "", "", "0"]
GEO_ROUGH_OGC = ["g-rough-ogc", "ESA10m_2020", "2", "", "", "0", "MTDGeoDataOGC", "",
                 "s-rough-1", "", "", "", "rough:WC10_2020", "ESA10m_2020", "0"]
GEO_ROUGH_FILE = ["g-rough-file", "ROUGH_TILE_1", "2", "rough1.tif", "5", "0",
                  "MTDGeoDataFile", "f-rough-1", "", r"DATAFILES\ROUGHNESS\rough1.tif",
                  "rough1.tif", "MTDFileRoughness", "", "", "100"]


def fake_db(rows):
    def _fake(db, sql, timeout=120, var_width=None):
        if "FROM dbo.GeoData g" not in sql:
            raise AssertionError("假库只准备了 GeoData 查询:\n" + sql)
        want = "g.Nature = 2" if "g.Nature = 2" in sql else "g.Nature = 1"
        return [r for r in rows if (r[2] == "2") == (want.endswith("2"))]
    return _fake


class TestScanDb(unittest.TestCase):
    ROWS = [GEO_ORO_OGC, GEO_ORO_FILE, GEO_ORO_BROKEN, GEO_ROUGH_OGC, GEO_ROUGH_FILE]

    def _scan(self, nature):
        with mock.patch.object(mw, "_query_rows", side_effect=fake_db(self.ROWS)):
            return mel.scan_db(DB, nature)

    def test_terrain_entries_keep_ogc_file_and_unknown_distinct(self):
        entries = self._scan(mel.NATURE_TERRAIN)
        self.assertEqual([e.id for e in entries], ["g-oro-ogc", "g-oro-file", "g-oro-broken"])
        by_id = {e.id: e for e in entries}
        self.assertEqual(by_id["g-oro-ogc"].kind, "ogc")
        self.assertEqual(by_id["g-oro-ogc"].ogc_stream_id, "s-oro-1")
        self.assertEqual(by_id["g-oro-ogc"].idogc, "oro:NASADEM")
        self.assertEqual(by_id["g-oro-file"].kind, "file")
        self.assertEqual(by_id["g-oro-file"].file_id, "f-oro-1")
        self.assertEqual(by_id["g-oro-file"].file_name, "tile_a.tif")
        self.assertEqual(by_id["g-oro-file"].epsg, 4531)
        self.assertEqual(by_id["g-oro-file"].size, 123456)
        self.assertEqual(by_id["g-oro-broken"].kind, "unknown")
        self.assertTrue(by_id["g-oro-broken"].note)

    def test_roughness_entries_use_same_catalog_with_nature_filter(self):
        entries = self._scan(mel.NATURE_ROUGHNESS)
        self.assertEqual([e.id for e in entries], ["g-rough-ogc", "g-rough-file"])
        self.assertTrue(all(e.nature == mel.NATURE_ROUGHNESS for e in entries))
        self.assertEqual(entries[1].discriminator, "MTDGeoDataFile")

    def test_label_marks_kind_and_epsg(self):
        entries = self._scan(mel.NATURE_TERRAIN)
        self.assertIn("[在线]", entries[0].label())
        self.assertIn("[文件]", entries[1].label())
        self.assertIn("EPSG:4531", entries[1].label())
        self.assertIn("tile_a.tif", entries[1].label())

    def test_unknown_nature_is_input_error(self):
        with self.assertRaises(mel.LibraryError) as ctx:
            mel.scan_db(DB, 9)
        self.assertEqual(ctx.exception.code, mw.ImportCode.INPUT)

    def test_scan_select_sanitizes_pipe_and_skips_description(self):
        """文本列必须净化 `|`/换行（sqlcmd 分列），且不读长文本 Description。"""
        captured = {}

        def _fake(db, sql, timeout=120, var_width=None):
            captured["sql"] = sql
            return []

        with mock.patch.object(mw, "_query_rows", side_effect=_fake):
            mel.scan_db(DB, mel.NATURE_TERRAIN)
        sql = captured["sql"]
        self.assertGreaterEqual(sql.count("REPLACE("), 6)
        self.assertNotIn("g.Description", sql)


class TestResolveEntry(unittest.TestCase):
    ROWS = [GEO_ORO_OGC, GEO_ORO_FILE, GEO_ORO_BROKEN]

    def _resolve(self, selector):
        with mock.patch.object(mw, "_query_rows", side_effect=fake_db(self.ROWS)):
            return mel.resolve_entry(DB, selector, mel.NATURE_TERRAIN)

    def test_resolve_by_title_and_id(self):
        self.assertEqual(self._resolve("TILE_A").file_id, "f-oro-1")
        self.assertEqual(self._resolve("g-oro-ogc").ogc_stream_id, "s-oro-1")
        self.assertEqual(self._resolve("tile_a").file_id, "f-oro-1")   # 大小写无关

    def test_raw_pipe_title_matches_sanitized_catalog_entry(self):
        """目录 SQL 把标题里的 `|` 净化为 `¦`；手输原始标题要能命中同一条目。"""
        rows = self.ROWS + [GEO_ORO_FILE[:1] + ["T1¦T2"] + GEO_ORO_FILE[2:]]
        rows[-1][0] = "g-oro-pipe"
        rows[-1][7] = "f-oro-pipe"
        with mock.patch.object(mw, "_query_rows", side_effect=fake_db(rows)):
            entry = mel.resolve_entry(DB, "T1|T2", mel.NATURE_TERRAIN)
        self.assertEqual(entry.file_id, "f-oro-pipe")

    def test_unknown_selector_is_precondition_with_available_titles(self):
        with self.assertRaises(mel.LibraryError) as ctx:
            self._resolve("NOPE")
        self.assertEqual(ctx.exception.code, mw.ImportCode.PRECONDITION)
        self.assertIn("NASADEM30m", ctx.exception.message)

    def test_entry_without_source_is_precondition(self):
        with self.assertRaises(mel.LibraryError) as ctx:
            self._resolve("BROKEN")
        self.assertEqual(ctx.exception.code, mw.ImportCode.PRECONDITION)
        self.assertIn("没有可挂载的来源", ctx.exception.message)

    def test_ambiguous_title_is_refused_not_first_wins(self):
        rows = self.ROWS + [GEO_ORO_FILE[:1] + ["TILE_A"] + GEO_ORO_FILE[2:]]
        rows[-1][0] = "g-oro-file-2"
        rows[-1][7] = "f-oro-2"
        with mock.patch.object(mw, "_query_rows", side_effect=fake_db(rows)):
            with self.assertRaises(mel.LibraryError) as ctx:
                mel.resolve_entry(DB, "TILE_A", mel.NATURE_TERRAIN)
        self.assertEqual(ctx.exception.code, mw.ImportCode.INPUT)
        self.assertIn("2 行", ctx.exception.message)

    def test_other_nature_selector_is_not_matched(self):
        with mock.patch.object(mw, "_query_rows", side_effect=fake_db(self.ROWS)):
            with self.assertRaises(mel.LibraryError):
                mel.resolve_entry(DB, "ROUGH_TILE_1", mel.NATURE_TERRAIN)


class TestScanVault(unittest.TestCase):
    def _make_vault(self, root: Path) -> None:
        base = root / "DATAFILES"
        (base / "OROGRAPHY" / "tileB").mkdir(parents=True)
        (base / "OROGRAPHY" / "tile_a.tif").write_bytes(b"tif")
        (base / "OROGRAPHY" / "tileB" / "tile_b.tiff").write_bytes(b"tif2")
        (base / "OROGRAPHY" / "notes.txt").write_text("ignore", encoding="utf-8")
        (base / "ROUGHNESS").mkdir(parents=True)
        (base / "ROUGHNESS" / "rough1.tif").write_bytes(b"r")

    def test_scan_vault_recurses_and_filters_extensions(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._make_vault(root)
            entries = mel.scan_vault(str(root), mel.NATURE_TERRAIN)
        names = sorted(e.file_name for e in entries)
        self.assertEqual(names, ["tile_a.tif", "tile_b.tiff"])
        self.assertTrue(all(e.kind == "vault" and not e.registered for e in entries))
        self.assertTrue(all("需先在 MUP 资料库导入" in e.note for e in entries))
        self.assertTrue(all(e.absolute_path for e in entries))

    def test_scan_vault_limit_is_explicit_not_silent(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._make_vault(root)
            entries = mel.scan_vault(str(root), mel.NATURE_TERRAIN, limit=1)
        self.assertEqual(len(entries), 1)
        self.assertIn("只显示前 1 个", entries[0].note)

    def test_missing_vault_root_degrades_to_empty(self):
        self.assertEqual(mel.scan_vault(r"Z:\no\such\dir", mel.NATURE_TERRAIN), [])
        self.assertEqual(mel.scan_vault(None, mel.NATURE_TERRAIN), [])

    def test_scan_dedupes_registered_file_by_relative_path(self):
        """已登记文件（同一相对路径）只保留 GeoData 条目：vault 里不再重复列出。

        去重键是 **vault 相对路径**（反斜杠 + normcase），不是 basename：
        不同子目录的同名文件是不同文件，按 basename 去重会把未登记的那个藏起来
        （W6 复审 P2-1）。
        """
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._make_vault(root)
            with mock.patch.object(mw, "_query_rows",
                                   side_effect=fake_db([GEO_ORO_FILE])):
                entries = mel.scan(DB, mel.NATURE_TERRAIN, vault_root=str(root))
        names = sorted(e.file_name for e in entries)
        # tile_a.tif 已登记：只保留 GeoData 条目；tile_b.tiff 未登记：仍列为 vault
        self.assertEqual(names, ["tile_a.tif", "tile_b.tiff"])
        by_name = {e.file_name: e for e in entries}
        self.assertEqual(by_name["tile_a.tif"].kind, "file")
        self.assertEqual(by_name["tile_b.tiff"].kind, "vault")
        # 已登记的那个路径只出现一次（库内条目），没有第二份 vault 条目
        same = [e for e in entries
                if e.file_name == "tile_a.tif" and e.kind == "vault"]
        self.assertEqual(same, [])

    def test_scan_keeps_same_name_files_in_different_subdirs(self):
        """不同子目录的同名文件都要出现在列表里（basename 相同不再互相隐藏）。"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            base = root / "DATAFILES" / "OROGRAPHY"
            (base / "tileA").mkdir(parents=True)
            (base / "tileB").mkdir(parents=True)
            (base / "tileA" / "same.tif").write_bytes(b"a")
            (base / "tileB" / "same.tif").write_bytes(b"b")
            entries = mel.scan(None, mel.NATURE_TERRAIN, vault_root=str(root))
        rels = sorted(e.file_path for e in entries)
        self.assertEqual(rels, [r"DATAFILES\OROGRAPHY\tileA\same.tif",
                                r"DATAFILES\OROGRAPHY\tileB\same.tif"])
        self.assertTrue(all(e.kind == "vault" for e in entries))

    def test_scan_hides_vault_entry_already_registered_at_same_path(self):
        """同相对路径已登记 → vault 条目不再重复出现（登记态仍显示库内条目）。"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._make_vault(root)
            with mock.patch.object(mw, "_query_rows",
                                   side_effect=fake_db([GEO_ORO_FILE])):
                entries = mel.scan(DB, mel.NATURE_TERRAIN, vault_root=str(root))
        paths = [e.file_path for e in entries if e.kind == "vault"]
        self.assertNotIn(r"DATAFILES\OROGRAPHY\tile_a.tif", paths)
        registered = [e for e in entries
                      if e.kind == "file" and e.file_name == "tile_a.tif"]
        self.assertEqual(len(registered), 1)
        self.assertEqual(registered[0].file_path, r"DATAFILES\OROGRAPHY\tile_a.tif")

    def test_scan_without_db_scans_vault_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._make_vault(root)
            entries = mel.scan(None, mel.NATURE_ROUGHNESS, vault_root=str(root))
        self.assertEqual([e.file_name for e in entries], ["rough1.tif"])


class TestCli(unittest.TestCase):
    def test_cli_json_lists_entries_and_never_writes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            TestScanVault()._make_vault(root)
            buf = io.StringIO()
            with mock.patch.object(mw, "_query_rows",
                                   side_effect=fake_db([GEO_ORO_OGC, GEO_ORO_FILE])), \
                    mock.patch.object(mw, "_run_sql",
                                      side_effect=AssertionError("只读扫描不能写库")), \
                    redirect_stdout(buf):
                code = mel.main(["--db", DB, "--kind", "terrain",
                                 "--vault-root", str(root), "--json"])
        self.assertEqual(code, 0)
        payload = json.loads(buf.getvalue())
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["count"], 3)
        kinds = sorted(e["kind"] for e in payload["entries"])
        self.assertEqual(kinds, ["file", "ogc", "vault"])

    def test_cli_scan_failure_is_typed_exit(self):
        buf = io.StringIO()
        with mock.patch.object(mel, "scan",
                               side_effect=mel.LibraryError(mw.ImportCode.DB_GUARD, "无法读取目录")), \
                redirect_stdout(buf):
            code = mel.main(["--db", DB, "--kind", "terrain", "--json"])
        self.assertEqual(code, 2)
        payload = json.loads(buf.getvalue())
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["code"], mw.ImportCode.DB_GUARD)
        self.assertIn("无法读取目录", payload["message"])


if __name__ == "__main__":
    unittest.main()
