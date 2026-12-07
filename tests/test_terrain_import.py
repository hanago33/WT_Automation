# encoding: utf-8
"""mup_terrain_import 纯函数测试（不写库、不写 vault、不触 MUP）。

数据库写测只在副本库（MUPLocalDb_*_verify，见
99_synthesis/2026-11-04-terrain-import-api-zcode.md）。
金样 FootprintJSON 四角值取自生产 MUPLocalDb GUI 金样（只读查询，2026-11-04）。
"""
import hashlib
import math
import os
import struct
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import mup_terrain_import as t

# 金样 FootprintJSON 四角（NW,NE,SE,SW）——生产 MUPLocalDb dbo.GeoData 只读观测
GOLD_CORNERS = [
    (129.57474541486596, 46.518838730807843),
    (129.75183239665461, 46.517811826286447),
    (129.7494390261937, 46.343483097757868),
    (129.57291569321518, 46.344503806109508),
]
GOLD_TIEPOINT = (43544111.17029979, 5153911.16993208)   # 金样 tif ModelTiepoint (0,0)
GOLD_W, GOLD_H, GOLD_SCALE = 906, 1292, 15.0


def _write_tif(path: Path, width=GOLD_W, height=GOLD_H, sx=GOLD_SCALE, sy=GOLD_SCALE,
               tie=GOLD_TIEPOINT, projected_epsg=None, user_defined=True,
               nodata="-32767", bigtiff=False, bad_magic=False, with_geo=True,
               linear_unit=9001, angular_unit=None, raster_type=None,
               geographic_epsg=None):
    """合成最小 GeoTIFF（float32、单条带、GeoKeys 与金样同形态）。

    raster_type: GTRasterTypeGeoKey（1=PixelIsArea、2=PixelIsPoint）；缺省时
    user-defined 夹具照金样写 2，其余照 GDAL 常态写 1。geographic_epsg 给值时
    生成「只有地理 GeoKeys（1024=2 + 2048）」的经纬度 tif，不写 3072。
    """
    geokeys = []
    doubles = []
    if with_geo:
        if geographic_epsg is not None:
            geokeys = [
                (1024, 0, 1, 2), (1025, 0, 1, raster_type or 1),
                (2048, 0, 1, int(geographic_epsg)),
            ]
        elif user_defined:
            geokeys = [
                (1024, 0, 1, 1), (1025, 0, 1, raster_type or 2),
                (2048, 0, 1, 4326), (2056, 0, 1, 7030),
                (3072, 0, 1, 32767), (3075, 0, 1, 1), (3076, 0, 1, linear_unit),
                (3080, 0, 1, 129), (3082, 34736, 1, 0), (3092, 34736, 1, 1),
            ]
            doubles = [43500000.0, 1.0]
        else:
            geokeys = [
                (1024, 0, 1, 1), (1025, 0, 1, raster_type or 1),
                (2048, 0, 1, 4490), (2056, 0, 1, 1024),
                (3072, 0, 1, projected_epsg or 4531), (3075, 0, 1, 1),
                (3076, 0, 1, linear_unit),
                (3080, 0, 1, 129), (3082, 34736, 1, 0), (3092, 34736, 1, 1),
            ]
            doubles = [43500000.0, 1.0]
        if angular_unit is not None:
            geokeys.append((2054, 0, 1, angular_unit))

    pixel = b"\x00\x00\x00\x00" * width * height
    entries = []          # (tag, type, count, raw_value_or_None, external_bytes)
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

    add(256, 3, [width])                       # ImageWidth
    add(257, 3, [height])                      # ImageLength
    add(258, 3, [32])                          # BitsPerSample
    add(259, 3, [1])                           # Compression=none
    add(262, 3, [1])                           # Photometric
    add(273, 4, [0])                           # StripOffsets（占位，后填）
    add(277, 3, [1])                           # SamplesPerPixel
    add(278, 3, [height])                      # RowsPerStrip
    add(279, 4, [len(pixel)])                  # StripByteCounts
    add(339, 3, [3])                           # SampleFormat=float
    add(33550, 12, [sx, sy, 1.0])              # ModelPixelScale
    add(33922, 12, [0.0, 0.0, 0.0, tie[0], tie[1], 0.0])  # ModelTiepoint (0,0)→(x,y)
    if with_geo:
        gk = [1, 1, 0, len(geokeys)]
        for kid, loc, cnt, val in geokeys:
            gk += [kid, loc, cnt, val]
        add(34735, 3, gk)                      # GeoKeyDirectory
        if doubles:
            add(34736, 12, doubles)            # GeoDoubleParams
    if nodata:
        add(42113, 2, nodata)                  # GDAL_NODATA

    ifd_offset = 8
    ifd_size = 2 + 12 * len(entries) + 4
    data_offset = ifd_offset + ifd_size
    # 外部值区
    externals = []
    pos = data_offset
    for e in entries:
        if e[3] is None:
            externals.append(pos)
            e[3] = struct.pack("<I", pos)
            pos += len(e[4])
            ext += e[4]
        else:
            externals.append(None)
    strip_offset = pos
    entries[5][3] = struct.pack("<I", strip_offset)   # StripOffsets（第 6 个标签）

    out = bytearray()
    out += b"II"
    out += struct.pack("<H", 43 if bigtiff else (4987 if bad_magic else 42))
    out += struct.pack("<I", ifd_offset)
    out += struct.pack("<H", len(entries))
    for e in entries:
        out += struct.pack("<HHI", e[0], e[1], e[2]) + (e[3] if e[3] is not None else b"\x00" * 4)
    out += struct.pack("<I", 0)
    out += ext
    out += pixel
    path.write_bytes(bytes(out))
    return path


_TIFF_TYPE_SIZE = {1: 1, 2: 1, 3: 2, 4: 4, 12: 8}
_TIFF_TYPE_CODE = {1: "B", 3: "H", 4: "I", 12: "d"}


def _tiff_block_bytes(block, predictor, dtype):
    """块数组 → 未压缩字节；predictor=2 时按行写水平差分（TIFF 编码侧）。"""
    import numpy as np

    block = np.ascontiguousarray(block)
    if predictor != 2:
        return block.tobytes()
    unsigned = np.dtype("{}{}u{}".format(dtype.byteorder, "", dtype.itemsize))
    work = block.view(unsigned).astype(unsigned)
    diff = work.copy()
    diff[:, 1:] = work[:, 1:] - work[:, :-1]
    return diff.tobytes()


def _pack_tiff_file(entries, blocks, endian="<"):
    """把 (tag, type, values) 列表和像元块打包成最小 TIFF（II/MM 均可）。"""
    count = len(entries)
    extra_size = 0
    for _tag, typ, values in entries:
        size = len(values) * _TIFF_TYPE_SIZE[typ]
        if size > 4:
            extra_size += size + (size % 2)
    ifd_size = 2 + 12 * count + 4
    data_start = 8 + ifd_size + extra_size
    offsets, cursor = [], data_start
    for blob in blocks:
        offsets.append(cursor)
        cursor += len(blob)
    filled = [(tag, typ, offsets if tag in (273, 324) else values)
              for tag, typ, values in entries]

    out = bytearray(b"II" if endian == "<" else b"MM")
    out += struct.pack(endian + "HI", 42, 8)
    ifd = bytearray(struct.pack(endian + "H", count))
    extra = bytearray()
    base = 8 + ifd_size
    for tag, typ, values in sorted(filled):
        packed = struct.pack(endian + str(len(values)) + _TIFF_TYPE_CODE[typ], *values)
        size = len(values) * _TIFF_TYPE_SIZE[typ]
        ifd += struct.pack(endian + "HHI", tag, typ, len(values))
        if size <= 4:
            ifd += packed + b"\x00" * (4 - size)
        else:
            ifd += struct.pack(endian + "I", base + len(extra))
            extra += packed + b"\x00" * (len(packed) % 2)
    ifd += struct.pack(endian + "I", 0)
    out += ifd + extra
    for blob in blocks:
        out += blob
    return bytes(out)


def _write_window_tiff(path: Path, array, *, compression=1, rows_per_strip=None,
                       tile=None, predictor=1, nodata=None, endian="<",
                       origin=(100.0, 200.0), scale=10.0):
    """合成 strip/tile 布局的 GeoTIFF（Pillow 写不出多 strip，故手工打包）。

    compression: 1=未压缩、8/32946=Deflate；tile=(宽, 高) 时写 tile 布局；
    predictor=2 时整数样本按行做水平差分。Pillow 可直接读回作对照。
    """
    import numpy as np
    import zlib

    arr = np.asarray(array)
    height, width = arr.shape
    kind = arr.dtype.kind
    sample_format = {"u": 1, "i": 2, "f": 3}[kind]
    bits = arr.dtype.itemsize * 8
    dtype = np.dtype("{}{}{}".format(endian, kind, arr.dtype.itemsize))
    work = np.ascontiguousarray(arr.astype(dtype))

    if tile:
        tw, th = tile
        blocks = []
        for top in range(0, height, th):
            for left in range(0, width, tw):
                block = np.zeros((th, tw), dtype=dtype)
                sub = work[top:top + th, left:left + tw]
                block[:sub.shape[0], :sub.shape[1]] = sub
                blocks.append(_tiff_block_bytes(block, predictor, dtype))
    else:
        rps = rows_per_strip or height
        blocks = [_tiff_block_bytes(work[top:top + rps], predictor, dtype)
                  for top in range(0, height, rps)]
    if compression in (8, 32946):
        blocks = [zlib.compress(blob) for blob in blocks]

    entries = [
        (256, 4, [width]), (257, 4, [height]), (258, 3, [bits]),
        (259, 3, [compression]), (262, 3, [1]), (277, 3, [1]),
        (284, 3, [1]), (339, 3, [sample_format]),
        (33550, 12, [float(scale), float(scale), 0.0]),
        (33922, 12, [0.0, 0.0, 0.0, float(origin[0]), float(origin[1]), 0.0]),
    ]
    if predictor == 2:
        entries.append((317, 3, [2]))
    if tile:
        entries += [(322, 4, [tile[0]]), (323, 4, [tile[1]]),
                    (324, 4, [0] * len(blocks)),
                    (325, 4, [len(blob) for blob in blocks])]
    else:
        entries += [(278, 4, [rows_per_strip or height]),
                    (273, 4, [0] * len(blocks)),
                    (279, 4, [len(blob) for blob in blocks])]
    if nodata is not None:
        entries.append((42113, 2, list(str(nodata).encode("ascii")) + [0]))
    path.write_bytes(_pack_tiff_file(entries, blocks, endian))
    return path


class TestTerrainImportUnit(unittest.TestCase):
    def test_apply_ok_whitelist(self):
        self.assertTrue(t.apply_ok("MUPLocalDb_terrain_verify"))
        self.assertTrue(t.apply_ok("x_test"))
        self.assertTrue(t.apply_ok("x_sandbox"))
        self.assertFalse(t.apply_ok("MUPLocalDb"))
        self.assertFalse(t.apply_ok("master"))
        self.assertFalse(t.apply_ok("MUPLocalDb_terrain_poc"))

    def test_spec_validate(self):
        ok = t.TerrainSpec(terrain_name="TEST1")
        self.assertEqual(ok.validate(), [])
        bad = t.TerrainSpec(terrain_name="", access_level=9)
        self.assertEqual(len(bad.validate()), 2)

    def test_parse_geotiff_gold_shape(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = _write_tif(Path(tmp) / "a.tif")
            res = t.parse_geotiff(p)
            self.assertTrue(res.ok, res.message)
            meta = res.data["meta_obj"]
            self.assertEqual((meta.width, meta.height), (GOLD_W, GOLD_H))
            self.assertEqual(meta.md5, hashlib.md5(p.read_bytes()).digest())
            self.assertEqual((meta.pixel_scale_x, meta.pixel_scale_y), (15.0, 15.0))
            self.assertEqual(meta.nodata, -32767.0)
            self.assertEqual(meta.epsg, 32767)      # 金样 tif 即 user-defined
            self.assertEqual(meta.geographic_epsg, 4326)
            self.assertAlmostEqual(meta.bbox["xmin"], GOLD_TIEPOINT[0], places=6)
            self.assertAlmostEqual(meta.bbox["ymax"], GOLD_TIEPOINT[1], places=6)
            self.assertAlmostEqual(meta.bbox["xmax"], GOLD_TIEPOINT[0] + GOLD_W * 15.0, places=6)
            self.assertAlmostEqual(meta.bbox["ymin"], GOLD_TIEPOINT[1] - GOLD_H * 15.0, places=6)

    def test_parse_geotiff_failures(self):
        with tempfile.TemporaryDirectory() as tmp:
            res = t.parse_geotiff(Path(tmp) / "missing.tif")
            self.assertEqual(res.code, t.ImportCode.INPUT)
            junk = Path(tmp) / "junk.tif"
            junk.write_bytes(b"not a tif at all........")
            self.assertEqual(t.parse_geotiff(junk).code, t.ImportCode.INPUT)
            big = _write_tif(Path(tmp) / "big.tif", bigtiff=True)
            self.assertEqual(t.parse_geotiff(big).code, t.ImportCode.UNSUPPORTED)
            badmagic = _write_tif(Path(tmp) / "badmagic.tif", bad_magic=True)
            self.assertEqual(t.parse_geotiff(badmagic).code, t.ImportCode.INPUT)
            tiny = Path(tmp) / "tiny.tif"   # 无定位标签（无 PixelScale/Tiepoint）
            tiny.write_bytes(b"II" + struct.pack("<H", 42) + struct.pack("<I", 8)
                             + struct.pack("<H", 0) + struct.pack("<I", 0))
            self.assertEqual(t.parse_geotiff(tiny).code, t.ImportCode.INPUT)

    def test_footprint_matches_gold_corners(self):
        """合成金样几何 → 四角须与 GUI 金样 FootprintJSON 逐角一致（<1e-7°）。"""
        with tempfile.TemporaryDirectory() as tmp:
            p = _write_tif(Path(tmp) / "gold_shape.tif")
            res = t.parse_geotiff(p)
            meta = res.data["meta_obj"]
            fp = t.footprint_corners(meta, 4531)
            self.assertTrue(fp.ok, fp.message)
            self.assertEqual(fp.data["param_source"], "geokeys")
            # 金样离 CM 很近：走原级数、不触发牛顿修正（FootprintJSON 字节口径不变）
            self.assertEqual(fp.data["refined_corners"], 0)
            for (lon, lat), (glon, glat) in zip(fp.data["corners"], GOLD_CORNERS):
                self.assertLess(abs(lon - glon), 1e-7, "lon 偏差超限")
                self.assertLess(abs(lat - glat), 1e-7, "lat 偏差超限")

    def test_footprint_json_format(self):
        ring = t.footprint_json(GOLD_CORNERS)
        self.assertEqual(
            ring,
            '{"type":"Polygon","coordinates":[[[129.57474541486596,46.518838730807843],'
            '[129.75183239665461,46.517811826286447],[129.7494390261937,46.343483097757868],'
            '[129.57291569321518,46.344503806109508],[129.57474541486596,46.518838730807843]]]}')

    def test_tm_roundtrip_closure(self):
        p = t.SUPPORTED_TM_PARAMS[4531]
        for lat, lon in ((46.4, 129.3), (46.6, 129.7), (45.0, 129.0), (48.0, 129.5)):
            x, y = t.tm_forward(lat, lon, p)
            lat2, lon2 = t.tm_inverse(x, y, p)
            self.assertLess(math.hypot(lat2 - lat, lon2 - lon) * 111_320.0, 1e-3)

    def test_target_epsg_mismatch_refused(self):
        """tif GeoKeys 携带真实 EPSG 且与 --target-epsg 不一致 → INPUT（不触库）。"""
        with tempfile.TemporaryDirectory() as tmp:
            p = _write_tif(Path(tmp) / "fixed.tif", user_defined=False, projected_epsg=4531)
            meta = t.parse_geotiff(p).data["meta_obj"]
            res = t.build_plan(t.TerrainSpec(terrain_name="X"), meta, "MUPLocalDb_terrain_verify",
                               target_epsg=32650)
            self.assertEqual(res.code, t.ImportCode.INPUT)
            self.assertIn("不一致", res.message)

    def test_user_defined_crs_allowed(self):
        """user-defined(32767) + 完整 TM GeoKeys 允许（金样先例），Epsg 取 --target-epsg。"""
        with tempfile.TemporaryDirectory() as tmp:
            p = _write_tif(Path(tmp) / "gold.tif")
            meta = t.parse_geotiff(p).data["meta_obj"]
            self.assertEqual(meta.epsg, 32767)
            fp = t.footprint_corners(meta, 4531)
            self.assertTrue(fp.ok, fp.message)

    def test_footprint_unsupported_epsg(self):
        """无 TM GeoKeys 且 EPSG 不在参数表 → UNSUPPORTED（fail-closed）。"""
        with tempfile.TemporaryDirectory() as tmp:
            p = _write_tif(Path(tmp) / "etrs.tif", with_geo=False)
            meta = t.parse_geotiff(p).data["meta_obj"]
            self.assertIsNone(t.resolve_epsg_params(25832))
            self.assertIsNone(t._params_from_geokeys({}))
            fp = t.footprint_corners(meta, 25832)
            self.assertEqual(fp.code, t.ImportCode.UNSUPPORTED)

    def test_far_easting_closes_by_refinement(self):
        """带内靠带边（UTM 33N，离 CM 约 250 km、50°N）：截断误差 >1mm 不得误拒。

        回归（2026-11-26 内网）：合法分幅因 7 阶截断级数闭合超 1mm 被判 VERIFY。
        """
        with tempfile.TemporaryDirectory() as tmp:
            p = _write_tif(Path(tmp) / "edge.tif", with_geo=False,
                           tie=(750000.0, 5600000.0))
            meta = t.parse_geotiff(p).data["meta_obj"]
            params = t.resolve_epsg_params(32633)
            x0, y0 = meta.bbox["xmin"], meta.bbox["ymax"]
            lat, lon = t.tm_inverse(x0, y0, params)
            self.assertGreater(
                t._closure_error_m(x0, y0, lat, lon, params),
                t._TM_CLOSURE_TOLERANCE_M, "用例前提：原始级数须超 1mm")
            fp = t.footprint_corners(meta, 32633)
            self.assertTrue(fp.ok, fp.message)
            self.assertGreaterEqual(fp.data["refined_corners"], 1)
            clon, clat = fp.data["corners"][0]
            # 无 1025 → GDAL PixelIsArea：tiepoint 即像元左上角，四角不位移。
            cx0, cy0 = meta.bbox["xmin"], meta.bbox["ymax"]
            self.assertLess(t._closure_error_m(cx0, cy0, clat, clon, params), 1e-3)
            self.assertAlmostEqual(clon, 15.0, delta=4.0)   # UTM 33N 中央经线 15°E 以东
            self.assertAlmostEqual(clat, 50.4, delta=0.5)

    def test_wide_tile_within_sanity_limit_is_accepted(self):
        """跨带边的大分幅（离 CM 300 km）不应被一刀切拒绝：守卫只抓量级错配。"""
        with tempfile.TemporaryDirectory() as tmp:
            p = _write_tif(Path(tmp) / "wide.tif", with_geo=False,
                           tie=(800000.0, 5153911.0), width=4, height=4)
            meta = t.parse_geotiff(p).data["meta_obj"]
            fp = t.footprint_corners(meta, 4552)   # CM 129°、假东 500 km
            self.assertTrue(fp.ok, fp.message)
            self.assertGreaterEqual(fp.data["refined_corners"], 1)

    def test_prefixed_zone_mismatch_is_actionable(self):
        """坐标带号前缀与 EPSG 不相容（39.5M vs 4531 假东 43.5M）→ INPUT + 候选 EPSG。"""
        with tempfile.TemporaryDirectory() as tmp:
            p = _write_tif(Path(tmp) / "prefix.tif", with_geo=False,
                           tie=(39500000.0, 5153911.0), width=4, height=4)
            meta = t.parse_geotiff(p).data["meta_obj"]
            fp = t.footprint_corners(meta, 4531)
            self.assertEqual(fp.code, t.ImportCode.INPUT)
            self.assertIn("假东", fp.message)
            self.assertIn("4527", fp.message)   # 带号前缀 39 → CGCS2000 3°带 zone39
            self.assertIn("4548", fp.message)   # 或按中央经线 117° 命名

    def test_degrees_like_coordinates_are_refused(self):
        """把经纬度当投影坐标（EPSG:4531 + x≈129）→ INPUT 且提示量级像经纬度。"""
        with tempfile.TemporaryDirectory() as tmp:
            p = _write_tif(Path(tmp) / "degrees.tif", with_geo=False,
                           tie=(129.6, 46.5), width=4, height=4)
            meta = t.parse_geotiff(p).data["meta_obj"]
            fp = t.footprint_corners(meta, 4531)
            self.assertEqual(fp.code, t.ImportCode.INPUT)
            self.assertIn("像经纬度", fp.message)

    def test_non_metric_projection_units_are_refused(self):
        """GeoKeys 声明非米/非度的单位 → UNSUPPORTED（不按米/度硬算出错 footprint）。"""
        with tempfile.TemporaryDirectory() as tmp:
            p = _write_tif(Path(tmp) / "feet.tif", linear_unit=9002)
            meta = t.parse_geotiff(p).data["meta_obj"]
            fp = t.footprint_corners(meta, 4531)
            self.assertEqual(fp.code, t.ImportCode.UNSUPPORTED)
            self.assertIn("9002", fp.message)
            p2 = _write_tif(Path(tmp) / "radian.tif", angular_unit=9101)
            meta2 = t.parse_geotiff(p2).data["meta_obj"]
            fp2 = t.footprint_corners(meta2, 4531)
            self.assertEqual(fp2.code, t.ImportCode.UNSUPPORTED)
            self.assertIn("9101", fp2.message)

    def test_refined_inverse_refuses_impossible_geometry(self):
        """前向映射根本够不到目标点（椭球 a=1 m）→ 修正返回 None，不伪造四角。"""
        params = ((1.0, 298.257222101), 129.0, 500000.0, 0.0, 1.0)
        x, y = 43_500_000.0, 5_000_000.0
        lat, lon = t.tm_inverse(x, y, params)
        self.assertGreater(t._closure_error_m(x, y, lat, lon, params), 1e-3)
        self.assertIsNone(t._tm_inverse_refined(x, y, params))

    # --- 2026-11-26 内网回归：经纬度（度）粗糙度/地形 tif -------------------
    def test_geographic_target_passes_degrees_through(self):
        """无投影声明、坐标像经纬度 → 推断 4326，四角即经纬度（不投影、不位移）。"""
        with tempfile.TemporaryDirectory() as tmp:
            p = _write_tif(Path(tmp) / "geog.tif", with_geo=False,
                           tie=(120.0, 42.0), sx=0.01, sy=0.01, width=4, height=3)
            meta = t.parse_geotiff(p).data["meta_obj"]
            self.assertEqual(t.infer_tif_epsg(meta), (4326, "degrees"))
            fp = t.footprint_corners(meta, 4326)
            self.assertTrue(fp.ok, fp.message)
            self.assertEqual(fp.data["param_source"], "geographic")
            self.assertEqual(fp.data["corners"][0], (120.0, 42.0))
            self.assertAlmostEqual(fp.data["corners"][2][0], 120.04)
            self.assertAlmostEqual(fp.data["corners"][2][1], 41.97)

    def test_geographic_geokeys_detected_and_4490_mapped(self):
        """只有 2048 的经纬度 tif：4326 原样；4490 折成 MUP 目录内的 4326。"""
        with tempfile.TemporaryDirectory() as tmp:
            p = _write_tif(Path(tmp) / "g4326.tif", geographic_epsg=4326,
                           tie=(120.0, 42.0), sx=0.01, sy=0.01, width=4, height=4)
            meta = t.parse_geotiff(p).data["meta_obj"]
            self.assertEqual(t.detect_tif_epsg(meta), 4326)
            self.assertEqual(t.infer_tif_epsg(meta), (4326, "geokeys"))
            fp = t.footprint_corners(meta, 4326)
            self.assertTrue(fp.ok, fp.message)
            self.assertEqual(fp.data["corners"][0], (120.0, 42.0))

            p2 = _write_tif(Path(tmp) / "g4490.tif", geographic_epsg=4490,
                            tie=(120.0, 42.0), sx=0.01, sy=0.01, width=4, height=4)
            meta2 = t.parse_geotiff(p2).data["meta_obj"]
            self.assertEqual(t.detect_tif_epsg(meta2), 4326)
            self.assertIn("4490", t.declared_epsg_mismatch(meta2, 4490))

    def test_geographic_target_refuses_projected_tif(self):
        """投影 tif 配地理 target-epsg（方向错配）→ INPUT，不硬算。"""
        with tempfile.TemporaryDirectory() as tmp:
            p = _write_tif(Path(tmp) / "gold.tif")     # user-defined TM + 金样尺度
            meta = t.parse_geotiff(p).data["meta_obj"]
            fp = t.footprint_corners(meta, 4326)
            self.assertEqual(fp.code, t.ImportCode.INPUT)
            self.assertIn("投影坐标系", fp.message)

    def test_geographic_target_refuses_metre_coords(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = _write_tif(Path(tmp) / "metre.tif", with_geo=False,
                           tie=(43544111.0, 5153911.0), width=4, height=4)
            meta = t.parse_geotiff(p).data["meta_obj"]
            fp = t.footprint_corners(meta, 4326)
            self.assertEqual(fp.code, t.ImportCode.INPUT)
            self.assertIn("不像经纬度", fp.message)

    def test_projected_target_with_degrees_coords_suggests_4326(self):
        """经纬度 tif + 默认 4531 → INPUT 且点名 EPSG:4326（内网真实报错场景）。"""
        with tempfile.TemporaryDirectory() as tmp:
            p = _write_tif(Path(tmp) / "deg.tif", geographic_epsg=4326,
                           tie=(120.0, 42.0), sx=0.01, sy=0.01, width=4, height=4)
            meta = t.parse_geotiff(p).data["meta_obj"]
            fp = t.footprint_corners(meta, 4531)
            self.assertEqual(fp.code, t.ImportCode.INPUT)
            self.assertIn("EPSG:4326", fp.message)
            self.assertIn("假东", fp.message)
            # 写者一致性判据同口径：4326 才能过，4531 会被点名
            self.assertTrue(t.declared_epsg_mismatch(meta, 4531))
            self.assertEqual(t.declared_epsg_mismatch(meta, 4326), "")

    def test_pixel_area_does_not_shift_corners(self):
        """GDAL 语义：1025=1（PixelIsArea）tiepoint 即左上角；只有 1025=2 才位移半像元。"""
        with tempfile.TemporaryDirectory() as tmp:
            tie = (43544111.17029979, 5153911.16993208)
            area = _write_tif(Path(tmp) / "area.tif", user_defined=False,
                              projected_epsg=4531, raster_type=1, width=8, height=8,
                              tie=tie)
            point = _write_tif(Path(tmp) / "point.tif", user_defined=False,
                               projected_epsg=4531, raster_type=2, width=8, height=8,
                               tie=tie)
            meta_area = t.parse_geotiff(area).data["meta_obj"]
            meta_point = t.parse_geotiff(point).data["meta_obj"]
            params = t._params_from_geokeys(meta_area.geokeys)
            self.assertIsNotNone(params)
            fp_area = t.footprint_corners(meta_area, 4531)
            fp_point = t.footprint_corners(meta_point, 4531)
            self.assertTrue(fp_area.ok, fp_area.message)
            self.assertTrue(fp_point.ok, fp_point.message)
            half = meta_area.pixel_scale_x / 2.0
            lat_a, lon_a = t.tm_inverse(meta_area.bbox["xmin"], meta_area.bbox["ymax"],
                                        params)
            lat_p, lon_p = t.tm_inverse(meta_area.bbox["xmin"] - half,
                                        meta_area.bbox["ymax"] + half, params)
            for got, want in ((fp_area.data["corners"][0], (lon_a, lat_a)),
                              (fp_point.data["corners"][0], (lon_p, lat_p))):
                self.assertAlmostEqual(got[0], want[0], places=10)
                self.assertAlmostEqual(got[1], want[1], places=10)

    def test_pixel_coords_follow_raster_type(self):
        from types import SimpleNamespace
        base = dict(pixel_scale_x=10.0, pixel_scale_y=10.0, width=2, height=2,
                    bbox={"xmin": 100.0, "xmax": 120.0, "ymin": 180.0, "ymax": 200.0})
        area = SimpleNamespace(geokeys={"GTRasterTypeGeoKey": 1}, **base)
        point = SimpleNamespace(geokeys={"GTRasterTypeGeoKey": 2}, **base)
        # PixelIsArea：像元中心在角点内半格
        self.assertEqual(t._pixel_coords(area, 105.0, 195.0), (0, 0))
        self.assertEqual(t._pixel_coords(area, 115.0, 185.0), (1, 1))
        self.assertEqual(t._pixel_coords(area, 100.0, 200.0), (0, 0))
        # PixelIsPoint：tiepoint 即像元中心
        self.assertEqual(t._pixel_coords(point, 100.0, 200.0), (0, 0))
        self.assertEqual(t._pixel_coords(point, 110.0, 190.0), (1, 1))

    def test_run_prod_guard(self):
        """--db MUPLocalDb --apply 无 --danger-write-prod → DB_GUARD（不触库不触 vault）。"""
        with tempfile.TemporaryDirectory() as tmp:
            p = _write_tif(Path(tmp) / "a.tif", width=4, height=4)
            spec = t.TerrainSpec(terrain_name="A")
            res = t.run(spec, p, "MUPLocalDb", apply=True)
            self.assertEqual(res.code, t.ImportCode.DB_GUARD)
            res2 = t.run(spec, p, "MUPLocalDb_not_whitelisted", apply=True)
            self.assertEqual(res2.code, t.ImportCode.DB_GUARD)

    def test_run_allow_prod_bypasses_copy_whitelist(self):
        """显式 --danger-write-prod 下，生产库不再被第二道副本白名单误拦。

        回归（2026-11-25 内网）：`DEFAULT_PROD_DBS` 补上 MUPDB 后，`run()` 的第二道
        `if apply and not apply_ok(db)` 没有 is_prod_db 豁免 → 授权后仍报
        「目标库不在允许列表」。这里用 stub 解析器证明流程已越过两道守卫。
        """
        with tempfile.TemporaryDirectory() as tmp:
            p = _write_tif(Path(tmp) / "a.tif", width=4, height=4)
            spec = t.TerrainSpec(terrain_name="A")
            stub = t.mw.ImportResult(False, t.ImportCode.INPUT, "stub-after-guard")
            with mock.patch.object(t, "parse_geotiff", return_value=stub):
                res = t.run(spec, p, "MUPDB", apply=True, allow_prod=True)
            self.assertEqual(res.code, t.ImportCode.INPUT)
            self.assertEqual(res.message, "stub-after-guard")

    def test_apply_plan_vault_check_failure_is_structured(self):
        """FTP 连接/认证失败不得以裸 traceback 退出（CLI 裸崩 → 编排器空 message）。

        回归（2026-11-25 内网）：apply_plan 第一处 `backend.exists()` 抛出的 VaultError
        不被任何 except 捕获，进程退出码 1 且 stdout 为空，manifest 只剩「接口退出码 1：」。
        """
        class _BoomBackend:
            kind = "ftp"

            def exists(self, rel):
                raise t.mvw.VaultWriteError("FTP 存在性检查失败：<连接/认证被拒>")

            def uri_for(self, rel):
                return "ftp://user@host/" + str(rel)

            def close(self):
                raise AssertionError("外部传入的 backend 不由 apply_plan 关闭")

        plan = mock.Mock(adopt=False, vault_rel_path="DATAFILES\\OROGRAPHY\\a.tif")
        res = t.apply_plan("MUPDB", plan, vault_backend=_BoomBackend(),
                           allow_prod=True)
        self.assertFalse(res.ok)
        self.assertEqual(res.code, t.ImportCode.DB_WRITE)
        self.assertIn("Vault 检查失败", res.message)
        self.assertIn("连接/认证被拒", res.message)
        self.assertEqual(res.data["vault"]["kind"], "ftp")

    def test_apply_plan_missing_ftp_password_file_is_guard(self):
        """内网真因：连接配置没给 FTP 口令 → 口令文件缺失必须结构化拒绝。

        回归（2026-11-25 内网）：只配了数据库/HPC 口令时，`mvw.build` 里
        `resolve_password` 抛的是 FtpVaultConfigError（ValueError 子类），
        apply_plan 只捕 VaultConfigError → 裸崩空 stdout。归一化后这里必须是
        可读的 DB_GUARD，并且点名 MUP_FTP_PW_FILE。
        """
        plan = mock.Mock(adopt=False, vault_rel_path="DATAFILES\\OROGRAPHY\\a.tif")
        with tempfile.TemporaryDirectory() as tmp:
            env = {"MUP_FTP_PW": "", "MUP_VAULT_KIND": "",
                   "MUP_FTP_PW_FILE": os.path.join(tmp, "missing.txt")}
            with mock.patch.dict(os.environ, env):
                res = t.apply_plan("MUPDB", plan, vault_root="ftp://user@host:21",
                                   allow_prod=True)
        self.assertFalse(res.ok)
        self.assertEqual(res.code, t.ImportCode.DB_GUARD)
        self.assertIn("MUP_FTP_PW_FILE", res.message)

    def test_official_wkt_loader(self):
        """P2 修复：官方 WKT 内嵌为常量（权威回退），本地文件优先且与常量逐字符一致。"""
        self.assertEqual(len(t.OFFICIAL_WKT_4531), 725)
        self.assertIn("PROJCS[", t.OFFICIAL_WKT_4531)
        self.assertIn('AUTHORITY["EPSG", "4531"]', t.OFFICIAL_WKT_4531)
        self.assertEqual(t.load_official_wkt(), t.OFFICIAL_WKT_4531)

    def test_lit_or_null(self):
        """快照回读的文本 'NULL' 必须还原为 NULL 关键字（OGC 流 File_Id 回滚回归）。"""
        self.assertEqual(t._lit_or_null("NULL"), "NULL")
        self.assertEqual(t._lit_or_null("null"), "NULL")
        self.assertEqual(t._lit_or_null(None), "NULL")
        self.assertEqual(t._lit_or_null("abc"), "N'abc'")

    def test_site_mount_empty_projection_no_false_conflict(self):
        """P1 回归：Sites.Projection 为 SQL NULL（sqlcmd 回读文本 'NULL'）的站点
        不得虚假 CONFLICT 强制 --allow-projection-overwrite；回滚必须还原真
        NULL 关键字，而非 N'NULL' 脏字符串。"""
        from unittest import mock

        def fake_query(db, sql):
            s = sql.upper()
            if "FROM DBO.GEODATA WHERE TITLE" in s or "FROM DBO.FILES WHERE PATH" in s:
                return []
            if "MUPUSEROBJECT" in s:
                return [["owner-1"]]
            if "FROM DBO.SITES WHERE" in s:
                return [["site-1", "DEMO", 38560818.0, 3164215.0, 8000.0, "NULL"]]
            if "FROM DBO.ENVIRONMENTDATA WHERE PARENT_ID" in s:
                return [["env-1"]]
            if "MTDSITEENVIRONMENTFILEDATASOURCE" in s:
                return []
            if "MTDSITEENVIRONMENTOGCSTREAMDATASOURCE" in s:
                return []
            if "FROM DBO.CASES WHERE PARENT_ID" in s:
                return []
            raise AssertionError("未预期的查询: " + sql)

        with tempfile.TemporaryDirectory() as tmp:
            p = _write_tif(Path(tmp) / "s.tif", width=4, height=4,
                           tie=(43550906.0, 5144221.0))
            meta = t.parse_geotiff(p).data["meta_obj"]
            with mock.patch.object(t.mw, "_query_rows", side_effect=fake_query):
                res = t.build_plan(t.TerrainSpec(terrain_name="S"), meta,
                                   "MUPLocalDb_terrain_verify", site="DEMO")
        self.assertTrue(res.ok, res.message)                  # 不再虚假 CONFLICT
        rb = res.data["plan_obj"].rollback_sql
        self.assertIn("SET Projection=NULL WHERE", rb)        # 真 NULL 关键字还原
        self.assertNotIn("N'NULL'", rb)

    def test_site_mount_rollback_sql(self):
        """站点挂载回滚脚本：NULL 快照还原 + UPDATE 无杂散括号 + 顺序先 DS 后地形行。"""
        from unittest import mock
        try:
            t.load_official_wkt()
        except Exception as exc:
            self.skipTest(f"官方 WKT 文件不可用: {exc}")

        def fake_query(db, sql):
            s = sql.upper()
            if "FROM DBO.GEODATA WHERE TITLE" in s or "FROM DBO.FILES WHERE PATH" in s:
                return []
            if "MUPUSEROBJECT" in s:
                return [["owner-1"]]
            if "FROM DBO.SITES WHERE" in s:
                return [["site-1", "DEMO", 38560818.0, 3164215.0, 8000.0, "PROJCS[OLD]"]]
            if "FROM DBO.ENVIRONMENTDATA WHERE PARENT_ID" in s:
                return [["env-1"]]
            if "MTDSITEENVIRONMENTFILEDATASOURCE" in s:
                return []
            if "MTDSITEENVIRONMENTOGCSTREAMDATASOURCE" in s:
                return [["ogc-1", "MTDSiteEnvironmentOgcStreamDataSource", "NULL",
                         "stream-1", "env-1"]]
            if "FROM DBO.CASES WHERE PARENT_ID" in s:
                return [["case-1", "WT", 38560818.0, 3164215.0]]
            raise AssertionError("未预期的查询: " + sql)

        with tempfile.TemporaryDirectory() as tmp:
            p = _write_tif(Path(tmp) / "s.tif", width=4, height=4,
                           tie=(43550906.0, 5144221.0))
            meta = t.parse_geotiff(p).data["meta_obj"]
            with mock.patch.object(t.mw, "_query_rows", side_effect=fake_query):
                res = t.build_plan(t.TerrainSpec(terrain_name="S"), meta,
                                   "MUPLocalDb_terrain_verify", site="DEMO",
                                   allow_projection_overwrite=True)
        self.assertTrue(res.ok, res.message)
        plan = res.data["plan_obj"]
        self.assertIsNotNone(plan.site)
        rb = plan.rollback_sql
        self.assertNotIn("N'NULL'", rb)
        for line in rb.splitlines():
            if line.startswith("UPDATE"):
                self.assertFalse(line.rstrip().endswith(");"),
                                 "UPDATE 语句有杂散括号: " + line)
        self.assertIn(",NULL,", rb)                      # OGC 流 File_Id 以 NULL 关键字还原
        ds_delete = rb.index("DELETE FROM dbo.DataSource")
        geo_delete = rb.index("DELETE FROM dbo.GeoData")
        self.assertLess(ds_delete, geo_delete)           # 先站点挂载行后地形行
        self.assertIn("PROJCS[OLD]", rb)                 # 站点投影快照还原

    def test_launcher_wiring_present(self):
        import inspect
        import WT_Launcher
        self.assertTrue(hasattr(WT_Launcher.LauncherApp, "_simple_terrain_data_layer"))
        src = inspect.getsource(WT_Launcher)
        self.assertIn("mup_terrain_import", src)
        self.assertIn('key == "terrain"', src)


class TestTerrainExcelStackWiring(unittest.TestCase):
    """Excel terrain 面：FileOrderIndex / stack / allow-duplicate-order 贯通（两子分支）。"""

    @staticmethod
    def _argv(row):
        import mup_excel_build as eb
        return eb.build_argv("terrain", [row], "MUPLocalDb_x_verify", False, None,
                             [Path.cwd()], None, None)[0]

    def test_mount_stream_branch_sends_order_and_stack_flags(self):
        argv = self._argv({"site": "S", "mount-stream": "NASADEM30m",
                           "file-order-index": 1, "stack": True,
                           "allow-duplicate-order": True})
        self.assertEqual(argv[:2], ["--mount-stream", "NASADEM30m"])
        self.assertIn("--file-order-index", argv)
        self.assertEqual(argv[argv.index("--file-order-index") + 1], "1")
        self.assertIn("--stack", argv)
        self.assertIn("--allow-duplicate-order", argv)

    def test_tif_branch_sends_order_and_stack_flags(self):
        argv = self._argv({"site": "S", "tif": "a.tif", "file-order-index": 2,
                           "stack": True, "allow-duplicate-order": True,
                           "mount-site": True})
        self.assertEqual(argv[0], "--tif")
        self.assertIn("--file-order-index", argv)
        self.assertEqual(argv[argv.index("--file-order-index") + 1], "2")
        self.assertIn("--stack", argv)
        self.assertIn("--allow-duplicate-order", argv)

    def test_empty_cells_do_not_emit_flags(self):
        for row in ({"site": "S", "mount-stream": "NASADEM30m"},
                    {"site": "S", "tif": "a.tif"}):
            argv = self._argv(row)
            for flag in ("--file-order-index", "--stack", "--allow-duplicate-order"):
                self.assertNotIn(flag, argv, (row, argv))

    def test_sample_workbook_terrain_headers_carry_new_columns(self):
        """样例 terrain 表头按 schema 顺序带齐各批末尾列且值留空（行不含新 flag）。"""
        import openpyxl
        import mup_excel_build as eb
        sample = Path(__file__).resolve().parent.parent / "samples" / "e2e_fullchain_sample.xlsx"
        book = openpyxl.load_workbook(sample, read_only=True, data_only=True)
        try:
            headers = [eb._norm_header(cell) for cell in
                       next(book["terrain"].iter_rows(values_only=True))]
        finally:
            book.close()
        schema = list(eb.TERRAIN_COLUMNS)
        # 2026-11-16 分幅三列 + 2026-11-23 资料库条目列按批追加在末尾（列序保持稳定）。
        stack_columns = ("file-order-index", "stack", "allow-duplicate-order")
        new_columns = ("tiles", "tile-deg", "area-latlon", "geodata")
        self.assertEqual(headers, schema)                 # 样例表头与 schema 同序同全集
        self.assertEqual(tuple(headers[-4:]), new_columns)
        self.assertEqual(tuple(headers[-7:-4]), stack_columns)
        tables, warnings, base_dirs = eb.parse_workbook(sample)
        self.assertEqual(warnings, [])
        row = tables["terrain"][0]
        for column in stack_columns + new_columns:
            self.assertIsNone(row[column])
        argv = eb.build_argv("terrain", [row], "MUPLocalDb_x_verify", False, "E2E站",
                             base_dirs, None, None)[0]
        for column in stack_columns + new_columns:
            self.assertNotIn("--" + column, argv)


class TestSqlTextTerrainBatchB(unittest.TestCase):
    """批次B：terrain 面中文名 hex 形状钉死——读侧（同名冲突 Files.Path/GeoData.Title、
    流挂载站点按名解析）+ 写侧（Files.Path/DisplayName、GeoData.Title/Description/
    FileName、Sites.Projection），ASCII 维持 N'...'（计划形状零变化）。"""

    @staticmethod
    def _hex_of(text):
        return "CONVERT(nvarchar(max), 0x%s)" % text.encode("utf-16-le").hex().upper()

    def test_same_name_conflicts_use_hex_for_user_text(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = _write_tif(Path(tmp) / "样例地形.tif")
            meta = t.parse_geotiff(p).data["meta_obj"]
            spec = t.TerrainSpec(terrain_name="样例地形")
            with mock.patch.object(t.mw, "_query_rows", return_value=[]) as query:
                issues = t._same_name_conflicts("MUPLocalDb_zh_verify", spec, meta.path.name)
            self.assertEqual(issues, [])
            sqls = [c.args[1] for c in query.call_args_list]
            self.assertTrue(any("WHERE Path=" + self._hex_of(
                t.OROGRAPHY_REL + "\\" + "样例地形.tif") in s for s in sqls), sqls)
            self.assertTrue(any("WHERE Title=" + self._hex_of("样例地形") in s for s in sqls))
        # ASCII：维持 N'...' 形状
        spec = t.TerrainSpec(terrain_name="ASCII_NAME")
        with mock.patch.object(t.mw, "_query_rows", return_value=[]) as query:
            t._same_name_conflicts("MUPLocalDb_zh_verify", spec, "ascii.tif")
        sqls = [c.args[1] for c in query.call_args_list]
        self.assertTrue(any("WHERE Path=N'" in s and "CONVERT" not in s for s in sqls), sqls)
        self.assertTrue(any("WHERE Title=N'ASCII_NAME'" in s for s in sqls))

    def test_tif_write_plan_user_text_uses_hex(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = _write_tif(Path(tmp) / "样例地形.tif")
            meta = t.parse_geotiff(p).data["meta_obj"]
            spec = t.TerrainSpec(terrain_name="样例地形", description="中文描述")
            with mock.patch.object(t.mw, "_query_rows", return_value=[]) as query, \
                    mock.patch.object(t.mw, "_pick_owner", return_value=("owner-1", "")):
                res = t.build_plan(spec, meta, "MUPLocalDb_zh_verify", owner_id="owner-1")
            self.assertTrue(res.ok, res.message)
            plan = res.data["plan_obj"]
            for text in ("样例地形", "中文描述", "样例地形.tif",
                         t.OROGRAPHY_REL + "\\" + "样例地形.tif"):
                self.assertIn(self._hex_of(text), plan.sql, text)
            # GUID/Discriminator/生成的 ASCII FootprintJSON 维持 N'...'
            self.assertIn("N'MTDGeoDataFile'", plan.sql)
            self.assertIn("N'" + t.DISC_FILE_OROGRAPHY + "'", plan.sql)
        # ASCII 计划形状零变化：全 N'...'，无 CONVERT
        with tempfile.TemporaryDirectory() as tmp:
            p = _write_tif(Path(tmp) / "ascii.tif")
            meta = t.parse_geotiff(p).data["meta_obj"]
            spec = t.TerrainSpec(terrain_name="ASCII_NAME", description="desc")
            with mock.patch.object(t.mw, "_query_rows", return_value=[]), \
                    mock.patch.object(t.mw, "_pick_owner", return_value=("owner-1", "")):
                res = t.build_plan(spec, meta, "MUPLocalDb_zh_verify", owner_id="owner-1")
            self.assertTrue(res.ok, res.message)
            self.assertNotIn("CONVERT(nvarchar", res.data["plan_obj"].sql)
            self.assertIn("N'ASCII_NAME'", res.data["plan_obj"].sql)

    def test_verify_text_columns_are_in_library_equality(self):
        """写后校验的文本列（Path/DisplayName/Title/FileName）走库内 0/1 判等：
        读回文本通道的乱码值不再参与判等（site 面 _verify 同口径）。"""
        with tempfile.TemporaryDirectory() as tmp:
            p = _write_tif(Path(tmp) / "a.tif", width=4, height=4)
            meta = t.parse_geotiff(p).data["meta_obj"]
            with mock.patch.object(t.mw, "_query_rows", return_value=[]), \
                    mock.patch.object(t.mw, "_pick_owner", return_value=("owner-1", "")):
                res = t.build_plan(t.TerrainSpec(terrain_name="S"), meta,
                                   "MUPLocalDb_zh_verify", owner_id="owner-1")
            plan = res.data["plan_obj"]
            # 直接检查 verify SQL：4 个 _sql_text_eq 子查询在第一条查询里（0/1 列）；
            # mock 行全 1 → 计数块通过，后面的金样块在假行上失败也无妨，本测试只钉 SQL 形状。
            with mock.patch.object(t.mw, "_query_rows",
                                   return_value=[[1, 1, 1, 16, 1, 1, 1, 1, 1, 1, 1]]) as query:
                t._verify("MUPLocalDb_zh_verify", plan, Path(tmp))
            first_sql = query.call_args_list[0].args[1]
            for column in ("Path", "DisplayName", "Title", "FileName"):
                self.assertIn("CASE WHEN %s = " % column, first_sql, column)
            self.assertIn("THEN 1 ELSE 0 END", first_sql)

    def test_verify_reuses_md5_without_whole_file_read(self):
        """P2-B：计划阶段整读一次算 MD5，写后校验只分块 hash，不再 read_bytes。"""
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            target = vault / "DATAFILES" / "OROGRAPHY" / "a.tif"
            target.parent.mkdir(parents=True)
            _write_tif(target, width=4, height=4)
            data = target.read_bytes()
            digest = hashlib.md5(data).digest()
            reads: list[Path] = []
            real_read_bytes = Path.read_bytes

            def counting_read_bytes(self):
                reads.append(Path(self))
                return real_read_bytes(self)

            with mock.patch.object(Path, "read_bytes", counting_read_bytes):
                parsed = t.parse_geotiff(target)
            self.assertTrue(parsed.ok, parsed.message)
            meta = parsed.data["meta_obj"]
            plan = t.WritePlan(
                spec=t.TerrainSpec(terrain_name="S"), meta=meta, file_id="f-1",
                geodata_id="g-1", display_name="a.tif",
                vault_rel_path=t.PATH_SEP.join(["DATAFILES", "OROGRAPHY", "a.tif"]),
                footprint="{}", epsg=4531, owner_id="o", site=None)
            routes = {
                "DATALENGTH(Hash)": [[1, 1, 1, 16, 1, len(data), 1, 1, 1, 1, 1]],
                "SELECT RemoteStatus, Size": [[
                    "0", str(len(data)), "NULL", "NULL", "NULL", "NULL",
                    t.DISC_FILE_OROGRAPHY] + ["NULL"] * 11],
                "SELECT FileExtension, Nature": [[
                    str(t.FILE_EXTENSION_TIF), str(t.NATURE_OROGRAPHY), "0.0", "0.0",
                    "4531", t.DISC_GEODATA_FILE, "f-1", "NULL", "2", "{}", "o", "o"]],
            }

            def fake_db(sql):
                for marker, rows in routes.items():
                    if marker in sql:
                        return rows
                raise AssertionError("未预期的校验查询:\n" + sql)

            with mock.patch.object(t.mw, "_query_rows",
                                   side_effect=lambda db, sql, **kw: fake_db(sql)), \
                    mock.patch.object(Path, "read_bytes", counting_read_bytes):
                out = t._verify("MUPLocalDb_terrain_md5_verify", plan, vault)
            chunked = t._md5_file_chunked(target)
        self.assertTrue(out.ok, out.data)
        self.assertEqual(reads, [target])           # 计划阶段整读一次，校验不再整读
        self.assertEqual(meta.md5, digest)          # Hash 仍与已知 MD5 一致
        self.assertEqual(chunked, digest)
        self.assertEqual(len(digest), 16)           # Files.Hash 口径不变
        self.assertEqual(t.SQL_NULL_SENTINEL, "NULL")


def _adopt_fake_db(db, sql, timeout=120, var_width=None):
    """收养测试用的假库：只有冲突查询与 Owner 查询会命中。"""
    s = sql.upper()
    if "FROM DBO.FILES WHERE PATH" in s:
        return []
    if "FROM DBO.GEODATA WHERE TITLE" in s:
        return []
    if "MUPUSEROBJECT" in s:
        return [["owner-1"]]
    raise AssertionError("未预期的查询: " + sql)


ADOPT_SUB = Path("DATAFILES") / "OROGRAPHY" / "tiles"
ADOPT_REL = t.PATH_SEP.join(["DATAFILES", "OROGRAPHY", "tiles", "tile_a.tif"])


class TestTerrainAdoptVaultFile(unittest.TestCase):
    """--adopt-vault-file：收养 vault 内既有 GeoTIFF（内网分幅）。

    三条安全承诺各有测试钉住：
    1. 不复制（copyfile 一次都不调用）、不写文件 journal；
    2. 失败只回滚库行，原文件字节不变（收养的文件不是我们写的，不能删）；
    3. 路径越界（resolve 后不在 --vault-root 内）一律拒绝。
    """

    DB = "MUPLocalDb_adopt_verify"

    def _make_vault(self, tmp):
        vault = Path(tmp) / "vault"
        target = vault / ADOPT_SUB / "tile_a.tif"
        target.parent.mkdir(parents=True, exist_ok=True)
        _write_tif(target, width=4, height=4)
        return vault, target

    def _plan(self, target):
        meta = t.parse_geotiff(target).data["meta_obj"]
        spec = t.TerrainSpec(terrain_name="TILE_A")
        extra = {"owner_id": "owner-1", "vault_rel_path": ADOPT_REL, "adopt": True}
        with mock.patch.object(t.mw, "_query_rows", side_effect=_adopt_fake_db):
            with mock.patch.object(t.mw, "_pick_owner", return_value=("owner-1", "")):
                res = t.build_plan(spec, meta, self.DB, **extra)
        self.assertTrue(res.ok, res.message)
        return res.data["plan_obj"]

    def test_rel_keeps_nested_subdirectory(self):
        """相对路径保留文件当前在 vault 里的位置（含子目录），不搬到 DATAFILES/OROGRAPHY。"""
        with tempfile.TemporaryDirectory() as tmp:
            vault, target = self._make_vault(tmp)
            rel, err = t._adopt_vault_rel(target, vault)
            self.assertIsNone(err)
            self.assertEqual(rel, ADOPT_REL)

    def test_rel_accepts_vault_root_with_different_case(self):
        """P2-14：vault 根大小写不同也能解析（Windows 路径大小写不敏感）。"""
        with tempfile.TemporaryDirectory() as tmp:
            vault, target = self._make_vault(tmp)
            upper = Path(str(vault).replace("vault", "VAULT"))
            rel, err = t._adopt_vault_rel(target, upper)
            self.assertIsNone(err, getattr(err, "message", ""))
            self.assertEqual(rel, ADOPT_REL)

    def test_rel_rejects_dotdot_traversal(self):
        """P2-14：`..` 穿越到 vault 外 → 越界拒绝（resolve 后比较）。"""
        with tempfile.TemporaryDirectory() as tmp:
            vault, _target = self._make_vault(tmp)
            outside = Path(tmp) / "outside.tif"
            _write_tif(outside, width=4, height=4)
            sneaky = vault / "DATAFILES" / ".." / ".." / "outside.tif"
            rel, err = t._adopt_vault_rel(sneaky, vault)
            self.assertIsNone(rel)
            self.assertEqual(err.code, t.ImportCode.DB_GUARD)

    def test_rel_rejects_path_outside_vault(self):
        """越界拒绝：resolve 后不在 --vault-root 内的文件一律不收养（DB_GUARD）。"""
        with tempfile.TemporaryDirectory() as tmp:
            vault, _target = self._make_vault(tmp)
            outside = Path(tmp) / "outside" / "tile_b.tif"
            outside.parent.mkdir(parents=True, exist_ok=True)
            _write_tif(outside, width=4, height=4)
            rel, err = t._adopt_vault_rel(outside, vault)
            self.assertIsNone(rel)
            self.assertIsNotNone(err)
            self.assertEqual(err.code, t.ImportCode.DB_GUARD)
            self.assertIn("越界", err.message)

    def test_rel_rejects_missing_file(self):
        """文件必须真实存在。"""
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            vault.mkdir(parents=True, exist_ok=True)
            rel, err = t._adopt_vault_rel(vault / "nope.tif", vault)
            self.assertIsNone(rel)
            self.assertIsNotNone(err)
            self.assertEqual(err.code, t.ImportCode.INPUT)

    def test_plan_uses_existing_rel_and_rollback_deletes_two_rows_only(self):
        """收养计划的 Files.Path = 文件当前相对路径；rollback 只删两行，不碰物理文件。"""
        with tempfile.TemporaryDirectory() as tmp:
            _vault, target = self._make_vault(tmp)
            plan = self._plan(target)
            self.assertTrue(plan.adopt)
            self.assertEqual(plan.vault_rel_path, ADOPT_REL)
            self.assertIn("INSERT INTO dbo.Files", plan.sql)
            self.assertIn("INSERT INTO dbo.GeoData", plan.sql)
            self.assertIn(ADOPT_REL, plan.sql)
            deletes = [ln for ln in plan.rollback_sql.splitlines()
                       if ln.strip().upper().startswith("DELETE")]
            self.assertEqual(len(deletes), 2)
            self.assertTrue(any("dbo.GeoData" in d for d in deletes))
            self.assertTrue(any("dbo.Files" in d for d in deletes))
            # rollback 不含任何文件删除动作（物理文件路径一个都不该出现）
            self.assertNotIn(".tif", plan.rollback_sql)
            for banned in ("unlink", "os.remove", "shutil"):
                self.assertNotIn(banned, plan.rollback_sql)

    @mock.patch.object(t.shutil, "copyfile",
                       side_effect=AssertionError("收养模式不得复制文件"))
    @mock.patch.object(t.mup_file_journal, "as_journal",
                       side_effect=AssertionError("收养模式不得写 journal"))
    @mock.patch.object(t.mw, "_run_sql", return_value=(False, "", "boom"))
    def test_apply_failure_keeps_original_file_and_never_copies(self, run_sql, journal, copyfile):
        """写库失败：只报错，不复制、不写 journal、不删原文件。"""
        with tempfile.TemporaryDirectory() as tmp:
            vault, target = self._make_vault(tmp)
            before = target.read_bytes()
            plan = self._plan(target)
            res = t.apply_plan(self.DB, plan, vault)
            self.assertFalse(res.ok)
            self.assertEqual(res.code, t.ImportCode.DB_WRITE)
            self.assertTrue(target.is_file())
            self.assertEqual(target.read_bytes(), before)

    @mock.patch.object(t.shutil, "copyfile",
                       side_effect=AssertionError("收养模式不得复制文件"))
    @mock.patch.object(t.mup_file_journal, "as_journal",
                       side_effect=AssertionError("收养模式不得写 journal"))
    @mock.patch.object(t.mw, "_run_sql", return_value=(True, "", ""))
    @mock.patch.object(t, "_verify", return_value=t.mw.ImportResult(
        True, t.ImportCode.OK, "写后校验通过"))
    def test_apply_success_does_not_copy_or_touch_original(self, verify, run_sql, journal, copyfile):
        """写库成功：copyfile 不调用、journal 不写、原文件字节不变。"""
        with tempfile.TemporaryDirectory() as tmp:
            vault, target = self._make_vault(tmp)
            before = target.read_bytes()
            plan = self._plan(target)
            res = t.apply_plan(self.DB, plan, vault)
            self.assertTrue(res.ok, res.message)
            self.assertEqual(target.read_bytes(), before)
            files = [p for p in vault.rglob("*") if p.is_file()]
            self.assertEqual(files, [target])

    @mock.patch.object(t.mw, "copy_vault_guard", return_value=None)
    @mock.patch.object(t.mw, "_pick_owner", return_value=("owner-1", ""))
    @mock.patch.object(t.mw, "_query_rows", side_effect=_adopt_fake_db)
    def test_run_dry_run_keeps_vault_untouched(self, query, owner, guard):
        """dry-run：计划里的相对路径含子目录，vault 里一个字节都没多。"""
        with tempfile.TemporaryDirectory() as tmp:
            vault, target = self._make_vault(tmp)
            out = Path(tmp) / "out"
            spec = t.TerrainSpec(terrain_name="TILE_A")
            res = t.run(spec, target, self.DB, apply=False,
                        vault_root=vault, out_dir=out, adopt=True)
            self.assertTrue(res.ok, res.message)
            plan = res.data["plan"]
            self.assertTrue(plan["adopt"])
            self.assertEqual(plan["vault_rel_path"], ADOPT_REL)
            files = [p for p in vault.rglob("*") if p.is_file()]
            self.assertEqual(files, [target])

    @mock.patch.object(t.mw, "copy_vault_guard", return_value=None)
    def test_run_adopt_rejects_path_outside_vault(self, guard):
        """run() 层同样把关越界路径（不写库、不写文件）。"""
        with tempfile.TemporaryDirectory() as tmp:
            vault, _target = self._make_vault(tmp)
            outside = Path(tmp) / "outside.tif"
            _write_tif(outside, width=4, height=4)
            spec = t.TerrainSpec(terrain_name="TILE_A")
            res = t.run(spec, outside, self.DB, apply=False,
                        vault_root=vault, out_dir=Path(tmp) / "out", adopt=True)
            self.assertFalse(res.ok)
            self.assertEqual(res.code, t.ImportCode.DB_GUARD)

    @mock.patch.object(t.mw, "copy_vault_guard", return_value=None)
    @mock.patch.object(t.mw, "_pick_owner", return_value=("owner-1", ""))
    @mock.patch.object(t.mw, "_query_rows", side_effect=_adopt_fake_db)
    def test_run_adopt_nested_subdir_warns_flat_parse(self, query, owner, guard):
        """P1-3：保留子目录 → warnings 里明确「扁平口径、未经 GUI 验收」。"""
        with tempfile.TemporaryDirectory() as tmp:
            vault, target = self._make_vault(tmp)
            spec = t.TerrainSpec(terrain_name="TILE_A")
            res = t.run(spec, target, self.DB, apply=False,
                        vault_root=vault, out_dir=Path(tmp) / "out", adopt=True)
            self.assertTrue(res.ok, res.message)
            messages = [w.get("message", "") for w in (res.data.get("warnings") or [])]
            self.assertTrue(any("扁平口径" in m and "子目录" in m for m in messages),
                            messages)

    @mock.patch.object(t.mw, "copy_vault_guard", return_value=None)
    @mock.patch.object(t.mw, "_pick_owner", return_value=("owner-1", ""))
    @mock.patch.object(t.mw, "_query_rows", side_effect=_adopt_fake_db)
    def test_run_adopt_flat_file_has_no_nested_warning(self, query, owner, guard):
        r"""平坦落点（DATAFILES\OROGRAPHY\x.tif）不触发嵌套告警。"""
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            target = vault / "DATAFILES" / "OROGRAPHY" / "tile_flat.tif"
            target.parent.mkdir(parents=True, exist_ok=True)
            _write_tif(target, width=4, height=4)
            spec = t.TerrainSpec(terrain_name="TILE_FLAT")
            res = t.run(spec, target, self.DB, apply=False,
                        vault_root=vault, out_dir=Path(tmp) / "out", adopt=True)
            self.assertTrue(res.ok, res.message)
            messages = [w.get("message", "") for w in (res.data.get("warnings") or [])]
            self.assertFalse(any("子目录" in m for m in messages), messages)

    def test_apply_verify_failure_rolls_back_db_rows_only(self):
        """P2-14：写后校验失败 → 只回滚库行，原文件字节不变、不复制、不写 journal。"""
        with tempfile.TemporaryDirectory() as tmp:
            vault, target = self._make_vault(tmp)
            before = target.read_bytes()
            plan = self._plan(target)
            failed = t.mw.ImportResult(False, t.ImportCode.VERIFY, "写后校验：行数不符")
            with mock.patch.object(t.shutil, "copyfile",
                                   side_effect=AssertionError("收养模式不得复制文件")), \
                    mock.patch.object(t.mup_file_journal, "as_journal",
                                      side_effect=AssertionError("收养模式不得写 journal")), \
                    mock.patch.object(t.mw, "_run_sql", return_value=(True, "", "")), \
                    mock.patch.object(t, "_verify", return_value=failed), \
                    mock.patch.object(t.mw, "_rollback_db",
                                      return_value={"executed": True, "ok": True,
                                                    "stdout": "", "stderr": "",
                                                    "skipped": ""}) as rollback:
                res = t.apply_plan(self.DB, plan, vault)
            self.assertFalse(res.ok)
            self.assertEqual(res.code, t.ImportCode.VERIFY)
            self.assertEqual(rollback.call_count, 1)
            self.assertTrue(res.data["db_rollback"]["ok"])
            self.assertIn("不删原文件", res.data["file_journal"]["skipped"])
            self.assertTrue(target.is_file())
            self.assertEqual(target.read_bytes(), before)

    def test_cli_adopt_wiring_and_guards(self):
        """CLI：--adopt-vault-file 走收养分支（无 journal），且与 --tif/无 vault-root 互斥。"""
        with tempfile.TemporaryDirectory() as tmp:
            vault, target = self._make_vault(tmp)
            parser = t._build_parser()
            argv = ["--adopt-vault-file", str(target), "--vault-root", str(vault),
                    "--db", self.DB, "--terrain-name", "TILE_A"]
            args = parser.parse_args(argv)
            captured = {}

            def fake_run(spec, tif_path, db, **kw):
                captured["spec"] = spec
                captured["path"] = Path(tif_path)
                captured["kw"] = kw
                return t.mw.ImportResult(True, t.ImportCode.OK, "ok")

            with mock.patch.object(t, "run", side_effect=fake_run):
                res = t.dispatch(args)
            self.assertTrue(res.ok, res.message)
            self.assertTrue(captured["kw"]["adopt"])
            self.assertIsNone(captured["kw"]["file_journal"])
            self.assertEqual(captured["path"], target)
            self.assertEqual(captured["spec"].terrain_name, "TILE_A")

            both_argv = ["--adopt-vault-file", str(target), "--tif", str(target),
                         "--vault-root", str(vault), "--db", self.DB]
            res2 = t.dispatch(parser.parse_args(both_argv))
            self.assertFalse(res2.ok)
            self.assertEqual(res2.code, t.ImportCode.INPUT)

            no_vault_argv = ["--adopt-vault-file", str(target), "--db", self.DB]
            res3 = t.dispatch(parser.parse_args(no_vault_argv))
            self.assertFalse(res3.ok)
            self.assertEqual(res3.code, t.ImportCode.INPUT)


class TestGroundElevationSampling(unittest.TestCase):
    """sample_ground_elevations：最近邻像元、CRS 换算/闸门、NoData、多分幅顺序。"""

    def _dem(self, path, *, values, origin=(100.0, 200.0), scale=10.0,
             epsg=None, nodata=None, geographic_epsg=None):
        try:
            from PIL import Image
            import numpy as np
        except ImportError:
            self.skipTest("Pillow/numpy 不可用")
        info = {
            33550: (float(scale), float(scale), 0.0),
            33922: (0.0, 0.0, 0.0, float(origin[0]), float(origin[1]), 0.0),
        }
        if geographic_epsg is not None:
            # 只有地理 GeoKeys（2048），不写 3072：模拟经纬度 GeoTIFF。
            info[34735] = (1, 1, 0, 1, 2048, 0, 1, int(geographic_epsg))
        elif epsg is not None:
            info[34735] = (1, 1, 0, 1, 3072, 0, 1, int(epsg))
        if nodata is not None:
            info[42113] = str(nodata)
        array = np.asarray(values, dtype="float32")
        Image.fromarray(array, mode="F").save(str(path), tiffinfo=info)
        return array

    def test_pixel_center_uses_mup_convention(self):
        """MUP/GDAL 像元中心口径：坐标=像元中心时取该像元原值。"""
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "dem.tif"
            self._dem(path, values=[[10.0, 20.0], [30.0, 40.0]])
            res = t.sample_ground_elevations(
                [path], [{"label": "A", "x": 105.0, "y": 195.0}])
            self.assertEqual(res["values"]["A"]["value"], 10.0)
            res2 = t.sample_ground_elevations(
                [path], [{"label": "B", "x": 115.0, "y": 185.0}])
            self.assertEqual(res2["values"]["B"]["value"], 40.0)

    def test_bilinear_interpolates_between_pixel_centers(self):
        """MUP 栅格采样口径是四邻双线性，不是最近邻（与 PCM 写入口径对齐）。"""
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "dem.tif"
            self._dem(path, values=[[10.0, 20.0], [30.0, 40.0]])
            res = t.sample_ground_elevations(
                [path], [{"label": "A", "x": 110.0, "y": 190.0}])
            self.assertAlmostEqual(res["values"]["A"]["value"], 25.0, places=6)

    def test_nodata_corner_falls_back_to_center_pixel(self):
        """MUP 规则：四角任一 NoData → 不插值，直接返回中心像元值。"""
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "dem.tif"
            self._dem(path, values=[[10.0, -9999.0], [30.0, 40.0]], nodata=-9999)
            res = t.sample_ground_elevations(
                [path], [{"label": "A", "x": 110.0, "y": 190.0}])
            self.assertEqual(res["values"]["A"]["value"], 40.0)

    def test_minus_32767_is_treated_as_nodata(self):
        """MUP 硬编码 -32767 为 NoData 哨兵（即使 GeoTIFF 没声明 NoData）。"""
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "dem.tif"
            self._dem(path, values=[[10.0, -32767.0], [30.0, 40.0]])
            res = t.sample_ground_elevations(
                [path], [{"label": "A", "x": 110.0, "y": 190.0}])
            self.assertEqual(res["values"]["A"]["value"], 40.0)

    def test_geographic_tile_is_converted_to_target_projection(self):
        """资料库经纬度 tif + 投影机位：只换算采样点，不改变坐标/挂载。"""
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "dem_deg.tif"
            lat, lon = 46.43, 129.66
            self._dem(path, values=[[123.4]], origin=(129.655, 46.435),
                      scale=0.01, geographic_epsg=4490)
            x, y = t.tm_forward(lat, lon, t.resolve_epsg_params(4531))
            res = t.sample_ground_elevations(
                [path], [{"label": "A", "x": x, "y": y}], target_epsg=4531)
            self.assertAlmostEqual(res["values"]["A"]["value"], 123.4, places=3)
            self.assertTrue(any("换算到分幅坐标" in note
                                for note in res["notes"]), res["notes"])

    def test_projected_zone_mismatch_is_converted(self):
        """同一 CGCS2000 基准、不同 3° 带：按同名椭球换算后仍可采样。"""
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "dem_zone42.tif"
            lat, lon = 46.43, 129.66
            x42, y42 = t.tm_forward(lat, lon, t.resolve_epsg_params(4530))
            self._dem(path, values=[[66.6]], origin=(x42 - 5.0, y42 + 5.0),
                      scale=10.0, epsg=4530)
            x43, y43 = t.tm_forward(lat, lon, t.resolve_epsg_params(4531))
            res = t.sample_ground_elevations(
                [path], [{"label": "A", "x": x43, "y": y43}], target_epsg=4531)
            self.assertAlmostEqual(res["values"]["A"]["value"], 66.6, places=3)

    def test_datum_mismatch_is_skipped_with_reason(self):
        """西安 1980 分幅 vs CGCS2000 目标：不做基准换算（fail-closed）。"""
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "dem_xian.tif"
            self._dem(path, values=[[1.0]], epsg=2362)
            res = t.sample_ground_elevations(
                [path], [{"label": "A", "x": 100.0, "y": 200.0}],
                target_epsg=4531)
            self.assertEqual(res["values"], {})
            self.assertTrue(any("基准" in text and "Xian1980" in text
                                for text in res["problems"]), res["problems"])

    def test_unsupported_projection_is_skipped_with_reason(self):
        """EPSG:2154 不在内置参数表：无法换算，跳过并点名两侧投影。"""
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "dem_l93.tif"
            self._dem(path, values=[[1.0]], epsg=2154)
            res = t.sample_ground_elevations(
                [path], [{"label": "A", "x": 100.0, "y": 200.0}],
                target_epsg=4531)
            self.assertEqual(res["values"], {})
            self.assertTrue(any("EPSG:2154" in text and "EPSG:4531" in text
                                and "无法换算" in text
                                for text in res["problems"]), res["problems"])

    def test_nodata_and_out_of_range_are_reported(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "dem.tif"
            self._dem(path, values=[[-9999.0, 5.0]], nodata=-9999)
            res = t.sample_ground_elevations(
                [path],
                [{"label": "A", "x": 100.0, "y": 200.0},     # NoData 像元
                 {"label": "B", "x": 500.0, "y": 200.0}])    # 范围外
            self.assertEqual(res["values"], {})
            self.assertTrue(any("NoData" in text or "覆盖范围" in text
                                for text in res["problems"]), res["problems"])

    def test_first_tile_in_plan_order_wins(self):
        with tempfile.TemporaryDirectory() as tmp:
            first = Path(tmp) / "first.tif"
            second = Path(tmp) / "second.tif"
            self._dem(first, values=[[11.0]], origin=(100.0, 200.0))
            self._dem(second, values=[[22.0]], origin=(100.0, 200.0))
            res = t.sample_ground_elevations(
                [first, second], [{"label": "A", "x": 100.0, "y": 200.0}])
            self.assertEqual(res["values"]["A"]["value"], 11.0)
            res_rev = t.sample_ground_elevations(
                [second, first], [{"label": "A", "x": 100.0, "y": 200.0}])
            self.assertEqual(res_rev["values"]["A"]["value"], 22.0)

    def test_decompression_bomb_limit_does_not_reject_trusted_tile(self):
        """Pillow 的防解压炸弹上限会误拒可信大分幅（18001² NASADEM）。

        内网 2026-12-07：Pillow 12.2 在 open 和真正解码时都会查这个上限；
        只在 open 期间放开仍会在 np.asarray 解码时报同一句。资料库分幅在
        vault 取回时已按 Size+MD5 校验：上限必须覆盖 open + 解码全程，
        结束后恢复调用前的值，不影响同进程其他图像。
        """
        try:
            import numpy as np
            from PIL import Image
        except ImportError:
            self.skipTest("Pillow/numpy 不可用")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "dem.tif"
            self._dem(path, values=[[10.0, 20.0], [30.0, 40.0]])
            original = Image.MAX_IMAGE_PIXELS
            Image.MAX_IMAGE_PIXELS = 1      # 任何图像都超过上限
            seen = {}
            real_asarray = np.asarray

            def _spy(*args, **kwargs):
                seen["limit"] = Image.MAX_IMAGE_PIXELS
                return real_asarray(*args, **kwargs)

            try:
                with mock.patch.object(np, "asarray", side_effect=_spy):
                    res = t.sample_ground_elevations(
                        [path], [{"label": "A", "x": 100.0, "y": 200.0}])
                self.assertEqual(res["values"]["A"]["value"], 10.0)
                # 解码发生时上限仍是放开的（覆盖 Pillow 12 的 load 复核）。
                self.assertIsNone(seen.get("limit"))
                # 采样结束必须恢复调用前（被压低的）值，而不是 None。
                self.assertEqual(Image.MAX_IMAGE_PIXELS, 1)
            finally:
                Image.MAX_IMAGE_PIXELS = original

    def test_uint16_dem_values_are_preserved(self):
        """真实 DEM 多为 uint16（I;16）：去掉 float64 整幅拷贝后数值仍原样。"""
        try:
            import numpy as np
            from PIL import Image
        except ImportError:
            self.skipTest("Pillow/numpy 不可用")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "dem_u16.tif"
            info = {
                33550: (10.0, 10.0, 0.0),
                33922: (0.0, 0.0, 0.0, 100.0, 200.0, 0.0),
            }
            array = np.asarray([[65535, 1234]], dtype="uint16")
            Image.fromarray(array).save(str(path), tiffinfo=info)
            res = t.sample_ground_elevations(
                [path], [{"label": "A", "x": 100.0, "y": 200.0}])
            self.assertEqual(res["values"]["A"]["value"], 65535.0)

    def test_decode_memory_error_is_reported_not_raised(self):
        """整幅解码内存不足 → 显式 problem（保留其余点继续），不中断全链。"""
        try:
            import numpy as np
        except ImportError:
            self.skipTest("numpy 不可用")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "dem.tif"
            self._dem(path, values=[[10.0]])
            with mock.patch.object(np, "asarray", side_effect=MemoryError("boom")):
                res = t.sample_ground_elevations(
                    [path], [{"label": "A", "x": 100.0, "y": 200.0}])
        self.assertEqual(res["values"], {})
        self.assertTrue(any("内存不足" in text for text in res["problems"]),
                        res["problems"])


class TestTerrainWindowSampling(unittest.TestCase):
    """TIFF strip/tile 窗口读取：支持矩阵、不整幅解码、回退与 Predictor=2。

    背景：1° NASADEM 为 18001×18001≈3.24 亿像元，整幅解码约 1.3 GB；采样只需
    覆盖机位的少数行/瓦片。这里用**手工打包**的 TIFF（Pillow 写不出多 strip）
    覆盖 Pillow 写不出的布局，再用 Pillow 整幅解码做逐个像元对照。
    """

    @staticmethod
    def _window_values(path, coords):
        parsed = t.parse_geotiff(Path(path))
        assert parsed.ok, parsed.message
        reader = t._TiffWindowReader(parsed.data["meta_obj"])
        try:
            return [reader.value(row, col) for row, col in coords]
        finally:
            reader.close()

    @staticmethod
    def _full_values(path, coords):
        import numpy as np
        from PIL import Image

        array = np.asarray(Image.open(str(path)))
        return [float(array[row, col]) for row, col in coords]

    def test_uncompressed_strip_window_matches_full_decode(self):
        import numpy as np

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "strip_raw.tif"
            array = np.arange(1, 65, dtype="uint16").reshape(8, 8)
            _write_window_tiff(path, array, rows_per_strip=2)
            coords = [(0, 0), (1, 3), (4, 5), (7, 7), (7, 0)]
            self.assertEqual(self._window_values(path, coords),
                             self._full_values(path, coords))
            # 双线性口径不变：(130, 170) 落在像元 (2.5, 2.5)
            res = t.sample_ground_elevations(
                [path], [{"label": "A", "x": 130.0, "y": 170.0}])
            self.assertAlmostEqual(res["values"]["A"]["value"],
                                   float(array[2:4, 2:4].mean()), places=6)

    def test_deflate_strip_only_decompresses_sampled_bands(self):
        import numpy as np
        import zlib

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "strip_deflate.tif"
            array = np.arange(1, 65, dtype="uint16").reshape(8, 8)
            _write_window_tiff(path, array, rows_per_strip=2, compression=8)
            self.assertEqual(self._window_values(path, [(7, 0), (7, 7)]),
                             self._full_values(path, [(7, 0), (7, 7)]))
            calls = []
            real = zlib.decompress

            def counting(payload, *args, **kwargs):
                calls.append(len(payload))
                return real(payload, *args, **kwargs)

            # 采样第 7 行（y=125）→ 只碰第 4 条带（共 4 条带）
            with mock.patch.object(zlib, "decompress", counting):
                res = t.sample_ground_elevations(
                    [path], [{"label": "A", "x": 100.0, "y": 125.0}])
            self.assertIn("A", res["values"])
            self.assertLess(len(calls), 4)

    def test_supported_format_never_decodes_whole_image(self):
        import numpy as np
        from PIL import Image

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "strip_deflate.tif"
            array = np.arange(1, 65, dtype="uint16").reshape(8, 8)
            _write_window_tiff(path, array, rows_per_strip=2, compression=8)
            with mock.patch.object(Image.Image, "load",
                                   side_effect=AssertionError("不应整幅解码")):
                res = t.sample_ground_elevations(
                    [path], [{"label": "A", "x": 130.0, "y": 170.0}])
            self.assertAlmostEqual(res["values"]["A"]["value"],
                                   float(array[2:4, 2:4].mean()), places=6)

    def test_unsupported_compression_falls_back_to_pillow(self):
        import numpy as np
        from PIL import Image

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "lzw.tif"
            info = {33550: (10.0, 10.0, 0.0),
                    33922: (0.0, 0.0, 0.0, 100.0, 200.0, 0.0)}
            array = np.arange(1, 65, dtype="uint16").reshape(8, 8)
            Image.fromarray(array).save(str(path), tiffinfo=info,
                                        compression="tiff_lzw")
            meta = t.parse_geotiff(path).data["meta_obj"]
            self.assertEqual(meta.compression, 5)
            with self.assertRaises(t._TiffWindowUnsupported):
                t._TiffWindowReader(meta)
            loads = []
            real_load = Image.Image.load

            def spy(image, *args, **kwargs):
                loads.append(1)
                return real_load(image, *args, **kwargs)

            with mock.patch.object(Image.Image, "load", spy):
                res = t.sample_ground_elevations(
                    [path], [{"label": "A", "x": 130.0, "y": 170.0}])
            self.assertTrue(loads)     # 确实走了 Pillow 整幅解码
            self.assertAlmostEqual(res["values"]["A"]["value"],
                                   float(array[2:4, 2:4].mean()), places=6)

    def test_minus_32767_in_window_read_keeps_nodata_semantics(self):
        import numpy as np

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "strip_nodata.tif"
            array = np.asarray([[10, -32767], [30, 40]], dtype="int16")
            _write_window_tiff(path, array, rows_per_strip=1, compression=8)
            self.assertEqual(self._window_values(path, [(0, 1)]), [-32767.0])
            # 四角含 -32767 → 回退中心像元（(1,1)=40），与整幅路径一致
            res = t.sample_ground_elevations(
                [path], [{"label": "A", "x": 110.0, "y": 190.0}])
            self.assertEqual(res["values"]["A"]["value"], 40.0)
            # 中心像元本身是 -32767 → 该分幅无值
            center_nodata = Path(tmp) / "strip_nodata_center.tif"
            _write_window_tiff(center_nodata,
                               np.asarray([[10, 20], [30, -32767]], dtype="int16"),
                               rows_per_strip=1)
            res2 = t.sample_ground_elevations(
                [center_nodata], [{"label": "B", "x": 110.0, "y": 190.0}])
            self.assertEqual(res2["values"], {})

    def test_deflate_predictor2_uint16_matches_pillow(self):
        import numpy as np
        from PIL import Image

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "pred_pillow.tif"
            info = {33550: (10.0, 10.0, 0.0),
                    33922: (0.0, 0.0, 0.0, 100.0, 200.0, 0.0),
                    278: 4, 317: 2}
            array = np.arange(16, dtype="uint16").reshape(4, 4) * 3 + 7
            Image.fromarray(array).save(str(path), tiffinfo=info,
                                        compression="tiff_deflate")
            meta = t.parse_geotiff(path).data["meta_obj"]
            self.assertEqual(meta.layout.predictor, 2)
            coords = [(0, 0), (0, 3), (3, 3)]
            self.assertEqual(self._window_values(path, coords),
                             [float(array[row, col]) for row, col in coords])

    def test_predictor2_multi_strip_matches_full_decode(self):
        import numpy as np

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "pred_strip.tif"
            array = (np.arange(1, 49, dtype="uint16").reshape(6, 8) * 5 + 11)
            _write_window_tiff(path, array, rows_per_strip=2,
                               compression=8, predictor=2)
            coords = [(0, 0), (1, 4), (5, 7), (3, 2)]
            self.assertEqual(self._window_values(path, coords),
                             self._full_values(path, coords))

    def test_apply_predictor_reconstructs_manual_diff_bytes(self):
        import numpy as np

        unsigned = np.asarray([5, 1, 2], dtype="<u2").reshape(1, 3)
        self.assertEqual([int(v) for v in t._apply_predictor(unsigned, 16)[0]],
                         [5, 6, 8])
        signed = np.asarray([-5, 1, 2], dtype="<i2").reshape(1, 3)
        self.assertEqual([int(v) for v in t._apply_predictor(signed, 16)[0]],
                         [-5, -4, -2])

    def test_deflate_tile_window_covers_edge_tiles(self):
        import numpy as np

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "tiles.tif"
            array = np.arange(1, 57, dtype="uint16").reshape(7, 8)
            _write_window_tiff(path, array, tile=(4, 4), compression=8)
            coords = [(0, 0), (0, 7), (6, 7), (5, 3), (3, 4)]
            self.assertEqual(self._window_values(path, coords),
                             self._full_values(path, coords))
            res = t.sample_ground_elevations(
                [path], [{"label": "A", "x": 130.0, "y": 170.0}])
            self.assertAlmostEqual(res["values"]["A"]["value"],
                                   float(array[2:4, 2:4].mean()), places=6)

    def test_big_endian_strip_window_matches_full_decode(self):
        import numpy as np

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "mm_strip.tif"
            array = np.arange(1, 65, dtype="uint16").reshape(8, 8)
            _write_window_tiff(path, array, rows_per_strip=2, endian=">")
            coords = [(0, 0), (2, 5), (7, 7)]
            self.assertEqual(self._window_values(path, coords),
                             self._full_values(path, coords))

    def test_block_cache_is_bounded(self):
        import numpy as np

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "many_strips.tif"
            array = np.arange(1, 241, dtype="uint16").reshape(30, 8)
            _write_window_tiff(path, array, rows_per_strip=1, compression=8)
            parsed = t.parse_geotiff(path)
            reader = t._TiffWindowReader(parsed.data["meta_obj"])
            try:
                for row in range(30):
                    self.assertEqual(reader.value(row, 0), float(array[row, 0]))
                self.assertLessEqual(len(reader._cache), 8)
            finally:
                reader.close()


class TestTerrainOnExistingReuse(unittest.TestCase):
    """库内既有同名登记：skip=沿用身份+刷新权威列+接管归属；replace=可换字节。

    内网 2026-11-27：旧一次运行已建好地形登记（且 Owner 是别人），重跑预检把
    「已有同名」一律当死结。这里钉住容错语义——沿用同一 Files/GeoData 行，
    不新建行、不重复挂载，OwnerId 接管并把旧值写进 rollback。
    """

    DB = "MUPLocalDb_terrain_reuse_verify"

    def _meta(self, tmp):
        path = Path(tmp) / "dem.tif"
        _write_tif(path, width=4, height=4)
        parsed = t.parse_geotiff(path)
        self.assertTrue(parsed.ok, parsed.message)
        return parsed.data["meta_obj"]

    @staticmethod
    def _fake_db(meta, *, n_title="1", n_path="1", old_size=None,
                 old_hash=None, old_owner="old-owner"):
        old_size = str(int(meta.size_bytes if old_size is None else old_size))
        old_hash = (meta.md5.hex() if old_hash is None else old_hash).upper()

        def fake(db, sql, timeout=120, var_width=None):
            text = " ".join(sql.split())
            up = text.upper()
            if up.startswith("SELECT TOP 1 ID FROM DBO.FILES WHERE PATH="):
                return [["file-1"]]
            if up.startswith("SELECT TOP 1 ID FROM DBO.GEODATA WHERE TITLE="):
                return [["geo-1"]]
            if "SELECT (SELECT COUNT(*)" in up:
                return [[n_title, n_path]]
            if "FROM DBO.GEODATA G WHERE G.TITLE=" in up:
                return [["geo-1", "file-1", old_size, "4531", old_owner, "2",
                         t.DISC_GEODATA_FILE, str(t.NATURE_OROGRAPHY),
                         str(t.FILE_EXTENSION_TIF), '{"old":true}']]
            if "FROM DBO.FILES F WHERE F.PATH=" in up:
                return [["file-1", old_size, "16", old_hash,
                         t.DISC_FILE_OROGRAPHY]]
            if "MUPUSEROBJECT" in up:
                return [["old-login"]]
            raise AssertionError("未预期的查询: " + sql)

        return fake

    def _build(self, meta, fake, on_existing, site=None):
        with mock.patch.object(t.mw, "_query_rows", side_effect=fake):
            return t.build_plan(t.TerrainSpec(terrain_name="样例地形"),
                                meta, self.DB, owner_id="owner-new",
                                on_existing=on_existing, site=site)

    def test_skip_reuses_same_rows_and_takes_over_owner(self):
        with tempfile.TemporaryDirectory() as tmp:
            meta = self._meta(tmp)
            res = self._build(meta, self._fake_db(meta), "skip")
            self.assertTrue(res.ok, res.message)
            plan = res.data["plan_obj"]
            self.assertTrue(plan.reused)
            self.assertFalse(plan.replaced_existing)
            self.assertEqual(plan.existing_owner, "old-owner")
            self.assertEqual(plan.existing_owner_login, "old-login")
            self.assertEqual(plan.file_id, "file-1")
            self.assertEqual(plan.geodata_id, "geo-1")
            self.assertNotIn("INSERT INTO dbo.Files", plan.sql)
            self.assertNotIn("INSERT INTO dbo.GeoData", plan.sql)
            self.assertIn("UPDATE dbo.Files SET Hash=", plan.sql)
            self.assertIn("UPDATE dbo.GeoData SET Size=", plan.sql)
            self.assertIn("OwnerId=N'owner-new'", plan.sql)
            # 回滚还原旧 Owner/Hash/Footprint，不是删行
            self.assertIn("OwnerId=N'old-owner'", plan.rollback_sql)
            self.assertIn("0x" + meta.md5.hex().upper(), plan.rollback_sql)
            self.assertIn('{"old":true}', plan.rollback_sql)

    def test_skip_refuses_when_bytes_differ(self):
        with tempfile.TemporaryDirectory() as tmp:
            meta = self._meta(tmp)
            fake = self._fake_db(meta, old_size=int(meta.size_bytes) + 4)
            res = self._build(meta, fake, "skip")
            self.assertFalse(res.ok)
            self.assertIn("不一致", res.message)

    def test_replace_allows_new_bytes_on_same_registration(self):
        with tempfile.TemporaryDirectory() as tmp:
            meta = self._meta(tmp)
            fake = self._fake_db(meta, old_hash="00" * 16)
            res = self._build(meta, fake, "replace")
            self.assertTrue(res.ok, res.message)
            plan = res.data["plan_obj"]
            self.assertTrue(plan.reused)
            self.assertTrue(plan.replaced_existing)
            self.assertNotIn("INSERT INTO dbo.Files", plan.sql)

    def test_duplicate_registration_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            meta = self._meta(tmp)
            fake = self._fake_db(meta, n_title="2")
            res = self._build(meta, fake, "skip")
            self.assertFalse(res.ok)
            self.assertIn("无法确定沿用哪一条", res.message)

    def test_mount_already_present_is_not_reinserted(self):
        with tempfile.TemporaryDirectory() as tmp:
            meta = self._meta(tmp)
            fake = self._fake_db(meta)
            mount = {"site_id": "site-1", "site_name": "样例站", "env_id": "env-1",
                     "projection": "PROJCS[\"旧投影\"]", "center_x": 1.0,
                     "center_y": 2.0}
            with mock.patch.object(t, "_existing_file_mount", return_value=mount):
                res = self._build(meta, fake, "skip", site="样例站")
            self.assertTrue(res.ok, res.message)
            plan = res.data["plan_obj"]
            self.assertNotIn("INSERT INTO dbo.DataSource", plan.sql)
            self.assertNotIn("INSERT INTO dbo.EnvironmentData", plan.sql)
            self.assertIn("UPDATE dbo.Sites SET Projection=", plan.sql)
            self.assertIn("0x" + "PROJCS[\"旧投影\"]".encode("utf-16-le").hex().upper(),
                          plan.rollback_sql)
            self.assertFalse(plan.site.created_env)

    def test_existing_mount_probe_reads_center_full_precision(self):
        """站点中心回读不得落回 6 位有效数字（内网 2026-11-30 重跑 skip 误报根因）。

        `CAST(float AS varchar)` 默认 style 0 只有 6 位有效数字：大坐标（带号/40 度带，
        如 40533190.77）会被截成 4.05332e+007，差几十米。这个值进
        SiteMount.center_old_*，写后校验按 1e-6 断言「站点中心未被挂载改动」，于是
        每次重跑 skip 都在地形步以「站点挂载校验不一致」退出 5（内网实测快照
        40533200.0 vs 校验读 40533190.773，差 ≈9.2 m）。改为 style 3（17 位
        有效数字，double 往返无损）后与校验侧的原始 SELECT 同值。
        """
        sqls = []

        def fake(db, sql, timeout=120, var_width=None):
            sqls.append(" ".join(sql.split()))
            return [["site-1", "样例站", "env-1", "PROJCS[X]",
                     "4.0533190773000000e+007", "4.9712579250000000e+006"]]

        with mock.patch.object(t.mw, "_query_rows", side_effect=fake):
            probe = t._existing_file_mount(self.DB, "样例站", "file-1")
        self.assertIsNotNone(probe)
        self.assertNotIn("error", probe)
        self.assertEqual(probe["center_x"], 40533190.773)
        self.assertEqual(probe["center_y"], 4971257.925)
        self.assertIn("CONVERT(varchar(41), s.CenterX, 3)", sqls[0])
        self.assertNotIn("CAST(s.CenterX AS varchar", sqls[0])
        # 内网 #69 的判据：满精度快照与校验侧原始读数的差必须远小于 1e-6 容差。
        self.assertTrue(t._same_number("40533190.773", probe["center_x"]))
        self.assertFalse(t._same_number("4.05332e+007", probe["center_x"]))

    def test_site_check_failure_names_the_failed_item(self):
        """写后校验失败必须点名失败项（内网只看到笼统一句无法定位）。"""
        detail = t._site_check_detail(["site_center_unchanged", "ogc_retired", "新键"])
        self.assertIn("站点中心被改动（site_center_unchanged）", detail)
        self.assertIn("旧 OGC 挂载未退役（ogc_retired）", detail)
        self.assertIn("新键", detail, "未知校验收键不得被吞掉")
        self.assertIn("；", detail)

    def test_skip_reused_registration_verifies_remote_size_only(self):
        """沿用既有登记时不再把整份远端文件下载回本机重算 MD5。

        build_plan 的 existing_registration 已按 Files.Hash+Size 确认同一条登记；
        远端再下载 531MB（内网 terrain 步 45–51s 的主要来源）只是探测带外篡改。
        改后沿用只核对远端 SIZE，并在结果里如实记 size-only。
        """
        calls = {}

        class _Backend:
            kind = "ftp"

            def uri_for(self, rel):
                return "ftp://vault/" + rel

            def verify(self, rel, expect_size=None, expect_md5=None, deep=True):
                calls.update(rel=rel, deep=deep)
                return {"size": expect_size, "md5_checked": bool(deep)}

            def close(self):
                pass

        with tempfile.TemporaryDirectory() as tmp:
            meta = self._meta(tmp)
            plan_res = self._build(meta, self._fake_db(meta), "skip")
            self.assertTrue(plan_res.ok, plan_res.message)
            plan = plan_res.data["plan_obj"]
            self.assertTrue(plan.reused)
            self.assertTrue(plan.existing_skip_ok)
            with mock.patch.object(
                    t.mvw, "probe_exists",
                    return_value={"exists": True, "error": None,
                                  "uri": "ftp://vault/x"}), \
                    mock.patch.object(t.mw, "_run_sql",
                                      return_value=(True, "", "")), \
                    mock.patch.object(t, "_verify", return_value=t.mw.ImportResult(
                        True, t.ImportCode.OK, "写后校验通过")):
                res = t.apply_plan(self.DB, plan, vault_backend=_Backend(),
                                   on_existing="skip")
        self.assertTrue(res.ok, res.message)
        self.assertFalse(calls["deep"])
        self.assertEqual(res.data["vault_recheck"], "size")
        self.assertIn("未重算 MD5", res.message)

    def test_skip_without_registration_still_verifies_bytes(self):
        """vault 有同名孤儿文件、库内没有登记时仍做字节级核对（要新写 Hash）。"""
        calls = {}

        class _Backend:
            kind = "ftp"

            def uri_for(self, rel):
                return "ftp://vault/" + rel

            def verify(self, rel, expect_size=None, expect_md5=None, deep=True):
                calls.update(deep=deep)
                return {"size": expect_size, "md5_checked": bool(deep)}

            def close(self):
                pass

        with tempfile.TemporaryDirectory() as tmp:
            meta = self._meta(tmp)
            plan = t.WritePlan(
                spec=t.TerrainSpec(terrain_name="孤儿地形"), meta=meta,
                file_id="new-file", geodata_id="new-geo",
                display_name=meta.path.name,
                vault_rel_path=t.copy_vault_rel(Path(tmp) / meta.path.name),
                footprint="{}", epsg=4531, owner_id="owner-new")
            with mock.patch.object(
                    t.mvw, "probe_exists",
                    return_value={"exists": True, "error": None,
                                  "uri": "ftp://vault/x"}), \
                    mock.patch.object(t.mw, "_run_sql",
                                      return_value=(True, "", "")), \
                    mock.patch.object(t, "_verify", return_value=t.mw.ImportResult(
                        True, t.ImportCode.OK, "写后校验通过")):
                res = t.apply_plan(self.DB, plan, vault_backend=_Backend(),
                                   on_existing="skip")
        self.assertTrue(res.ok, res.message)
        self.assertTrue(calls["deep"])

    def test_missing_vault_file_blocks_skip(self):
        """库内有登记但 vault 没有字节：skip 不能偷换成上传。"""
        with tempfile.TemporaryDirectory() as tmp:
            meta = self._meta(tmp)
            fake = self._fake_db(meta)

            class _Backend:
                kind = "local"

                def uri_for(self, rel):
                    return "file:///" + rel

                def close(self):
                    pass

            with mock.patch.object(t.mvw, "probe_exists",
                                   return_value={"exists": False, "error": None,
                                                 "uri": "file:///x"}), \
                    mock.patch.object(t.mw, "_query_rows", side_effect=fake):
                plan_res = t.build_plan(t.TerrainSpec(terrain_name="样例地形"),
                                        meta, self.DB, owner_id="owner-new",
                                        on_existing="skip")
                self.assertTrue(plan_res.ok, plan_res.message)
                out = t.apply_plan(self.DB, plan_res.data["plan_obj"],
                                   vault_root="unused", on_existing="skip",
                                   vault_backend=_Backend())
            self.assertFalse(out.ok)
            self.assertIn("vault 里没有对应文件", out.message)


class TestTerrainOwnerLogin(unittest.TestCase):
    """测试 terrain parser 与 build_plan 透传 --owner-login 到 _pick_owner。"""

    def test_terrain_parser_accepts_owner_login(self):
        parser = t._build_parser()
        args = parser.parse_args(["--db", "MUPLocalDb_x_verify", "--tif", "x.tif",
                                  "--owner-login", "operator_t"])
        self.assertEqual(args.owner_login, "operator_t")

    def test_terrain_build_plan_passes_owner_login_to_pick_owner(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "dem.tif"
            _write_tif(p, width=4, height=4)
            meta = t.parse_geotiff(p).data["meta_obj"]
            spec = t.TerrainSpec(terrain_name="样例地形", owner_login="operator_t")
            with mock.patch.object(t.mw, "_pick_owner", return_value=("owner-1", "")) as mock_pick, \
                    mock.patch.object(t, "_same_name_conflicts", return_value=[]):
                res = t.build_plan(spec, meta, "MUPLocalDb_x_verify")
            self.assertTrue(res.ok, res.message)
            mock_pick.assert_called_once_with("MUPLocalDb_x_verify", None, login="operator_t")


if __name__ == "__main__":
    unittest.main()
