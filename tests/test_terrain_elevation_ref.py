# encoding: utf-8
"""资料库地形只读参考 tif：解析 / 取回 / 校验 / 缓存复用。"""
import hashlib
import os
import shutil
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import mup_terrain_elevation_ref as mter
import mup_vault_write as mvw


def _md5(payload):
    return hashlib.md5(payload).hexdigest().upper()


class ResolveFileRefsTests(unittest.TestCase):
    def _entry(self, **kwargs):
        base = {"kind": "file", "title": "分幅A", "file_id": "fid-1"}
        base.update(kwargs)
        return SimpleNamespace(**base)

    def test_file_ogc_and_unreachable_are_reported_separately(self):
        def resolve(_db, selector, _nature):
            if selector == "geo-file":
                return self._entry()
            if selector == "geo-ogc":
                return self._entry(kind="ogc", title="在线A", file_id="")
            raise RuntimeError("库不可达")

        with patch.object(mter.mel, "resolve_entry", side_effect=resolve), \
                patch.object(mter, "_file_meta",
                             return_value=(r"DATAFILES\OROGRAPHY\a.tif",
                                           128, "A" * 32)):
            refs, errors = mter.resolve_file_refs(
                "MUPDB_verify", ["geo-file", "geo-ogc", "geo-missing"])

        self.assertEqual(len(refs), 1)
        self.assertEqual(refs[0].rel_path, r"DATAFILES\OROGRAPHY\a.tif")
        self.assertEqual(refs[0].md5_hex, "A" * 32)
        self.assertEqual(len(errors), 2)
        self.assertTrue(any("在线流（OGC）" in text for text in errors), errors)
        self.assertTrue(any("库不可达" in text for text in errors), errors)

    def test_non_md5_hash_length_is_not_guessed(self):
        rows = [[r"DATAFILES\OROGRAPHY\a.tif", "128", "A" * 64]]
        with patch.object(mter.mw, "_query_rows", return_value=rows):
            rel, size, md5_hex = mter._file_meta("MUPDB_verify", "fid-1")
        self.assertEqual(rel, r"DATAFILES\OROGRAPHY\a.tif")
        self.assertEqual(size, 128)
        self.assertEqual(md5_hex, "", "非 16 字节 MD5 口径的 Hash 不能拿来对账")

    def test_empty_size_is_rejected(self):
        rows = [[r"DATAFILES\OROGRAPHY\a.tif", "0", ""]]
        with patch.object(mter.mw, "_query_rows", return_value=rows):
            with self.assertRaises(mter.ElevationRefError):
                mter._file_meta("MUPDB_verify", "fid-1")


class EnsureCachedTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="elev_ref_")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.vault = os.path.join(self.tmp, "vault")
        self.cache = os.path.join(self.tmp, "cache")
        rel = os.path.join("DATAFILES", "OROGRAPHY", "a.tif")
        source = os.path.join(self.vault, rel)
        os.makedirs(os.path.dirname(source), exist_ok=True)
        self.payload = b"TERRAIN-BYTES" * 100
        with open(source, "wb") as handle:
            handle.write(self.payload)
        self.ref = mter.TerrainFileRef(
            selector="geo-file", title="分幅A", file_id="fid-1",
            rel_path=r"DATAFILES\OROGRAPHY\a.tif",
            size=len(self.payload), md5_hex=_md5(self.payload))

    def _backend(self):
        return mvw.build(self.vault)

    def test_download_verify_and_reuse(self):
        backend = self._backend()
        try:
            path, downloaded = mter.ensure_cached(self.ref, backend, self.cache)
            self.assertTrue(downloaded)
            with open(path, "rb") as handle:
                self.assertEqual(handle.read(), self.payload)
            path2, downloaded2 = mter.ensure_cached(self.ref, backend, self.cache)
        finally:
            backend.close()
        self.assertEqual(path, path2)
        self.assertFalse(downloaded2, "校验通过的缓存不应重复取回")

    def test_corrupted_cache_is_redownloaded(self):
        backend = self._backend()
        try:
            path, _ = mter.ensure_cached(self.ref, backend, self.cache)
            # 同尺寸坏字节 + 新 mtime：sidecar 失配 → 必须重算 MD5 并重取。
            with open(path, "wb") as handle:
                handle.write(b"X" * len(self.payload))
            os.utime(path, None)
            fixed, downloaded = mter.ensure_cached(self.ref, backend, self.cache)
        finally:
            backend.close()
        self.assertTrue(downloaded)
        with open(fixed, "rb") as handle:
            self.assertEqual(handle.read(), self.payload)

    def test_md5_mismatch_fails_closed_and_removes_cache(self):
        bad = mter.TerrainFileRef(
            selector="geo-file", title="分幅A", file_id="fid-1",
            rel_path=self.ref.rel_path, size=self.ref.size,
            md5_hex="B" * 32)
        backend = self._backend()
        try:
            with self.assertRaises(mter.ElevationRefError) as caught:
                mter.ensure_cached(bad, backend, self.cache)
        finally:
            backend.close()
        self.assertIn("MD5", str(caught.exception))
        self.assertFalse(mter.cache_path(self.cache, bad).exists())

    def test_size_mismatch_fails_closed(self):
        bad = mter.TerrainFileRef(
            selector="geo-file", title="分幅A", file_id="fid-1",
            rel_path=self.ref.rel_path, size=self.ref.size + 1,
            md5_hex=self.ref.md5_hex)
        backend = self._backend()
        try:
            with self.assertRaises(mter.ElevationRefError) as caught:
                mter.ensure_cached(bad, backend, self.cache)
        finally:
            backend.close()
        self.assertIn("字节数不符", str(caught.exception))

    def test_prepare_requires_vault_root(self):
        with patch.object(mter, "resolve_file_refs",
                          return_value=([self.ref], [])):
            result = mter.prepare_elevation_refs(
                "MUPDB_verify", ["geo-file"], "", self.cache)
        self.assertEqual(result["paths"], [])
        self.assertTrue(any("vault 根" in text for text in result["errors"]),
                        result["errors"])

    def test_prepare_returns_validated_paths(self):
        with patch.object(mter, "resolve_file_refs",
                          return_value=([self.ref], [])):
            result = mter.prepare_elevation_refs(
                "MUPDB_verify", ["geo-file"], self.vault, self.cache)
        self.assertEqual(result["errors"], [])
        self.assertEqual(len(result["paths"]), 1)
        self.assertEqual(len(result["downloaded"]), 1)
        self.assertTrue(os.path.isfile(result["paths"][0]))


if __name__ == "__main__":
    unittest.main()
