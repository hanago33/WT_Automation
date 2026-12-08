# encoding: utf-8
"""地形图导入（模式 B，对标 mup_weather_import / mup_turbine_import）：
GeoTIFF 元数据解析 + WGS84 footprint + GeoData 全局库两行落库（可选站点挂载）。

职责
----
  GeoTIFF（地形/DEM .tif） + 元参数（名称/访问级别/目标 EPSG）
      -> stdlib 解析 TIFF/GeoTIFF 元数据（尺寸/像元/NoData/GeoKeys；不读像元、不依赖 GDAL）
      -> 16 字节 MD5 + FootprintJSON（WGS84 四角，横轴墨卡托逆变换，纯 Python）
      -> 两行落库（Files: MTDFileOrography + GeoData: MTDGeoDataFile）
      -> vault 原样字节复制 DATAFILES\\OROGRAPHY\\<源文件名>
  可选 --site：站点挂载扩展（接口预留）—— DataSource(MTDSiteEnvironmentFileDataSource)
      + Sites.Projection（官方 725 字符 WKT），快照回滚。
      站点/工况中心（Sites.CenterX/CenterY、Cases.CenterX/CenterY）**只读不写**：
      中心由 mup_site_import 按项目范围推导，是地形/绘图/CFD 的共同参照原点，
      挂载地形不得重定位站点（2026-11-16 用户报「WT 坐标偏差」即此缺陷）。
  --mount-stream（2026-11-05 「创建新的地形数据」表单取证）：选内置 OGC 流目录
      （NASADEM30m / SRTM30m / SRTM90m_Meteodyn）→ 恰好 3 行落库：
      EnvironmentData(MTDSiteOrographyData, Unit=10000=米) +
      DataSource(MTDSiteEnvironmentOgcStreamDataSource → OgcStream) +
      Case_EnvironmentDatas。无 tif、无 vault、无投影联动（与粗糙度写者同构）。
  --mount-geodata（2026-11-23 资料库扫描/选择）：直接选 dbo.GeoData 里已有的地形条目
      （Nature=1；OGC 条目走 OgcStream，已登记文件走 Files + MTDSiteEnvironmentFileDataSource）
      → 同样是 3 行、零 vault 写入。分幅覆盖不全时对第二幅重复调用并配
      --file-order-index（+ --stack）：每层一行 EnvironmentData，既有行不动。
  --mount-site：既有 --site 的「首挂解锁」——站点没有地形 EnvironmentData 骨架行时，
      在同一事务里先自建骨架（EnvironmentData + Case_EnvironmentDatas），再写文件
      DataSource + 投影；骨架行已存在时行为与今天逐字一致（不改语义）。
  --stack：多层叠加（用户第 3 条需求 (b)/(c) 的机制层）——厂商口径（美迪 MUP 公众号问答
      05 期问题 2 选项 (2)、07 期第 40 行）要求实测地形与在线地形（NASADEM/SRTM）**同时
      挂载**、实测在上 / 在线在下，软件计算时用在线数据补齐实测未覆盖的外围。实现上
      每一层 = 同站点**再新建**一行 EnvironmentData（+ 自己的 DataSource/Case_EnvironmentDatas），
      **不删/不复用既有行**；层序靠 FileOrderIndex（实测在上=较小值、在线在下=较大值），
      默认拒绝与既有层同序（--allow-duplicate-order 放行）。--tif 路径必须配 --mount-site
      （叠加层总是新建骨架行），--mount-stream 路径天然新建三行。
      现网零多层金样（2 行 orography/2 行 roughness、FileOrderIndex 全 0）⇒ 顺序语义属
      inference，MUP GUI 验收待办。

证据锚点（99_synthesis/2026-11-04-terrain-*.md 四轮验证 + 本轮独立复算，均为观测）
----
  · GUI 金样（生产 MUPLocalDb，TEST1_Project_CGCS2000_43_1，2026-11-04 用户导入）：
      Files:   Discriminator='MTDFileOrography'，Path='DATAFILES\\OROGRAPHY\\<名>.tif'，
               RemoteStatus=0，Hash=16 字节原始 MD5，Size，DisplayName=<名>.tif，
               WktProjection=NULL，TimeStampStr/OfflineTimeStampStr/IsFromPostCFD/
               IsEncrypted/CustomLocation_Id/ParentFile_Id 全 NULL。
      GeoData: Discriminator='MTDGeoDataFile'，FileExtension=5（枚举 TIF），Nature=1（Orography），
               Epsg=4531，Longitude/Latitude=0.0（CreateNewGeoDataFor 从不填坐标），
               AccessLevel=2，FootprintJSON=WGS84 四角 GeoJSON，
               OGCStream_Id=NULL，Description=''（GUI 金样为空串），File_Id 指向 Files。
  · 本轮新观测（金样 tif 只读复制出 vault 后逐标签复算）：
      1) 金样 tif 本身就是 user-defined CRS（ProjectedCSTypeGeoKey=32767）+ 完整 TM GeoKeys
         （CM129/FE43500000/k1/WGS84 椭球）+ PCS citation "PCS Name = <目录名>"；
         GUI 仍记 Epsg=4531 ⇒ GeoData.Epsg 来自 GUI 目录/用户选择，不是 GeoKeys 回显。
      2) 金样 FootprintJSON = 栅格矩形整体西移 sx/2、北移 sy/2。REA 取证（2026-11-26，
         MTDGisTools：MTDGISRasterReader.GetBoundingBoxInWGS84 用 GDAL geotransform 的
         四角 + GetTransformedPosition(x=gt0+gt1*px+gt2*py, y=gt3+gt4*px+gt5*py)）表明：
         这是 **GDAL 的 PixelIsPoint 语义**，不是 MUP 自造的约定——金样 tif 的
         GTRasterTypeGeoKey=2（tiepoint 指像元中心，GDAL 把 gt 原点移到像元左上角，
         即 -sx/2、+sy/2）；GTRasterTypeGeoKey=1/缺省（PixelIsArea）时 **不位移**。
         四角 xy 已用 MUP 自家投影栈（MTDProjectionConvertion 反射探针）逐角确证与金样
         逐位一致。本模块纯 Python 反算与之残差：
         lon ≤ 2.2e-11°，lat ≤ 4.3e-8°（≈4.8mm，DotSpatial 子午线弧长实现差，footprint 无影响）。
      3) 导入侧的投影是 **用户选的那个**（MTDGeoDataService.ComputeFootprint →
         MTDGisFileHelper.getBoundingBoxInWGS84(file, projection.WKT, 1)），tif 自带 WKT
         不参与；空 WKT（未选投影）则原值直通。GeoData.Epsg 必须能在 MUP 内置投影目录
         （MTDGisTools.Resources.ProjectionList）解析：目录含 4326/4610/4214 等 318 条
         地理坐标系，**不含 EPSG:4490（CGCS2000 地理）**。经纬度 tif 按 4326 登记
         （坐标数值不变；CGCS2000 与 WGS84 差异厘米级，目录内没有 4490）。
  · 消费端：GeoData+Files 两行冷启动即被「地理信息数据」识别（codebuddy PoC 用户复核通过）；
    站点挂载消费端亦被识别（地形面板无点击列出 TIF）；投影双重卡点根因 =
    WKT 硬编码字符串全等比较（必须用官方 725 字符串）+ dbo.Cases 中心坐标漏更。
  · 站点挂载投影接受与地图定位属 [推断]（官方 WKT + Cases 联动后的预期修复），GUI 待验。

红线
----
  · 默认 dry-run；写库必须 --apply 且 --db 显式；默认拒绝 MUPLocalDb（--danger-write-prod 才放行）。
  · 副本库写库必须配对副本 vault：--vault-root 显式且不得指向生产 vault（文件只进副本/沙盒 vault）。
  · 流挂载（--mount-stream）与库内条目挂载（--mount-geodata 且来源已登记）零 Vault、
    零文件写入：产物只落 --out-dir（默认系统临时目录）。
  · 单事务 + 回滚脚本（站点挂载部分为快照回滚）+ 写后校验（行数 + Hash 二进制等值
    + vault 文件 MD5 + 与金样模板逐字段比对）。
  · 同名拒绝（Files.Path / GeoData.Title / vault 目标文件已存在）；不启动 MUP、不触 HASP/GUI。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import shutil
import struct
import tempfile
import uuid
import zlib
from collections import OrderedDict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

import mup_environment_library as mel
import mup_file_journal
import mup_vault_write as mvw
import mup_weather_import as mw  # 错误代数 / SQL 工具 / vault 白名单（与 mup_site_import 同款复用）

# 错误代数重导出（API 使用方从本模块取，语义与气象/站点接口完全一致）
ImportCode = mw.ImportCode
ImportIssue = mw.ImportIssue
ImportResult = mw.ImportResult

__all__ = [
    "ImportIssue",
    "ImportResult",
    "ImportCode",
    "TerrainSpec",
    "GeoTiffMeta",
    "SiteMount",
    "WritePlan",
    "parse_geotiff",
    "ElevationSamplingError",
    "sample_ground_elevations",
    "footprint_corners",
    "detect_tif_epsg",
    "catalog_epsg",
    "infer_tif_epsg",
    "declared_epsg_mismatch",
    "footprint_json",
    "tm_forward",
    "tm_inverse",
    "resolve_epsg_params",
    "load_official_wkt",
    "build_prefixed_gk_wkt",
    "wkt_epsg_number",
    "wkt_false_easting",
    "coordinate_band_problem",
    "prefixed_epsg_from_easting",
    "build_plan",
    "apply_plan",
    "apply_ok",
    "copy_vault_rel",
    "probe_copy_target",
    "ON_EXISTING_CHOICES",
    "run",
    "StreamMountSpec",
    "StreamMountPlan",
    "resolve_ogc_stream",
    "build_stream_mount_plan",
    "apply_stream_plan",
    "run_stream_mount",
    "main",
]

DEFAULT_TARGET_EPSG = 4531
# 官方 EPSG:4531 WKT（MUP 内置目录 725 字符排版；MBASiteViewModel 对 dbo.Sites.Projection
# 做硬编码字符串字面全等比较，必须逐字符一致，antigravity CIL 证据）。
# 模块常量为权威回退：load_official_wkt 优先取本地文件（--wkt-file 显式或脚本同目录
# 缺省），无文件时降级用此常量——摆脱对 99_synthesis 临时研究目录的硬编码依赖。
OFFICIAL_WKT_4531 = 'PROJCS["CGCS2000 / 3-degree Gauss-Kruger zone 43", GEOGCS["China Geodetic Coordinate System 2000", DATUM["China 2000", SPHEROID["CGCS2000", 6378137, 298.257222101, AUTHORITY["EPSG", "1024"]], AUTHORITY["EPSG", "1043"]], PRIMEM["Greenwich", 0, AUTHORITY["EPSG", "8901"]], UNIT["degree", 0.0174532925199433], AXIS["Geodetic longitude", EAST], AXIS["Geodetic latitude", NORTH], AUTHORITY["EPSG", "4490"]], UNIT["m", 1], PROJECTION["Transverse_Mercator", AUTHORITY["EPSG", "9807"]], PARAMETER["central_meridian", 129], PARAMETER["latitude_of_origin", 0], PARAMETER["scale_factor", 1], PARAMETER["false_easting", 43500000], PARAMETER["false_northing", 0], AUTHORITY["EPSG", "4531"], AXIS["Easting", EAST], AXIS["Northing", NORTH]]'
DEFAULT_WKT_PATH = Path(__file__).with_name("wkt_4531_official.txt")

# MUP 投影目录 WKT 的文本模板（CGCS2000 带前缀高斯-克吕格，3°/6°）。
# 用 EPSG:4531 的参数生成后与 OFFICIAL_WKT_4531 **逐字节相同**（tests/test_projection_band.py
# 钉住这个锚），所以其余带号（例：40 带 = EPSG:4528）可生成 MUP 目录同款文本——
# 不再把 zone 43 写死到 40 带坐标上（内网 2026-11-27 实测：站点声明 4531、坐标与
# 地形/机位都是 40 带，MUP 按错投影反算，绘图框显示歪斜）。
_PREFIXED_GK_WKT_TEMPLATE = (
    'PROJCS["CGCS2000 / {degree}-degree Gauss-Kruger zone {zone}", '
    'GEOGCS["China Geodetic Coordinate System 2000", '
    'DATUM["China 2000", SPHEROID["CGCS2000", 6378137, 298.257222101, '
    'AUTHORITY["EPSG", "1024"]], AUTHORITY["EPSG", "1043"]], '
    'PRIMEM["Greenwich", 0, AUTHORITY["EPSG", "8901"]], '
    'UNIT["degree", 0.0174532925199433], AXIS["Geodetic longitude", EAST], '
    'AXIS["Geodetic latitude", NORTH], AUTHORITY["EPSG", "4490"]], '
    'UNIT["m", 1], PROJECTION["Transverse_Mercator", AUTHORITY["EPSG", "9807"]], '
    'PARAMETER["central_meridian", {cm}], PARAMETER["latitude_of_origin", 0], '
    'PARAMETER["scale_factor", 1], PARAMETER["false_easting", {fe}], '
    'PARAMETER["false_northing", 0], AUTHORITY["EPSG", "{epsg}"], '
    'AXIS["Easting", EAST], AXIS["Northing", NORTH]]'
)
_AUTHORITY_EPSG_RE = re.compile(r'AUTHORITY\["EPSG",\s*"(\d+)"\]')
_FALSE_EASTING_RE = re.compile(r'PARAMETER\["false_easting",\s*(-?\d+(?:\.\d+)?)\]')


def build_prefixed_gk_wkt(epsg: int) -> Optional[str]:
    """EPSG → MUP 投影目录同款 WKT 文本；非「CGCS2000 带前缀 3°/6°」系列返回 None。

    只覆盖有 4531 逐字节锚证的模板族（4513..4533 / 4491..4501）。其它 EPSG（CM 命名
    系列、Xian80、UTM…）目录文本未取证，调用方应 fail-closed 用 --wkt-file。
    """
    try:
        code = int(epsg)
    except (TypeError, ValueError):
        return None
    series = None
    for first, degree, first_zone, count in ((4513, 3, 25, 21), (4491, 6, 13, 11)):
        index = code - first
        if 0 <= index < count:
            series = (degree, first_zone + index)
            break
    if series is None:
        return None
    params = resolve_epsg_params(code)
    if params is None:
        return None
    degree, zone = series
    cm = float(degree * zone) if degree == 3 else float(6.0 * zone - 3.0)
    fe = float(zone * 1_000_000 + 500_000)
    if abs(params[1] - cm) > 1e-9 or abs(params[2] - fe) > 1e-9:
        return None  # 参数表与模板族不一致：不生成（fail-closed）
    return _PREFIXED_GK_WKT_TEMPLATE.format(
        degree=degree, zone=zone, cm=_plain_number(cm), fe=_plain_number(fe), epsg=code)


def _plain_number(value: float) -> str:
    """129.0 → "129"、43500000.0 → "43500000"（MUP 目录文本是无小数的整数写法）。"""
    return str(int(value)) if float(value).is_integer() else repr(float(value))


def wkt_epsg_number(wkt: str) -> Optional[int]:
    """WKT 文本 → 顶层投影坐标系 EPSG（最后一条 AUTHORITY；无则 None）。"""
    matches = _AUTHORITY_EPSG_RE.findall(str(wkt or ""))
    if not matches:
        return None
    try:
        return int(matches[-1])
    except ValueError:
        return None


def wkt_false_easting(wkt: str) -> Optional[float]:
    match = _FALSE_EASTING_RE.search(str(wkt or ""))
    if not match:
        return None
    try:
        return float(match.group(1))
    except ValueError:
        return None


def coordinate_band_problem(x: float, epsg: int) -> Optional[str]:
    """坐标 X 与投影带号的一致性判据；一致 / 无法判断返回 None，否则给可执行原因。

    带前缀的 GK（假东 = 带号×1e6+500000）要求 X 落在 [带号×1e6, (带号+1)×1e6)；
    无前缀（假东 50 万）要求 [0, 1e6)。这条判据就是内网「坐标 40 带、投影声明 43 带」
    的拦截点——错带数据在 MUP 里会按错投影反算，绘图框/图形全部失真。
    """
    params = resolve_epsg_params(int(epsg)) if epsg else None
    if params is None:
        return None  # 地理坐标系 / 未收录投影：没有带号可判
    try:
        value = float(x)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(value):
        return None
    fe = float(params[2])
    if fe >= 1_000_000.0:
        band = int(fe // 1_000_000)
        lo, hi = float(band * 1_000_000), float((band + 1) * 1_000_000)
        if lo <= value < hi:
            return None
        actual = int(value // 1_000_000) if abs(value) >= 1_000_000 else None
        return ("坐标 X={:.3f} 不在 EPSG:{}（{} 带，东坐标前缀 {}，量程 [{:.0f}, {:.0f})）内{}"
                "——投影带号与坐标不一致").format(
                    value, int(epsg), band, band, lo, hi,
                    "，该 X 属 {} 带".format(actual) if actual is not None else "")
    if 0.0 <= value < 1_000_000.0:
        return None
    return ("坐标 X={:.3f} 不在 EPSG:{}（无带号前缀，假东 {:.0f}）的常用量程 [0, 1000000) 内"
            "——投影带号与坐标不一致").format(value, int(epsg), fe)
def prefixed_epsg_from_easting(x: float) -> Optional[int]:
    """带号前缀东坐标（如 40533190）→ CGCS2000 带前缀系列 EPSG；判断不了返回 None。

    3° 带系 EPSG 4513–4533 的带号是 25–45，6° 带系 EPSG 4491–4501 的带号是
    13–23，两个量程不重叠，所以 x 的百万位前缀足以唯一确定系列与 EPSG。
    只用于「解析不到投影时按坐标兜底」——显式声明的 EPSG 永远优先。
    """
    try:
        value = float(x)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(value):
        return None
    band = int(abs(value) // 1_000_000)
    if 25 <= band <= 45:
        return 4513 + band - 25
    if 13 <= band <= 23:
        return 4491 + band - 13
    return None


OROGRAPHY_REL = "DATAFILES\\OROGRAPHY"
# dbo.Files.Path 的分隔符口径（库内是反斜杠路径，与 OROGRAPHY_REL 一致）。
# 收养模式要把「文件当前在 vault 里的相对路径」写进 Path，跨平台都得用反斜杠。
PATH_SEP = "\\"
DISC_FILE_OROGRAPHY = "MTDFileOrography"
DISC_GEODATA_FILE = "MTDGeoDataFile"
DISC_DS_FILE = "MTDSiteEnvironmentFileDataSource"
DISC_DS_OGC = "MTDSiteEnvironmentOgcStreamDataSource"
DISC_ENV_OROGRAPHY = "MTDSiteOrographyData"
# 粗糙度挂载行族（并列检查用，不属本入口）：判别值唯一口径 =
# mup_environment_library.ROUGHNESS_ENV_DISCRIMINATORS（读者侧只此一份）。
# 旧写法只认 WithDatabase ⇒ 文件型基类行 MTDSiteRoughnessData 被当成「站点没有粗糙度
# 挂载」：--require-peer 假失败并把已写好的地形行自动回滚（2026-11-23 codebuddy P1-2）。
DISC_ENV_ROUGHNESS = mel.ROUGHNESS_ENV_BASE            # 基类：文件型源、无对照表
DISC_ENV_ROUGHNESS_DB = mel.ROUGHNESS_ENV_WITH_DB       # 带对照表：OGC/Index 口径
ROUGHNESS_ENV_DISCRIMINATORS = tuple(mel.ROUGHNESS_ENV_DISCRIMINATORS)
DISC_OGC_OROGRAPHY = "MTDOGCStreamOrography"     # 地形流目录（生产 3 条）
DISC_OGC_ROUGHNESS = "MTDOGCStreamRoughness"     # 粗糙度流目录（8 条）——只用于拒绝
UNIT_METER = 10000            # MeteodynUtils.Tools.LengthUnit.Meter（金样唯一观测值=米）
STREAM_SOURCE_PREFIX = "oro:"  # OgcStream.IdOgcData 前缀（oro:NASADEM / oro:SRTM_1arcSec …）
# 快照哨兵：sqlcmd 把 SQL NULL 打成文本 'NULL'，与 mup_roughness_import 同口径
NULL_SENTINEL = "~NULL~"
# DataSource.TopographyStream_Id 的 SQL NULL 哨兵（写后校验 SELECT 的 ISNULL 口径）。
# 与上面的快照哨兵是两回事：快照哨兵必须选一个不可能出现在真值里的串，
# 这里则刻意用 sqlcmd 对 SQL NULL 的原生渲染文本 "NULL"，两写者同一常量。
SQL_NULL_SENTINEL = "NULL"
# 挂载载荷（plan.json）的来源说明：**按来源分支**，不许把文件型来源说成 OGC 流。
# 旧写法只有一句「地形数据来自 Geoserver OGC 流」，--mount-geodata 指向已登记文件
# 条目（source_kind=file）时与事实不符——文件在 dbo.Files 里，不在 Geoserver 侧。
NOTE_ZERO_VAULT_OGC = ("零 Vault/零文件写入：地形数据来自 Geoserver OGC 流"
                       "（create-terrain 表单直复刻）")
NOTE_ZERO_VAULT_FILE = ("零 Vault/零文件写入：地形数据来自资料库里已登记的 GeoData 文件条目"
                        "（挂接 dbo.Files 行，不复制数据文件）")
# 挂载行列清单（金样 DEMO 378c4759 / test 43b59b0d 实测，与粗糙度写者同一张表同一列集）
ENV_MOUNT_COLS = ("Id", "Unit", "ParentName", "Tags_SerializedValue", "FileOrderIndex",
                  "AttributName", "Density", "ValueInformation", "Discriminator",
                  "CorrespondenceFile_Id", "Parent_Id", "XOffset", "YOffset", "ZOffset",
                  "UseRasterization")
ENV_MOUNT_INT = {"Unit", "FileOrderIndex", "Density", "ValueInformation", "UseRasterization"}
ENV_MOUNT_FLOAT = {"XOffset", "YOffset", "ZOffset"}
# 本接口不认识的可空列：旧行若带非 NULL 值 ⇒ 让位回滚还原不了，必须 fail-closed 拒绝
ENV_MOUNT_REST = (
    "MesoMicro_StartDate", "MesoMicro_EndDate", "MesoMicro_Description",
    "MesoMicro_NorthWestLatitude", "MesoMicro_NorthWestLongitude",
    "MesoMicro_SouthEastLatitude", "MesoMicro_SouthEastLongitude",
    "MesoMicro_TemporalResolution", "MesoMicro_NbLatitude", "MesoMicro_NbLongitude",
    "MesoMicro_HorizontalResInMeter", "MesoMicro_Origin",
    "StabilityClassesCollection_SerializedValue", "MesoMicro_IsTemporalResRegular")
FILE_EXTENSION_TIF = 5   # MTD.File.Model.ExtensionType.TIF（金样观测）
NATURE_OROGRAPHY = 1     # MTD.File.Model.NatureType.Orography（金样观测）
EPSG_USER_DEFINED = 32767


# --- GeoTIFF 解析（纯 stdlib，仅元数据；参照 terrain_review_antigravity/parse_geotiff.py）---
TIFF_TYPE_SIZES = {1: 1, 2: 1, 3: 2, 4: 4, 5: 8, 6: 1, 7: 1, 8: 2, 9: 4, 10: 8, 11: 4, 12: 8}

TAG_NAMES = {
    256: "ImageWidth", 257: "ImageLength", 258: "BitsPerSample", 259: "Compression",
    262: "PhotometricInterpretation", 273: "StripOffsets", 277: "SamplesPerPixel",
    278: "RowsPerStrip", 279: "StripByteCounts", 284: "PlanarConfiguration",
    317: "Predictor",
    322: "TileWidth", 323: "TileLength", 324: "TileOffsets", 325: "TileByteCounts",
    330: "SubIFDs", 339: "SampleFormat", 33550: "ModelPixelScale", 33922: "ModelTiepoint",
    34264: "ModelTransformation", 34735: "GeoKeyDirectory", 34736: "GeoDoubleParams",
    34737: "GeoAsciiParams", 42112: "GDAL_METADATA", 42113: "GDAL_NODATA",
}

GEOKEY_NAMES = {
    1024: "GTModelTypeGeoKey", 1025: "GTRasterTypeGeoKey", 1026: "GTCitationGeoKey",
    2048: "GeographicTypeGeoKey", 2049: "GeogCitationGeoKey", 2056: "GeogEllipsoidGeoKey",
    2057: "GeogSemiMajorAxisGeoKey", 2058: "GeogSemiMinorAxisGeoKey",
    2059: "GeogInvFlatteningGeoKey", 2054: "GeogAngularUnitsGeoKey",
    3072: "ProjectedCSTypeGeoKey", 3073: "PCSCitationGeoKey", 3074: "ProjectionGeoKey",
    3075: "ProjCoordTransGeoKey", 3076: "ProjLinearUnitsGeoKey", 3078: "ProjStdParallel1GeoKey",
    3080: "ProjNatOriginLongGeoKey", 3081: "ProjNatOriginLatGeoKey",
    3082: "ProjFalseEastingGeoKey", 3083: "ProjFalseNorthingGeoKey",
    3092: "ProjScaleAtNatOriginGeoKey", 3093: "ProjScaleAtCenterGeoKey",
}

# GeogEllipsoidGeoKey (2056) 内置映射（金样=7030 WGS84）
ELLIPSOID_GEOKEYS = {7030: "WGS84", 1024: "CGCS2000", 7049: "Xian1980"}
# GeographicTypeGeoKey (2048) 内置映射（金样=4326 WGS84）
GEOGRAPHIC_GEOKEYS = {4326: "WGS84", 4490: "CGCS2000", 4610: "Xian1980"}


class GeoTiffError(ValueError):
    """GeoTIFF 元数据解析失败（格式不支持/结构非法）。"""


@dataclass
class _TiffLayout:
    """TIFF 像元块布局（strip/tile），供 _TiffWindowReader 按需解码。

    只描述「怎么定位一块像元字节」，不含任何像元值：未压缩按行 seek 读，
    压缩格式只解压覆盖采样点的条带/瓦片。
    """

    endian: str                       # struct 字节序前缀：'<'（II）/ '>'（MM）
    compression: int
    bits_per_sample: int
    sample_format: int                # 1=uint 2=int 3=float
    samples_per_pixel: int
    planar_configuration: int
    predictor: int
    is_tiled: bool
    rows_per_strip: int = 0
    strip_offsets: tuple = ()
    strip_byte_counts: tuple = ()
    tile_width: int = 0
    tile_length: int = 0
    tile_offsets: tuple = ()
    tile_byte_counts: tuple = ()


def _tiff_scalar_int(value: Any, default: Any = None) -> Any:
    """标签值归一化：标量 / 单元素列表 → int；其它形态返回 default。"""
    if isinstance(value, bool):
        return default
    if isinstance(value, int):
        return value
    if isinstance(value, (list, tuple)) and len(value) == 1:
        item = value[0]
        if isinstance(item, int) and not isinstance(item, bool):
            return item
    return default


def _tiff_int_tuple(value: Any) -> Optional[tuple]:
    """SHORT/LONG 的 offsets/bytecounts → tuple[int, ...]；形态不认识返回 None。"""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return (value,)
    if isinstance(value, (list, tuple)) and all(
            isinstance(item, int) and not isinstance(item, bool) for item in value):
        return tuple(value)
    return None


def _tiff_layout_from_entries(entries: dict[str, dict], endian: str,
                              width: int, height: int) -> Optional[_TiffLayout]:
    """从已解析的 IFD 标签构造布局；缺字段/形态不认识时返回 None（回退 Pillow）。"""
    def raw(name: str) -> Any:
        return entries.get(name, {}).get("value")

    compression = _tiff_scalar_int(raw("Compression"), 1)
    bits = _tiff_scalar_int(raw("BitsPerSample"))
    sample_format = _tiff_scalar_int(raw("SampleFormat"), 1)
    samples = _tiff_scalar_int(raw("SamplesPerPixel"), 1)
    planar = _tiff_scalar_int(raw("PlanarConfiguration"), 1)
    predictor = _tiff_scalar_int(raw("Predictor"), 1)
    if None in (compression, bits, sample_format, samples, planar, predictor):
        return None

    layout = _TiffLayout(
        endian=endian, compression=int(compression), bits_per_sample=int(bits),
        sample_format=int(sample_format), samples_per_pixel=int(samples),
        planar_configuration=int(planar), predictor=int(predictor),
        is_tiled="TileWidth" in entries,
    )
    if layout.is_tiled:
        layout.tile_width = _tiff_scalar_int(raw("TileWidth"), 0)
        layout.tile_length = _tiff_scalar_int(raw("TileLength"), 0)
        offsets = _tiff_int_tuple(raw("TileOffsets"))
        counts = _tiff_int_tuple(raw("TileByteCounts"))
        if not layout.tile_width or not layout.tile_length or not offsets or counts is None:
            return None
        layout.tile_offsets, layout.tile_byte_counts = offsets, counts
    else:
        rows_per_strip = _tiff_scalar_int(raw("RowsPerStrip"))
        offsets = _tiff_int_tuple(raw("StripOffsets"))
        counts = _tiff_int_tuple(raw("StripByteCounts"))
        if offsets is None or counts is None or not offsets:
            return None
        if not rows_per_strip or rows_per_strip <= 0:   # 缺省 = 整幅一条带
            rows_per_strip = height
        layout.rows_per_strip = int(rows_per_strip)
        layout.strip_offsets, layout.strip_byte_counts = offsets, counts
    return layout


@dataclass
class GeoTiffMeta:
    path: Path
    size_bytes: int
    md5: bytes
    width: int
    height: int
    bits_per_sample: Any
    sample_format: Any
    compression: Any
    is_tiled: bool
    tile_width: Any = None
    tile_length: Any = None
    pixel_scale_x: float = 0.0
    pixel_scale_y: float = 0.0
    bbox: dict[str, float] = field(default_factory=dict)
    nodata: Optional[float] = None
    nodata_raw: Optional[str] = None
    geokeys: dict[str, Any] = field(default_factory=dict)
    epsg: Optional[int] = None          # ProjectedCSTypeGeoKey（无则为 None）
    geographic_epsg: Optional[int] = None
    citation: str = ""
    endian: str = ""                    # '<'（II）/ '>'（MM）；空 = 未知
    layout: Optional[_TiffLayout] = None  # 像元块布局（窗口读取用；不进 to_dict）

    def to_dict(self) -> dict:
        return {
            "path": str(self.path), "size_bytes": self.size_bytes,
            "md5": self.md5.hex().upper(), "width": self.width, "height": self.height,
            "bits_per_sample": self.bits_per_sample, "sample_format": self.sample_format,
            "compression": self.compression, "is_tiled": self.is_tiled,
            "tile_width": self.tile_width, "tile_length": self.tile_length,
            "pixel_scale": [self.pixel_scale_x, self.pixel_scale_y],
            "bbox": dict(self.bbox), "nodata": self.nodata,
            "epsg": self.epsg, "geographic_epsg": self.geographic_epsg,
            "citation": self.citation,
            "geokeys": {k: v for k, v in self.geokeys.items()},
        }


def _tiff_values(data: bytes, endian: str, typ: int, count: int, raw: bytes) -> Any:
    if typ == 2:  # ASCII
        return raw.decode("ascii", errors="replace").rstrip("\x00")
    fmt_by_type = {1: "B", 3: "H", 4: "I", 6: "b", 7: "B", 8: "h", 9: "i",
                   11: "f", 12: "d"}
    if typ in (5, 10):  # RATIONAL / SRATIONAL
        out = []
        step = 8
        for idx in range(count):
            chunk = raw[idx * step:(idx + 1) * step]
            if typ == 5:
                num, den = struct.unpack(endian + "II", chunk)
            else:
                num, den = struct.unpack(endian + "ii", chunk)
            out.append((num, den))
        return out[0] if count == 1 else out
    base = fmt_by_type.get(typ)
    if base is None:
        return raw
    vals = list(struct.unpack(endian + str(count) + base, raw))
    return vals[0] if count == 1 else vals


def parse_geotiff(path: Path) -> mw.ImportResult:
    """解析 GeoTIFF 元数据（IFD0 + GeoKeys），同一次读出 MD5。不读像元、不依赖 GDAL。"""
    path = Path(path)
    if not path.is_file():
        return mw.ImportResult(False, mw.ImportCode.INPUT, f"tif 文件不存在: {path}")
    data = path.read_bytes()
    if len(data) < 8:
        return mw.ImportResult(False, mw.ImportCode.INPUT, f"tif 文件过小（{len(data)} B）")
    md5 = hashlib.md5(data).digest()

    endian = {b"II": "<", b"MM": ">"}.get(data[:2])
    if endian is None:
        return mw.ImportResult(False, mw.ImportCode.INPUT, "不是 TIFF（字节序头非 II/MM）")
    magic = struct.unpack(endian + "H", data[2:4])[0]
    if magic == 43:
        return mw.ImportResult(False, mw.ImportCode.UNSUPPORTED, "BigTIFF 不支持（请另存为普通 TIFF）")
    if magic != 42:
        return mw.ImportResult(False, mw.ImportCode.INPUT, f"不是标准 TIFF（magic={magic}）")

    ifd_offset = struct.unpack(endian + "I", data[4:8])[0]
    try:
        num_entries = struct.unpack(endian + "H", data[ifd_offset:ifd_offset + 2])[0]
        entries: dict[str, dict] = {}
        pos = ifd_offset + 2
        for _ in range(num_entries):
            tag, typ, count = struct.unpack(endian + "HHI", data[pos:pos + 8])
            raw_field = data[pos + 8:pos + 12]
            size = count * TIFF_TYPE_SIZES.get(typ, 1)
            if size <= 4:
                raw = raw_field[:size]
            else:
                val_offset = struct.unpack(endian + "I", raw_field)[0]
                raw = data[val_offset:val_offset + size]
                if len(raw) < size:
                    return mw.ImportResult(False, mw.ImportCode.INPUT,
                                           f"标签 {TAG_NAMES.get(tag, tag)} 值越界（文件截断）")
            entries[TAG_NAMES.get(tag, f"Tag_{tag}")] = {
                "tag": tag, "type": typ, "count": count,
                "value": _tiff_values(data, endian, typ, count, raw),
            }
            pos += 12
    except (struct.error, IndexError) as exc:
        return mw.ImportResult(False, mw.ImportCode.INPUT, f"TIFF IFD 解析失败: {exc}")

    def _entry_int(name: str) -> Any:
        v = entries.get(name, {}).get("value")
        return v

    width, height = _entry_int("ImageWidth"), _entry_int("ImageLength")
    if not isinstance(width, int) or not isinstance(height, int) or width <= 0 or height <= 0:
        return mw.ImportResult(False, mw.ImportCode.INPUT, f"尺寸非法: {width} x {height}")

    scale = entries.get("ModelPixelScale", {}).get("value")
    tiepoint = entries.get("ModelTiepoint", {}).get("value")
    transform = entries.get("ModelTransformation", {}).get("value")
    sx = sy = 0.0
    x00 = y00 = 0.0
    if isinstance(scale, list) and len(scale) >= 2 and isinstance(tiepoint, list) and len(tiepoint) >= 6:
        sx, sy = float(scale[0]), float(scale[1])
        i, j, _k, x, y = (float(v) for v in tiepoint[:5])
        if sx <= 0 or sy <= 0:
            return mw.ImportResult(False, mw.ImportCode.INPUT, f"像元尺寸非法: {sx} x {sy}")
        x00, y00 = x - i * sx, y + j * sy          # 像素 (0,0) 左上角 = (xmin, ymax)
    elif isinstance(transform, list) and len(transform) == 16:
        # 仅接受正北朝上（无旋转/剪切）的仿射：x=m0*i+m3, y=m5*j+m7（m5<0）
        if not (transform[1] == 0 and transform[2] == 0 and transform[4] == 0
                and transform[6] == 0 and transform[5] < 0 < transform[0]):
            return mw.ImportResult(False, mw.ImportCode.UNSUPPORTED,
                                   "ModelTransformation 带旋转/剪切（非正北朝上），不支持")
        sx, sy = float(transform[0]), float(-transform[5])
        x00, y00 = float(transform[3]), float(transform[7])
    else:
        return mw.ImportResult(False, mw.ImportCode.INPUT,
                               "缺少 GeoTIFF 定位标签（ModelPixelScale+ModelTiepoint 或 ModelTransformation）")

    bbox = {
        "xmin": x00, "xmax": x00 + width * sx,
        "ymin": y00 - height * sy, "ymax": y00,
    }

    nodata_raw = entries.get("GDAL_NODATA", {}).get("value")
    nodata: Optional[float] = None
    if isinstance(nodata_raw, str) and nodata_raw.strip():
        try:
            nodata = float(nodata_raw.strip().strip("\x00"))
        except ValueError:
            nodata = None

    geokeys: dict[str, Any] = {}
    epsg: Optional[int] = None
    geographic_epsg: Optional[int] = None
    citation = ""
    gkd = entries.get("GeoKeyDirectory", {}).get("value")
    if isinstance(gkd, list) and len(gkd) >= 4:
        num_keys = gkd[3]
        doubles = entries.get("GeoDoubleParams", {}).get("value", [])
        if isinstance(doubles, (int, float)):
            doubles = [doubles]
        ascii_params = entries.get("GeoAsciiParams", {}).get("value") or ""
        if not isinstance(ascii_params, str):
            ascii_params = ""
        for k in range(num_keys):
            idx = 4 + k * 4
            if idx + 4 > len(gkd):
                break
            kid, loc, count, offset = gkd[idx:idx + 4]
            name = GEOKEY_NAMES.get(kid, f"GeoKey_{kid}")
            if loc == 0:
                val: Any = offset
            elif loc == 34736 and isinstance(doubles, list):
                val = doubles[offset:offset + count]
                val = val[0] if count == 1 and val else val
            elif loc == 34737:
                val = ascii_params[offset:offset + count].rstrip("|").rstrip("\x00")
            else:
                val = f"loc_{loc}@{offset}x{count}"
            geokeys[name] = val
            if kid == 3072 and isinstance(val, int):
                epsg = val
            if kid == 2048 and isinstance(val, int):
                geographic_epsg = val
            if kid in (1026, 3073) and isinstance(val, str):
                citation = citation or val

    meta = GeoTiffMeta(
        path=path, size_bytes=len(data), md5=md5, width=width, height=height,
        bits_per_sample=entries.get("BitsPerSample", {}).get("value"),
        sample_format=entries.get("SampleFormat", {}).get("value"),
        compression=entries.get("Compression", {}).get("value"),
        is_tiled="TileWidth" in entries,
        tile_width=entries.get("TileWidth", {}).get("value"),
        tile_length=entries.get("TileLength", {}).get("value"),
        pixel_scale_x=sx, pixel_scale_y=sy, bbox=bbox, nodata=nodata,
        nodata_raw=nodata_raw if isinstance(nodata_raw, str) else None,
        geokeys=geokeys, epsg=epsg, geographic_epsg=geographic_epsg, citation=citation,
        endian=endian,
        layout=_tiff_layout_from_entries(entries, endian, width, height),
    )
    return mw.ImportResult(True, mw.ImportCode.OK, "GeoTIFF 元数据解析完成",
                           data={"meta_obj": meta, "meta": meta.to_dict()})


# --- 地面高程采样（项目地形 tif → 元素地面高程） -----------------------------
class ElevationSamplingError(RuntimeError):
    """地形像元采样失败（格式/依赖/定位不支持）；调用方保留显式缺值，不猜。"""


# MUP 内置投影目录（MTDGisTools.Resources.ProjectionList，REA 2026-11-26）已确认存在的
# 地理坐标系：4326 WGS84、4610 Xian 1980、4214 Beijing 1954。目录里 **没有 4490**
# （CGCS2000 地理坐标），所以经纬度 tif 按 4326 登记，不能回显 4490。
MUP_CATALOG_GEOGRAPHIC_EPSGS = frozenset({4326, 4610, 4214})
# 经纬度数值在 4490（CGCS2000）与 4326（WGS84）下完全相同（差异在基准，厘米级），
# 登记 MUP 目录能解析的 4326；见 mup_terrain_import 模块头第 3 条证据。
_GEOGRAPHIC_TO_MUP_CATALOG = {4326: 4326, 4490: 4326, 4610: 4610, 4214: 4214}


def detect_tif_epsg(meta: GeoTiffMeta) -> Optional[int]:
    """tif **自身声明**、且 MUP 投影目录能解析的 EPSG；未声明返回 None。

    取值规则（只读 GeoKeys，不看坐标量级，因此可作写库前的一致性判据）：
      · ProjectedCSTypeGeoKey(3072) 存在且非 0/32767 → 该投影 EPSG；
      · 3072=32767 或带 TM 投影键（ProjCoordTrans/ProjFalseEasting/GTModelType=1）
        → 文件是 user-defined 投影，返回 None（只能人工给目录内 EPSG，金样先例）；
      · 否则看 GeographicTypeGeoKey(2048)：4490 折成 4326（MUP 目录无 4490，
        数值不变）；4326/4610/4214 原样；
      · 都没有 → None。
    """
    projected = int(meta.epsg or 0)
    if projected and projected != EPSG_USER_DEFINED:
        return projected
    geokeys = meta.geokeys or {}
    if (projected == EPSG_USER_DEFINED
            or geokeys.get("ProjCoordTransGeoKey") is not None
            or geokeys.get("ProjFalseEastingGeoKey") is not None
            or geokeys.get("GTModelTypeGeoKey") == 1):
        return None
    geographic = int(meta.geographic_epsg or 0)
    if geographic in _GEOGRAPHIC_TO_MUP_CATALOG:
        return _GEOGRAPHIC_TO_MUP_CATALOG[geographic]
    return None


def catalog_epsg(epsg: Optional[int]) -> Optional[int]:
    """任意来源的 EPSG → MUP 内置投影目录可登记的 EPSG；0/32767/None → None。

    供只有 GeoKeyDirectory、没有 geotransform 的最小 tif（CRS-only 读取）统一
    4490→4326 的口径；有 GeoTiffMeta 时仍以 detect_tif_epsg 为准（判据 owner）。
    """
    value = int(epsg or 0)
    if value in (0, EPSG_USER_DEFINED):
        return None
    return _GEOGRAPHIC_TO_MUP_CATALOG.get(value, value)


def declared_epsg_mismatch(meta: GeoTiffMeta, target_epsg: int) -> str:
    """写库前投影一致性提示；一致（或文件未声明投影）返回空串。

    单一口径 owner：地形/粗糙度两个写者都调用这里，避免各自复写 `meta.epsg` 判据
    而漏掉地理坐标系（3072 不存在、只有 2048）的情形。
    """
    declared = detect_tif_epsg(meta)
    if declared is None or int(target_epsg) == int(declared):
        return ""
    text = ("--target-epsg({}) 与 tif 声明的 EPSG:{} 不一致；请传与文件一致的投影"
            .format(target_epsg, declared))
    if int(meta.geographic_epsg or 0) == 4490 and declared == 4326:
        text += ("（tif GeoKeys 是 EPSG:4490 CGCS2000 经纬度；MUP 内置投影目录没有 4490，"
                 "统一登记 4326，经纬度数值不变）")
    elif declared in GEOGRAPHIC_EPSGS:
        text += ("（tif 是经纬度 GeoTIFF：target-epsg 应为 EPSG:{}，坐标即经纬度）"
                 .format(declared))
    return text


def _bbox_looks_geographic(meta: GeoTiffMeta) -> bool:
    """角点量级像经纬度（|x|≤180、|y|≤90）。只作无投影声明时的推断依据。"""
    b = meta.bbox or {}
    try:
        values = [float(b[key]) for key in ("xmin", "xmax", "ymin", "ymax")]
    except (KeyError, TypeError, ValueError):
        return False
    if not all(math.isfinite(value) for value in values):
        return False
    xmin, xmax, ymin, ymax = values
    return (-180.0 <= xmin <= 180.0 and -180.0 <= xmax <= 180.0
            and -90.0 <= ymin <= 90.0 and -90.0 <= ymax <= 90.0)


def infer_tif_epsg(meta: GeoTiffMeta) -> tuple[Optional[int], str]:
    """自动填写 target-epsg 的推断：(EPSG|None, 依据码)。

    依据码：geokeys=文件 GeoKeys 声明（可靠）；degrees=文件无投影声明但坐标量级
    像经纬度 → 推断 4326（**推断**，调用方必须在提示里说明）；空串=无法判断。
    写库前的一致性判据请用 detect_tif_epsg（不含 degrees 推断）。
    """
    declared = detect_tif_epsg(meta)
    if declared is not None:
        return declared, "geokeys"
    geokeys = meta.geokeys or {}
    if (int(meta.epsg or 0) == EPSG_USER_DEFINED
            or geokeys.get("ProjCoordTransGeoKey") is not None
            or geokeys.get("ProjFalseEastingGeoKey") is not None
            or geokeys.get("GTModelTypeGeoKey") == 1):
        return None, ""
    if _bbox_looks_geographic(meta):
        return 4326, "degrees"
    return None, ""


def _pixel_is_point(meta: GeoTiffMeta) -> bool:
    """GTRasterTypeGeoKey=2 ⇒ tiepoint 是像元中心（GDAL 会把 gt 原点平移半个像元）。"""
    return meta.geokeys.get("GTRasterTypeGeoKey") == 2


def _bilinear_coords(meta: GeoTiffMeta, x: float, y: float):
    """(x, y) → 双线性插值的四个角点与权重 (r0, c0, r1, c1, dr, dc)。

    连续像素坐标 col_f = (x - xmin)/sx - 0.5（像元中心在 i+0.5）；
    floor 后的小数部分就是与相邻像元中心的权重。坐标不在栅格内返回 None。
    """
    sx, sy = float(meta.pixel_scale_x), float(meta.pixel_scale_y)
    if sx <= 0 or sy <= 0:
        return None
    bbox = meta.bbox
    if not (bbox["xmin"] <= x <= bbox["xmax"] and bbox["ymin"] <= y <= bbox["ymax"]):
        return None
    col_f = (x - bbox["xmin"]) / sx - 0.5
    row_f = (bbox["ymax"] - y) / sy - 0.5
    c0 = int(math.floor(col_f))
    r0 = int(math.floor(row_f))
    dc = col_f - c0
    dr = row_f - r0
    c1, r1 = c0 + 1, r0 + 1
    width, height = int(meta.width), int(meta.height)
    c0 = min(max(c0, 0), width - 1)
    c1 = min(max(c1, 0), width - 1)
    r0 = min(max(r0, 0), height - 1)
    r1 = min(max(r1, 0), height - 1)
    return r0, c0, r1, c1, dr, dc


def _pixel_coords(meta: GeoTiffMeta, x: float, y: float) -> Optional[tuple[int, int]]:
    """(x, y) → 最近邻像元 (row, col)；不在栅格命名范围内返回 None。

    像元中心口径跟 GDAL geotransform（REA 2026-11-26 证据）：
      · PixelIsPoint（1025=2）：tiepoint 是 (0,0) 像元中心 ⇒ 像元中心在
        bbox_min + i*sx（bbox 为 tiepoint 起算），用 round(v)；
      · PixelIsArea（1025=1/缺省）：tiepoint 是像元左上角 ⇒ 像元中心在
        bbox_min + (i+0.5)*sx，用 floor(v)（边界落右侧/下侧像元）。
    """
    sx, sy = float(meta.pixel_scale_x), float(meta.pixel_scale_y)
    if sx <= 0 or sy <= 0:
        return None
    bbox = meta.bbox
    if not (bbox["xmin"] <= x <= bbox["xmax"] and bbox["ymin"] <= y <= bbox["ymax"]):
        return None
    # floor(v+0.5) 而非 round()：后者是 banker's rounding（0.5→0），边界像元会漂。
    half = 0.5 if _pixel_is_point(meta) else 0.0
    col = int(math.floor((x - bbox["xmin"]) / sx + half))
    row = int(math.floor((bbox["ymax"] - y) / sy + half))
    if not (0 <= row < meta.height and 0 <= col < meta.width):
        return None
    return row, col


class _TiffWindowUnsupported(Exception):
    """内部信号：当前 TIFF 布局/编码不支持窗口读取，调用方静默回退 Pillow。"""


# (SampleFormat, BitsPerSample) → numpy dtype 代码；未列出的组合一律不支持。
_TIFF_DTYPE_CODES = {
    (1, 8): "u1", (1, 16): "u2", (1, 32): "u4",
    (2, 8): "i1", (2, 16): "i2", (2, 32): "i4",
    (3, 32): "f4", (3, 64): "f8",
}
_TIFF_UNCOMPRESSED = 1
_TIFF_DEFLATE = frozenset({8, 32946})


def _apply_predictor(block, bits: int):
    """Predictor=2（水平差分）还原：按行累加，回绕在无符号域完成。

    block 是 2D numpy 数组（已按文件字节序解码）；差分是逐行的，故整块切片
    累加等价于 MUP/GDAL 的解码结果。有符号样本先 view 成同宽无符号再累加，
    最后 view 回原 dtype（2 的补码回绕与 TIFF 编码一致）。
    """
    import numpy as np

    dtype = block.dtype
    order = dtype.str[0] if dtype.str[:1] in ("<", ">") else "<"
    unsigned = np.dtype("{}{}u{}".format(order, "", dtype.itemsize))
    work = block.view(unsigned)
    acc = np.cumsum(work.astype(np.uint64), axis=1, dtype=np.uint64)
    if bits < 64:
        acc &= np.uint64((1 << bits) - 1)
    return acc.astype(unsigned).view(dtype)


class _TiffWindowReader:
    """按 TIFF strip/tile 窗口读取单个像元值（绝不整幅解码）。

    支持矩阵：
      · 压缩：未压缩(1)、Deflate(8/32946，zlib)；
      · 布局：strip、tile；
      · 样本：单样本(SamplesPerPixel=1 且 PlanarConfiguration=1)，
        uint8/16/32、int8/16/32、float32/64；
      · Predictor=1/2（2 仅整数，逐行水平差分）。
    其它形态（LZW/PackBits/JPEG、多样本、BigTIFF、缺标签…）在构造或读取时
    抛 _TiffWindowUnsupported，由 _sample_band_values 静默回退整幅解码。

    只解码覆盖 (row, col) 的块：未压缩 strip 按行 seek 读，压缩 strip/tile
    只解压该块；解压后的小块进 LRU（上限 CACHE_LIMIT 块）。
    """

    CACHE_LIMIT = 8

    def __init__(self, meta: GeoTiffMeta):
        layout = meta.layout
        if layout is None:
            raise _TiffWindowUnsupported("缺少 TIFF 块布局")
        if int(layout.compression) != _TIFF_UNCOMPRESSED and \
                int(layout.compression) not in _TIFF_DEFLATE:
            raise _TiffWindowUnsupported(
                "压缩方式 {} 不支持窗口读取".format(layout.compression))
        if int(layout.samples_per_pixel) != 1 or int(layout.planar_configuration) != 1:
            raise _TiffWindowUnsupported("仅支持单样本平面（SamplesPerPixel=1）")
        if not (0 <= int(layout.predictor) <= 2):
            raise _TiffWindowUnsupported(
                "Predictor={} 不支持".format(layout.predictor))
        if int(layout.predictor) == 2 and int(layout.sample_format) == 3:
            raise _TiffWindowUnsupported("浮点样本不支持 Predictor=2")
        code = _TIFF_DTYPE_CODES.get(
            (int(layout.sample_format), int(layout.bits_per_sample)))
        if code is None:
            raise _TiffWindowUnsupported(
                "SampleFormat={} BitsPerSample={} 不支持".format(
                    layout.sample_format, layout.bits_per_sample))
        try:
            import numpy as np  # 只在窗口路径需要
        except ImportError:
            raise _TiffWindowUnsupported("numpy 不可用")

        self._layout = layout
        self._width = int(meta.width)
        self._height = int(meta.height)
        self._endian = layout.endian if layout.endian in ("<", ">") else "<"
        self._dtype = np.dtype(self._endian + code)
        self._itemsize = self._dtype.itemsize
        self._compression = int(layout.compression)
        self._predictor = int(layout.predictor)
        self._bits = int(layout.bits_per_sample)
        if self._width <= 0 or self._height <= 0:
            raise _TiffWindowUnsupported("图像尺寸非法")
        if layout.is_tiled:
            if layout.tile_width <= 0 or layout.tile_length <= 0:
                raise _TiffWindowUnsupported("tile 尺寸非法")
            self._tiles_across = (self._width + layout.tile_width - 1) // layout.tile_width
        else:
            if layout.rows_per_strip <= 0:
                raise _TiffWindowUnsupported("RowsPerStrip 非法")
        self._cache: "OrderedDict[tuple, object]" = OrderedDict()
        try:
            self._fh = open(str(meta.path), "rb")
        except OSError as exc:
            raise _TiffWindowUnsupported("tif 打开失败: {}".format(exc))

    # --- 句柄 / 缓存 ------------------------------------------------------
    def close(self) -> None:
        handle, self._fh = getattr(self, "_fh", None), None
        if handle is not None:
            try:
                handle.close()
            except OSError:      # pragma: no cover —— 关闭失败不影响采样
                pass
        self._cache.clear()

    def _cache_get(self, key: tuple):
        block = self._cache.get(key)
        if block is not None:
            self._cache.move_to_end(key)
        return block

    def _cache_put(self, key: tuple, block) -> None:
        self._cache[key] = block
        self._cache.move_to_end(key)
        while len(self._cache) > self.CACHE_LIMIT:
            self._cache.popitem(last=False)

    # --- 块读取 / 解码 ----------------------------------------------------
    def _read(self, offset: int, bytecount: int) -> bytes:
        if offset < 0 or bytecount <= 0:
            raise _TiffWindowUnsupported("块偏移/长度非法")
        self._fh.seek(int(offset))
        payload = self._fh.read(int(bytecount))
        if len(payload) != int(bytecount):     # 文件截断
            raise _TiffWindowUnsupported("块越界（文件截断）")
        return payload

    def _decompress(self, payload: bytes) -> bytes:
        if self._compression == _TIFF_UNCOMPRESSED:
            return payload
        try:
            return zlib.decompress(payload)
        except zlib.error as exc:
            raise _TiffWindowUnsupported("Deflate 解压失败: {}".format(exc))

    def _decode(self, payload: bytes, rows: int, width: int):
        """块字节 → 2D 数组 (rows, width)；长度不足按完整行截断，多出的忽略。"""
        import numpy as np

        per_row = width * self._itemsize
        if per_row <= 0 or rows <= 0:
            raise _TiffWindowUnsupported("块尺寸非法")
        usable = (len(payload) // self._itemsize) * self._itemsize
        if usable <= 0:
            raise _TiffWindowUnsupported("块内没有完整样本")
        if usable != len(payload):
            payload = payload[:usable]
        available_rows = usable // per_row
        if available_rows < rows:
            rows = available_rows
        if rows <= 0:
            raise _TiffWindowUnsupported("块内没有完整行")
        # np.asarray(memoryview) 走缓冲协议（零拷贝），不复制整块字节。
        buffer = np.asarray(memoryview(payload), dtype=np.uint8)
        block = buffer.view(self._dtype)[:rows * width].reshape(rows, width)
        if self._predictor == 2:
            block = _apply_predictor(block, self._bits)
        return block

    # --- strip / tile 定位 ------------------------------------------------
    def _strip_rows(self, index: int) -> int:
        start = index * self._layout.rows_per_strip
        return min(self._layout.rows_per_strip, self._height - start)

    def _strip(self, index: int):
        key = ("strip", index)
        cached = self._cache_get(key)
        if cached is not None:
            return cached
        offsets, counts = self._layout.strip_offsets, self._layout.strip_byte_counts
        if index < 0 or index >= len(offsets) or index >= len(counts):
            raise _TiffWindowUnsupported("strip 索引越界")
        rows = self._strip_rows(index)
        if rows <= 0:
            raise _TiffWindowUnsupported("strip 行范围非法")
        block = self._decode(self._decompress(self._read(offsets[index], counts[index])),
                             rows, self._width)
        self._cache_put(key, block)
        return block

    def _strip_row(self, index: int, row_in_strip: int):
        """未压缩 strip：直接 seek 到该行，只读 width*itemsize 字节。"""
        key = ("row", index, row_in_strip)
        cached = self._cache_get(key)
        if cached is not None:
            return cached
        offsets, counts = self._layout.strip_offsets, self._layout.strip_byte_counts
        if index < 0 or index >= len(offsets) or index >= len(counts):
            raise _TiffWindowUnsupported("strip 索引越界")
        need = self._width * self._itemsize
        start = offsets[index] + row_in_strip * need
        if start + need > offsets[index] + counts[index]:
            raise _TiffWindowUnsupported("strip 字节数不足（写者未填 StripByteCounts）")
        row = self._decode(self._read(start, need), 1, self._width)[0]
        self._cache_put(key, row)
        return row

    def _tile(self, index: int):
        key = ("tile", index)
        cached = self._cache_get(key)
        if cached is not None:
            return cached
        offsets, counts = self._layout.tile_offsets, self._layout.tile_byte_counts
        if index < 0 or index >= len(offsets) or index >= len(counts):
            raise _TiffWindowUnsupported("tile 索引越界")
        block = self._decode(self._decompress(self._read(offsets[index], counts[index])),
                             self._layout.tile_length, self._layout.tile_width)
        self._cache_put(key, block)
        return block

    # --- 对外取值 ---------------------------------------------------------
    def value(self, row: int, col: int) -> float:
        row, col = int(row), int(col)
        if not (0 <= row < self._height and 0 <= col < self._width):
            raise _TiffWindowUnsupported("像元坐标越界: ({}, {})".format(row, col))
        if self._layout.is_tiled:
            index = (row // self._layout.tile_length) * self._tiles_across + \
                    col // self._layout.tile_width
            block = self._tile(index)
            return float(block[row % self._layout.tile_length,
                               col % self._layout.tile_width])
        index = row // self._layout.rows_per_strip
        row_in_strip = row % self._layout.rows_per_strip
        if self._compression == _TIFF_UNCOMPRESSED:
            return float(self._strip_row(index, row_in_strip)[col])
        return float(self._strip(index)[row_in_strip, col])


def _window_sample_values(meta: GeoTiffMeta, coords) -> Optional[list]:
    """按 TIFF 块窗口取值；布局/编码不受支持或块级异常时返回 None（调用方回退）。

    构造失败（缺标签、LZW/PackBits、多样本…）与读取失败（截断、解压错误、
    索引越界）都算「不支持」，绝不把内部异常泄漏给调用方。内存不足例外：
    此时整幅解码只会更糟，直接按既有诊断语义报错。
    """
    reader = None
    try:
        reader = _TiffWindowReader(meta)
    except _TiffWindowUnsupported:
        return None
    except ImportError:                 # numpy 不可用 → 交给 Pillow 路径报错
        return None
    except Exception:                   # noqa: BLE001 —— 布局形态异常一律回退
        return None
    try:
        return [reader.value(row, col) for row, col in coords]
    except _TiffWindowUnsupported:
        return None
    except MemoryError:
        raise ElevationSamplingError(
            "tif 像元解码内存不足: {}（{}x{}）；"
            "请提供覆盖采样点的小范围分幅".format(
                meta.path, meta.width, meta.height))
    except Exception:                   # noqa: BLE001 —— 解码异常随格式变化 → 回退
        return None
    finally:
        reader.close()


def _sample_band_values(meta: GeoTiffMeta, coords) -> list:
    """读取指定 (row, col) 的像元值（float）。

    优先走 _TiffWindowReader：按 strip/tile 窗口读取，只解码覆盖采样点的块
    （未压缩按行 seek），不整幅解码——1° NASADEM 这类 3.24 亿像元分幅不再
    分配 GB 级数组。布局/压缩/样本形态不受支持时**静默回退**整幅解码。

    回退路径在图像仍打开时取值：np.asarray(image) 是像元缓冲的零拷贝视图，
    图像 close 后该缓冲可能被释放（越界/读到脏值）。只把读出的 float 带出去。

    大分幅说明：Pillow 默认以 MAX_IMAGE_PIXELS 拒绝「解压炸弹」（超过约 1.79
    亿像元即报错）。资料库分幅在 vault 取回时已按 Files.Size+MD5 校验（见
    prepare_elevation_refs），1° NASADEM（18001×18001≈3.24 亿像元）是正常
    地形。Pillow 10 只在 open 时查、Pillow 12 在真正 load/解码时还会再查
    （内网 12.2 实测：仅在 open 期间放开，读像元时仍报同一句），所以上限必须
    覆盖 open + 解码全程，结束后恢复原值；文件校验失败的分幅在取回阶段已被
    拒绝，不依赖这道兜底。
    """
    try:
        from PIL import Image
        import numpy as np
    except ImportError as exc:  # pragma: no cover —— 运行环境缺依赖
        raise ElevationSamplingError(
            "采样地面高程需要 Pillow + numpy（当前不可用：{}）".format(exc))
    previous_limit = getattr(Image, "MAX_IMAGE_PIXELS", None)
    pixels = int(meta.width) * int(meta.height)
    # 只对超过上限的可信分幅临时放开；小图仍走 Pillow 原生防线。
    relaxed = previous_limit is not None and pixels > previous_limit
    if relaxed:
        Image.MAX_IMAGE_PIXELS = None
    try:
        values = _window_sample_values(meta, coords)
        if values is not None:
            return values
        # ---- 回退：现有 Pillow 整幅解码路径（行为与改造前一致）----
        try:
            image = Image.open(str(meta.path))
        except Exception as exc:  # noqa: BLE001 —— PIL 的异常类型随格式变化
            raise ElevationSamplingError(
                "tif 像元打开失败: {}: {}".format(meta.path, exc))
        try:
            if tuple(image.size) != (int(meta.width), int(meta.height)):
                raise ElevationSamplingError(
                    "tif 像元尺寸与元数据不一致: {}={} vs 元数据 {}x{}".format(
                        meta.path, image.size, meta.width, meta.height))
            if image.mode not in ("F", "I", "I;16", "I;16S", "L"):
                raise ElevationSamplingError(
                    "tif 像元类型 {} 不受支持（DEM 应为单波段数值栅格）: {}".format(
                        image.mode, meta.path))
            try:
                array = np.asarray(image)
            except MemoryError:
                raise ElevationSamplingError(
                    "tif 像元解码内存不足: {}（{}x{}，{} 像元）；"
                    "请提供覆盖采样点的小范围分幅".format(
                        meta.path, meta.width, meta.height, pixels))
            except Exception as exc:  # noqa: BLE001 —— 解码器异常随压缩格式变化
                raise ElevationSamplingError(
                    "tif 像元解码失败: {}（{}x{}，压缩方式 {}）: {}".format(
                        meta.path, meta.width, meta.height, meta.compression, exc))
            if getattr(array, "ndim", None) != 2:
                raise ElevationSamplingError(
                    "tif 不是单波段栅格: {}".format(meta.path))
            # 必须在 image.close() 之前取值（视图指向图像缓冲）。
            return [float(array[row, col]) for row, col in coords]
        finally:
            image.close()
    finally:
        if relaxed:
            Image.MAX_IMAGE_PIXELS = previous_limit


def _is_nodata(value: float, nodata: Optional[float]) -> bool:
    """NoData 判定：NaN/inf、数据集自带 NoData、以及 MUP 硬编码哨兵 -32767。"""
    if value is None:
        return True
    try:
        number = float(value)
    except (TypeError, ValueError):
        return True
    if not math.isfinite(number):
        return True
    # MUP 硬编码 -32767 为 NoData 哨兵（与数据集自带 NoData 并行识别）。
    if number == -32767:
        return True
    if nodata is None:
        return False
    try:
        return abs(number - float(nodata)) <= max(1e-6, abs(float(nodata)) * 1e-9)
    except (TypeError, ValueError):
        return False


@dataclass(frozen=True)
class _SamplingCrs:
    """采样用的坐标参考（仅做最近邻像元换算，不写库、不改挂载）。

    params 是内置横轴墨卡托参数（projected 时）；geographic=True 表示经纬度
    （x=经度、y=纬度）。supported=False 表示 EPSG 不在内置参数表，无法与其它
    投影换算（仍可按原坐标采样，若目标恰好同一投影）。
    """

    label: str
    datum: str = ""
    params: Optional[tuple] = None
    geographic: bool = False
    supported: bool = True


def _sampling_crs_for_epsg(epsg: int) -> _SamplingCrs:
    value = int(epsg)
    params = SUPPORTED_TM_PARAMS.get(value)
    if params is not None:
        return _SamplingCrs("EPSG:{}".format(value), str(params[0]), params)
    if value in GEOGRAPHIC_EPSGS:
        return _SamplingCrs("EPSG:{}".format(value), GEOGRAPHIC_EPSGS[value],
                            geographic=True)
    return _SamplingCrs("EPSG:{}".format(value), supported=False)


def _tile_sampling_crs(meta: GeoTiffMeta) -> tuple[Optional[_SamplingCrs], str]:
    """分幅自身能声明的 CRS；第二项是「推断/假定」说明（空=无）。

    顺序：GeoKeys 声明（projected/geographic）→ user-defined 完整 TM 参数 →
    未声明但角点量级像经纬度（**推断**，显式返回说明）。都没有 → None，调用方
    按「与元素同一投影」假定（沿用旧口径，不静默）。
    """
    declared = detect_tif_epsg(meta)
    if declared is not None:
        return _sampling_crs_for_epsg(declared), ""
    params = _params_from_geokeys(meta.geokeys)
    if params is not None:
        return _SamplingCrs("tif 自定义 TM 参数", str(params[0]), params), ""
    if _bbox_looks_geographic(meta):
        return (_SamplingCrs("经纬度（角点推断）", geographic=True),
                "未声明投影但角点是经纬度量级，按经纬度换算采样")
    return None, ""


def _datum_key(spec) -> str:
    """椭球/基准的实践分组：WGS84 与 CGCS2000 视为同一组（差异厘米级）。"""
    if isinstance(spec, str):
        name = spec.replace(" ", "")
        if name in ("WGS84", "CGCS2000"):
            return "modern"
        if name.startswith("Xian"):
            return "xian"
        if name.startswith("Beijing"):
            return "beijing"
        pair = _ELLIPSOIDS.get(spec)
        if pair is None:
            return ""
        spec = pair
    try:
        a, rf = float(spec[0]), float(spec[1])
    except (TypeError, ValueError, IndexError):
        return ""
    if abs(a - 6378137.0) < 1.0 and abs(rf - 298.2572) < 0.01:
        return "modern"
    if abs(a - 6378140.0) < 1.0:
        return "xian"
    if abs(a - 6378245.0) < 5.0:
        return "beijing"
    return "custom:{:.3f}".format(a)


def _crs_datum_key(crs: _SamplingCrs) -> str:
    return _datum_key(crs.params[0]) if crs.params is not None else _datum_key(crs.datum)


def _transform_xy(x: float, y: float, src: _SamplingCrs,
                  dst: _SamplingCrs) -> Optional[tuple[float, float]]:
    """目标坐标 → 分幅坐标（只做同名基准的 TM/经纬度换算）。"""
    if src.geographic and dst.geographic:
        return x, y
    if src.geographic:
        lat, lon = y, x
    else:
        fixed = _tm_inverse_refined(x, y, src.params)
        lat, lon = fixed if fixed is not None else tm_inverse(x, y, src.params)
    if not (math.isfinite(lat) and math.isfinite(lon)):
        return None
    if dst.geographic:
        return lon, lat
    tx, ty = tm_forward(lat, lon, dst.params)
    if not (math.isfinite(tx) and math.isfinite(ty)):
        return None
    return tx, ty


def sample_ground_elevations(tif_paths, points, target_epsg=None) -> dict:
    """从项目地形 tif 采样每个 (label, x, y) 的地面高程（只读，不写任何文件）。

    多分幅时按 tif_paths 顺序取第一个覆盖该点的分幅（调用方把项目实测层放前）。
    CRS 闸：tif 与 target_epsg 的投影不同且同属内置参数表、基准相同 → 仅把
    **采样点**换算到分幅坐标（不写回任何坐标）；基准不同或投影不在参数表 →
    跳过该分幅并记录原因；tif 未声明 EPSG → 按「与元素同一投影」假定并提示。
    返回 {"values": {label: {"value": float, "tif": basename}},
          "notes": [...], "problems": [...], "used_tifs": [...]}；
    调用方负责把 problems 变成可见告警，并只在 values 命中时填高程。
    """
    values: dict[str, dict] = {}
    notes: list[str] = []
    problems: list[str] = []
    used_tifs: set[str] = set()

    normalized: list[tuple[str, float, float]] = []
    for item in points or []:
        if isinstance(item, dict):
            label = str(item.get("label") or "").strip()
            x_raw, y_raw = item.get("x"), item.get("y")
        else:
            label, x_raw, y_raw = (list(item) + [None, None, None])[:3]
            label = str(label or "").strip()
        try:
            x, y = float(x_raw), float(y_raw)
        except (TypeError, ValueError):
            problems.append("点 {} 坐标不是数值: ({!r}, {!r})".format(label, x_raw, y_raw))
            continue
        if not label:
            problems.append("存在空 label 的点，跳过采样")
            continue
        if not (math.isfinite(x) and math.isfinite(y)):
            problems.append("点 {} 坐标不是有限数值".format(label))
            continue
        normalized.append((label, x, y))

    target = None
    if target_epsg not in (None, ""):
        try:
            target = int(target_epsg)
        except (TypeError, ValueError):
            problems.append("目标 EPSG 不是整数: {!r}".format(target_epsg))
    target_crs = _sampling_crs_for_epsg(target) if target is not None else None

    seen_paths: set[str] = set()
    tiles: list[tuple[GeoTiffMeta, Optional[_SamplingCrs]]] = []
    for path in tif_paths or []:
        text = str(path or "").strip()
        if not text:
            continue
        key = os.path.normcase(os.path.abspath(text))
        if key in seen_paths:
            continue
        seen_paths.add(key)
        candidate = Path(text)
        if not candidate.is_file():
            problems.append("地形候选不存在: {}".format(text))
            continue
        parsed = parse_geotiff(candidate)
        if not parsed.ok:
            problems.append("地形元数据无法解析（{}）: {}".format(parsed.message, candidate.name))
            continue
        meta = parsed.data["meta_obj"]
        tile_crs, inferred = _tile_sampling_crs(meta)
        if inferred:
            notes.append("地形 {}：{}".format(candidate.name, inferred))
        transform = None
        if tile_crs is None:
            notes.append(
                "地形 {} 未声明 EPSG：按与元素坐标同一投影假定采样（请人工确认）"
                .format(candidate.name))
        elif target_crs is not None and tile_crs.label != target_crs.label:
            if not (tile_crs.supported and target_crs.supported):
                problems.append(
                    "地形 {} 的 {} 与目标 {} 无法换算（不在同一内置投影参数表），"
                    "已跳过该分幅".format(candidate.name, tile_crs.label,
                                          target_crs.label))
                continue
            src_key, tile_key = _crs_datum_key(target_crs), _crs_datum_key(tile_crs)
            if src_key and tile_key and src_key != tile_key:
                problems.append(
                    "地形 {} 的基准（{}）与目标 EPSG:{} 的基准不同，不做基准换算，"
                    "已跳过该分幅".format(
                        candidate.name, tile_crs.datum or tile_crs.label, target))
                continue
            transform = tile_crs
            notes.append(
                "地形 {}：文件投影 {} 与目标 EPSG:{} 不同，已按同名基准把采样点"
                "换算到分幅坐标（仅用于本次高程采样；栅格本身不重投影，挂载保留"
                "自身 EPSG）".format(
                    candidate.name, tile_crs.label, target))
        elif tile_crs is not None and target_crs is None:
            if tile_crs.geographic:
                # 目标投影未知时不能断言坐标口径；按原坐标直通尝试（若元素本来
                # 就是经纬度仍能命中），越界会由逐点 problem 说明。
                notes.append(
                    "地形 {} 是经纬度 tif，但目标 EPSG 未知：按原坐标直通尝试采样"
                    "（未做投影换算）".format(candidate.name))
            else:
                notes.append(
                    "地形 {}：目标 EPSG 未知，未核对投影差异".format(candidate.name))
        tiles.append((meta, transform))

    pending = list(normalized)
    for meta, transform in tiles:
        if not pending:
            break
        # 先只算本分幅的像元坐标（换算失败的点留给下一张分幅/最终汇总），
        # 再把命中的坐标一次性送入 _sample_band_values（打开-解码-取值-关闭）。
        # 口径与 MUP 栅格采样一致：四邻像元双线性；任一角 NoData → 回退中心
        # 像元值；中心像元 NoData → 视为该层无值（交给下一层/最终汇总）。
        hits: list[tuple[str, float, float, tuple]] = []
        deferred: set[str] = set()
        for label, x, y in pending:
            sample_x, sample_y = x, y
            if transform is not None:
                moved = _transform_xy(x, y, target_crs, transform)
                if moved is None:
                    problems.append(
                        "点 {} 的坐标无法换算到分幅 {} 的投影".format(
                            label, meta.path.name))
                    deferred.add(label)
                    continue
                sample_x, sample_y = moved
            center = _pixel_coords(meta, sample_x, sample_y)
            corners = _bilinear_coords(meta, sample_x, sample_y)
            if center is None or corners is None:
                deferred.add(label)
                continue
            cr, cc = center
            r0, c0, r1, c1, dr, dc = corners
            hits.append((label, x, y, (r0, c0, r1, c1, dr, dc, cr, cc)))
        if hits:
            flat_coords: list[tuple[int, int]] = []
            for _label, _x, _y, spec in hits:
                r0, c0, r1, c1, _dr, _dc, cr, cc = spec
                flat_coords.extend([
                    (r0, c0), (r0, c1), (r1, c0), (r1, c1), (cr, cc),
                ])
            try:
                decoded = _sample_band_values(meta, flat_coords)
            except ElevationSamplingError as exc:
                problems.append(str(exc))
                deferred.update(label for label, _x, _y, _spec in hits)
            else:
                for idx, (label, _x, _y, spec) in enumerate(hits):
                    v00, v01, v10, v11, center_value = decoded[idx * 5:idx * 5 + 5]
                    if _is_nodata(center_value, meta.nodata):
                        deferred.add(label)
                        continue
                    if any(_is_nodata(v, meta.nodata) for v in (v00, v01, v10, v11)):
                        value = center_value
                    else:
                        dr, dc = spec[4], spec[5]
                        value = ((1.0 - dr) * (1.0 - dc) * v00
                                 + (1.0 - dr) * dc * v01
                                 + dr * (1.0 - dc) * v10
                                 + dr * dc * v11)
                    values[label] = {"value": value, "tif": meta.path.name}
                    used_tifs.add(meta.path.name)
        # 保持原始 pending 顺序（逐点问题是按此顺序汇总的）。
        pending = [item for item in pending if item[0] in deferred]

    for label, x, y in pending:
        problems.append(
            "点 {} ({:.3f}, {:.3f}) 不在任何候选地形 tif 的覆盖范围或落在 NoData".format(
                label, x, y))
    if used_tifs:
        notes.append(
            "使用地形分幅：{}（四邻双线性插值，NoData 回退中心像元；"
            "-32767 视为 NoData；假定 DEM 垂直基准与 MUP 地面高程一致）"
            .format("、".join(sorted(used_tifs))))
    return {"values": values, "notes": notes, "problems": problems,
            "used_tifs": sorted(used_tifs)}


# --- 投影参数表（横轴墨卡托）与 WGS84 footprint -------------------------------
_ELLIPSOIDS = {
    "CGCS2000": (6378137.0, 298.257222101),   # EPSG:1024
    "Xian1980": (6378140.0, 298.257),         # EPSG:7049（DEMO 站点 WKT 观测）
    "WGS84": (6378137.0, 298.257223563),
}


def _gk_series(first_epsg: int, first_zone: int, count: int, ellipsoid: str,
               prefixed: bool, degree: int) -> dict[int, tuple]:
    """高斯-克吕格系列：zone n -> CM=degree*n（3°带）或 degree*n-3（6°带），FE=带号前缀+50万。"""
    out = {}
    for i in range(count):
        zone = first_zone + i
        cm = float(degree * zone if degree == 3 else 6.0 * zone - 3.0)
        fe = zone * 1_000_000.0 + 500_000.0 if prefixed else 500_000.0
        out[first_epsg + i] = (ellipsoid, cm, fe, 0.0, 1.0)
    return out


def _utm_series(first_epsg: int, south: bool) -> dict[int, tuple]:
    out = {}
    for i in range(60):
        zone = i + 1
        out[first_epsg + i] = ("WGS84", 6.0 * zone - 183.0, 500_000.0,
                               10_000_000.0 if south else 0.0, 0.9996)
    return out


# 仅收录有依据的族：CGCS2000 GK 系列（EPSG 公开定义），
# Xian 1980 3° 带以 DEMO 站点 WKT 观测（2362=zone38, CM114, FE38500000, 6378140/298.257）为锚，
# UTM 为公开定义。其余 EPSG 一律 UNSUPPORTED（fail-closed），可用 --footprint-json 提供四角。
SUPPORTED_TM_PARAMS: dict[int, tuple] = {
    **_gk_series(4491, 13, 11, "CGCS2000", True, 6),    # 4491..4501 6°带 带号前缀
    **_gk_series(4502, 13, 11, "CGCS2000", False, 6),   # 4502..4512 6°带 CM 命名
    **_gk_series(4513, 25, 21, "CGCS2000", True, 3),    # 4513..4533 3°带 带号前缀（4531=zone43）
    **_gk_series(4534, 25, 21, "CGCS2000", False, 3),   # 4534..4554 3°带 CM 命名
    **_gk_series(2349, 25, 21, "Xian1980", True, 3),    # 2349..2369 3°带（2362=zone38 已锚定）
    **_utm_series(32601, False),                        # WGS84 UTM north
    **_utm_series(32701, True),                         # WGS84 UTM south
}
# 地理坐标系：四角即经纬度直通（MUP 用用户选的投影 WKT 走 ProjNet，地理 CRS 同样支持）。
# 4490 只用于数值直通；登记进库时按 MUP 目录折成 4326（目录无 4490），见 detect_tif_epsg。
GEOGRAPHIC_EPSGS = {4326: "WGS84", 4490: "CGCS2000", 4610: "Xian 1980", 4214: "Beijing 1954"}


def resolve_epsg_params(epsg: int) -> Optional[tuple[str, float, float, float, float]]:
    """返回 (椭球, 中央经线, 假东, 假北, 比例因子)；地理坐标系/未知返回 None。"""
    return SUPPORTED_TM_PARAMS.get(int(epsg))


def _params_from_geokeys(geokeys: dict[str, Any]) -> Optional[tuple[str, float, float, float, float]]:
    """从 GeoKeys 重建 user-defined 横轴墨卡托参数（金样正是此形态）。

    需要 ProjCoordTransGeoKey=1（TM）+ ProjNatOriginLong + ProjFalseEasting；
    椭球按 2056/2057+2059/2058/2048 解析；缺任一项返回 None（fail-closed）。
    """
    if geokeys.get("ProjCoordTransGeoKey") != 1:
        return None
    cm = geokeys.get("ProjNatOriginLongGeoKey")
    fe = geokeys.get("ProjFalseEastingGeoKey")
    if not isinstance(cm, (int, float)) or not isinstance(fe, (int, float)):
        return None
    fn = geokeys.get("ProjFalseNorthingGeoKey", 0.0)
    k0 = geokeys.get("ProjScaleAtNatOriginGeoKey", 1.0)
    if not isinstance(fn, (int, float)) or not isinstance(k0, (int, float)):
        return None
    ell = None
    code = geokeys.get("GeogEllipsoidGeoKey")
    if isinstance(code, int) and code in ELLIPSOID_GEOKEYS:
        ell = ELLIPSOID_GEOKEYS[code]
    else:
        a_val = geokeys.get("GeogSemiMajorAxisGeoKey")
        rf_val = geokeys.get("GeogInvFlatteningGeoKey")
        b_val = geokeys.get("GeogSemiMinorAxisGeoKey")
        if isinstance(a_val, (int, float)) and a_val > 0:
            if isinstance(rf_val, (int, float)) and rf_val > 0:
                ell = (float(a_val), float(rf_val))       # 自定义 (a, 1/f)
            elif isinstance(b_val, (int, float)) and 0 < b_val < a_val:
                ell = (float(a_val), float(a_val) / (float(a_val) - float(b_val)))
    if ell is None:
        gcode = geokeys.get("GeographicTypeGeoKey")
        if isinstance(gcode, int) and gcode in GEOGRAPHIC_GEOKEYS:
            ell = GEOGRAPHIC_GEOKEYS[gcode]
    if ell is None:
        return None
    return (ell, float(cm), float(fe), float(fn), float(k0))


def _ellipsoid_constants(spec) -> tuple[float, float, float, float]:
    """spec 为 _ELLIPSOIDS 键名或 (a, 1/f) 元组（GeoKeys 自定义椭球）。"""
    if isinstance(spec, (tuple, list)):
        a, rf = spec
    else:
        a, rf = _ELLIPSOIDS[spec]
    f = 1.0 / rf
    e2 = f * (2.0 - f)
    return a, f, e2, e2 / (1.0 - e2)


def _gauss_legendre(n: int) -> list[tuple[float, float]]:
    """[0,1] 区间 n 点 Gauss-Legendre 节点/权重（Legendre 多项式 Newton 求根）。"""
    nodes = []
    for i in range(1, n + 1):
        x = math.cos(math.pi * (i - 0.25) / (n + 0.5))
        dp = 0.0
        for _ in range(100):
            p0, p1 = 1.0, x
            for k in range(2, n + 1):
                p0, p1 = p1, ((2 * k - 1) * x * p1 - (k - 1) * p0) / k
            dp = n * (x * p1 - p0) / (x * x - 1.0)
            dx = p1 / dp
            x -= dx
            if abs(dx) < 1e-15:
                break
        nodes.append((x, 2.0 / ((1.0 - x * x) * dp * dp)))
    return nodes


_GL_NODES = _gauss_legendre(32)


def _meridian_arc(phi: float, a: float, e2: float) -> float:
    """M(φ)=∫₀^φ a(1-e²)/(1-e²sin²θ)^{3/2}dθ，Gauss-Legendre 32 点（机器精度；金样对齐用）。"""
    if phi == 0.0:
        return 0.0
    half = phi / 2.0
    total = 0.0
    for xi, wi in _GL_NODES:
        t = half * (xi + 1.0)
        total += wi / (1.0 - e2 * math.sin(t) ** 2) ** 1.5
    return a * (1.0 - e2) * half * total


def tm_forward(lat_deg: float, lon_deg: float, params: tuple) -> tuple[float, float]:
    """横轴墨卡托正算（EPSG Guidance 7-2 近似式，带内精度毫米级）。"""
    ell, cm, fe, fn, k0 = params
    a, _f, e2, ep2 = _ellipsoid_constants(ell)
    phi = math.radians(lat_deg)
    dlam = math.radians(lon_deg - cm)
    sin_p, cos_p, tan_p = math.sin(phi), math.cos(phi), math.tan(phi)
    n = a / math.sqrt(1.0 - e2 * sin_p ** 2)
    t = tan_p ** 2
    c = ep2 * cos_p ** 2
    aa = dlam * cos_p
    m = _meridian_arc(phi, a, e2)
    x = fe + k0 * n * (aa + (1 - t + c) * aa ** 3 / 6.0
                       + (5 - 18 * t + t ** 2 + 72 * c - 58 * ep2) * aa ** 5 / 120.0)
    y = fn + k0 * (m + n * tan_p * (aa ** 2 / 2.0
                  + (5 - t + 9 * c + 4 * c ** 2) * aa ** 4 / 24.0
                  + (61 - 58 * t + t ** 2 + 600 * c - 330 * ep2) * aa ** 6 / 720.0))
    return x, y


def tm_inverse(x: float, y: float, params: tuple) -> tuple[float, float]:
    """横轴墨卡托反算 -> (lat_deg, lon_deg)。"""
    ell, cm, fe, fn, k0 = params
    a, _f, e2, ep2 = _ellipsoid_constants(ell)
    m1 = (y - fn) / k0
    mu1 = m1 / (a * (1 - e2 / 4 - 3 * e2 ** 2 / 64 - 5 * e2 ** 3 / 256))
    e1 = (1 - math.sqrt(1 - e2)) / (1 + math.sqrt(1 - e2))
    phi1 = mu1 + (3 * e1 / 2 - 27 * e1 ** 3 / 32) * math.sin(2 * mu1) \
        + (21 * e1 ** 2 / 16 - 55 * e1 ** 4 / 32) * math.sin(4 * mu1) \
        + (151 * e1 ** 3 / 96) * math.sin(6 * mu1) \
        + (1097 * e1 ** 4 / 512) * math.sin(8 * mu1)
    sin1, cos1, tan1 = math.sin(phi1), math.cos(phi1), math.tan(phi1)
    c1 = ep2 * cos1 ** 2
    t1 = tan1 ** 2
    n1 = a / math.sqrt(1 - e2 * sin1 ** 2)
    r1 = a * (1 - e2) / (1 - e2 * sin1 ** 2) ** 1.5
    d = (x - fe) / (n1 * k0)
    phi = phi1 - (n1 * tan1 / r1) * (d ** 2 / 2.0
          - (5 + 3 * t1 + 10 * c1 - 4 * c1 ** 2 - 9 * ep2) * d ** 4 / 24.0
          + (61 + 90 * t1 + 298 * c1 + 45 * t1 ** 2 - 252 * ep2 - 3 * c1 ** 2) * d ** 6 / 720.0)
    lam = math.radians(cm) + (d - (1 + 2 * t1 + c1) * d ** 3 / 6.0
          + (5 - 2 * c1 + 28 * t1 - 3 * c1 ** 2 + 8 * ep2 + 24 * t1 ** 2) * d ** 5 / 120.0) / cos1
    return math.degrees(phi), math.degrees(lam)


# --- footprint 两级守卫：参数相容（假东）→ 数值闭合（级数截断）---------------
# 1) 参数相容：横轴墨卡托的假东/假北参数只有在「角点与假东的距离在同一条
#    坐标系的量级」时才有意义。统一上限 ±600 km：带号前缀错配是整百万米
#    （≥1000 km）、经纬度当米用是上千万米、英尺/米混用是数千万米，都会先被
#    拦下并报 INPUT（附候选 EPSG）；而「跨多个带的大分幅」这类合法但不常见的
#    数据（≤600 km）不会被一刀切拒绝，交给闭环修正。注：只查东距（x-fe）；
#    北距（y-fn）随纬度可达数千公里，不能按带宽设限。
# 2) 数值闭合：tm_forward/tm_inverse 是 EPSG 7-2 截断级数，离中央经线越远
#    截断误差越大（50°N、离 CM 500 km 约 140 mm），1 mm 闭合门限会误拒
#    「带内但靠带边/高纬」的合法分幅。闭合超限时先做牛顿修正（把初值收敛到
#    tm_forward 的精确逆），仍超差才判 VERIFY。近中央经线（金样）仍走原公式，
#    保证 FootprintJSON 与 GUI 金样的字节口径不变。
_TM_CLOSURE_TOLERANCE_M = 1e-3
_EASTING_SANITY_LIMIT_M = 600_000.0


def _zone_offset_limit(epsg: int, param_src: str) -> tuple[float, str]:
    """(东距上限 m, 参数来源说明)：角点 x 与假东的允许差。"""
    if param_src == "geokeys":
        return _EASTING_SANITY_LIMIT_M, "tif 自带 GeoKeys"
    if 4491 <= epsg <= 4512:
        return _EASTING_SANITY_LIMIT_M, "6° 带（EPSG 4491–4512）"
    if 4513 <= epsg <= 4554 or 2349 <= epsg <= 2369:
        return _EASTING_SANITY_LIMIT_M, "3° 带（EPSG 4513–4554/2349–2369）"
    if 32601 <= epsg <= 32660 or 32701 <= epsg <= 32760:
        return _EASTING_SANITY_LIMIT_M, "UTM（EPSG 326xx/327xx）"
    return _EASTING_SANITY_LIMIT_M, "EPSG:{}".format(epsg)


def _zone_epsg_hint(epsg: int, x: float, y: float,
                    meta: Optional[GeoTiffMeta] = None) -> str:
    """按坐标量级/带号前缀/tif 声明给候选 EPSG（只作提示，不改判定）。"""
    declared = detect_tif_epsg(meta) if meta is not None else None
    inferred, source = (None, "") if meta is None else infer_tif_epsg(meta)
    suggestion = declared if declared is not None else (
        inferred if source == "degrees" else None)
    if suggestion is not None and int(suggestion) != int(epsg):
        if suggestion in GEOGRAPHIC_EPSGS:
            basis = ("tif GeoKeys 声明" if declared is not None
                     else "坐标量级判断（tif 无投影声明）")
            return ("坐标量级像经纬度（x≈{:g}, y≈{:g}）；按{}，target-epsg 应为 "
                    "EPSG:{}（MUP 投影目录内的地理坐标系，四角即经纬度）".format(
                        x, y, basis, suggestion))
        return ("tif GeoKeys 声明投影 EPSG:{}；请把 target-epsg 改为 EPSG:{}（当前 EPSG:{}）"
                .format(suggestion, suggestion, epsg))
    if abs(x) < 1_000 and abs(y) < 1_000:
        return ("坐标量级像经纬度（x≈{:g}, y≈{:g}），而 EPSG:{} 是投影坐标系"
                "（坐标应为米）；请把 target-epsg 改为 EPSG:4326（WGS 84，MUP 投影目录内）"
                .format(x, y, epsg))
    prefix = int(abs(float(x)) // 1_000_000)
    if 13 <= prefix <= 23 and 4491 <= epsg <= 4512:
        return ("按坐标带号前缀 {}，同族候选 EPSG:{}（带号前缀）/ EPSG:{}（中央经线）"
                .format(prefix, 4491 + prefix - 13, 4502 + prefix - 13))
    if 25 <= prefix <= 45:
        if 4513 <= epsg <= 4554:
            return ("按坐标带号前缀 {}，同族候选 EPSG:{}（带号前缀）/ EPSG:{}（中央经线）"
                    .format(prefix, 4513 + prefix - 25, 4534 + prefix - 25))
        if 2349 <= epsg <= 2369:
            return ("按坐标带号前缀 {}，同族候选 EPSG:{}"
                    .format(prefix, 2349 + prefix - 25))
    if 4513 <= epsg <= 4533 and prefix == 0:
        return ("EPSG:{} 是带号前缀版（假东含带号）；坐标 x≈{:g} 无带号前缀，"
                "同族对照 EPSG:{}（中央经线版）".format(epsg, x, 4534 + epsg - 4513))
    if 4491 <= epsg <= 4501 and prefix == 0:
        return ("EPSG:{} 是带号前缀版（假东含带号）；坐标 x≈{:g} 无带号前缀，"
                "同族对照 EPSG:{}（中央经线版）".format(epsg, x, 4502 + epsg - 4491))
    return ""


def _zone_easting_problem(epsg: int, params: tuple, param_src: str,
                          corners_xy: list[tuple[float, float]],
                          meta: Optional[GeoTiffMeta] = None
                          ) -> Optional[mw.ImportResult]:
    """角点东距与假东相差超出量级上限 → INPUT（含 EPSG 候选提示）。"""
    limit, family = _zone_offset_limit(epsg, param_src)
    fe = params[2]
    worst = max(corners_xy, key=lambda p: abs(p[0] - fe))
    dx = worst[0] - fe
    if abs(dx) <= limit:
        return None
    hint = _zone_epsg_hint(epsg, worst[0], worst[1], meta)
    message = ("tif 坐标与 {} 的假东不相容：@({:g},{:g}) 相对假东 {:g} 差 {:+.1f} km"
               "（内置上限 ±{:.0f} km）。{}。请核对工作簿 target-epsg/--target-epsg；"
               "无法确定投影时可用 --footprint-json 提供四角").format(
                   family, worst[0], worst[1], fe, dx / 1000.0, limit / 1000.0, hint)
    return mw.ImportResult(False, mw.ImportCode.INPUT, message)


def _closure_error_m(x: float, y: float, lat: float, lon: float, params: tuple) -> float:
    """正算(反算(x,y)) 与 (x,y) 的闭合偏差（米）；非有限值记 inf。"""
    xb, yb = tm_forward(lat, lon, params)
    if not (math.isfinite(xb) and math.isfinite(yb)):
        return math.inf
    return math.hypot(xb - x, yb - y)


def _tm_inverse_refined(x: float, y: float, params: tuple,
                        max_iter: int = 6) -> Optional[tuple[float, float]]:
    """牛顿修正 tm_inverse 初值：收敛到 tm_forward 的精确逆。

    截断级数的误差只影响初值，不影响收敛终点；发散/奇异/不收敛返回 None。
    """
    lat, lon = tm_inverse(x, y, params)
    for _ in range(max_iter):
        err = _closure_error_m(x, y, lat, lon, params)
        if err <= 1e-7:
            return lat, lon
        if not math.isfinite(err):
            return None
        h = 1e-8  # ≈1 mm 前向差分步长（度）
        xp, yp = tm_forward(lat + h, lon, params)
        xm, ym = tm_forward(lat - h, lon, params)
        xq, yq = tm_forward(lat, lon + h, params)
        xr, yr = tm_forward(lat, lon - h, params)
        j11, j21 = (xp - xm) / (2 * h), (yp - ym) / (2 * h)
        j12, j22 = (xq - xr) / (2 * h), (yq - yr) / (2 * h)
        det = j11 * j22 - j12 * j21
        if not math.isfinite(det) or abs(det) < 1e-12:
            return None
        ex, ey = x - (xp + xm) / 2.0, y - (yp + ym) / 2.0
        dlat = (j22 * ex - j12 * ey) / det
        dlon = (-j21 * ex + j11 * ey) / det
        if not (math.isfinite(dlat) and math.isfinite(dlon)) \
                or abs(dlat) > 5.0 or abs(dlon) > 5.0:
            return None
        lat += dlat
        lon += dlon
    if _closure_error_m(x, y, lat, lon, params) <= _TM_CLOSURE_TOLERANCE_M:
        return lat, lon
    return None


def _declared_projection_hint(meta: GeoTiffMeta) -> str:
    """文件声明/像的投影是谁（给冲突/越界消息用）。"""
    projected = int(meta.epsg or 0)
    if projected and projected != EPSG_USER_DEFINED:
        return "EPSG:{}".format(projected)
    geokeys = meta.geokeys or {}
    if (projected == EPSG_USER_DEFINED
            or geokeys.get("ProjCoordTransGeoKey") is not None
            or geokeys.get("ProjFalseEastingGeoKey") is not None):
        return "user-defined 投影（32767，GeoKeys 自带 TM 参数）"
    return ""


def _geographic_footprint(meta: GeoTiffMeta, epsg: int,
                          corners_xy: list[tuple[float, float]]) -> ImportResult:
    """地理坐标系目标：四角就是经纬度（MUP 用选中投影 WKT 走 ProjNet，地理 CRS 直通）。

    fail-closed：tif 若声明了投影坐标系（TM GeoKeys / 3072 / GTModelType=1），
    与地理 target-epsg 冲突 → INPUT；角点量级不像经纬度（如米制坐标）→ INPUT。
    """
    params = _params_from_geokeys(meta.geokeys)
    projected = int(meta.epsg or 0)
    if params is not None or meta.geokeys.get("GTModelTypeGeoKey") == 1 \
            or (projected and projected != EPSG_USER_DEFINED):
        declared = _declared_projection_hint(meta) or "投影坐标系"
        return mw.ImportResult(
            False, mw.ImportCode.INPUT,
            "tif 是投影坐标系（{}），与地理目标 EPSG:{} 冲突；请把 target-epsg "
            "改为文件声明的投影 EPSG（user-defined 32767 时可选目录内同参数 EPSG）"
            .format(declared, epsg))
    angular_unit = meta.geokeys.get("GeogAngularUnitsGeoKey")
    if isinstance(angular_unit, int) and angular_unit != 9102:
        return mw.ImportResult(
            False, mw.ImportCode.UNSUPPORTED,
            "tif 角度单位不是度（GeogAngularUnitsGeoKey={}）；请导出以度为单位的 "
            "GeoTIFF 或用 --footprint-json 提供四角".format(angular_unit))
    for x, y in corners_xy:
        if not (math.isfinite(x) and math.isfinite(y)) \
                or not (-180.0 <= x <= 360.0) or not (-90.0 <= y <= 90.0):
            declared = _declared_projection_hint(meta)
            if declared.startswith("user-defined"):
                fix = ("文件是 user-defined 投影（32767）；请按实际投影选择 MUP "
                       "目录内 EPSG")
            elif declared:
                fix = "文件声明的投影是 {}，请把 target-epsg 改为该 EPSG".format(declared)
            else:
                fix = "tif 没有可用的投影声明；若坐标是米制投影请给对应 target-epsg"
            return mw.ImportResult(
                False, mw.ImportCode.INPUT,
                "target-epsg=EPSG:{} 是地理坐标系（度），但 tif 角点 @({:g},{:g}) "
                "不像经纬度（经度限 ±180/360、纬度限 ±90）。{}；无法确定时可用 "
                "--footprint-json 提供四角".format(epsg, x, y, fix))
    return mw.ImportResult(
        True, mw.ImportCode.OK, "footprint 四角计算完成",
        data={"corners": [(x, y) for x, y in corners_xy],
              "ring_order": "NW,NE,SE,SW",
              "param_source": "geographic", "refined_corners": 0})


def footprint_corners(meta: GeoTiffMeta, epsg: Optional[int] = None) -> ImportResult:
    """footprint 四角 WGS84 经纬度，角序与金样一致（NW→NE→SE→SW，闭合环由 footprint_json 补）。

    算法对齐 MUP 的导入路径（REA 2026-11-26 证据，见模块头第 2/3 条）：
    `MTDGeoDataService.ComputeFootprint` → `MTDGisFileHelper.getBoundingBoxInWGS84(
    file, projection.WKT, 1)` → `MTDGISRasterReader.GetBoundingBoxInWGS84`：
      · 用 GDAL geotransform 在像元**角点** (0,0)/(0,H)/(W,0)/(W,H) 取 bbox
        （GetTransformedPosition: x=gt0+gt1*px+gt2*py, y=gt3+gt4*px+gt5*py）；
      · 用**用户选中的**投影 WKT 做 ProjNet 变换到 WGS84；空 WKT 原值直通。
    GDAL 的 gt 原点永远是像元左上角：tif 写 GTRasterTypeGeoKey=2（PixelIsPoint，
    tiepoint=像元中心）时 GDAL 把原点平移 -sx/2、+sy/2 ——金样观测的西移/北移即此，
    PixelIsArea（1025=1/缺省）不平移。本函数按同一口径取四角。
    投影参数优先取 tif 自身 GeoKeys（金样 tif 即 user-defined CRS 32767 + 完整 TM
    GeoKeys + WGS84 椭球）；GeoKeys 不完整时才回退 --target-epsg 的内置参数表。
    地理坐标系（4326/4490/4610/4214）四角即经纬度直通，并拒绝投影 tif 冒充地理。
    """
    epsg = int(epsg if epsg is not None
               else (detect_tif_epsg(meta) or meta.epsg or meta.geographic_epsg or 0))
    b = meta.bbox
    half = _pixel_is_point(meta)
    hx = meta.pixel_scale_x / 2.0 if half else 0.0
    hy = meta.pixel_scale_y / 2.0 if half else 0.0
    corners_xy = [(b["xmin"] - hx, b["ymax"] + hy), (b["xmax"] - hx, b["ymax"] + hy),
                  (b["xmax"] - hx, b["ymin"] + hy), (b["xmin"] - hx, b["ymin"] + hy)]
    if epsg in GEOGRAPHIC_EPSGS:
        return _geographic_footprint(meta, epsg, corners_xy)
    params = _params_from_geokeys(meta.geokeys)
    param_src = "geokeys"
    if params is None:
        params = resolve_epsg_params(epsg)
        param_src = "epsg_table"
    if params is None:
        declared = detect_tif_epsg(meta)
        hint = ""
        if declared is not None and declared != epsg:
            hint = "；tif 自身声明 EPSG:{}，请把 target-epsg 改为该值".format(declared)
        elif _bbox_looks_geographic(meta):
            hint = ("；tif 角点量级像经纬度，请把 target-epsg 改为 EPSG:4326"
                    "（WGS 84，MUP 投影目录内）")
        return mw.ImportResult(
            False, mw.ImportCode.UNSUPPORTED,
            f"EPSG:{epsg} 不在内置投影参数表且 tif GeoKeys 未定义完整 TM 参数，"
            "无法计算 WGS84 footprint；请用 --footprint-json 提供四角 GeoJSON"
            + hint,
            data={"supported": sorted(SUPPORTED_TM_PARAMS) + sorted(GEOGRAPHIC_EPSGS)})
    if param_src == "geokeys":
        # 单位不可解释时宁可拒绝，也不按度/米硬算出一份错 footprint。
        linear_unit = meta.geokeys.get("ProjLinearUnitsGeoKey")
        if isinstance(linear_unit, int) and linear_unit != 9001:
            return mw.ImportResult(
                False, mw.ImportCode.UNSUPPORTED,
                "tif 投影坐标不是米制（ProjLinearUnitsGeoKey={}）；暂不支持该线性单位，"
                "请导出米制 GeoTIFF 或用 --footprint-json 提供四角".format(linear_unit))
        angular_unit = meta.geokeys.get("GeogAngularUnitsGeoKey")
        if isinstance(angular_unit, int) and angular_unit != 9102:
            return mw.ImportResult(
                False, mw.ImportCode.UNSUPPORTED,
                "tif 角度单位不是度（GeogAngularUnitsGeoKey={}）；暂不支持该角度单位，"
                "请导出以度为单位的 GeoTIFF 或用 --footprint-json 提供四角"
                .format(angular_unit))
    refined = 0
    problem = _zone_easting_problem(epsg, params, param_src, corners_xy, meta)
    if problem is not None:
        return problem
    corners = []
    for x0, y0 in corners_xy:
        lat, lon = tm_inverse(x0, y0, params)
        err = _closure_error_m(x0, y0, lat, lon, params)
        if err > _TM_CLOSURE_TOLERANCE_M:
            fixed = _tm_inverse_refined(x0, y0, params)
            if fixed is not None:
                lat2, lon2 = fixed
                err2 = _closure_error_m(x0, y0, lat2, lon2, params)
                if err2 <= _TM_CLOSURE_TOLERANCE_M:
                    lat, lon, err = lat2, lon2, err2
                    refined += 1
        if err > _TM_CLOSURE_TOLERANCE_M:
            return mw.ImportResult(
                False, mw.ImportCode.VERIFY,
                "投影往返闭合超差（>1mm）@({:g},{:g})：偏差 {:.3f} mm"
                "（EPSG:{}，参数来源：{}）；若坐标带号/单位与 EPSG 不符，"
                "请核对 target-epsg 或用 --footprint-json 提供四角".format(
                    x0, y0, err * 1000.0, epsg, param_src))
        corners.append((lon, lat))
    return mw.ImportResult(True, mw.ImportCode.OK, "footprint 四角计算完成",
                           data={"corners": corners, "ring_order": "NW,NE,SE,SW",
                                 "param_source": param_src,
                                 "refined_corners": refined})


def _net_double_str(x: float) -> str:
    """.NET Framework double 'R' 排版（金样 FootprintJSON 序列化约定）：
    15 位有效数字，不能精确回读则 17 位。Python repr（最短表示）会丢尾数
    （如 129.75183239665461 → 129.7518323966546），与金样字节不符。"""
    s15 = "%.15g" % x
    try:
        if float(s15) == x:
            return s15
    except (ValueError, OverflowError):
        pass
    return "%.17g" % x


def footprint_json(corners: list[tuple[float, float]]) -> str:
    pts = ",".join("[%s,%s]" % (_net_double_str(lon), _net_double_str(lat))
                   for lon, lat in corners)
    first = "[%s,%s]" % (_net_double_str(corners[0][0]), _net_double_str(corners[0][1]))
    return '{"type":"Polygon","coordinates":[[' + pts + "," + first + "]]}"


def load_official_wkt(path: Optional[Path] = None) -> str:
    """官方 EPSG WKT（MUP 内置目录 725 字符排版；UI 投影选择器做字符串全等比较）。

    优先取本地文件（--wkt-file 显式指定，或脚本同目录缺省路径）；缺省路径无文件时
    降级用内嵌常量 OFFICIAL_WKT_4531。显式指定的文件不存在则 fail-closed 报错。
    """
    if path is None and not DEFAULT_WKT_PATH.is_file():
        return OFFICIAL_WKT_4531
    p = Path(path or DEFAULT_WKT_PATH)
    if not p.is_file():
        raise RuntimeError(f"官方 WKT 文件不存在: {p}")
    text = p.read_text(encoding="utf-8-sig").strip()
    if "PROJCS[" not in text:
        raise RuntimeError(f"WKT 文件内容不合法: {p}")
    return text


# --- 输入模型 ----------------------------------------------------------------
@dataclass
class TerrainSpec:
    terrain_name: str                # GeoData.Title（--terrain-name，默认取 tif 主名）
    access_level: int = 2            # 金样=2（Private）
    owner_id: Optional[str] = None
    owner_login: Optional[str] = None
    description: Optional[str] = None
    # 2026-11-16 用户第 3 条需求（多层叠加）· 厂商口径（美迪 MUP 公众号问答 05 期问题 2、
    # 07 期第 40 行）：实测地形与在线地形（NASADEM/SRTM）**同时挂载**，实测在上、在线在下，
    # 软件计算时用在线数据补齐实测未覆盖的外围。库结构上「层」= 同站点多行 EnvironmentData
    # + 各自的 DataSource（1:N，EnvironmentData_Id 无唯一约束），层间靠 FileOrderIndex 定序。
    # 注意：现网零多层金样（见 docs 报告），这三个字段的顺序语义属 inference，待 GUI 验收。
    file_order_index: int = 0        # 本层 FileOrderIndex（实测在上=较小值，在线在下=较大值）
    stack: bool = False              # 在既有地形挂载之外再挂一层（不删既有行）
    allow_duplicate_order: bool = False   # 允许与既有行 FileOrderIndex 相同（默认拒绝）

    def validate(self) -> list[mw.ImportIssue]:
        issues: list[mw.ImportIssue] = []
        if not str(self.terrain_name or "").strip():
            issues.append(mw.ImportIssue(mw.ImportCode.INPUT, "地形名称不能为空"))
        if int(self.access_level) not in (0, 1, 2):
            issues.append(mw.ImportIssue(mw.ImportCode.INPUT, "访问级别只能是 0/1/2"))
        if int(self.file_order_index) < 0:
            issues.append(mw.ImportIssue(mw.ImportCode.INPUT,
                                         "FileOrderIndex 必须 >= 0（金样全为 0）"))
        return issues


@dataclass
class SiteMount:
    """站点挂载扩展（接口预留）：对既有站点写 DataSource + 投影。

    中心（Sites.CenterX/CenterY、Cases.CenterX/CenterY）是站点的**只读快照**：
    center_old_* 记录挂载前的值，供 _verify 断言「未被本次挂载改动」。
    """
    site_selector: str               # 站点 Name 或 Id
    site_id: str = ""
    site_name: str = ""
    env_id: str = ""                 # MTDSiteOrographyData 行
    ds_id: str = ""                  # 新增 DataSource 行
    projection_wkt: str = ""
    projection_old: Optional[str] = None
    center_old_x: float = 0.0        # 挂载前快照（只读，用于「未改动」校验）
    center_old_y: float = 0.0
    retired_ogc: list[dict[str, Any]] = field(default_factory=list)  # 让位的 OGC 流 DataSource
    projection_overwrite_allowed: bool = False
    # --mount-site 首挂/叠加解锁：站点没有地形骨架行（或 stack 叠加层）时自建
    # （created_env=True 才写这两行）
    created_env: bool = False
    env_unit: int = UNIT_METER       # 自建骨架行的 Unit（金样唯一观测值 10000=米）
    env_file_order_index: int = 0    # 自建骨架行的 FileOrderIndex（叠加层靠它定序）
    mount_case_id: str = ""          # Case_EnvironmentDatas 的工况
    mount_case_name: str = ""

    def to_dict(self) -> dict:
        return {
            "site_selector": self.site_selector, "site_id": self.site_id,
            "site_name": self.site_name, "env_id": self.env_id, "ds_id": self.ds_id,
            "projection_len": len(self.projection_wkt or ""),
            "projection_old_len": (len(self.projection_old) if self.projection_old else 0),
            "center_old": [self.center_old_x, self.center_old_y],
            "retired_ogc_rows": len(self.retired_ogc),
            "created_env": self.created_env, "env_unit": int(self.env_unit),
            "env_file_order_index": int(self.env_file_order_index),
            "mount_case_id": self.mount_case_id, "mount_case_name": self.mount_case_name,
            "verification_status": "db_verified_gui_pending",
        }


@dataclass
class WritePlan:
    spec: TerrainSpec
    meta: GeoTiffMeta
    file_id: str
    geodata_id: str
    display_name: str
    vault_rel_path: str
    footprint: str
    epsg: int
    owner_id: str
    site: Optional[SiteMount] = None
    sql: str = ""
    rollback_sql: str = ""
    # 收养模式（--adopt-vault-file）：源 GeoTIFF **已在 vault 内**，本次只登记
    # Files + GeoData 两行——不复制、不写文件 journal、失败也不删原文件。
    adopt: bool = False
    # 库内同名登记沿用（--on-existing skip/replace）：不新建 Files/GeoData，只把
    # 本次权威值写回既有行（含 OwnerId 接管）；这两项进报告，排障能一眼看出这一步
    # 「没有新建行」。
    reused: bool = False
    replaced_existing: bool = False
    # 既有登记的 Files.Hash+Size 已与本次源文件一致（skip_ok）。apply 的
    # --on-existing skip 据此把远端核对降为 SIZE（见 apply_plan 的注释）。
    existing_skip_ok: bool = False
    existing_owner: str = ""
    existing_owner_login: str = ""

    def to_dict(self) -> dict:
        return {
            "file_id": self.file_id, "geodata_id": self.geodata_id,
            "display_name": self.display_name, "vault_rel_path": self.vault_rel_path,
            "epsg": self.epsg, "footprint_len": len(self.footprint),
            "owner_id": self.owner_id, "tif": self.meta.to_dict(),
            "site_mount": self.site.to_dict() if self.site else None,
            "adopt": self.adopt, "reused": self.reused,
            "replaced_existing": self.replaced_existing,
            "existing_skip_ok": self.existing_skip_ok,
            "existing_owner": self.existing_owner,
            "existing_owner_login": self.existing_owner_login,
        }


# --- 计划 --------------------------------------------------------------------
def _lit(value: Optional[str]) -> str:
    return mw._sql_literal(value)


def _lit_or_null(value: Optional[str]) -> str:
    """快照回读值：sqlcmd 把 NULL 渲染为文本 'NULL'，还原时必须回成 NULL 关键字。"""
    if value is None or (isinstance(value, str) and value.strip().upper() == "NULL"):
        return "NULL"
    return _lit(value)


def _sql_hex(data: bytes) -> str:
    return "0x" + data.hex().upper()


MD5_CHUNK_BYTES = 1024 * 1024


def _md5_file_chunked(path: Path) -> bytes:
    """分块读文件算 16 字节 MD5（写后校验用，避免大 tif 再次整文件进内存）。

    计划阶段 parse_geotiff 已整读一次算元数据与 MD5；校验阶段只需确认 vault 字节
    与计划 MD5 相同，按固定 1 MiB 块流式读取即可，判据（16 字节 MD5 等值）不变。
    """
    h = hashlib.md5()
    with Path(path).open("rb") as fh:
        while True:
            chunk = fh.read(MD5_CHUNK_BYTES)
            if not chunk:
                break
            h.update(chunk)
    return h.digest()


def _resolve_vault(explicit) -> tuple[Any, Optional[Path]]:
    """返回 (写入用 vault 后端, 生产 vault 根或 None)。

    显式参数接受本地 base/local_* 根或 ``ftp://`` URI；缺省一律报错，绝不静默
    回退生产 Vault（与气象写者同口径）。回退会让副本库写入把 .tif 落进生产
    Vault，而 rollback.sql 只删库行、不清理文件。

    生产根只用于「副本库不得配对生产 vault」比对（仅本地后端有该概念），取自
    mup_paths.production_vault_root()（按「有项目产物」识别，不按 mtime）。
    P0-4：连接配置声明 FTP 时，本地空壳由 ``mvw.build`` 拒绝。
    """
    import mup_paths  # 唯一解析器（env -> ini -> 盘符）
    prod = mup_paths.production_vault_root()
    if not explicit:
        raise RuntimeError(
            "必须显式 --vault-root（沙盒/副本 vault 或 ftp:// URI）；缺省不回退生产 Vault")
    try:
        backend = mvw.build(explicit, require_dir=True)
    except mvw.VaultConfigError as exc:
        raise RuntimeError(str(exc)) from exc
    return backend, (Path(prod) if prod else None)


def _vault_note(backend, prod_root: Optional[Path]) -> dict:
    """payload 里的 vault 摘要：本地根照旧，FTP 用公开 URI（不含口令）。"""
    note = {"kind": backend.kind,
            "production_root": str(prod_root) if prod_root else None}
    if backend.kind == mvw.KIND_LOCAL:
        note["write_root"] = str(backend.root)
    else:
        info = backend.describe()
        note["write_root"] = info.get("uri", "")
        note["ftp_user"] = info.get("user", "")
    return note


def _same_name_conflicts(db: str, spec: TerrainSpec, display_name: str,
                         rel: Optional[str] = None) -> list[mw.ImportIssue]:
    """同名/同路径冲突（fail-closed）。

    rel 缺省是「复制进 vault 的目标相对路径」（DATAFILES\\OROGRAPHY\\<名>）；
    收养模式传**文件当前在 vault 里的相对路径**（含子目录），冲突判据才是
    「这条 Files.Path 已被登记过」，而不是「磁盘上已有这个文件」——
    收养的文件本来就在磁盘上。
    """
    issues: list[mw.ImportIssue] = []
    rel = rel or f"{OROGRAPHY_REL}\\{display_name}"
    try:
        if mw._query_rows(db, f"SELECT TOP 1 Id FROM dbo.Files WHERE Path={mw._sql_text(rel)};"):
            issues.append(mw.ImportIssue(mw.ImportCode.CONFLICT, f"Files.Path 已存在: {rel}"))
        if mw._query_rows(db, f"SELECT TOP 1 Id FROM dbo.GeoData WHERE Title={mw._sql_text(spec.terrain_name)};"):
            issues.append(mw.ImportIssue(mw.ImportCode.CONFLICT, f"GeoData.Title 已存在: {spec.terrain_name}"))
    except Exception as exc:
        issues.append(mw.ImportIssue(mw.ImportCode.DB_GUARD, f"无法读取目标库: {exc}"))
    return issues


def existing_registration(db: str, title: str, rel: str,
                          size_bytes: Optional[int] = None,
                          md5: Optional[bytes] = None) -> dict:
    """只读：同名 GeoData + 同路径 Files 的既有登记事实（skip/replace 的唯一判据）。

    预检与写者（build_plan）共用本函数，避免两套「能不能沿用」口径。判据：
      · 两侧都恰好 1 行且 GeoData.File_Id 指向同路径 Files.Id（同一条登记）；
      · `skip_ok` 另要求行内 Size 与本次源文件一致、Files.Hash 与本次 MD5 一致
        ——沿用的必须是同一份字节，不能把同名另一份 tif 当地形。
    文本列不走 `|` 分列通道（Description/FileName 不读）；回滚只需要数值、GUID、
    ASCII FootprintJSON 与 Hash 二进制，归这里读都安全。
    """
    out: dict[str, Any] = {
        "checked": False, "exists": False, "duplicate": False,
        "title": str(title or ""), "rel": str(rel or ""),
        "file_id": "", "geodata_id": "", "file_size": 0, "geodata_size": 0,
        "file_hash_hex": "", "epsg": 0, "owner_id": "", "owner_login": "",
        "access_level": -1, "footprint": "",
        "linked_ok": False, "skip_ok": False, "reason": "",
    }
    try:
        counts = mw._query_rows(
            db,
            "SELECT (SELECT COUNT(*) FROM dbo.GeoData WHERE Title=" +
            mw._sql_text(out["title"]) + "),"
            "(SELECT COUNT(*) FROM dbo.Files WHERE Path=" +
            mw._sql_text(out["rel"]) + ");")
        n_title = int(counts[0][0]) if counts and counts[0] else 0
        n_path = int(counts[0][1]) if counts and len(counts[0]) > 1 else 0
        out["checked"] = True
        if not n_title and not n_path:
            return out
        out["exists"] = True
        if n_title > 1 or n_path > 1:
            out["duplicate"] = True
            out["reason"] = ("同名 GeoData {} 行 / 同路径 Files {} 行，无法确定沿用哪一条"
                             .format(n_title, n_path))
            return out
        grows = mw._query_rows(
            db,
            "SELECT g.Id, ISNULL(g.File_Id,''), ISNULL(g.Size,0), ISNULL(g.Epsg,0), "
            "ISNULL(g.OwnerId,''), ISNULL(g.AccessLevel,-1), ISNULL(g.Discriminator,''), "
            "ISNULL(g.Nature,-1), ISNULL(g.FileExtension,-1), "
            "ISNULL(CONVERT(varchar(max), g.FootprintJSON),'') "
            "FROM dbo.GeoData g WHERE g.Title=" + mw._sql_text(out["title"]) +
            " ORDER BY g.Id;")
        frows = mw._query_rows(
            db,
            "SELECT f.Id, ISNULL(f.Size,0), ISNULL(DATALENGTH(f.Hash),0), "
            "ISNULL(CONVERT(varchar(max), f.Hash, 2),''), ISNULL(f.Discriminator,'') "
            "FROM dbo.Files f WHERE f.Path=" + mw._sql_text(out["rel"]) +
            " ORDER BY f.Id;")
        if not grows or not frows:
            out["reason"] = "同名 GeoData 与同路径 Files 不是成对存在（只有一侧）"
            return out
        g, f = grows[0], frows[0]
        out.update({
            "geodata_id": g[0], "file_id": f[0],
            "geodata_size": int(g[2] or 0), "epsg": int(g[3] or 0),
            "owner_id": g[4], "owner_login": mw.owner_login_for(db, g[4]),
            "access_level": int(g[5] or -1), "footprint": g[9],
        })
        out["file_size"] = int(f[1] or 0)
        hash_len = int(f[2] or 0)
        out["file_hash_hex"] = str(f[3] or "").strip().lower()
        linked = (g[6] == DISC_GEODATA_FILE and int(g[7] or 0) == NATURE_OROGRAPHY
                  and int(g[8] or 0) == FILE_EXTENSION_TIF
                  and f[4] == DISC_FILE_OROGRAPHY
                  and str(g[1] or "").strip() == str(f[0] or "").strip())
        if not linked:
            out["reason"] = ("既有 GeoData/File 行的判别值或 File_Id 关联不是「地形文件」形态"
                             "（GeoData.File_Id={!r}，Files.Id={!r}）".format(g[1], f[0]))
            return out
        out["linked_ok"] = True
        problems: list[str] = []
        if size_bytes is not None:
            if out["file_size"] != int(size_bytes) or out["geodata_size"] != int(size_bytes):
                problems.append("既有登记大小 {} / {} 与本次源文件 {} 不一致".format(
                    out["file_size"], out["geodata_size"], int(size_bytes)))
        if md5 is not None:
            if hash_len != 16:
                problems.append("既有 Files.Hash 为空或长度不是 16 字节，无法确认内容")
            elif not out["file_hash_hex"] or out["file_hash_hex"] != md5.hex():
                problems.append("既有 Files.Hash 读不出或与本次源文件 MD5 不一致")
        if problems:
            out["reason"] = "；".join(problems)
            return out
        out["skip_ok"] = True
        return out
    except Exception as exc:  # noqa: BLE001 —— 读不到就由调用方 fail-closed
        out["checked"] = False
        out["reason"] = "读取既有登记失败: {}".format(exc)
        return out


def _existing_file_mount(db: str, selector: str, file_id: str) -> Optional[dict]:
    """只读：站点是否已经挂着这条地形 File（skip/replace 时不重复插挂载行）。

    判据只看「同站点、地形骨架行、DataSource.File_Id」——这正是本模块挂载写入的
    三行口径；已挂则沿用原挂载，不再生成新的 DataSource/骨架行。
    """
    try:
        rows = mw._query_rows(
            db,
            "SELECT s.Id, ISNULL(s.Name,''), ds.EnvironmentData_Id, "
            "ISNULL(CONVERT(varchar(max), s.Projection),''), "
            # 站点中心必须**满精度**回读：CAST(float AS varchar) 默认 style 0 只保留
            # 6 位有效数字（如 40533190.77 → 4.05332e+007），大坐标（带号/40 度带）
            # 会差几十米。这个数进 SiteMount.center_old_*，写后校验按 1e-6 断言
            # 「站点中心未被挂载改动」——内网 2026-11-30 重跑 skip 时正因此误报
            # 「站点挂载校验不一致」（快照 40533200.0 vs 校验读 40533190.773，
            # 差 ≈9.2 m）。style 3 = 17 位有效数字，IEEE double 往返无损；
            # 写后校验读的是原始 SELECT CenterX（sqlcmd 文本），两边同值。
            "ISNULL(CONVERT(varchar(41), s.CenterX, 3),'0'), "
            "ISNULL(CONVERT(varchar(41), s.CenterY, 3),'0') "
            "FROM dbo.DataSource ds "
            "JOIN dbo.EnvironmentData e ON e.Id=ds.EnvironmentData_Id "
            "JOIN dbo.Sites s ON s.Id=e.Parent_Id "
            f"WHERE ds.File_Id={_lit(file_id)} AND e.Discriminator={_lit(DISC_ENV_OROGRAPHY)} "
            f"AND ({mw._sql_name_or_id('s.Name', 's.Id', selector)}) "
            "ORDER BY ds.Id;")
    except Exception as exc:  # noqa: BLE001 —— 读不到就按「不确定」返回，调用方照旧挂载
        return {"error": str(exc)}
    if not rows:
        return None
    r = rows[0]
    try:
        return {"site_id": r[0], "site_name": r[1], "env_id": r[2],
                "projection": r[3], "center_x": float(r[4] or 0),
                "center_y": float(r[5] or 0)}
    except (IndexError, ValueError):
        return {"error": "站点既有挂载查询列形状不符"}


def _adopt_registration_statements(existing: dict, spec: TerrainSpec, meta: GeoTiffMeta,
                                   epsg: int, footprint: str, owner_id: str
                                   ) -> tuple[list[str], list[str]]:
    """skip/replace 沿用登记行时，把本次权威信息写回既有行（含归属接管）。

    回滚只涉及数值、GUID、ASCII FootprintJSON 与 Hash 二进制；Description/FileName
    等用户文本列不动，避免为了回滚再把裸文本塞进 `|` 输出通道。
    """
    file_id, geodata_id = existing["file_id"], existing["geodata_id"]
    old_hash = str(existing.get("file_hash_hex") or "").strip()
    old_hash_sql = ("0x" + old_hash.upper()) if old_hash else "NULL"
    stmts = [
        "UPDATE dbo.Files SET Hash=" + _sql_hex(meta.md5) +
        ", Size=" + str(int(meta.size_bytes)) + f" WHERE Id={_lit(file_id)};",
        "UPDATE dbo.GeoData SET Size=" + str(int(meta.size_bytes)) +
        ", FootprintJSON=" + _lit(footprint) + ", Epsg=" + str(int(epsg)) +
        ", AccessLevel=" + str(int(spec.access_level)) +
        f", OwnerId={_lit(owner_id)} WHERE Id={_lit(geodata_id)};",
    ]
    rollback = [
        "UPDATE dbo.GeoData SET Size=" + str(int(existing.get("geodata_size") or 0)) +
        ", FootprintJSON=" + mw._sql_text(existing.get("footprint") or "") +
        ", Epsg=" + str(int(existing.get("epsg") or 0)) +
        ", AccessLevel=" + str(int(existing.get("access_level") if
                                    int(existing.get("access_level") or -1) >= 0 else 2)) +
        f", OwnerId={_lit(existing.get('owner_id') or '')} WHERE Id={_lit(geodata_id)};",
        "UPDATE dbo.Files SET Hash=" + old_hash_sql +
        ", Size=" + str(int(existing.get("file_size") or 0)) +
        f" WHERE Id={_lit(file_id)};",
    ]
    return stmts, rollback


def _adopt_rel_warnings(rel: Optional[str]) -> list[str]:
    r"""收养模式的落点告警（P1-3）：不在 DATAFILES\OROGRAPHY 下 / 嵌套子目录。

    MUP 的 `MTDPath.OrographyFile` 是「目录+文件名」的扁平口径（IL 证据），
    嵌套路径的解析口径**未经 MUP GUI 验收**。这里不拦登记（adopt 保留文件原位置），
    但必须把「可能解析不到」这件事写进 warnings，别让用户以为错落点没问题。
    """
    if not rel:
        return []
    text = str(rel).replace("/", PATH_SEP)
    prefix = OROGRAPHY_REL + PATH_SEP
    if not text.lower().startswith(prefix.lower()):
        return ["采用文件不在 %s 下（当前 %s）：MUP 自身的地形解析路径只覆盖该目录，"
                "请确认这是地形分幅" % (OROGRAPHY_REL, text)]
    rest = text[len(prefix):]
    if PATH_SEP in rest:
        return ["采用文件保留了子目录（当前 %s）：MUP 自身解析路径是扁平口径，"
                "保留子目录未经 MUP GUI 验收，建议放到平坦目录或验收后再用" % text]
    return []


def _adopt_vault_rel(src: Path, vault_root: Path) -> tuple[Optional[str], Optional[mw.ImportResult]]:
    """收养模式：算出源文件在 vault 里的相对路径（含子目录），并做存在性/越界把关。

    口径：
    - 先 resolve()（软链接一并解开）——用户给的是绝对路径，符号链接指向 vault 外的
      文件必须拒，否则「登记 vault 内文件」就变成登记 vault 外的任意文件。
    - 相对路径保留**文件当前在 vault 里的位置**（含子目录），不搬到
      DATAFILES/OROGRAPHY：内网分幅 tif 本来躺在哪个目录，登记的 Path 就是哪个。
    - 越界用 DB_GUARD（不是 INPUT）：这是「写库守卫」层的红线，与生产库守卫同族。
    """
    try:
        resolved = Path(src).resolve()
        root = Path(vault_root).resolve()
    except OSError as exc:
        msg = "路径解析失败: %s" % exc
        return None, mw.ImportResult(False, mw.ImportCode.INPUT, msg)
    if not resolved.is_file():
        msg = "待收养文件不存在: %s" % resolved
        return None, mw.ImportResult(False, mw.ImportCode.INPUT, msg)
    try:
        rel = resolved.relative_to(root)
    except ValueError:
        msg = "待收养文件不在 --vault-root 内（越界拒绝）: %s 不属于 %s" % (resolved, root)
        return None, mw.ImportResult(False, mw.ImportCode.DB_GUARD, msg)
    text = str(rel).replace("/", PATH_SEP)
    if not text:
        msg = "待收养路径无效: %s" % resolved
        return None, mw.ImportResult(False, mw.ImportCode.INPUT, msg)
    return text, None


# --- 挂载行公用件（流挂载与文件首挂共用，口径同 mup_roughness_import）------
def _rows(db: str, sql: str) -> list[list[str]]:
    # mw._query_rows 自带 SET NOCOUNT ON，这里不再重复前缀
    return mw._query_rows(db, sql)


def _num(text: str) -> str:
    """把 sqlcmd 的数值渲染统一成可比字符串（0.000000000000000e+000 -> 0）。"""
    s = str(text or "").strip()
    try:
        f = float(s)
    except ValueError:
        return s
    return str(int(f)) if f == int(f) else repr(f)


def _same_number(text: Any, old: float) -> bool:
    """sqlcmd 数值文本与挂载前快照是否相等（NULL 文本/空值一律判不等）。"""
    try:
        return abs(float(text) - float(old)) < 1e-6
    except (TypeError, ValueError):
        return False


def _existing_env_orders(db: str, site_id: str) -> tuple[set[str], Optional[mw.ImportResult]]:
    """站点既有地形行的 FileOrderIndex 集合（**只读**：stack 叠加只用来判序冲突）。

    stack 模式不删既有行（那是 --replace 的语义），只发这一条附加查询；非 stack 路径
    维持改动前逐字一致的 SQL（既有 Cast 断言与假库路由不受影响）。
    """
    try:
        rows = _rows(db, "SELECT Id, ISNULL(FileOrderIndex,0) FROM dbo.EnvironmentData "
                         "WHERE Parent_Id=" + _lit(site_id) +
                         f" AND Discriminator={_lit(DISC_ENV_OROGRAPHY)};")
    except Exception as exc:
        return set(), mw.ImportResult(False, mw.ImportCode.DB_GUARD,
                                      f"无法读取既有地形行的 FileOrderIndex: {exc}")
    return {_num(r[1]) for r in rows if len(r) > 1}, None


def _check_order_available(used: set[str], file_order_index: int,
                           allow_duplicate_order: bool,
                           site_label: str) -> Optional[mw.ImportResult]:
    """叠加层的 FileOrderIndex 与既有行冲突 → INPUT（顺序相同的叠加没有意义）。

    现网金样全部是单层且 FileOrderIndex=0，所以「实测在上=较小、在线在下=较大」这个
    顺序语义来自厂商口径（05 期问题 2 / 07 期第 40 行），**未经 MUP GUI 验收**。
    """
    if allow_duplicate_order:
        return None
    if _num(str(int(file_order_index))) in used:
        return mw.ImportResult(
            False, mw.ImportCode.INPUT,
            f"站点 {site_label} 已有地形行使用 FileOrderIndex={int(file_order_index)}；"
            "顺序相同的叠加无意义。请换一个序号（实测地形在上=较小值、在线地形在下=较大值），"
            "或显式加 --allow-duplicate-order")
    return None


def _pick_case(db: str, site_id: str, selector: Optional[str],
               site_label: str = "") -> tuple[Optional[list[str]], Optional[mw.ImportResult]]:
    """在站点下选工况：无 --case 且站点多个工况时不猜，直接让用户点名。"""
    label = site_label or site_id
    try:
        if selector:
            # 工况名是用户可输中文文本 → Name 分支走 _sql_text；Id 分支只对 ASCII
            # 选择器保留（GUID/ASCII 形状零变化；非 ASCII 的 N'...' 会炸批次）。
            id_pred = ("Id=" + _lit(selector) + " OR "
                       if all(ord(ch) < 128 for ch in str(selector)) else "")
            rows = _rows(db, "SELECT Id, Name FROM dbo.Cases WHERE Parent_Id=" + _lit(site_id) +
                         " AND (" + id_pred + "Name=" + mw._sql_text(selector) + ");")
            if not rows:
                return None, mw.ImportResult(False, mw.ImportCode.PRECONDITION,
                                             f"站点 {label} 下找不到工况 {selector}")
            return rows[0], None
        rows = _rows(db, "SELECT Id, Name FROM dbo.Cases WHERE Parent_Id=" + _lit(site_id) +
                     " ORDER BY Name;")
    except Exception as exc:
        return None, mw.ImportResult(False, mw.ImportCode.DB_GUARD, f"无法读取 dbo.Cases: {exc}")
    if not rows:
        return None, mw.ImportResult(False, mw.ImportCode.PRECONDITION,
                                     f"站点 {label} 没有工况，无法写 Case_EnvironmentDatas"
                                     "（请先建站点/工况）")
    if len(rows) > 1:
        return None, mw.ImportResult(
            False, mw.ImportCode.INPUT,
            f"站点 {label} 下有 {len(rows)} 个工况，必须用 --case 指定："
            + ", ".join(r[1] if len(r) > 1 else r[0] for r in rows))
    return rows[0], None


def _snapshot_env_row(db: str, env_id: str) -> tuple[dict[str, Any], Optional[mw.ImportResult]]:
    """读出将被 --replace 摘掉的旧地形挂载行，拼成可回滚的字面量。

    fail-closed：该行若还带 MesoMicro / 稳定性集合等本接口不认识的非 NULL 列，直接拒绝
    ——回滚脚本还原不了它，静默让位等于丢数据。
    """
    sel = ", ".join("ISNULL(CAST([{}] AS nvarchar(max)), @nul)".format(c) for c in ENV_MOUNT_COLS)
    extra = " + ".join("CASE WHEN [{}] IS NULL THEN 0 ELSE 1 END".format(c)
                       for c in ENV_MOUNT_REST)
    sql = ("SET NOCOUNT ON; DECLARE @nul nvarchar(8) = N'" + NULL_SENTINEL + "';\n"
           "SELECT " + sel + ", " + extra + " FROM dbo.EnvironmentData WHERE Id="
           + _lit(env_id) + ";")
    try:
        rows = _rows(db, sql)
    except Exception as exc:
        return {}, mw.ImportResult(False, mw.ImportCode.DB_GUARD,
                                   "无法快照旧挂载行 %s: %s" % (env_id, exc))
    if not rows:
        return {}, mw.ImportResult(False, mw.ImportCode.DB_GUARD,
                                   "快照旧挂载行失败（查无此行）: " + env_id)
    row = rows[0]
    if len(row) < len(ENV_MOUNT_COLS) + 1:
        return {}, mw.ImportResult(False, mw.ImportCode.DB_GUARD,
                                   "快照列数不足（%d < %d）" % (len(row), len(ENV_MOUNT_COLS) + 1))
    if _num(row[len(ENV_MOUNT_COLS)]) != "0":
        return {}, mw.ImportResult(
            False, mw.ImportCode.INPUT,
            "旧地形挂载行 %s 含 MesoMicro/稳定性等非地形列数据，本接口无法安全让位还原，"
            "请人工处理（或去掉 --replace）" % env_id)
    literals: list[str] = []
    for idx, col in enumerate(ENV_MOUNT_COLS):
        raw = row[idx].strip()
        if raw == NULL_SENTINEL:
            literals.append("NULL")
        elif col in ENV_MOUNT_INT:
            literals.append(str(int(float(raw))))
        elif col in ENV_MOUNT_FLOAT:
            literals.append(repr(float(raw)))
        else:
            # 快照回读的文本列再写回去：走 _sql_text（ASCII 同 _lit，非 ASCII 与
            # 代码页无关——读回的是真值文本，N'...' 会在 GBK stdin 通道再次改写）。
            literals.append(mw._sql_text(raw))
    return {"columns": list(ENV_MOUNT_COLS), "literals": literals}, None


def _env_skeleton_insert(env_id: str, site_id: str, unit: int = UNIT_METER,
                         file_order_index: int = 0, use_rasterization: int = 0) -> str:
    """地形挂载骨架行（站点级 EnvironmentData / MTDSiteOrographyData）的 INSERT。

    列值逐列抄生产金样（DEMO 378c4759-85d6-40fb-8540-513938ce9772 /
    test 43b59b0d-…，2026-11-05 只读取证 FOR JSON 全列转储）：
      · `Unit=10000` = MeteodynUtils.Tools.LengthUnit.Meter，即表单「单位=米」；
        金样两行都只有这一个观测值，故不额外开旗（出现第二观测值再参数化）。
      · `Tags_SerializedValue=N''`——空串而不是 NULL（粗糙度金样同口径，NULL 会让 GUI 反序列化炸）。
      · `Density` / `ValueInformation` / `CorrespondenceFile_Id` / `ParentName` / `AttributName`
        = NULL（这三项是粗糙度表单专用，地形行不填）。
      · `FileOrderIndex` 由调用方给出（首挂金样=0；--stack 叠加层 = 较小值在上、较大值在下）。
        列序见下：第 5 列 FileOrderIndex 对第 5 个值，别按「末尾追加」猜位置。
      · `XOffset=YOffset=ZOffset=0`、`UseRasterization=0`。
      · `Parent_Id` 指向 **Sites.Id**（站点级，不是 Case 级；该 FK 是 CASCADE）。
    """
    return ("INSERT INTO dbo.EnvironmentData (Id,Unit,ParentName,Tags_SerializedValue,"
            "FileOrderIndex,AttributName,Density,ValueInformation,Discriminator,"
            "CorrespondenceFile_Id,Parent_Id,XOffset,YOffset,ZOffset,UseRasterization) VALUES ("
            f"{_lit(env_id)},{int(unit)},NULL,{_lit('')},{int(file_order_index)},NULL,NULL,NULL,"
            f"{_lit(DISC_ENV_OROGRAPHY)},NULL,{_lit(site_id)},0,0,0,{int(use_rasterization)});")


def _plan_site_mount(db: str, selector: str, meta: GeoTiffMeta, epsg: int,
                     wkt_file: Optional[Path],
                     allow_overwrite: bool,
                     mount_skeleton: bool = False,
                     case_selector: Optional[str] = None,
                     stack: bool = False,
                     file_order_index: int = 0,
                     allow_duplicate_order: bool = False) -> mw.ImportResult:
    """解析既有站点并产出挂载参数（不写库）。

    mount_skeleton=True（CLI --mount-site）时解锁「首挂」：站点还没有地形 EnvironmentData
    骨架行 ⇒ 在同事务里自建骨架（ENV + Case_EnvironmentDatas）；骨架行已存在时行为与本函数
    改动前逐字一致（仅多一个 created_env=False 的标记位）。

    stack=True（CLI --stack）时解锁「叠加」：厂商口径（美迪 MUP 公众号问答 05 期问题 2）
    要求实测地形与在线地形**同时挂载**、实测在上/在线在下。库结构上每一层就是**新的一行**
    EnvironmentData + 自己的 DataSource（DataSource 与 EnvironmentData 是 1:N，
    EnvironmentData_Id 无唯一约束），所以叠加一律新建骨架行、**不删/不复用既有行**
    （让位删旧仍只属 --replace）。叠加层必须 --mount-site（在 validate/build_plan 强制），
    且 FileOrderIndex 默认不得与既有层重复（--allow-duplicate-order 才放行）。

    站点/工况中心只读：挂载地形不改 Sites.CenterX/CenterY，也不改 Cases 的中心。
    """
    try:
        # 站点名是用户可输中文文本 → Name 分支走 _sql_text；Id 分支只对 ASCII 选择器
        # 保留（GUID/ASCII 形状零变化）。非 ASCII 的 N'...' 会被 GBK stdin 通道改写
        # 甚至吞引号炸批次（实测 Msg 105），见 mw._sql_name_or_id。
        rows = mw._query_rows(
            db, "SELECT Id, Name, CenterX, CenterY, Radius, Projection FROM dbo.Sites "
                f"WHERE {mw._sql_name_or_id('Name', 'Id', selector)};")
    except Exception as exc:
        return mw.ImportResult(False, mw.ImportCode.DB_GUARD, f"无法读取站点: {exc}")
    if not rows:
        return mw.ImportResult(False, mw.ImportCode.INPUT, f"站点不存在: {selector}")
    if len(rows) > 1:
        return mw.ImportResult(False, mw.ImportCode.INPUT,
                               f"站点名不唯一（{len(rows)} 行），请用站点 Id")
    site_id, site_name, sx, sy, radius, proj_old = rows[0]

    try:
        env_rows = mw._query_rows(
            db, "SELECT Id FROM dbo.EnvironmentData WHERE Parent_Id=" + _lit(site_id) +
            f" AND Discriminator={_lit(DISC_ENV_OROGRAPHY)};")
    except Exception as exc:
        return mw.ImportResult(False, mw.ImportCode.DB_GUARD, f"无法读取 EnvironmentData: {exc}")
    created_env = False
    mount_case_id = ""
    mount_case_name = ""
    env_id = ""
    if stack:
        # 叠加：无论站点已有几行地形，**一律新建一行 EnvironmentData**（不复用旧行）。
        # 这里先做序冲突判定（只读既有行），再选工况；任何旧行都不进 retired。
        if not mount_skeleton:
            return mw.ImportResult(
                False, mw.ImportCode.INPUT,
                f"--stack 叠加需要在既有挂载之外新建地形骨架行，请与 --mount-site 同用"
                f"（站点 {site_name}）")
        used_orders, oerr = _existing_env_orders(db, site_id)
        if oerr:
            return oerr
        conflict = _check_order_available(used_orders, file_order_index,
                                          allow_duplicate_order, site_name)
        if conflict:
            return conflict
        case_row, cerr = _pick_case(db, site_id, case_selector, site_label=site_name)
        if cerr:
            return cerr
        created_env = True
        mount_case_id = case_row[0]
        mount_case_name = case_row[1] if len(case_row) > 1 else ""
        env_id = str(uuid.uuid4())
    elif not env_rows:
        if not mount_skeleton:
            return mw.ImportResult(
                False, mw.ImportCode.INPUT,
                f"站点 {site_name} 没有地形 EnvironmentData({DISC_ENV_OROGRAPHY}) 行"
                "；首挂请加 --mount-site（同事务自建骨架行）")
        case_row, cerr = _pick_case(db, site_id, case_selector, site_label=site_name)
        if cerr:
            return cerr
        created_env = True
        mount_case_id = case_row[0]
        mount_case_name = case_row[1] if len(case_row) > 1 else ""
        env_id = str(uuid.uuid4())
    elif len(env_rows) > 1:
        # 非 stack：站点已有多层地形 —— 换源用 --replace，叠一层用 --stack（新建骨架行）
        return mw.ImportResult(
            False, mw.ImportCode.INPUT,
            f"站点 {site_name} 有 {len(env_rows)} 行地形 EnvironmentData，拒绝挂载"
            "；如需在既有行之外再叠一层请加 --stack --mount-site")
    else:
        env_id = env_rows[0][0]

    try:
        ds_rows = mw._query_rows(
            db, "SELECT Id, File_Id FROM dbo.DataSource WHERE EnvironmentData_Id=" +
            _lit(env_id) + f" AND Discriminator={_lit(DISC_DS_FILE)};")
    except Exception as exc:
        return mw.ImportResult(False, mw.ImportCode.DB_GUARD, f"无法读取 DataSource: {exc}")
    if ds_rows:
        # stack 模式下 env_id 是本轮新生成的 GUID，天然查不到行；能走到这里只可能是
        # 非 stack 复用既有 env 行的路径——同站点第二个文件地形仍属冲突。
        return mw.ImportResult(False, mw.ImportCode.CONFLICT,
                               f"站点 {site_name} 已挂载文件地形 File_Id={ds_rows[0][1]}")
    try:
        ogc_rows = mw._query_rows(
            db, "SELECT Id, Discriminator, File_Id, TopographyStream_Id, EnvironmentData_Id "
                "FROM dbo.DataSource WHERE EnvironmentData_Id=" + _lit(env_id) +
            f" AND Discriminator={_lit(DISC_DS_OGC)};")
    except Exception as exc:
        return mw.ImportResult(False, mw.ImportCode.DB_GUARD, f"无法读取 DataSource: {exc}")

    # 站点挂载要写 Sites.Projection（与地形文件同投影）：按 target EPSG 生成 MUP
    # 目录同款 WKT（CGCS2000 带前缀 3°/6° 系列，4531 逐字节锚证）；其它投影仍要
    # --wkt-file 提供官方文本（目录文本未取证 → fail-closed，不猜）。
    wkt = build_prefixed_gk_wkt(epsg) if epsg else None
    if not wkt:
        if not wkt_file:
            return mw.ImportResult(
                False, mw.ImportCode.UNSUPPORTED,
                f"站点挂载需要官方投影 WKT：EPSG:{epsg} 不在内置模板族"
                f"（CGCS2000 带前缀 3°/6°）；请用 --wkt-file 提供")
        try:
            wkt = load_official_wkt(wkt_file)
        except Exception as exc:
            return mw.ImportResult(False, mw.ImportCode.INPUT, str(exc))

    # sqlcmd 把 SQL NULL 渲染为文本 'NULL'（4 字符）：无投影站点必须视为无投影，
    # 否则误判为已有投影，触发虚假 CONFLICT 强制 --allow-projection-overwrite（P1 修复）。
    proj_old_real = bool(proj_old) and bool(proj_old.strip()) \
        and proj_old.strip().upper() != "NULL"
    if proj_old_real and proj_old != wkt and not allow_overwrite:
        return mw.ImportResult(
            False, mw.ImportCode.CONFLICT,
            f"站点 {site_name} 已有其他投影（{len(proj_old)} 字符）；"
            "覆盖需显式 --allow-projection-overwrite")

    # 站点中心只读：本模块不改 Sites/Cases 的中心（见模块 docstring）。
    # center_old_* 仅作为挂载前快照，供 _verify 断言「未被本次挂载改动」。
    mount = SiteMount(
        site_selector=selector, site_id=site_id, site_name=site_name, env_id=env_id,
        ds_id=str(uuid.uuid4()), projection_wkt=wkt, projection_old=proj_old,
        center_old_x=float(sx), center_old_y=float(sy),
        retired_ogc=[{"id": r[0], "disc": r[1], "file_id": r[2], "stream_id": r[3],
                      "env_id": r[4]} for r in ogc_rows],
        projection_overwrite_allowed=allow_overwrite,
        created_env=created_env, env_unit=UNIT_METER,
        env_file_order_index=int(file_order_index),
        mount_case_id=mount_case_id, mount_case_name=mount_case_name)
    warnings: list[mw.ImportIssue] = []
    radius = float(radius or 0.0)
    if radius:
        # 覆盖性告警只针对「站点自己的中心」：DEM 四角是否都落在站点半径内。
        # 大型区域/瓦片 DEM 远超站点半径属正常（用户点 2/3 的常态），
        # 因此只告警不阻塞，并明说「可能是区域底图」。
        far = max(math.hypot(meta.bbox[x] - float(sx), meta.bbox[y] - float(sy))
                  for x, y in (("xmin", "ymin"), ("xmin", "ymax"),
                               ("xmax", "ymin"), ("xmax", "ymax")))
        if far > radius:
            warnings.append(mw.ImportIssue(
                mw.ImportCode.INPUT,
                f"DEM 最远角距站点中心 {far:.0f} m，超出站点半径 {radius:.0f} m；"
                "若这是区域/瓦片底图属正常，仅提示计算范围外的地形不会被用到"
                "（不阻塞写入）"))
    return mw.ImportResult(True, mw.ImportCode.OK, "站点挂载参数已解析",
                           data={"mount": mount}, issues=warnings)


def build_plan(spec: TerrainSpec, meta: GeoTiffMeta, db: str, owner_id: Optional[str] = None,
               target_epsg: int = DEFAULT_TARGET_EPSG, footprint_override: Optional[str] = None,
               site: Optional[str] = None, wkt_file: Optional[Path] = None,
               allow_projection_overwrite: bool = False,
               mount_site: bool = False,
               case_selector: Optional[str] = None,
               vault_rel_path: Optional[str] = None,
               adopt: bool = False,
               on_existing: str = "fail",
               login: Optional[str] = None) -> mw.ImportResult:
    """落库计划（Files + GeoData 两行，可选站点挂载三行）。

    vault_rel_path / adopt 是收养模式（--adopt-vault-file）的入口参数：
    - vault_rel_path：写进 dbo.Files.Path 的相对路径（收养模式=文件当前在 vault
      里的相对位置，含子目录；缺省=复制目标 DATAFILES/OROGRAPHY/<名>）。
    - adopt：标记「源文件已在 vault 内」，落库阶段不复制、不写文件 journal、
      失败也不删原文件。

    on_existing（库内同名 GeoData/Files 已存在时的处置，与 vault 文件同名共用同一
    策略值）：
      · fail = 提前拒绝（缺省）；
      · skip = 沿用既有登记行身份（不新建 Files/GeoData），把本次权威信息写回该行：
        Size/Hash、Epsg/FootprintJSON、AccessLevel、OwnerId（接管归属，旧值进回滚），
        站点已挂着同一 File 时不重复挂载；
      · replace = 同 skip，但 vault 字节按本次源文件 journaled 覆盖后再刷新 Hash/Size。
    两种沿用都必须先确认既有两行是**同一条地形登记**且大小/MD5 与本次源文件一致
    （skip）或链接形态正确（replace 可换字节）；无法确认就 fail-closed。
    """
    try:
        on_existing = _normalize_on_existing(on_existing)
    except ValueError as exc:
        return mw.ImportResult(False, mw.ImportCode.INPUT, str(exc))
    issues = spec.validate()
    if issues:
        return mw.ImportResult(False, mw.ImportCode.INPUT, "输入不合法", issues=issues)
    if spec.stack and not mount_site:
        # 叠加层一律新建 EnvironmentData 行（见 _plan_site_mount）：没有 --mount-site 就
        # 没有骨架行的落地路径。mount_site 是 build_plan 的参数而非 spec 字段，validate()
        # 尝不到它，所以这条语义约束在这里强制（测：stack 未给 --mount-site → INPUT）。
        return mw.ImportResult(
            False, mw.ImportCode.INPUT,
            "--stack 叠加必须与 --mount-site 同用（叠加层总是新建一行地形骨架行，"
            "不复用/不删既有行）")

    # 投影一致性：GeoData.Epsg 以 --target-epsg（调用方权威，GUI 同样从目录/用户选择得出）
    # 为准；tif 声明的 EPSG（含只有 2048 的地理坐标系）若与之不一致则拒
    # （user-defined 32767 允许——金样正是此形态）。判据 owner = detect_tif_epsg。
    mismatch = declared_epsg_mismatch(meta, int(target_epsg))
    if mismatch:
        return mw.ImportResult(
            False, mw.ImportCode.INPUT,
            mismatch + "（user-defined CRS 可任选目录内 EPSG，金样先例 32767+4531）")
    epsg = int(target_epsg)

    if footprint_override:
        try:
            obj = json.loads(Path(footprint_override).read_text(encoding="utf-8-sig")
                             if Path(footprint_override).is_file() else footprint_override)
            ring = obj["coordinates"][0]
            corners = [(float(p[0]), float(p[1])) for p in ring[:-1]] if ring[0] == ring[-1] \
                else [(float(p[0]), float(p[1])) for p in ring]
            if len(corners) != 4:
                raise ValueError("footprint 须为四角多边形")
        except Exception as exc:
            return mw.ImportResult(False, mw.ImportCode.INPUT, f"--footprint-json 解析失败: {exc}")
    else:
        fp = footprint_corners(meta, epsg)
        if not fp.ok:
            return fp
        corners = fp.data["corners"]
    fp_text = footprint_json(corners)

    display_name = meta.path.name
    # 收养模式：rel = 文件当前在 vault 里的相对路径（含子目录）；复制模式：默认落点。
    rel = vault_rel_path or f"{OROGRAPHY_REL}\\{display_name}"
    conflicts = _same_name_conflicts(db, spec, display_name, rel=rel)
    existing = None
    if conflicts:
        if on_existing == "fail":
            return mw.ImportResult(False, conflicts[0].code, "同名/冲突拒绝（fail-closed）",
                                   issues=conflicts)
        existing = existing_registration(db, spec.terrain_name, rel,
                                         int(meta.size_bytes), meta.md5)
        if not existing.get("checked"):
            return mw.ImportResult(False, mw.ImportCode.DB_GUARD,
                                   "无法确定既有地形登记能否沿用：" +
                                   str(existing.get("reason") or "unknown"))
        if not existing.get("exists"):
            return mw.ImportResult(False, conflicts[0].code,
                                   "同名/冲突拒绝（fail-closed）", issues=conflicts)
        if existing.get("duplicate") or not existing.get("linked_ok"):
            return mw.ImportResult(
                False, mw.ImportCode.CONFLICT,
                "既有同名地形登记不能安全沿用：{}。请在 MUP 里清理重复/残缺记录后重跑，"
                "或换一个地形名称".format(existing.get("reason") or "登记形态不完整"))
        if on_existing == "skip" and not existing.get("skip_ok"):
            return mw.ImportResult(
                False, mw.ImportCode.CONFLICT,
                "既有同名地形登记不能直接跳过沿用：{}。请选「覆盖」（用本次 tif 刷新"
                "vault 字节与登记）或清理旧记录后重跑".format(
                    existing.get("reason") or "无法确认既有文件与本次源文件一致"))

    resolved_owner, owner_err = mw._pick_owner(db, owner_id or spec.owner_id, login=login or spec.owner_login)
    if not resolved_owner:
        return mw.ImportResult(False, mw.ImportCode.DB_GUARD,
                               "无法确定 OwnerId: " + (owner_err or "unknown"))

    mount_result = None
    reuse_mount = None
    if site and existing is not None:
        reuse_mount = _existing_file_mount(db, site, existing["file_id"])
        if reuse_mount is not None and not spec.stack:
            # 站点已经挂着这条 File：不重复插 DataSource/骨架行；只按需修正投影。
            mount_result = None
    if mount_result is None and (site and (existing is None or reuse_mount is None
                                           or spec.stack)):
        mount_result = _plan_site_mount(db, site, meta, epsg, wkt_file,
                                        allow_projection_overwrite,
                                        mount_skeleton=mount_site,
                                        case_selector=case_selector,
                                        stack=spec.stack,
                                        file_order_index=spec.file_order_index,
                                        allow_duplicate_order=spec.allow_duplicate_order)
        if not mount_result.ok:
            return mount_result

    mount_obj: Optional[SiteMount] = None
    if existing is not None:
        file_id, geodata_id = existing["file_id"], existing["geodata_id"]
        stmts, rollback = _adopt_registration_statements(
            existing, spec, meta, epsg, fp_text, resolved_owner)
    else:
        file_id, geodata_id = str(uuid.uuid4()), str(uuid.uuid4())
        # 用户/Excel 可输中文的文本列（Path 内含文件名、DisplayName、Title、Description、
        # FileName）走 _sql_text；GUID/Discriminator/生成的 ASCII FootprintJSON 维持 _lit。
        stmts = [
            "INSERT INTO dbo.Files (Id,Path,RemoteStatus,Hash,Size,Discriminator,DisplayName) VALUES ("
            f"{_lit(file_id)},{mw._sql_text(rel)},0,{_sql_hex(meta.md5)},{int(meta.size_bytes)},"
            f"{_lit(DISC_FILE_OROGRAPHY)},{mw._sql_text(display_name)});",
            "INSERT INTO dbo.GeoData (Id,Title,Description,FileName,FileExtension,Size,Nature,"
            "Longitude,Latitude,FootprintJSON,Epsg,Discriminator,File_Id,OGCStream_Id,"
            "CreatorId,CreationDate,OwnerId,AccessLevel) VALUES ("
            f"{_lit(geodata_id)},{mw._sql_text(spec.terrain_name)},{mw._sql_text(spec.description or '')},"
            f"{mw._sql_text(display_name)},{FILE_EXTENSION_TIF},{int(meta.size_bytes)},{NATURE_OROGRAPHY},"
            f"0.0,0.0,{_lit(fp_text)},{epsg},{_lit(DISC_GEODATA_FILE)},{_lit(file_id)},NULL,"
            f"{_lit(resolved_owner)},SYSDATETIME(),{_lit(resolved_owner)},{int(spec.access_level)});",
        ]
        rollback = [
            f"DELETE FROM dbo.GeoData WHERE Id={_lit(geodata_id)};",
            f"DELETE FROM dbo.Files WHERE Id={_lit(file_id)};",
        ]
    if reuse_mount is not None and reuse_mount.get("error"):
        return mw.ImportResult(
            False, mw.ImportCode.DB_GUARD,
            "无法确认站点是否已挂着这条地形（{}）；为避免重复挂载，本次拒绝继续。"
            "请人工检查站点挂载后重跑".format(reuse_mount["error"]))
    if reuse_mount is not None and reuse_mount.get("error") is None and not spec.stack:
        # 站点已挂着同一 File：不重复挂载，只把站点投影修到本次目标（旧值进回滚）。
        wkt = build_prefixed_gk_wkt(epsg) if epsg else None
        if not wkt:
            if not wkt_file:
                return mw.ImportResult(
                    False, mw.ImportCode.UNSUPPORTED,
                    f"站点投影修正需要官方投影 WKT：EPSG:{epsg} 不在内置模板族"
                    f"（CGCS2000 带前缀 3°/6°）；请用 --wkt-file 提供")
            try:
                wkt = load_official_wkt(wkt_file)
            except Exception as exc:
                return mw.ImportResult(False, mw.ImportCode.INPUT, str(exc))
        old_proj = str(reuse_mount.get("projection") or "")
        old_real = bool(old_proj.strip()) and old_proj.strip().upper() != "NULL"
        rb_mount: list[str] = []
        if old_proj != wkt:
            stmts.append("UPDATE dbo.Sites SET Projection=" + mw._sql_text(wkt) +
                         f" WHERE Id={_lit(reuse_mount['site_id'])};")
            rb_mount.append(
                "UPDATE dbo.Sites SET Projection=" +
                (mw._sql_text(old_proj) if old_real else "NULL") +
                f" WHERE Id={_lit(reuse_mount['site_id'])};")
        mount_obj = SiteMount(
            site_selector=site, site_id=reuse_mount["site_id"],
            site_name=reuse_mount.get("site_name") or "", env_id=reuse_mount["env_id"],
            projection_wkt=wkt, projection_old=(old_proj if old_real else None),
            center_old_x=float(reuse_mount.get("center_x") or 0.0),
            center_old_y=float(reuse_mount.get("center_y") or 0.0),
            created_env=False)
        rollback = rb_mount + rollback
    elif mount_result is not None:
        mount: SiteMount = mount_result.data["mount"]
        mount.ds_id = str(uuid.uuid4())
        if mount.created_env:
            # 首挂（--mount-site）：同事务先自建站点级地形骨架行。
            # 叠加（--stack）走同一分支，但 FileOrderIndex 由 spec 给出（实测在上=较小值、
            # 在线在下=较大值）——列序见 _env_skeleton_insert：第 5 列 FileOrderIndex 对
            # 第 5 个值。
            stmts.append(_env_skeleton_insert(mount.env_id, mount.site_id,
                                              int(mount.env_unit),
                                              int(mount.env_file_order_index),
                                              use_rasterization=0))
        for r in mount.retired_ogc:
            stmts.append(
                f"DELETE FROM dbo.DataSource WHERE Id={_lit(r['id'])};")
        stmts.append(
            "INSERT INTO dbo.DataSource (Id,Discriminator,File_Id,TopographyStream_Id,"
            "EnvironmentData_Id) VALUES ("
            f"{_lit(mount.ds_id)},{_lit(DISC_DS_FILE)},{_lit(file_id)},NULL,{_lit(mount.env_id)});")
        if mount.created_env:
            stmts.append(
                "INSERT INTO dbo.Case_EnvironmentDatas (CaseId,EnvironmentDataId) VALUES ("
                f"{_lit(mount.mount_case_id)},{_lit(mount.env_id)});")
        # 只写投影：站点/工况中心由 mup_site_import 拥有，挂地形不得重定位
        #（重定位会让绘图/风机/CFD 的共同参照原点漂移，用户报「WT 坐标偏差」即此）。
        stmts.append(
            "UPDATE dbo.Sites SET Projection=" + mw._sql_text(mount.projection_wkt) +
            f" WHERE Id={_lit(mount.site_id)};")
        # 快照回滚：连接行 -> 新 DataSource -> 自建骨架行 -> 让位行还原 -> Sites 投影还原
        # -> 地形两行删除（删除一律子→父：Case_EnvironmentDatas → DataSource → EnvironmentData；
        #   EnvironmentData.Parent_Id→Sites 是 CASCADE，绝不能反过来，更不能误删站点行）
        rb_mount: list[str] = []
        if mount.created_env:
            rb_mount.append(
                "DELETE FROM dbo.Case_EnvironmentDatas WHERE CaseId=" + _lit(mount.mount_case_id) +
                f" AND EnvironmentDataId={_lit(mount.env_id)};")
        rb_mount.append(f"DELETE FROM dbo.DataSource WHERE Id={_lit(mount.ds_id)};")
        for r in mount.retired_ogc:
            rb_mount.append(
                "INSERT INTO dbo.DataSource (Id,Discriminator,File_Id,TopographyStream_Id,"
                "EnvironmentData_Id) VALUES ("
                f"{_lit_or_null(r['id'])},{_lit(r['disc'])},{_lit_or_null(r['file_id'])},"
                f"{_lit_or_null(r['stream_id'])},{_lit(r['env_id'])});")
        if mount.created_env:
            rb_mount.append(f"DELETE FROM dbo.EnvironmentData WHERE Id={_lit(mount.env_id)};")
        rb_mount.append(
            "UPDATE dbo.Sites SET Projection=" + _lit_or_null(mount.projection_old) +
            f" WHERE Id={_lit(mount.site_id)};")
        rollback = rb_mount + rollback
        mount_obj = mount

    sql = ("SET NOCOUNT ON; SET XACT_ABORT ON; BEGIN TRANSACTION;\n" + "\n".join(stmts)
           + "\nCOMMIT;\n")
    rollback_sql = ("SET NOCOUNT ON; SET XACT_ABORT ON; BEGIN TRANSACTION;\n"
                    + "\n".join(rollback) + "\nCOMMIT;\n")
    plan = WritePlan(
        spec=spec, meta=meta, file_id=file_id, geodata_id=geodata_id,
        display_name=display_name, vault_rel_path=rel, footprint=fp_text, epsg=epsg,
        owner_id=resolved_owner, site=mount_obj, sql=sql, rollback_sql=rollback_sql,
        adopt=adopt, reused=existing is not None,
        existing_skip_ok=bool(existing is not None
                              and existing.get("skip_ok")),
        replaced_existing=(existing is not None and on_existing == "replace"),
        existing_owner=(existing.get("owner_id") or "") if existing else "",
        existing_owner_login=(existing.get("owner_login") or "") if existing else "")
    plan_warnings: list[dict] = []
    if existing is not None:
        mode_text = "覆盖刷新" if on_existing == "replace" else "跳过上传/沿用"
        plan_warnings.append({"code": mw.ImportCode.OK, "message": (
            "既有同名地形登记：{}{}（Id={}，原 Owner={}）；本次按「{}」沿用同一行身份，"
            "已把 Epsg/FootprintJSON/Size/AccessLevel 刷新为本次权威值，"
            "OwnerId 接管为当前写入账号{}".format(
                spec.terrain_name,
                "（站点已挂着这条 File，不重复挂载）" if (reuse_mount and not spec.stack) else "",
                geodata_id, existing.get("owner_login") or existing.get("owner_id") or "?",
                mode_text,
                "（原值进 rollback.sql）" if (existing.get("owner_id") or "") != resolved_owner
                else ""))})
    result_data = {"plan": plan.to_dict(), "plan_obj": plan, "footprint_corners": corners}
    if mount_result is not None and mount_result.issues:
        result_data["warnings"] = [i.to_dict() for i in mount_result.issues] + plan_warnings
    elif plan_warnings:
        result_data["warnings"] = plan_warnings
    return mw.ImportResult(True, mw.ImportCode.OK, "写入计划已生成", data=result_data)


# --- 流挂载（--mount-stream）：「创建新的地形数据」表单直复刻 ----------------
@dataclass
class StreamMountSpec:
    """站点地形挂载的表单值（选内置 OGC 流目录或 GeoData 目录条目）。

    与 TerrainSpec 是两条独立入口：TerrainSpec+--tif 写全局库两行（Files/GeoData）并
    可选挂到站点；StreamMountSpec 只写站点挂载三行，无 tif、无 vault、无投影联动。
    """
    site: str                        # 站点 Name 或 Sites.Id
    stream: str = ""                 # OgcStream.DisplayName（NASADEM30m）或 IdOgcData（oro:NASADEM）
    geodata: Optional[str] = None    # dbo.GeoData 的 Id/Title（Nature=地形；OGC 或已登记文件）
    case: Optional[str] = None       # 工况 Name 或 Cases.Id（站点多工况时必填）
    unit: int = UNIT_METER           # 金样唯一观测值=10000（LengthUnit.Meter=米），不开 CLI 旗
    file_order_index: int = 0
    use_rasterization: int = 0
    replace: bool = False            # 站点已有地形挂载时让位（快照回滚可还原）
    require_peer: bool = False       # 要求站点同时有粗糙度挂载（默认只告警）
    # 2026-11-16 多层叠加（厂商口径：实测在上 / 在线在下；见 TerrainSpec 同名字段注释）
    stack: bool = False              # 在既有地形挂载之外再挂一层（不删既有行）
    allow_duplicate_order: bool = False   # 允许与既有行 FileOrderIndex 相同（默认拒绝）

    def validate(self) -> list[mw.ImportIssue]:
        issues: list[mw.ImportIssue] = []
        if not str(self.site or "").strip():
            issues.append(mw.ImportIssue(mw.ImportCode.INPUT, "--site 不能为空"))
        has_stream = bool(str(self.stream or "").strip())
        has_geodata = bool(str(self.geodata or "").strip())
        if has_stream == has_geodata:
            issues.append(mw.ImportIssue(
                mw.ImportCode.INPUT,
                "地形来源必须二选一：--mount-stream（OGC 流名）或 --mount-geodata（GeoData 条目）"))
        if int(self.unit) != UNIT_METER:
            issues.append(mw.ImportIssue(
                mw.ImportCode.INPUT,
                f"地形挂载 Unit 本轮只支持 {UNIT_METER}（米，金样唯一观测值），收到 {self.unit}"))
        if int(self.use_rasterization) not in (0, 1):
            issues.append(mw.ImportIssue(mw.ImportCode.INPUT, "UseRasterization 只能是 0/1"))
        if int(self.file_order_index) < 0:
            issues.append(mw.ImportIssue(mw.ImportCode.INPUT,
                                         "FileOrderIndex 必须 >= 0（金样全为 0）"))
        if self.replace and self.stack:
            issues.append(mw.ImportIssue(
                mw.ImportCode.INPUT,
                "--replace（删旧挂新）与 --stack（在既有行之外叠加一层）互斥，请二选一"))
        return issues


@dataclass
class StreamMountPlan:
    spec: StreamMountSpec
    env_id: str
    ds_id: str
    site_id: str
    site_name: str
    case_id: str
    case_name: str
    ogc_stream_id: str
    ogc_idogc: str
    ogc_display_name: str
    source_kind: str = "ogc"          # ogc | file
    geodata_id: str = ""
    geodata_title: str = ""
    data_file_id: str = ""
    data_file_display_name: str = ""
    data_file_discriminator: str = ""
    retired: list[dict[str, Any]] = field(default_factory=list)   # --replace 让位的旧三行快照
    sql: str = ""
    rollback_sql: str = ""

    def to_dict(self) -> dict:
        return {
            "environment_data_id": self.env_id,
            "data_source_id": self.ds_id,
            "site_id": self.site_id, "site_name": self.site_name,
            "case_id": self.case_id, "case_name": self.case_name,
            "source_kind": self.source_kind,
            "geodata_id": self.geodata_id,
            "geodata_title": self.geodata_title,
            "ogc_stream_id": self.ogc_stream_id,
            "ogc_idogc": self.ogc_idogc, "ogc_display_name": self.ogc_display_name,
            "data_file_id": self.data_file_id,
            "data_file": self.data_file_display_name,
            "data_file_discriminator": self.data_file_discriminator,
            "form_values": {
                "Unit": int(self.spec.unit),                 # 10000 = 米
                "FileOrderIndex": int(self.spec.file_order_index),
                "UseRasterization": int(self.spec.use_rasterization),
            },
            "replaced": list(self.retired),
            "stack": bool(self.spec.stack),
            "allow_duplicate_order": bool(self.spec.allow_duplicate_order),
            "verification_status": "db_verified_gui_pending",
        }


def resolve_ogc_stream(db: str, text: str) -> mw.ImportResult:
    """把 --mount-stream 的名字解析到 dbo.OgcStream 的**地形**（orography）流行。

    三种写法都吃：`NASADEM30m`（GUI 显示名）、`oro:NASADEM`（库内 IdOgcData）、`NASADEM`。
    fail-closed：命中粗糙度流（`MTDOGCStreamRoughness`，8 条）不属本入口——那是
    mup_roughness_import 的地盘，挂错类目会让站点出现两条同名不同域的挂载，故直接拒。
    """
    want = str(text or "").strip()
    if not want:
        return mw.ImportResult(False, mw.ImportCode.INPUT, "流名不能为空")
    try:
        streams = _rows(db, "SELECT Id, ISNULL(IdOgcData,''), ISNULL(DisplayName,'') "
                            "FROM dbo.OgcStream WHERE Discriminator="
                            + _lit(DISC_OGC_OROGRAPHY) + " ORDER BY DisplayName;")
    except Exception as exc:
        return mw.ImportResult(False, mw.ImportCode.DB_GUARD,
                               f"无法读取 {db}.dbo.OgcStream: {exc}")
    if not streams:
        return mw.ImportResult(
            False, mw.ImportCode.PRECONDITION,
            f"{db} 里没有 {DISC_OGC_OROGRAPHY} 流行（官方 Geoserver 地形目录未初始化）")

    def _match(rows: list[list[str]]) -> list[list[str]]:
        """IdOgcData 三种写法（带前缀/不带前缀/原样）+ DisplayName 全等，大小写无关。

        顺带让别的类目后缀（如 rough:WC10_2021）也能命中对应目录行，这样「名字存在但属
        粗糙度域」能被识别并明确指路，而不是含糊地报「库内没有此流」。
        """
        low = want.lower()
        keys = {low, STREAM_SOURCE_PREFIX + low}
        if low.startswith(STREAM_SOURCE_PREFIX):
            keys.add(low[len(STREAM_SOURCE_PREFIX):])
        hit = [x for x in rows if len(x) >= 2 and x[1].strip().lower() in keys]
        if not hit:
            hit = [x for x in rows if len(x) >= 3 and x[2].strip().lower() == low]
        return hit

    exact = _match(streams)
    if len(exact) > 1:
        return mw.ImportResult(False, mw.ImportCode.INPUT,
                               f"流名 {want} 在地形目录里命中多行，请写全：{[r[1] for r in exact]}")
    if not exact:
        try:
            rough = _rows(db, "SELECT Id, ISNULL(IdOgcData,''), ISNULL(DisplayName,'') "
                               "FROM dbo.OgcStream WHERE Discriminator="
                               + _lit(DISC_OGC_ROUGHNESS) + " ORDER BY DisplayName;")
        except Exception as exc:
            return mw.ImportResult(False, mw.ImportCode.DB_GUARD,
                                   f"无法读取 {db}.dbo.OgcStream(粗糙度): {exc}")
        if _match(rough):
            return mw.ImportResult(
                False, mw.ImportCode.INPUT,
                f"流 {want} 属于粗糙度域（{DISC_OGC_ROUGHNESS}），不属地形挂载入口；"
                f"请改用 mup_roughness_import.py --source {want}；地形可用："
                + ", ".join(sorted(r[2] if len(r) > 2 else r[0] for r in streams)))
        return mw.ImportResult(
            False, mw.ImportCode.PRECONDITION,
            f"库内没有地形流 {want}；可用：" + ", ".join(sorted(r[1] for r in streams if len(r) >= 2)))
    row = exact[0]
    return mw.ImportResult(True, mw.ImportCode.OK, "地形流目录已解析", data={
        "ogc_stream_id": row[0], "idogc": row[1],
        "display_name": row[2] if len(row) > 2 else ""})


def build_stream_mount_plan(spec: StreamMountSpec, db: str) -> mw.ImportResult:
    """出 SQL 前的全部取证与闸门（不写库）。"""
    issues = spec.validate()
    if issues:
        return mw.ImportResult(False, mw.ImportCode.INPUT, "输入不合法", issues=issues)

    try:
        # 站点名是用户可输中文文本 → Name 分支走 _sql_text；Id 分支只对 ASCII 选择器
        # 保留（非 ASCII 的 N'...' 会被 GBK stdin 通道改写甚至吞引号炸批次，实测
        # Msg 105；这是 excel 链 terrain 步退出码 7 的根因修复点）。
        sites = _rows(db, "SELECT Id, Name FROM dbo.Sites WHERE " +
                      mw._sql_name_or_id("Name", "Id", spec.site) + ";")
    except Exception as exc:
        return mw.ImportResult(False, mw.ImportCode.DB_GUARD, f"无法读取 {db}.dbo.Sites: {exc}")
    if not sites:
        return mw.ImportResult(False, mw.ImportCode.PRECONDITION,
                               f"站点不存在：{spec.site}")
    if len(sites) > 1:
        return mw.ImportResult(False, mw.ImportCode.INPUT,
                               f"站点名 {spec.site} 命中 {len(sites)} 行，请改用站点 Id")
    site_id, site_name = sites[0][0], sites[0][1] if len(sites[0]) > 1 else ""

    case_row, cerr = _pick_case(db, site_id, spec.case, site_label=site_name)
    if cerr:
        return cerr
    case_id, case_name = case_row[0], case_row[1] if len(case_row) > 1 else ""

    source_kind = "ogc"
    ogc = {"ogc_stream_id": "", "idogc": "", "display_name": ""}
    entry = None
    data_file_id = data_file_display_name = data_file_discriminator = ""
    if spec.geodata:
        try:
            entry = mel.resolve_entry(db, spec.geodata, mel.NATURE_TERRAIN)
        except mel.LibraryError as exc:
            return mw.ImportResult(False, exc.code, exc.message)
        if entry.kind == "file":
            source_kind = "file"
            data_file_id = entry.file_id
            data_file_display_name = entry.file_name or entry.title
            data_file_discriminator = "MTDFileOrography"
        else:
            ogc = {"ogc_stream_id": entry.ogc_stream_id,
                   "idogc": entry.idogc,
                   "display_name": entry.ogc_display_name or entry.title}
    else:
        resolved = resolve_ogc_stream(db, spec.stream)
        if not resolved.ok:
            return resolved
        ogc = resolved.data

    # 冲突闸门：站点已有地形挂载行 → 拒（对齐 mup_roughness_import 的口径）；
    # --replace 才对旧行让位（删旧挂新），--stack 则在既有行之外**再挂一层**（不删旧行）。
    try:
        existing = _rows(db, "SELECT Id FROM dbo.EnvironmentData WHERE Parent_Id=" + _lit(site_id) +
                         " AND Discriminator=" + _lit(DISC_ENV_OROGRAPHY) + ";")
    except Exception as exc:
        return mw.ImportResult(False, mw.ImportCode.DB_GUARD, f"无法读取 dbo.EnvironmentData: {exc}")
    retired: list[dict[str, Any]] = []
    if existing and not spec.replace and not spec.stack:
        return mw.ImportResult(
            False, mw.ImportCode.CONFLICT,
            f"站点 {site_name} 已有 {len(existing)} 行地形挂载"
            f"（EnvironmentData={existing[0][0]}）；换源请加 --replace，"
            "如需在既有挂载之外叠加一层（实测在上 / 在线在下）请加 --stack",
            data={"existing": [r[0] for r in existing]})
    if existing and spec.stack:
        # 叠加：既有行只读参与 FileOrderIndex 冲突判定，一律不进 retired（不删任何行）
        used_orders, oerr = _existing_env_orders(db, site_id)
        if oerr:
            return oerr
        conflict = _check_order_available(used_orders, spec.file_order_index,
                                          spec.allow_duplicate_order, site_name)
        if conflict:
            return conflict
    if existing and spec.replace:
        for row in existing:
            snap, serr = _snapshot_env_row(db, row[0])
            if serr:
                return serr
            try:
                ds = _rows(db, "SELECT Id, Discriminator, ISNULL(File_Id,''), "
                                "ISNULL(TopographyStream_Id,'') "
                                "FROM dbo.DataSource WHERE EnvironmentData_Id=" + _lit(row[0]) +
                                " ORDER BY Id;")
                mounts = _rows(db, "SELECT CaseId FROM dbo.Case_EnvironmentDatas "
                                    "WHERE EnvironmentDataId=" + _lit(row[0]) + ";")
            except Exception as exc:
                return mw.ImportResult(False, mw.ImportCode.DB_GUARD,
                                        f"无法快照旧挂载子行: {exc}")
            if not ds:
                # 0 条 DataSource 是异常形态：删 ENV 可能触发 FK，且回滚无从还原子行。
                # 不猜、不补行，交人工检查。
                return mw.ImportResult(
                    False, mw.ImportCode.INPUT,
                    f"旧地形挂载行 {row[0]} 没有 DataSource 子行，无法安全执行 --replace"
                    "（不猜测缺失子行；请人工检查该 EnvironmentData 后重试）")
            data_sources = [
                {
                    "id": r[0],
                    "discriminator": r[1] if len(r) > 1 else "",
                    "file_id": r[2] if len(r) > 2 else "",
                    "stream_id": r[3] if len(r) > 3 else "",
                }
                for r in ds
            ]
            retired.append({
                "environment_data_id": row[0],
                "data_sources": data_sources,
                # 兼容字段：只描述第一条子行；删除/回滚一律走 data_sources。
                "data_source_id": data_sources[0]["id"],
                "data_source_discriminator": data_sources[0]["discriminator"],
                "data_source_file_id": data_sources[0]["file_id"],
                "ogc_stream_id": data_sources[0]["stream_id"],
                "cases": [m[0] for m in mounts],
                "env_columns": snap["columns"],
                "env_literals": snap["literals"],
            })

    env_id, ds_id = str(uuid.uuid4()), str(uuid.uuid4())
    stmts: list[str] = []
    roll: list[str] = []

    for old in retired:                      # --replace：先摘旧三行（子→父）
        for cid in old["cases"]:
            stmts.append("DELETE FROM dbo.Case_EnvironmentDatas WHERE CaseId=" + _lit(cid) +
                         " AND EnvironmentDataId=" + _lit(old["environment_data_id"]) + ";")
        for ds in old["data_sources"]:
            stmts.append("DELETE FROM dbo.DataSource WHERE Id=" + _lit(ds["id"]) + ";")
        stmts.append("DELETE FROM dbo.EnvironmentData WHERE Id="
                     + _lit(old["environment_data_id"]) + ";")

    stmts.append(_env_skeleton_insert(env_id, site_id, int(spec.unit),
                                      int(spec.file_order_index), int(spec.use_rasterization)))
    if source_kind == "file":
        stmts.append(
            "INSERT INTO dbo.DataSource (Id,Discriminator,File_Id,TopographyStream_Id,"
            "EnvironmentData_Id) VALUES ("
            f"{_lit(ds_id)},{_lit(DISC_DS_FILE)},{_lit(data_file_id)},NULL,{_lit(env_id)});")
    else:
        stmts.append(
            "INSERT INTO dbo.DataSource (Id,Discriminator,File_Id,TopographyStream_Id,"
            "EnvironmentData_Id) VALUES ("
            f"{_lit(ds_id)},{_lit(DISC_DS_OGC)},NULL,{_lit(ogc['ogc_stream_id'])},{_lit(env_id)});")
    stmts.append(
        "INSERT INTO dbo.Case_EnvironmentDatas (CaseId,EnvironmentDataId) VALUES ("
        f"{_lit(case_id)},{_lit(env_id)});")

    # 回滚逆序：连接行 -> DataSource -> EnvironmentData，再把让位行按依赖序还原
    roll.append("DELETE FROM dbo.Case_EnvironmentDatas WHERE CaseId=" + _lit(case_id) +
                " AND EnvironmentDataId=" + _lit(env_id) + ";")
    roll.append("DELETE FROM dbo.DataSource WHERE Id=" + _lit(ds_id) + ";")
    roll.append("DELETE FROM dbo.EnvironmentData WHERE Id=" + _lit(env_id) + ";")
    for old in reversed(retired):
        if old.get("env_columns") and old.get("env_literals"):
            roll.append("INSERT INTO dbo.EnvironmentData (" + ",".join(old["env_columns"]) +
                        ") VALUES (" + ",".join(old["env_literals"]) + ");")
        for ds in reversed(old["data_sources"]):
            roll.append(
                "INSERT INTO dbo.DataSource (Id,Discriminator,File_Id,TopographyStream_Id,"
                "EnvironmentData_Id) VALUES (" + _lit(ds["id"]) + "," +
                _lit(ds["discriminator"] or DISC_DS_OGC) + "," +
                (_lit(ds["file_id"]) if ds["file_id"] else "NULL") +
                "," + (_lit(ds["stream_id"]) if ds["stream_id"] else "NULL") +
                "," + _lit(old["environment_data_id"]) + ");")
        for cid in old["cases"]:
            roll.append("INSERT INTO dbo.Case_EnvironmentDatas (CaseId,EnvironmentDataId) VALUES ("
                        + _lit(cid) + "," + _lit(old["environment_data_id"]) + ");")

    plan_sql = ("SET NOCOUNT ON; SET XACT_ABORT ON; BEGIN TRANSACTION;\n"
                + "\n".join(stmts) + "\nCOMMIT;\n")
    rollback_sql = ("SET NOCOUNT ON; SET XACT_ABORT ON; BEGIN TRANSACTION;\n"
                    + "\n".join(roll) + "\nCOMMIT;\n")
    plan = StreamMountPlan(
        spec=spec, env_id=env_id, ds_id=ds_id, site_id=site_id, site_name=site_name,
        case_id=case_id, case_name=case_name,
        ogc_stream_id=ogc.get("ogc_stream_id", ""),
        ogc_idogc=ogc.get("idogc", ""),
        ogc_display_name=ogc.get("display_name", ""),
        source_kind=source_kind,
        geodata_id=entry.id if entry else "",
        geodata_title=entry.title if entry else "",
        data_file_id=data_file_id,
        data_file_display_name=data_file_display_name,
        data_file_discriminator=data_file_discriminator,
        retired=retired, sql=plan_sql, rollback_sql=rollback_sql)
    return mw.ImportResult(True, mw.ImportCode.OK, "地形挂载计划已生成（3 行）",
                           data={"plan": plan.to_dict(), "plan_obj": plan})


def _verify_stream(db: str, plan: StreamMountPlan) -> mw.ImportResult:
    """写后逐列校验：三行都在且列值与金样口径一致、FK 无孤儿、与粗糙度挂载并列可数。"""
    checks: list[dict[str, Any]] = []
    warnings: list[str] = []
    try:
        env = _rows(db, "SELECT Unit, Discriminator, Parent_Id, FileOrderIndex, "
                        "ISNULL(CorrespondenceFile_Id,'NULL'), "
                        "ISNULL(CAST(Density AS varchar(10)),'NULL'), "
                        "ISNULL(CAST(ValueInformation AS varchar(10)),'NULL'), "
                        "ISNULL(CAST(ParentName AS varchar(50)),'NULL'), "
                        "ISNULL(CAST(AttributName AS varchar(50)),'NULL'), "
                        "XOffset, YOffset, ZOffset, UseRasterization, "
                        "ISNULL(DATALENGTH(Tags_SerializedValue),-1) "
                        "FROM dbo.EnvironmentData WHERE Id=" + _lit(plan.env_id) + ";")
        ds = _rows(db, "SELECT Discriminator, ISNULL(File_Id,'NULL'), "
                       "ISNULL(DataSource.TopographyStream_Id,'" + SQL_NULL_SENTINEL + "'), "
                       "EnvironmentData_Id FROM dbo.DataSource WHERE Id="
                       + _lit(plan.ds_id) + ";")
        ceds = _rows(db, "SELECT CaseId FROM dbo.Case_EnvironmentDatas WHERE EnvironmentDataId=" +
                     _lit(plan.env_id) + ";")
        orphans = _rows(db, "SELECT (SELECT COUNT(*) FROM dbo.DataSource d WHERE d.Id="
                            + _lit(plan.ds_id)
                            + " AND d.TopographyStream_Id IS NOT NULL AND NOT EXISTS "
                            "(SELECT 1 FROM dbo.OgcStream o WHERE o.Id=d.TopographyStream_Id)), "
                            "(SELECT COUNT(*) FROM dbo.DataSource d WHERE d.Id=" + _lit(plan.ds_id) +
                            " AND d.File_Id IS NOT NULL AND NOT EXISTS "
                            "(SELECT 1 FROM dbo.Files f WHERE f.Id=d.File_Id)), "
                            "(SELECT COUNT(*) FROM dbo.DataSource d WHERE d.Id=" + _lit(plan.ds_id) +
                            " AND NOT EXISTS (SELECT 1 FROM dbo.EnvironmentData e WHERE "
                            "e.Id=d.EnvironmentData_Id)), "
                            "(SELECT COUNT(*) FROM dbo.EnvironmentData e WHERE e.Id="
                            + _lit(plan.env_id) +
                            " AND NOT EXISTS (SELECT 1 FROM dbo.Sites s WHERE s.Id=e.Parent_Id)), "
                            "(SELECT COUNT(*) FROM dbo.Case_EnvironmentDatas c WHERE "
                            "c.EnvironmentDataId=" + _lit(plan.env_id) +
                            " AND NOT EXISTS (SELECT 1 FROM dbo.Cases k WHERE k.Id=c.CaseId));")
        peer = _rows(db, "SELECT Discriminator, COUNT(*) FROM dbo.EnvironmentData WHERE Parent_Id="
                         + _lit(plan.site_id) + " AND Discriminator IN ("
                         + _lit(DISC_ENV_OROGRAPHY) + ","
                         + ",".join(_lit(d) for d in ROUGHNESS_ENV_DISCRIMINATORS) +
                         ") GROUP BY Discriminator;")
    except Exception as exc:
        return mw.ImportResult(False, mw.ImportCode.VERIFY, "写后校验读库失败: %s" % exc)

    ok = True

    def _mismatch(name: str, want: str, got: str) -> None:
        nonlocal ok
        if _num(got).lower() != _num(want).lower():
            ok = False
            checks.append({"mismatch": name, "want": want, "got": got})

    want_env = [
        ("Unit", str(int(plan.spec.unit))),
        ("Discriminator", DISC_ENV_OROGRAPHY),
        ("Parent_Id", plan.site_id),                 # 站点级（FK→Sites，CASCADE）
        ("FileOrderIndex", str(int(plan.spec.file_order_index))),
        ("CorrespondenceFile_Id", "NULL"),           # 地形行不填索引文件（粗糙度才用）
        ("Density", "NULL"),
        ("ValueInformation", "NULL"),
        ("ParentName", "NULL"),
        ("AttributName", "NULL"),
        ("XOffset", "0"), ("YOffset", "0"), ("ZOffset", "0"),
        ("UseRasterization", str(int(plan.spec.use_rasterization))),
        ("TagsLen", "0"),                            # 金样是空串 N''，不是 NULL（NULL 读成 -1）
    ]
    got_env = env[0] if env else []
    checks.append({"target": "EnvironmentData", "present": bool(env), "got": got_env,
                   "want": [w for _, w in want_env]})
    if not env or len(got_env) < len(want_env):
        ok = False
        checks.append({"mismatch": "EnvironmentData", "reason": "行缺失或列数不足",
                       "want_len": len(want_env), "got_len": len(got_env)})
    else:
        for idx, (name, want) in enumerate(want_env):
            _mismatch("EnvironmentData." + name, want, got_env[idx])

    if plan.source_kind == "file":
        # 文件型来源：Files 行 + MTDSiteEnvironmentFileDataSource，不写流行 Id
        want_ds = [DISC_DS_FILE, plan.data_file_id, SQL_NULL_SENTINEL, plan.env_id]
    else:
        want_ds = [DISC_DS_OGC, "NULL", plan.ogc_stream_id, plan.env_id]
    ds_names = ("Discriminator", "File_Id", "TopographyStream_Id", "EnvironmentData_Id")
    checks.append({"target": "DataSource", "got": ds[0] if ds else None, "want": want_ds})
    if not ds or len(ds[0]) < len(want_ds):
        ok = False
        checks.append({"mismatch": "DataSource", "reason": "行缺失或列数不足"})
    else:
        for idx, want in enumerate(want_ds):
            _mismatch("DataSource." + ds_names[idx], want, ds[0][idx])

    case_list = [c[0] for c in ceds]
    checks.append({"target": "Case_EnvironmentDatas", "got": case_list, "want_case": plan.case_id})
    if plan.case_id not in case_list:
        ok = False
        checks.append({"mismatch": "Case_EnvironmentDatas", "want": plan.case_id, "got": case_list})

    want_orph = ["0", "0", "0", "0", "0"]
    got_orph = [v.strip() for v in (orphans[0][:5] if orphans else [])]
    checks.append({"target": "FK_orphans", "got": got_orph, "want": want_orph})
    if got_orph != want_orph:
        ok = False
        checks.append({"mismatch": "FK_orphans", "want": want_orph, "got": got_orph})

    # 与粗糙度挂载并列（同站点两类兄弟行并存，互不覆盖）。
    # 地形行数 >= 1 即可：多层叠加（实测在上 / 在线在下）会让同站点出现 2+ 行
    # MTDSiteOrographyData，所以这里数的是「至少有一行地形」，不是「恰好一行」。
    # 粗糙度同理：两族判别值（基类 MTDSiteRoughnessData + 带对照表子类
    # MTDSiteRoughnessDataWithDatabase）合计 >= 1 行即算「站点挂了粗糙度」。
    # 旧判据只认 WithDatabase 且要求「恰好 1 行」：文件型基类行 → 假失败（--require-peer
    # 会把已写好的地形行自动回滚）；多层叠加的 2 行 → 同样假失败（2026-11-23 codebuddy P1-2）。
    got_peer = {x[0]: x[1] for x in peer}
    oro_rows = int(_num(got_peer.get(DISC_ENV_OROGRAPHY, "0")) or 0)
    rough_rows = sum(int(_num(got_peer.get(d, "0")) or 0)
                      for d in ROUGHNESS_ENV_DISCRIMINATORS)
    checks.append({"target": "peer_with_roughness", "got": got_peer,
                   "orography_rows": oro_rows, "roughness_rows": rough_rows})
    if oro_rows < 1:
        ok = False
        checks.append({"mismatch": "peer_with_roughness",
                       "want": {DISC_ENV_OROGRAPHY: ">=1"}, "got": got_peer})
    if rough_rows < 1:
        msg = ("站点 %s 没有粗糙度挂载行（%s 族计数=0）：地形行本身合法，"
               "但「地形/粗糙度」并列不成立"
               % (plan.site_name, "/".join(ROUGHNESS_ENV_DISCRIMINATORS)))
        if plan.spec.require_peer:
            ok = False
            checks.append({"mismatch": "peer_with_roughness", "want": ">=1", "got": got_peer,
                           "reason": "--require-peer"})
        else:
            warnings.append(msg + "（只告警；要 fail-closed 请加 --require-peer）")

    return mw.ImportResult(ok, mw.ImportCode.OK if ok else mw.ImportCode.VERIFY,
                           "地形挂载行落库校验通过" if ok else "地形挂载行落库校验未通过",
                           data={"checks": checks, "warnings": warnings})


def apply_stream_plan(db: str, plan: StreamMountPlan,
                      allow_prod: bool = False) -> mw.ImportResult:
    if allow_prod is None:      # 防御：不允许悄悄写生产
        return mw.ImportResult(False, mw.ImportCode.DB_GUARD, "内部错误：allow_prod 未显式给出")
    if mw.is_prod_db(db):
        if not allow_prod:
            return mw.ImportResult(False, mw.ImportCode.DB_GUARD,
                                   f"拒绝写生产库 {db}；请用副本库，或显式 --danger-write-prod")
    elif not apply_ok(db):
        return mw.ImportResult(False, mw.ImportCode.DB_GUARD, f"目标库不在允许列表: {db}")
    ok, out, err = mw._run_sql(db, plan.sql, timeout=180)
    if not ok:
        return mw.ImportResult(False, mw.ImportCode.DB_WRITE, "写入失败: " + (err or out),
                               data={"rollback_hint": "执行 rollback.sql"})
    verified = _verify_stream(db, plan)
    if not verified.ok:
        rb_ok, rb_out, rb_err = mw._run_sql(db, plan.rollback_sql, timeout=180)
        # P1-1：mount-stream/replace 的 rollback.sql 含还原旧三行的 INSERT；这里已经
        # 执行过就必须带 executed 标记，否则编排器会二次执行并因主键冲突中断整轮清理。
        db_rollback = {"executed": True, "ok": bool(rb_ok), "stdout": rb_out or "",
                       "stderr": rb_err or "", "skipped": ""}
        return mw.ImportResult(False, verified.code, verified.message, data={
            "checks": verified.data.get("checks"),
            "db_rollback": db_rollback,
            "auto_rollback": db_rollback,
        })
    return mw.ImportResult(True, mw.ImportCode.OK, "写入并校验通过", data={
        "verify": verified.data, "sql_output": out})


def run_stream_mount(spec: StreamMountSpec, db: str, apply: bool = False,
                     allow_prod: bool = False,
                     out_dir: Optional[Path] = None) -> mw.ImportResult:
    """站点地形挂载编排：闸门 → 计划 → 产物（plan/apply/rollback）→（可选）写库 + 逐列校验。

    零 Vault、零文件写入：来源要么是 Meteodyn Geoserver 的 OGC 流，要么是资料库里
    已登记的 GeoData 文件条目；两条路都只往库里挂三行，不在本地落数据文件。
    """
    if apply and mw.is_prod_db(db) and not allow_prod:
        return mw.ImportResult(False, mw.ImportCode.DB_GUARD,
                               f"拒绝写生产库 {db}；请用副本库，或显式 --danger-write-prod")
    if apply and not mw.is_prod_db(db) and not apply_ok(db):
        return mw.ImportResult(False, mw.ImportCode.DB_GUARD, f"目标库不在允许列表: {db}")

    planned = build_stream_mount_plan(spec, db)
    if not planned.ok:
        return planned
    plan: StreamMountPlan = planned.data["plan_obj"]

    work = Path(out_dir) if out_dir else Path(tempfile.gettempdir()) / "terrain_mount_out"
    work.mkdir(parents=True, exist_ok=True)
    payload = {
        "spec": dict(spec.__dict__),
        "db": db,
        "plan": plan.to_dict(),
        # 说明必须跟着来源走：OGC 流 vs 资料库里已登记的文件条目（见 NOTE_ZERO_VAULT_*）。
        "note": (NOTE_ZERO_VAULT_FILE if plan.source_kind == "file"
                 else NOTE_ZERO_VAULT_OGC),
    }
    (work / "plan.json").write_text(json.dumps(payload, ensure_ascii=False, indent=2,
                                              default=str), encoding="utf-8")
    (work / "apply.sql").write_text(plan.sql, encoding="utf-8")
    (work / "rollback.sql").write_text(plan.rollback_sql, encoding="utf-8")

    if not apply:
        return mw.ImportResult(True, mw.ImportCode.OK, "dry-run 完成（未写库）", data={
            "plan": plan.to_dict(), "out_dir": str(work)})

    applied = apply_stream_plan(db, plan, allow_prod=allow_prod)
    data = {"plan": plan.to_dict(), "out_dir": str(work), "rollback": str(work / "rollback.sql")}
    if not applied.ok:
        data.update(applied.data)
        return mw.ImportResult(False, applied.code, applied.message, data=data)
    data.update(applied.data)
    data["warnings"] = (applied.data.get("verify") or {}).get("warnings") or []
    return mw.ImportResult(True, mw.ImportCode.OK, applied.message, data=data)


# --- 写后校验（行数 + Hash 二进制等值 + 金样模板逐字段 + vault 文件 MD5）--------
_SITE_CHECK_LABELS = {
    "site_center_unchanged": "站点中心被改动",
    "site_projection": "站点投影与本次不符",
    "ds_file_mounted": "DataSource 未挂上该 File",
    "ogc_retired": "旧 OGC 挂载未退役",
    "env_skeleton_created": "地形骨架行不符（序号/判别列）",
    "ced_mount_created": "Case 挂载行缺失",
}


def _site_check_detail(bad: list) -> str:
    """把写后校验的失败项折成人读文案（内网 2026-11-30：笼统一句话无法定位）。

    保留内部键名（排障/日志对照），前面给中文解释；未知键原样列出，不吞。
    """
    return "；".join("{}（{}）".format(_SITE_CHECK_LABELS.get(k, k), k)
                    for k in bad)


def _verify(db: str, plan: WritePlan, vault_root: Path) -> mw.ImportResult:
    lit, hx = _lit, _sql_hex
    try:
        # 文本列（Path/DisplayName/Title/FileName）只在库内判等后回 0/1（site 面 _verify
        # 同口径）：读回的文本本身要走 sqlcmd 输出通道，CP936 下可能被二次改写，
        # 不足以当证据；hex 写对的中文经文本通道读回必然失配，误报 verify 失败。
        rows = mw._query_rows(
            db,
            "SELECT "
            f"(SELECT COUNT(*) FROM dbo.Files WHERE Id={lit(plan.file_id)}),"
            f"(SELECT COUNT(*) FROM dbo.GeoData WHERE Id={lit(plan.geodata_id)}),"
            f"(SELECT COUNT(*) FROM dbo.GeoData WHERE File_Id={lit(plan.file_id)} "
            f"AND Discriminator={lit(DISC_GEODATA_FILE)}),"
            f"ISNULL((SELECT DATALENGTH(Hash) FROM dbo.Files WHERE Id={lit(plan.file_id)}),0),"
            f"(SELECT CASE WHEN Hash={hx(plan.meta.md5)} THEN 1 ELSE 0 END "
            f"FROM dbo.Files WHERE Id={lit(plan.file_id)}),"
            f"ISNULL((SELECT Size FROM dbo.GeoData WHERE Id={lit(plan.geodata_id)}),0),"
            f"(SELECT COUNT(*) FROM dbo.Files WHERE Path={mw._sql_text(plan.vault_rel_path)}),"
            f"(SELECT {mw._sql_text_eq('Path', plan.vault_rel_path)} "
            f"FROM dbo.Files WHERE Id={lit(plan.file_id)}),"
            f"(SELECT {mw._sql_text_eq('DisplayName', plan.display_name)} "
            f"FROM dbo.Files WHERE Id={lit(plan.file_id)}),"
            f"(SELECT {mw._sql_text_eq('Title', plan.spec.terrain_name)} "
            f"FROM dbo.GeoData WHERE Id={lit(plan.geodata_id)}),"
            f"(SELECT {mw._sql_text_eq('FileName', plan.display_name)} "
            f"FROM dbo.GeoData WHERE Id={lit(plan.geodata_id)});")
        if not rows:
            return mw.ImportResult(False, mw.ImportCode.VERIFY, "写后校验无返回")
        expected = [1, 1, 1, 16, 1, int(plan.meta.size_bytes), 1, 1, 1, 1, 1]
        got = [int(v) for v in rows[0]]
        if got != expected:
            return mw.ImportResult(False, mw.ImportCode.VERIFY,
                                   f"写后校验不一致: got={got} expected={expected}")
        text_eq = got[7:11]   # [Path, DisplayName, Title, FileName] 库内判等结果
    except Exception as exc:
        return mw.ImportResult(False, mw.ImportCode.VERIFY, f"写后校验查询失败: {exc}")

    # 金样模板逐字段（Files 22 列的审计列全 NULL + GeoData 关键字段）
    try:
        # P0-5 同族收口：用户可输文本不得以裸列形式进 `|` 分列输出通道。Path/
        # DisplayName/Title/FileName/Description 都是未使用的裸文本列（判等证据已由
        # 第一条查询的 0/1 列给出），含 `|` 时会把读回行拆错位 → 金样逐字段校验全体
        # 偏移 → 误报 verify 失败（进而误回滚），故全部删除。
        frow = mw._query_rows(
            db,
            "SELECT RemoteStatus, Size, TimeStampStr, OfflineTimeStampStr, "
            "WktProjection, IsFromPostCFD, Discriminator, CustomLocation_Id, ParentFile_Id, "
            "OPTWTLInput_Id, ClimatologyTimeSeries_Id, LargeParkFile_Id, WindResourceMap_Id, "
            "ProjectDocument_Id, ClimatoMultiMesoAssociation_File_Id, "
            "ClimatoMultiMesoData_File_Id, Category_Id, IsEncrypted "
            f"FROM dbo.Files WHERE Id={lit(plan.file_id)};")
        grow = mw._query_rows(
            db,
            "SELECT FileExtension, Nature, Longitude, Latitude, Epsg, "
            "Discriminator, File_Id, OGCStream_Id, AccessLevel, FootprintJSON, "
            f"CreatorId, OwnerId FROM dbo.GeoData WHERE Id={lit(plan.geodata_id)};")
        checks = {}
        if frow:
            f = frow[0]
            # 文本列改用第一条查询的库内 0/1 判等结果（text_eq = [Path, DisplayName,
            # Title, FileName]），不过 sqlcmd 文本通道（理由见上方 text_eq 注释）。
            checks["files_path"] = text_eq[0] == 1
            checks["files_remote_status"] = int(f[0]) == 0
            checks["files_size"] = int(f[1]) == int(plan.meta.size_bytes)
            checks["files_display"] = text_eq[1] == 1
            checks["files_disc"] = f[6] == DISC_FILE_OROGRAPHY
            checks["files_audit_null"] = all(v == "NULL" for v in (f[2], f[3], f[4], f[5],
                                                                    f[7], f[8], f[9], f[10],
                                                                    f[11], f[12], f[13], f[14],
                                                                    f[15], f[16], f[17]))
        if grow:
            g = grow[0]
            checks["geodata_title"] = text_eq[2] == 1
            checks["geodata_filename"] = text_eq[3] == 1
            checks["geodata_ext_nature"] = int(g[0]) == FILE_EXTENSION_TIF and int(g[1]) == NATURE_OROGRAPHY
            checks["geodata_lonlat_zero"] = float(g[2]) == 0.0 and float(g[3]) == 0.0
            checks["geodata_epsg"] = int(g[4]) == plan.epsg
            checks["geodata_disc_fileid"] = g[5] == DISC_GEODATA_FILE and g[6] == plan.file_id
            checks["geodata_stream_null"] = g[7] == "NULL"
            checks["geodata_access"] = int(g[8]) == int(plan.spec.access_level)
            checks["geodata_footprint"] = g[9] == plan.footprint
            checks["geodata_owner"] = g[10] == plan.owner_id and g[11] == plan.owner_id
        bad = [k for k, v in checks.items() if not v]
        if not frow or not grow or bad:
            return mw.ImportResult(False, mw.ImportCode.VERIFY, "金样模板逐字段校验不一致",
                                   data={"failed": bad, "checks": checks})
    except Exception as exc:
        return mw.ImportResult(False, mw.ImportCode.VERIFY, f"金样模板校验失败: {exc}")

    # vault 文件字节校验（本地 stat/MD5 或 FTP SIZE + 可选字节对账）
    try:
        backend = (vault_root if hasattr(vault_root, "kind")
                   else mvw.build(vault_root, require_dir=False))
        backend.verify(plan.vault_rel_path, expect_size=plan.meta.size_bytes,
                       expect_md5=plan.meta.md5,
                       deep=mvw.verify_bytes_enabled())
    except mvw.VaultConfigError as exc:
        return mw.ImportResult(False, mw.ImportCode.VERIFY, str(exc))
    except mvw.VaultError as exc:
        return mw.ImportResult(False, mw.ImportCode.VERIFY,
                               f"vault 文件校验失败: {exc}")

    if plan.site is not None:
        m = plan.site
        try:
            srows = mw._query_rows(
                db, "SELECT CenterX, CenterY, Projection FROM dbo.Sites WHERE Id=" +
                lit(m.site_id) + ";")
            drows = mw._query_rows(
                db, "SELECT COUNT(*) FROM dbo.DataSource WHERE EnvironmentData_Id=" +
                lit(m.env_id) + f" AND Discriminator={lit(DISC_DS_FILE)} AND File_Id=" +
                lit(plan.file_id) + ";")
            orows = mw._query_rows(
                db, "SELECT COUNT(*) FROM dbo.DataSource WHERE EnvironmentData_Id=" +
                lit(m.env_id) + f" AND Discriminator={lit(DISC_DS_OGC)};")
            erows = crows2 = []
            if m.created_env:      # 首挂/叠加自建骨架：额外校验骨架行 + 工况连接行
                erows = mw._query_rows(
                    db, "SELECT Unit, Discriminator, Parent_Id, "
                        "ISNULL(CorrespondenceFile_Id,'NULL'), "
                        "ISNULL(CAST(ParentName AS varchar(50)),'NULL'), "
                        "ISNULL(FileOrderIndex,0) "
                        "FROM dbo.EnvironmentData WHERE Id=" + lit(m.env_id) + ";")
                crows2 = mw._query_rows(
                    db, "SELECT CaseId FROM dbo.Case_EnvironmentDatas WHERE EnvironmentDataId=" +
                    lit(m.env_id) + ";")
        except Exception as exc:
            return mw.ImportResult(False, mw.ImportCode.VERIFY, f"站点挂载校验失败: {exc}")
        site_checks = {
            # 挂载只写投影；中心必须与挂载前快照一致（未被本模块重定位）
            "site_center_unchanged": bool(srows)
                                     and _same_number(srows[0][0], m.center_old_x)
                                     and _same_number(srows[0][1], m.center_old_y),
            "site_projection": bool(srows) and srows[0][2] == m.projection_wkt,
            "ds_file_mounted": drows and int(drows[0][0]) == 1,
            "ogc_retired": orows and int(orows[0][0]) == 0,
        }
        if m.created_env:
            site_checks["env_skeleton_created"] = (
                len(erows) == 1 and len(erows[0]) >= 6
                and _num(erows[0][0]) == str(int(m.env_unit))
                and erows[0][1] == DISC_ENV_OROGRAPHY
                and erows[0][2] == m.site_id
                and erows[0][3] == "NULL" and erows[0][4] == "NULL"
                and _num(erows[0][5]) == str(int(m.env_file_order_index)))
            site_checks["ced_mount_created"] = m.mount_case_id in [r[0] for r in crows2]
        bad = [k for k, v in site_checks.items() if not v]
        if bad:
            return mw.ImportResult(False, mw.ImportCode.VERIFY,
                                   "站点挂载校验不一致：" + _site_check_detail(bad),
                                   data={"failed": bad, "checks": site_checks})
        return mw.ImportResult(True, mw.ImportCode.OK, "写后校验通过（含站点挂载）",
                               data={"counts": expected, "site": site_checks})
    return mw.ImportResult(True, mw.ImportCode.OK, "写后校验通过", data={"counts": expected})


def _apply_adopt_plan(db: str, plan: WritePlan, vault_root: Path) -> mw.ImportResult:
    """收养模式落库：只登记 Files + GeoData 两行（原文件原地不动）。

    与 --tif 的关键差别（这三点是本模式的全部安全承诺）：
    1. 不复制：源文件本来就在 vault 内，copyfile 一次都不调用；
    2. 不写文件 journal：没有「我写的文件」可撤销，也就没有误删别人文件的可能；
    3. 失败不删原文件：写库失败只报错，写后校验失败只回滚库行
       （plan.rollback_sql 只有两条 DELETE），原文件字节不变。
    """
    ok, out, err = mw._run_sql(db, plan.sql)
    if not ok:
        msg = "写库失败: %s" % (err or out)
        data = {"file_journal": {"ok": True, "skipped": "收养模式不写文件 journal"}}
        return mw.ImportResult(False, mw.ImportCode.DB_WRITE, msg, data=data)
    verified = _verify(db, plan, vault_root)
    if verified.ok:
        return verified
    # 写后校验失败：只撤库行，不碰原文件。
    db_rollback = mw._rollback_db(db, plan.rollback_sql)
    data = dict(verified.data or {})
    data["db_rollback"] = db_rollback
    data["auto_rollback"] = db_rollback
    data["file_journal"] = {"ok": True, "skipped": "收养模式不删原文件"}
    failures = []
    if not db_rollback.get("ok"):
        detail = db_rollback.get("stderr") or db_rollback.get("stdout") or "未知错误"
        failures.append("DB 回滚失败: %s" % detail)
    message = verified.message
    if failures:
        message = "%s；%s" % (message, "；".join(failures))
    return mw.ImportResult(False, verified.code, message, data=data,
                           issues=verified.issues)


def apply_plan(db: str, plan: WritePlan, vault_root=None,
               allow_prod: bool = False, file_journal=None,
               vault_backend=None, on_existing: str = "fail") -> mw.ImportResult:
    """落库 + vault 文件写入。

    on_existing：vault 目标文件已存在时的处置（运行前预检的决策结果）
      · fail（缺省）—— 拒绝，什么都不写；
      · skip —— **不上传**，沿用既有文件；要求既有文件与本次源文件在写后
        校验同口径下一致（大小 + 本地/深校验时的 MD5），否则拒绝（不能把
        另一份同名文件当成这次的地形）；
      · replace —— journaled 覆盖（本地备份旧字节 / FTP 先下载旧字节留底），
        撤销时恢复原文件；没有 journal 一律拒绝（否则会毁掉既有字节）。
    """
    if mw.is_prod_db(db) and not allow_prod:
        return mw.ImportResult(False, mw.ImportCode.DB_GUARD,
                               f"拒绝写生产库 {db}；请用副本库，或显式 --danger-write-prod")
    if not mw.is_prod_db(db) and not apply_ok(db):
        return mw.ImportResult(False, mw.ImportCode.DB_GUARD, f"目标库不在允许列表: {db}")
    try:
        on_existing = _normalize_on_existing(on_existing)
    except ValueError as exc:
        return mw.ImportResult(False, mw.ImportCode.INPUT, str(exc))
    backend = vault_backend
    own_backend = False
    if backend is None:
        try:
            backend = (vault_root if hasattr(vault_root, "kind")
                       else mvw.build(vault_root, require_dir=True))
        except mvw.VaultConfigError as exc:
            return mw.ImportResult(False, mw.ImportCode.DB_GUARD, str(exc))
        own_backend = True
    try:
        if plan.adopt:
            # 收养模式：源文件已在 vault 内，一个字节都不写 vault（不复制/不删）。
            # FTP vault 没有本机文件可「收养」，fail-closed。
            if backend.kind != mvw.KIND_LOCAL:
                return mw.ImportResult(
                    False, mw.ImportCode.DB_GUARD,
                    "收养模式需要本地 vault（文件必须在本机 --vault-root 内）；"
                    "FTP vault 的文件不走收养")
            return _apply_adopt_plan(db, plan, backend)
        skip_upload = False
        reuse_same_bytes = False
        # 第一处 FTP/vault 交互：连接/认证失败必须结构化收口。裸 VaultError 逃出
        # 这个 try（只有 finally）会让进程带 traceback 退出，编排器只看到空 stdout。
        probed = mvw.probe_exists(backend, plan.vault_rel_path)
        if probed["error"] is not None:
            return mw.ImportResult(
                False, mw.ImportCode.DB_WRITE,
                "Vault 检查失败（{}）：{}".format(
                    probed["uri"] or plan.vault_rel_path, probed["error"]),
                data={"vault": {"kind": backend.kind, "error": probed["error"]}})
        if plan.reused and on_existing == "skip" and not probed["exists"]:
            # 库内已有登记却找不到 vault 文件：skip 的语义是「沿用既有字节」，
            # 没有字节可沿用就必须停，不能把「跳过」偷换成「帮你上传」。
            return mw.ImportResult(
                False, mw.ImportCode.CONFLICT,
                "库内已有同名地形登记，但 vault 里没有对应文件（{}）："
                "skip 无从沿用；请改选「覆盖」（用本次 tif 写入）后重跑".format(
                    backend.uri_for(plan.vault_rel_path)))
        if probed["exists"]:
            if on_existing == "fail":
                return mw.ImportResult(
                    False, mw.ImportCode.CONFLICT,
                    f"vault 目标文件已存在: {backend.uri_for(plan.vault_rel_path)}")
            if on_existing == "skip":
                try:
                    # 沿用既有**登记**（plan.reused）与「vault 有同名孤儿文件、
                    # 库内没有登记」是两种语义，核对强度也不同：
                    #   · plan.reused：build_plan 的 existing_registration 已按
                    #     Files.Hash == 本次源 MD5 + Size 双重确认过同一条登记
                    #     （skip_ok），随后 adopt 只是把同一个 Hash/Size 写回既有行。
                    #     这里再下载整份 vault 文件重算 MD5（内网 531MB 高程图
                    #     ≈30–50s）只是在查「远端字节有没有被带外改过」；
                    #     改为只核对远端 SIZE，并在结果里如实记 size-only。
                    #   · 无库内登记（plan.reused=False）：本次要**新写**
                    #     Files.Hash，必须字节级核对，否则会把「同名另一份 tif」
                    #     的哈希写歪；FTP 的深校验要下载一次旧文件，这条代价保留。
                    reuse_same_bytes = plan.reused and plan.existing_skip_ok
                    backend.verify(plan.vault_rel_path,
                                   expect_size=plan.meta.size_bytes,
                                   expect_md5=plan.meta.md5,
                                   deep=not reuse_same_bytes)
                except mvw.VaultError as exc:
                    return mw.ImportResult(
                        False, mw.ImportCode.CONFLICT,
                        "不能跳过上传：既有 vault 文件与本次地形源文件不一致"
                        f"（{backend.uri_for(plan.vault_rel_path)}）：{exc}；"
                        "请改选「覆盖」或取消本次写入")
                skip_upload = True
        try:
            journal = mup_file_journal.as_journal(file_journal)
        except mup_file_journal.FileJournalError as exc:
            return mw.ImportResult(False, mw.ImportCode.DB_GUARD,
                                   f"文件 journal 不可用: {exc}")
        if on_existing == "replace" and not skip_upload and journal is None:
            return mw.ImportResult(
                False, mw.ImportCode.DB_GUARD,
                "覆盖既有 vault 文件需要文件 journal（本地备份旧字节 / FTP 下载旧字节"
                "留底）；本次没有可用 journal，拒绝覆盖。请在编排器里启用文件 journal，"
                "或改选「跳过上传」")
        if skip_upload:
            file_note = {"ok": True, "skipped": "跳过上传：沿用既有 vault 文件",
                         "path": backend.uri_for(plan.vault_rel_path)}
        else:
            try:
                # P0-3：复制/上传之前先落记录。on_existing=replace 时目标可能已
                # 存在，journal 会先备份旧字节（本地）或先下载留底（FTP）。
                mvw.journaled_write_file(
                    backend, plan.vault_rel_path, plan.meta.path, journal=journal,
                    owner="terrain")
            except (mvw.VaultError, mup_file_journal.FileJournalError, OSError) as exc:
                cleanup = _rollback_file_journal(journal)
                return mw.ImportResult(False, mw.ImportCode.DB_WRITE,
                                       f"Vault 写入失败: {exc}",
                                       data={"file_journal": cleanup})
            file_note = None
        ok, out, err = mw._run_sql(db, plan.sql)
        if not ok:
            if skip_upload:
                cleanup = {"ok": True, "skipped": "跳过上传：保留既有 vault 文件"}
            elif journal is not None:
                cleanup = _rollback_file_journal(journal)
            else:
                cleanup = _delete_vault_file(backend, plan.vault_rel_path)
            return mw.ImportResult(False, mw.ImportCode.DB_WRITE, f"写库失败: {err or out}",
                                   data={"file_journal": cleanup})
        verified = _verify(db, plan, backend)
        if not verified.ok:
            # P0-1：写后校验失败 → 先撤库，再撤文件；两者结果都进 payload。
            db_rollback = mw._rollback_db(db, plan.rollback_sql)
            if skip_upload:
                cleanup = {"ok": True, "skipped": "跳过上传：保留既有 vault 文件"}
            elif journal is None:
                cleanup = _delete_vault_file(backend, plan.vault_rel_path)
            else:
                cleanup = _rollback_file_journal(journal)
            data = dict(verified.data or {})
            data["db_rollback"] = db_rollback
            data["file_journal"] = cleanup
            data["auto_rollback"] = db_rollback
            if skip_upload:
                data["upload_skipped"] = True
            failures = []
            if not db_rollback["ok"]:
                failures.append("DB 回滚失败: %s" % (
                    db_rollback.get("stderr") or db_rollback.get("stdout")
                    or db_rollback.get("skipped") or "未知错误"))
            if not cleanup.get("ok"):
                failures.append("文件回滚未完成: %s" % (
                    cleanup.get("error") or cleanup.get("conflicts")
                    or cleanup.get("failed") or "未知错误"))
            message = verified.message
            if failures:
                message = "%s；%s" % (message, "；".join(failures))
            return mw.ImportResult(False, verified.code, message, data=data,
                                   issues=verified.issues)
        if skip_upload:
            reuse_note = ("；沿用既有登记：库内 Hash 已与本次源文件一致，"
                          "远端只核对 SIZE（未重算 MD5）") if reuse_same_bytes else ""
            return mw.ImportResult(
                True, verified.code,
                "写入并校验通过（vault 文件已存在，按预检选择跳过上传）" + reuse_note,
                data={**(verified.data or {}), "file_journal": file_note,
                      "upload_skipped": True,
                      "vault_recheck": "size" if reuse_same_bytes else "md5"})
        return verified
    finally:
        if own_backend and backend is not None:
            backend.close()


def _delete_vault_file(backend, rel) -> dict:
    """没有 journal 时的文件撤销面：按后端删除，失败如实报告。"""
    try:
        backend.delete(rel)
        return {"ok": True, "removed": [backend.uri_for(rel)]}
    except mvw.VaultError as exc:
        return {"ok": False,
                "failed": [{"path": backend.uri_for(rel), "detail": str(exc)}]}


def _rollback_file_journal(journal) -> dict:
    """撤销 journal；失败只报告、不吞（保留 ownership）。"""
    if journal is None:
        return {"ok": True, "skipped": "未启用文件 journal"}
    try:
        return journal.rollback()
    except (mup_file_journal.FileJournalError, OSError) as exc:
        return {"ok": False, "error": "文件 journal 回滚失败: %s" % exc}


def apply_ok(db: str) -> bool:
    """写库白名单（复用气象接口口径）：*_verify / *_test / *_sandbox。"""
    return mw.apply_ok(db)


ON_EXISTING_CHOICES = ("fail", "skip", "replace")


def _normalize_on_existing(value) -> str:
    text = str(value or "fail").strip().lower()
    if text not in ON_EXISTING_CHOICES:
        raise ValueError("--on-existing 只能是 %s（收到 %r）"
                         % ("/".join(ON_EXISTING_CHOICES), value))
    return text


def copy_vault_rel(tif_path) -> str:
    """复制模式的目标相对路径（vault 文件落点的唯一口径）。"""
    return f"{OROGRAPHY_REL}\\{Path(tif_path).name}"


def probe_copy_target(db: str, tif_path, terrain_name: Optional[str],
                      backend) -> dict:
    """运行前预检：vault 是否已有同名文件 + 库内同名/同路径冲突。

    只读：不解析 tif、不写库、不碰 vault。返回值由调用方（全链预检）原样
    呈现给用户；``skip_ok`` 为真只代表**大小**一致，内容核对仍由 apply 时的
    写后校验同口径（本地/深校验含 MD5）执行。
    """
    src = Path(tif_path)
    rel = copy_vault_rel(src)
    probe = mvw.probe_file(backend, rel, src)
    name = str(terrain_name or "").strip() or src.stem
    issues = _same_name_conflicts(db, TerrainSpec(terrain_name=name), src.name, rel=rel)
    probe["kind"] = "terrain"
    probe["title"] = name
    probe["checked"] = True
    probe["db_conflicts"] = [i.message for i in issues
                             if i.code == mw.ImportCode.CONFLICT]
    probe["db_check_error"] = [i.message for i in issues
                               if i.code == mw.ImportCode.DB_GUARD]
    probe["skip_ok"] = bool(probe.get("exists") and probe.get("size_matches"))
    if probe["db_conflicts"]:
        # 库内同名登记事实：能不能沿用、原归属是谁——预检/对话框据此给选择，
        # 不再把「库内有同名行」一律当成只能人工清理的死结。
        facts = existing_registration(db, name, rel, int(probe.get("source_size") or 0))
        for key in ("exists", "duplicate", "file_id", "geodata_id", "file_size",
                    "geodata_size", "epsg", "owner_id", "owner_login",
                    "access_level", "linked_ok", "skip_ok", "reason"):
            probe["existing_" + key] = facts.get(key)
        probe["reuse_ok"] = bool(facts.get("skip_ok"))
        probe["reuse_reason"] = facts.get("reason") or ""
        if facts.get("reason") and not facts.get("skip_ok"):
            probe["db_conflicts"] = list(probe["db_conflicts"]) + [
                "既有登记不能直接沿用：" + str(facts.get("reason"))]
    return probe


# --- 编排 --------------------------------------------------------------------
def run(spec: TerrainSpec, tif_path: Path, db: str, apply: bool = False,
        allow_prod: bool = False, out_dir: Optional[Path] = None,
        vault_root: Optional[Path] = None, site: Optional[str] = None,
        footprint_override: Optional[str] = None, wkt_file: Optional[Path] = None,
        allow_projection_overwrite: bool = False,
        target_epsg: int = DEFAULT_TARGET_EPSG,
        mount_site: bool = False,
        case_selector: Optional[str] = None,
        file_journal=None,
        adopt: bool = False,
        on_existing: str = "fail") -> mw.ImportResult:
    """地形落库主流程（复制模式 / 收养模式）。

    adopt=True 时（--adopt-vault-file）：tif_path 指向**已在 vault 内**的源文件，
    本流程只登记 Files + GeoData 两行——不复制、不写文件 journal、失败不删原文件。
    on_existing：vault 目标同名文件的处置（fail/skip/replace，语义见 apply_plan）。
    """
    try:
        on_existing = _normalize_on_existing(on_existing)
    except ValueError as exc:
        return mw.ImportResult(False, mw.ImportCode.INPUT, str(exc))
    # 生产库判定一律走 mw.is_prod_db（大小写归一）：SQL Server 库名不分大小写，
    # 直接比常量集合会让 muplocaldb 这类变体旁路门禁（P1，与粗糙度写者同口径）。
    if apply and mw.is_prod_db(db) and not allow_prod:
        return mw.ImportResult(False, mw.ImportCode.DB_GUARD,
                               f"拒绝写生产库 {db}；请用副本库，或显式 --danger-write-prod")
    if apply and not mw.is_prod_db(db) and not apply_ok(db):
        return mw.ImportResult(False, mw.ImportCode.DB_GUARD, f"目标库不在允许列表: {db}")

    issues = spec.validate()
    if issues:
        return mw.ImportResult(False, mw.ImportCode.INPUT, "输入不合法", issues=issues)

    parsed = parse_geotiff(Path(tif_path))
    if not parsed.ok:
        return parsed
    meta: GeoTiffMeta = parsed.data["meta_obj"]

    write_root = None
    prod_root: Optional[Path] = None
    vault_note: dict = {}
    adopt_rel: Optional[str] = None
    adopt_warnings: list[str] = []
    if adopt:
        # 收养模式要先把 vault 根定死：Files.Path 写的是「文件当前在 vault 里的
        # 相对路径」，没有根就无从算起（复制模式的根在计划之后定，见下）。
        try:
            write_root, prod_root = _resolve_vault(vault_root)
        except Exception as exc:
            return mw.ImportResult(False, mw.ImportCode.DB_GUARD, str(exc),
                                   data={"vault": {"error": str(exc)}})
        vault_note = _vault_note(write_root, prod_root)
        if write_root.kind != mvw.KIND_LOCAL:
            return mw.ImportResult(
                False, mw.ImportCode.DB_GUARD,
                "收养模式需要本地 vault（文件必须在本机 --vault-root 内）；"
                "FTP vault 的文件不走收养", data={"vault": vault_note})
        adopt_rel, adopt_err = _adopt_vault_rel(Path(tif_path), write_root.root)
        if adopt_err is not None:
            err_data = dict(adopt_err.data or {})
            err_data["vault"] = vault_note
            return mw.ImportResult(False, adopt_err.code, adopt_err.message,
                                   data=err_data, issues=adopt_err.issues)
        # P1-3：不在 OROGRAPHY 下 / 嵌套子目录一律告警（不拦），挂进 adopt_warnings。
        adopt_warnings.extend(_adopt_rel_warnings(adopt_rel))

    work = Path(out_dir or (Path.cwd() / "terrain_import_out"))
    work.mkdir(parents=True, exist_ok=True)

    planned = build_plan(
        spec, meta, db, owner_id=spec.owner_id, target_epsg=target_epsg,
        footprint_override=footprint_override, site=site, wkt_file=wkt_file,
        allow_projection_overwrite=allow_projection_overwrite,
        mount_site=mount_site, case_selector=case_selector,
        vault_rel_path=adopt_rel, adopt=adopt, on_existing=on_existing,
        login=spec.owner_login)
    if not planned.ok:
        return planned
    plan: WritePlan = planned.data["plan_obj"]

    # 写入根在**任何模式**下都先定死：解析失败/dry-run 都不得放行。旧写法把
    # `--vault-root` 缺失/无效吞成 plan.json 里的 `vault.error` 再 `return OK`，
    # 编排器只看到一条绿，等 --apply 时才炸；更糟的是「dry-run 通过」被当成
    # 「这条链可以跑」，掩盖了落点还没定这件事。
    if write_root is None:
        try:
            write_root, prod_root = _resolve_vault(vault_root)
        except Exception as exc:
            return mw.ImportResult(False, mw.ImportCode.DB_GUARD, str(exc),
                                   data={"vault": {"error": str(exc)}})
        vault_note = _vault_note(write_root, prod_root)

    # 守卫口径归 mw.copy_vault_guard（weather/terrain/export 共用）：认不出生产参照
    # 也拒（fail-closed），旧写法 `if prod_root and ...` 会把「认不出」当成「没有」。
    # dry-run 同样要过：否则预览报绿、--apply 才拒，链级预检等于没做。
    # FTP vault 不属于「副本库不得配对生产 vault」的本地守卫：内网只有一个 FTP，
    # 副本库测试也写它（内网 P0 路线 C 的验收口径）。
    refused = None
    if write_root.kind == mvw.KIND_LOCAL:
        refused = mw.copy_vault_guard(db, write_root.root, prod_root)
    if refused is not None:
        if not adopt:
            return mw.ImportResult(False, refused.code, refused.message,
                                   data={"vault": vault_note})
        # 收养模式一个字节都不写 vault（不复制、不删），copy_vault_guard 管的
        # 「副本库不得把文件复制进生产 vault」在这里没有适用对象：源文件本来就在
        # vault 里，我们只读它、把行登记进目标库。故降级为告警并在 payload 留痕。
        adopt_warnings.append("收养模式不写 vault 文件（只读登记）；vault 复制守卫提示："
                               + refused.message)

    (work / "plan.json").write_text(json.dumps({
        "spec": spec.__dict__, "tif": meta.to_dict(), "plan": plan.to_dict(),
        "vault": vault_note,
    }, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    (work / "apply.sql").write_text(plan.sql, encoding="utf-8")
    (work / "rollback.sql").write_text(plan.rollback_sql, encoding="utf-8")

    vault_target = None
    dry_warnings = list(adopt_warnings)
    if not adopt:
        vault_target = probe_copy_target(db, tif_path, spec.terrain_name, write_root)
        if vault_target.get("exists"):
            state = "与本次源文件大小一致" if vault_target.get("size_matches") \
                else "与本次源文件大小不一致"
            dry_warnings.append(
                "vault 目标文件已存在（%s，%s）；按当前 --on-existing=%s，"
                "--apply 时%s" % (
                    vault_target.get("uri"), state, on_existing,
                    "会跳过上传并沿用既有文件" if on_existing == "skip"
                    else ("会用本次源文件覆盖（journal 备份旧字节）"
                          if on_existing == "replace"
                          else "会被拒绝（选择 skip/replace 或取消本次写入）")))

    if not apply:
        dry_msg = "dry-run 完成（未写库、未复制文件）"
        if adopt:
            dry_msg = "dry-run 完成（未写库；收养模式不复制、不删原文件）"
        return mw.ImportResult(True, mw.ImportCode.OK, dry_msg,
                               data={"plan": plan.to_dict(), "out_dir": str(work),
                                     "vault": vault_note,
                                     "vault_target": vault_target,
                                     "warnings": _merge_warnings(
                                         planned.data.get("warnings"), dry_warnings)})

    # 收养模式不碰文件 journal：没有「我写的文件」可撤销，也就没有误删原文件的可能。
    journal_arg = None if adopt else file_journal
    applied = apply_plan(db, plan, write_root, allow_prod=allow_prod,
                         file_journal=journal_arg, on_existing=on_existing)
    if not applied.ok:
        # P2-1/P1-1：回滚负载提升到顶层，编排器才能识别「写者已自行执行 DB 回滚」；
        # 只嵌在 verify 里会被链级回滚当成未执行，二次跑还原 INSERT 会主键冲突。
        return mw.ImportResult(False, applied.code, applied.message, data={
            "plan": plan.to_dict(), "rollback": str(work / "rollback.sql"),
            "out_dir": str(work), "vault": vault_note, "verify": applied.data,
            "file_journal": applied.data.get("file_journal"),
            "journal_path": _journal_path_text(journal_arg),
            "db_rollback": applied.data.get("db_rollback"),
            "auto_rollback": applied.data.get("auto_rollback"),
            "upload_skipped": bool(applied.data.get("upload_skipped")),
            "warnings": _merge_warnings(planned.data.get("warnings"), dry_warnings)})
    # journal 收口在 dispatch（只有 CLI 自己派生 journal 时才收口）；库函数不越权。
    return mw.ImportResult(True, mw.ImportCode.OK, applied.message if
                           applied.data.get("upload_skipped") else "写入并校验通过", data={
        "plan": plan.to_dict(), "verify": applied.data, "out_dir": str(work),
        "vault_file": write_root.uri_for(plan.vault_rel_path), "vault": vault_note,
        "vault_target": vault_target,
        "upload_skipped": bool(applied.data.get("upload_skipped")),
        "file_journal": applied.data.get("file_journal"),
        "journal_path": _journal_path_text(journal_arg),
        "warnings": _merge_warnings(planned.data.get("warnings"), dry_warnings)})


def _merge_warnings(issues, extra) -> list:
    """把计划阶段的告警与本阶段补充告警合成一份列表（结构一致：dict）。"""
    out = []
    for item in issues or []:
        out.append(item.to_dict() if hasattr(item, "to_dict") else item)
    for text in extra or []:
        out.append({"code": mw.ImportCode.INPUT, "message": text})
    return out


def _journal_path_text(file_journal) -> Optional[str]:
    """结果 payload 里的 journal 路径（未启用时为 None，不编造）。"""
    if file_journal is None:
        return None
    try:
        journal = mup_file_journal.as_journal(file_journal)
    except mup_file_journal.FileJournalError:
        return None
    return str(journal.path) if journal is not None else None


def _finalize_journal(file_journal) -> Optional[dict]:
    """成功路径：把 journal 标记 completed（保留审计面，之后不再参与撤销）。

    只在 **CLI 自己派生了 journal** 时调用（见 dispatch）：编排器显式传进来的 journal
    由编排器统一收口——写者抢着标 completed，后续步骤失败时编排器的级联回滚就撤不掉
    前面复制进 vault 的 tif 了（那正是 P0-3 要消灭的孤儿）。
    """
    if file_journal is None:
        return None
    try:
        journal = mup_file_journal.as_journal(file_journal)
    except mup_file_journal.FileJournalError as exc:
        return {"ok": False, "error": "文件 journal 载入失败: %s" % exc}
    if journal is None:
        return None
    try:
        journal.mark_completed()
    except (mup_file_journal.FileJournalError, OSError) as exc:
        return {"ok": False, "error": "文件 journal 标记完成失败: %s" % exc,
                "journal": str(journal.path)}
    return {"ok": True, "journal": str(journal.path), "completed": True}


# --- CLI --------------------------------------------------------------------
def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="地形图导入（模式 B）：GeoTIFF 元数据 + footprint + GeoData 两行落库；"
                    "--mount-stream/--mount-geodata 走站点地形挂载三行（create-terrain 表单直复刻）")
    p.add_argument("--tif", help="GeoTIFF 路径（原样字节复制进 vault）；"
                                 "与 --mount-stream / --mount-geodata 二选一")
    p.add_argument("--adopt-vault-file", dest="adopt_vault_file",
                   help="收养 vault 内既有 GeoTIFF（内网分幅）：按它在 --vault-root 下的"
                        "相对路径（含子目录）登记 Files+GeoData 两行，不复制、不写文件"
                        " journal、失败不删原文件；必须配 --vault-root，与 --tif 二选一")
    p.add_argument("--terrain-name", help="GeoData.Title（默认取 tif 主名）")
    p.add_argument("--target-epsg", type=int, default=DEFAULT_TARGET_EPSG,
                   help=f"目标投影（默认 {DEFAULT_TARGET_EPSG}；必须与 tif GeoKeys 一致）")
    p.add_argument("--access-level", type=int, default=2, choices=(0, 1, 2),
                   help="0=Public / 1=Group / 2=Private（金样=2）")
    p.add_argument("--description", help="GeoData.Description（未提供时写空串 N''，与 GUI 金样同构）")
    p.add_argument("--owner-id")
    p.add_argument("--owner-login",
                   help="多账号库按登录名解析 OwnerId/CreatorId，缺省读 MUP_OWNER_LOGIN；显式 owner_id 优先")
    p.add_argument("--footprint-json",
                   help="四角 GeoJSON 文件或字面量（内置投影表覆盖不到的 EPSG 用）")
    p.add_argument("--site", help="站点挂载扩展：既有站点 Name 或 Id（接口预留）")
    p.add_argument("--mount-stream", dest="mount_stream",
                   help="站点地形挂载（「创建新的地形数据」表单直复刻）：内置 OGC 地形流目录名"
                        "（NASADEM30m / oro:NASADEM / SRTM30m / SRTM90m_Meteodyn）；"
                        "只写 3 行，无 tif、无 vault、无投影联动")
    p.add_argument("--mount-geodata", dest="mount_geodata",
                   help="站点地形挂载：直接选资料库里已有的 GeoData 条目（Id 或 Title，"
                        "Nature=地形）。OGC 条目走流行、已登记文件走 Files；与 --mount-stream 二选一。"
                        "多分幅叠加时重复调用并配 --file-order-index/--stack")
    p.add_argument("--mount-site", dest="mount_site", action="store_true",
                   help="与 --tif + --site 连用：站点缺地形 EnvironmentData 骨架行时同事务自建"
                        "（首挂解锁）；骨架行已存在时行为不变")
    p.add_argument("--case", help="工况 Name 或 Id（写 Case_EnvironmentDatas；站点多工况时必填）")
    p.add_argument("--replace", action="store_true",
                   help="--mount-stream：站点已有地形挂载时让位（旧三行快照，rollback.sql 可还原）")
    p.add_argument("--require-peer", dest="require_peer", action="store_true",
                   help="--mount-stream：站点必须同时有粗糙度挂载，否则写后校验失败（默认只告警）")
    p.add_argument("--file-order-index", type=int, default=0,
                   help="FileOrderIndex：实测地形在上=较小值，在线地形在下=较大值（现网金样全为 0）")
    p.add_argument("--stack", action="store_true",
                   help="在既有地形挂载之外再挂一层（不删既有行）；--tif 路径必须配 --mount-site")
    p.add_argument("--allow-duplicate-order", dest="allow_duplicate_order", action="store_true",
                   help="允许与既有行 FileOrderIndex 相同（默认拒绝：同序叠加无意义）")
    p.add_argument("--wkt-file",
                   help=f"站点挂载用官方 WKT（缺省优先脚本同目录 {DEFAULT_WKT_PATH.name}，"
                        "无文件时用内置 4531 常量）")
    p.add_argument("--allow-projection-overwrite", action="store_true",
                   help="允许覆盖站点已有投影（默认拒绝）")
    p.add_argument("--db", required=True, help="目标数据库名（默认拒绝 MUPLocalDb）")
    p.add_argument("--apply", action="store_true", help="真正写库+复制文件（默认 dry-run）")
    p.add_argument("--danger-write-prod", action="store_true", help="允许写生产库（MUPLocalDb/MUPDB，需人工授权）")
    p.add_argument("--vault-root", help="vault 根：本地/共享目录或 ftp://user@host:21"
                                        "（路线 C 直接上传并做 SIZE 校核）；副本库必填且不得"
                                        "指向生产 vault，主库须指向 MUP 实际使用的生产 vault/FTP")
    p.add_argument("--out-dir")
    p.add_argument("--on-existing", dest="on_existing", default="fail",
                   choices=ON_EXISTING_CHOICES,
                   help="vault 目标同名文件已存在时的处置（只对 --tif 复制模式生效）："
                        "fail=拒绝（缺省）；skip=不上传、沿用既有文件（要求与本次源文件"
                        "大小一致，本地/深校验时还要求 MD5 一致）；replace=journaled 覆盖"
                        "（需要 --file-journal 备份旧字节）")
    p.add_argument("--file-journal",
                   help="写盘文件 journal 路径（缺省 %s，落在 --out-dir 同目录）；"
                        "记录本次复制的 vault .tif，校验失败时据此撤销"
                        % mup_file_journal.DEFAULT_JOURNAL_NAME)
    p.add_argument("--json", action="store_true", help="输出 JSON")
    return p


def main(argv: Optional[list[str]] = None) -> int:
    args = _build_parser().parse_args(argv)
    result = dispatch(args)
    if args.json:
        print(json.dumps(result.to_dict(), ensure_ascii=False, indent=2, default=str))
    else:
        print(("[OK] " if result.ok else "[FAIL] ") + result.message)
        plan = result.data.get("plan")
        if plan:
            if "environment_data_id" in plan:      # 站点挂载计划（3 行）
                for k in ("site_name", "case_name", "source_kind",
                          "ogc_display_name", "ogc_idogc",
                          "geodata_title", "data_file",
                          "environment_data_id", "data_source_id"):
                    print(f"  {k}={plan.get(k, '')}")
            else:                                   # 文件导入计划（2 行 + 可选站点挂载）
                print("  geodata_id=" + plan.get("geodata_id", ""))
                print("  file_id=" + plan.get("file_id", ""))
                print("  vault_rel=" + plan.get("vault_rel_path", ""))
                print("  epsg=" + str(plan.get("epsg", "")))
                if plan.get("site_mount"):
                    print("  site_mount=" + json.dumps(plan["site_mount"], ensure_ascii=False))
        if result.data.get("vault_file"):
            print("  vault_file=" + str(result.data["vault_file"]))
        for w in result.data.get("warnings") or []:
            print("  warn: " + (w.get("message", "") if isinstance(w, dict) else str(w)))
        for issue in result.issues:
            print("  issue: " + issue.code + " " + issue.message)
    return result.exit_code()


def dispatch(args: argparse.Namespace) -> mw.ImportResult:
    """CLI 参数 → 两条入口之一（纯三行流挂载 / GeoTIFF 文件导入）。"""
    out_dir = Path(args.out_dir) if args.out_dir else None
    mount_stream = getattr(args, "mount_stream", None)
    mount_geodata = getattr(args, "mount_geodata", None)
    adopt_file = getattr(args, "adopt_vault_file", None)
    if mount_stream and mount_geodata:
        return mw.ImportResult(False, mw.ImportCode.INPUT,
                               "--mount-stream 与 --mount-geodata 互斥，请只给一个地形来源")
    if adopt_file and (mount_stream or mount_geodata):
        return mw.ImportResult(False, mw.ImportCode.INPUT,
                               "--adopt-vault-file 与 --mount-stream/--mount-geodata 互斥，"
                               "请只给一个地形来源")
    if adopt_file and args.tif:
        return mw.ImportResult(False, mw.ImportCode.INPUT,
                               "--adopt-vault-file 与 --tif 二选一："
                               "收养的文件已在 vault 内，不需要也不允许再复制一份")
    if (mount_stream or mount_geodata or adopt_file) and args.on_existing != "fail":
        return mw.ImportResult(False, mw.ImportCode.INPUT,
                               "--on-existing 只对 --tif 复制模式生效："
                               "站点挂载不写 vault 文件，收养模式不复制文件")
    if mount_stream or mount_geodata:
        file_only = [name for name, val in (
            ("--tif", args.tif), ("--vault-root", args.vault_root),
            ("--footprint-json", args.footprint_json), ("--wkt-file", args.wkt_file),
            ("--terrain-name", args.terrain_name), ("--target-epsg",
                                                    args.target_epsg if args.target_epsg
                                                    != DEFAULT_TARGET_EPSG else None),
            ("--mount-site", args.mount_site),
            ("--adopt-vault-file", adopt_file)) if val]
        if file_only:
            return mw.ImportResult(
                False, mw.ImportCode.INPUT,
                "站点挂载是纯三行（无 tif/无 vault/无投影联动），"
                "不能与文件导入参数同用: " + ", ".join(file_only))
        if not args.site:
            return mw.ImportResult(False, mw.ImportCode.INPUT,
                                   "站点地形挂载需要 --site <站点 Name 或 Id>")
        spec = StreamMountSpec(
            site=args.site, stream=(mount_stream or ""),
            geodata=mount_geodata, case=args.case,
            file_order_index=args.file_order_index,
            replace=bool(args.replace), require_peer=bool(args.require_peer),
            stack=bool(args.stack),
            allow_duplicate_order=bool(args.allow_duplicate_order))
        return run_stream_mount(spec, args.db, apply=args.apply,
                                allow_prod=args.danger_write_prod, out_dir=out_dir)

    if not args.tif and not adopt_file:
        return mw.ImportResult(
            False, mw.ImportCode.INPUT,
            "必须给 --tif <GeoTIFF>（文件导入 + 可选站点挂载）、"
            "--adopt-vault-file <vault 内既有 GeoTIFF>、"
            "--mount-stream <地形流名> 或 --mount-geodata <资料库条目>（站点地形挂载三行）之一")
    if args.mount_site and not args.site:
        return mw.ImportResult(False, mw.ImportCode.INPUT,
                               "--mount-site 是站点首挂自建骨架，必须与 --tif + --site 同用")
    if adopt_file:
        # 收养模式：源文件已在 vault 内，只登记两行；不派生文件 journal
        # （没有「我写的文件」可撤销，也就没有误删原文件的可能）。
        if not args.vault_root:
            return mw.ImportResult(
                False, mw.ImportCode.INPUT,
                "--adopt-vault-file 必须配 --vault-root（要算文件在 vault 里的相对路径）")
        adopt_path = Path(args.adopt_vault_file)
        adopt_spec = TerrainSpec(
            terrain_name=(args.terrain_name or adopt_path.stem).strip(),
            access_level=args.access_level, owner_id=args.owner_id,
            owner_login=args.owner_login,
            description=args.description,
            file_order_index=args.file_order_index,
            stack=bool(args.stack),
            allow_duplicate_order=bool(args.allow_duplicate_order))
        return run(
            adopt_spec, adopt_path, args.db, apply=args.apply,
            allow_prod=args.danger_write_prod, out_dir=out_dir,
            vault_root=args.vault_root, site=args.site,
            footprint_override=args.footprint_json,
            wkt_file=Path(args.wkt_file) if args.wkt_file else None,
            allow_projection_overwrite=args.allow_projection_overwrite,
            target_epsg=args.target_epsg,
            mount_site=bool(args.mount_site), case_selector=args.case,
            file_journal=None, adopt=True)
    tif_path = Path(args.tif)
    spec = TerrainSpec(
        terrain_name=(args.terrain_name or tif_path.stem).strip(),
        access_level=args.access_level, owner_id=args.owner_id,
        owner_login=args.owner_login,
        description=args.description,
        file_order_index=args.file_order_index,
        stack=bool(args.stack),
        allow_duplicate_order=bool(args.allow_duplicate_order))
    # P0-3：journal 缺省落在 --out-dir（rollback.sql 同目录）；--mount-stream 零文件写入、
    # 不落 journal（路径仍回写进 payload 以便编排器统一读取）。
    journal_path = (Path(args.file_journal) if args.file_journal
                    else mup_file_journal.default_journal_path(
                        out_dir or (Path.cwd() / "terrain_import_out")))
    result = run(
        spec, tif_path, args.db, apply=args.apply, allow_prod=args.danger_write_prod,
        out_dir=out_dir,
        vault_root=args.vault_root or None,  # 不 Path()：FTP URI 交给后端解析
        site=args.site,
        footprint_override=args.footprint_json,
        wkt_file=Path(args.wkt_file) if args.wkt_file else None,
        allow_projection_overwrite=args.allow_projection_overwrite,
        target_epsg=args.target_epsg,
        mount_site=bool(args.mount_site), case_selector=args.case,
        file_journal=journal_path, on_existing=args.on_existing)
    if args.file_journal is None and result.ok:
        # 只有 CLI 自己派生的 journal 由 CLI 收口（标记 completed，留作审计面）；
        # 编排器 --file-journal 传进来的那份归编排器，写者越权收口会让后续步骤失败时
        # 编排器的级联回滚撤不掉已复制进 vault 的 tif。
        finalized = _finalize_journal(journal_path)
        if finalized is not None:
            result.data["file_journal_completed"] = finalized
    return result


if __name__ == "__main__":
    raise SystemExit(main())
