# encoding: utf-8
"""Excel 驱动建站 P0：薄编排层 mup_excel_build.py（全链脱 GUI 的入口）。

定位（2026-11-05 config-form survey §3.2①②③⑤ + zcode 蓝图 §3.2/§3.3）
--------------------------------------------------------------
用户给一份多 sheet Excel，本模块解析 → 校验 → **按序调既有 9 接口 CLI**（外加第 10
步 export_result 离线导出专用通道，见下方 sheet 映射说明）→ 每步用 chain_manifest 的
readyProbe/outputProbe 做就绪闸 → 汇总 manifest。

三条铁律（编排器自身的红线，先于各接口闸门）：
  · **零自写 SQL**：编排器对库的读只有 `mup_section_readiness` 的只读探针
    （SELECT COUNT(*)，探针 owner 语义不变）；业务 SQL 一律由被调接口自己产生。
    唯一写通道例外是 `--rollback-manifest`（G3 级联回滚）：它把**接口自己落盘的
    rollback.sql 原文**喂给接口同款执行通道（mup_weather_import._run_sql）逆序执行，
    编排器逐字转发、不拼一条业务 SQL、不改一个字节。
  · **生产库硬拒**：`--db` 命中生产库 MUPLocalDb（大小写不敏感）一律拒绝，连
    dry-run 也拒（规划用途请对副本库做）；`--apply` 还要求库名落在
    *_verify/_test/_sandbox 白名单。守卫函数复用 mup_weather_import 的
    is_prod_db / apply_ok（mup_site_import 同款引用），不改语义、不放宽。
    `--rollback-manifest` 同样吃这两道守卫（回滚是写操作，不因「只是清理」而放宽）。
  · **不触发计算**：argv 组装面只覆盖各接口「建对象/挂载」参数；`--danger-write-prod`
    与任何发送计算面不存在于本模块。synthesis 固定走 --seed（表单直建首种子，
    建对象不发送；同 case 无既有综合时按接口自身的 D1 边界 fail-closed）或
    --clone-from（克隆本 case 既有综合）——两条通道都只建对象，发送计算面在
    本模块不存在。样例工作簿的 synthesis 行走克隆通道，原因见 D1：零综合的新
    case 拿不到元素级 ComputationId 键映射，接口自己拒。

失败语义（survey §3.3：不做跨接口总事务，但 G3 起提供「一键逆序清理」）：
  · 静态校验期 fail-closed（G2）：核心容器 sheet（project/site）在 workbook 里
    有表头却无数据行 → 直接报错停链，**不得**把该步标成 skipped 让下游靠
    「队列更早位置有生产者」假放行。站点容器（site）空是下游真崩点；工程容器
    （project）空没有行级消费者，拦的是「sheet 在场却没数据行」这种半声明意图。
  · 任一步预检/接口退出码/写后探针失败 → 立即停链，manifest 落盘；每一步的
    rollback.sql 路径按执行顺序完整记进 `rollback_plan`（接口没报路径时按
    `--out-dir` 兜底推导，仍找不到就把这一步如实记进 `rollback_gaps`，不静默）。
  · 级联回滚 = `--rollback-manifest <manifest.json> --apply`：按 `rollback_plan`
    **逆序**逐段执行接口自产的 rollback.sql。编排器仍不假装原子：首个失败即停，
    未跑完的段落如实记 `not-run` 交给人工。

sheet→接口 1:1 映射（列名 = 各接口 argparse 名，减少转译层）：
  project   → mup_project_import    （project 板块：dbo.Projects 单行工程容器；
                                     P3-3 板块归属裁定，串最前）
  site      → mup_site_import       （project 板块：Sites+Cases+Configurations）
  terrain   → mup_terrain_import    （--mount-stream 站点挂载 或 --tif 全局库）
  weather   → mup_weather_import    （tim/tim-from/TI/TISD）
  turbine   → mup_turbine_import    （.wtg → blob → 12 行）
  element   → mup_element_import    （mast/turbine/result，按调用参数分组合并）
  mapping   → mup_mapping_import    （Quad_* 绘图。G4 起在 chain_manifest 的
                                     excelOnlySections.mapping 有板块契约：
                                     dependsOn=[project,element] + readyProbe +
                                     outputProbe=mapping_element_rows。为什么放
                                     在 sections 之外：mup_input_contract 的 GUI 绑定
                                     契约把「sections 里出现 SIMPLE_SECTIONS 之外的
                                     板块」判成**致命**问题（WT_Launcher._chain_problem_
                                     is_fatal → 弹窗阻止运行），而 mapping 只是数据层
                                     板块、GUI 没有对应板块键。编排器装载 manifest 时
                                     把 excelOnlySections 并回 sections 的内存副本再
                                     交给预检 owner，owner 侧的依赖/降级语义零改动。）
  cfd       → mup_cfd_import        （CFD 对象+参数快照；绝不发送计算）
  synthesis → mup_synthesis_import  （--seed 首种子表单直建）
  export_result → 专用分支（2026-11-08 数据层接入，CHAIN 第 10 步）：不走 _run_interface
                ——没有接口脚本，执行通道是 mup_offline_export.export_case 从 Vault 的
                {CaseGUID}_synthesis_{n}.wrp 离线产五件套+manifest（只读 Vault/LocalDB，
                无库写 ⇒ 无 rollback.sql，回滚=删输出文件）。sheet 有行才跑：每行先
                resolve_case_prefix（Vault 身份链，生产库只 SELECT）解析 Case，解析不到/
                discover_wrp 落空/输出已存在且未允许覆盖 → 该步 failed 停链（行=声明意图，
                不静默）；dry-run 只判可导出性不落盘。写后探针 export_result_outputs
                （mup_section_readiness 文件面探针）核五件套+manifest 存在且 sha256 自洽。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, Callable, Optional

import mup_section_readiness as sr
import mup_weather_import as mw  # G3 回滚执行通道：接口自己也用 mw._run_sql 跑 rollback.sql
from mup_weather_import import apply_ok, is_prod_db  # 生产库/白名单守卫的唯一口径

BASE_DIR = Path(__file__).resolve().parent
MANIFEST_PATH = BASE_DIR / "chain_manifest.json"

# 编排序 = survey §3.3 v1+v2 顺序。section=manifest 板块键：
#   · 十个 sheet 现在全部有板块归属（G4 收口 mapping 悬空；export_result 2026-11-08
#     接入，板块键 export_result 同样在 GUI 绑定契约的 sections 白名单里）；GUI 绑定
#     契约的板块在 chain_manifest 的 `sections`，数据层独有的 `mapping` 在
#     `excelOnlySections`，装载时并回内存副本（见 _load_manifest）。
#   · 仍允许 None：表示「manifest 里没有这个板块」，此时不做板块预检、探针名直接
#     取 PROBES 键（owner 仍是 mup_section_readiness，不新增抽象）。今天没有这种步。
CHAIN: list[tuple[str, Optional[str], str]] = [
    # (sheet, manifest 板块键(或 None), 该步写后 outputProbe 探针名)
    # P3-3 板块归属裁定：Projects 行（工程容器）与 Sites/Cases 行是同一 GUI「创建一个
    # 新建模」会话里的两件独立库事——project 步串最前先建容器，site 步照旧建站点。
    ("project", "project", "project_rows"),
    ("site", "project", "site_case_rows"),
    ("terrain", "terrain", "terrain_geodata_rows"),
    ("weather", "weather", "weather_climatology_rows"),
    ("turbine", "turbine", "turbine_type_rows"),
    ("element", "element", "element_point_rows"),
    ("mapping", "mapping", "mapping_element_rows"),
    ("cfd", "cfd", "cfd_object_rows"),
    ("synthesis", "comprehensive", "synthesis_seed_rows"),
    # 2026-11-08 数据层接入：离线导出步。它不走 INTERFACE_SCRIPTS/_run_interface（没有
    # 接口脚本；执行通道 = mup_offline_export.export_case，只读 Vault/LocalDB、无库写 ⇒
    # 无 rollback.sql，rollback_plan 里记 no_db_writes 段），run_chain 里专用分支处理。
    # outputProbe 是注册表里第一条文件面探针（mup_section_readiness kind="files"）：
    # 导出产物在输出目录、不在库里，DB 计数探不到。sheet 键带连字符（_norm_header 归一），
    # 板块键跟 manifest 保持下划线。
    ("export-result", "export_result", "export_result_outputs"),
]

SHEET_ORDER = [item[0] for item in CHAIN]

# --- G2：核心容器 sheet 的静态归属（不看库，编排器侧判据） --------------------
# 两张容器 sheet 拦的是**两种不同的病**，判据必须分开，否则会把不存在的问题说成会崩：
#   · site = Sites/Cases/Configurations 站点容器（mup_site_import 写）。下游接口
#     真的按站点名解析它（mup_element/mapping/cfd/synthesis/terrain 都查 dbo.Sites/
#     dbo.Cases），空容器 ⇒ 该步 skipped ⇒ 下游到接口里才崩 ⇒ **按行拦**。
#   · project = dbo.Projects 工程容器（mup_project_import 写）。链上没有任何下游消费
#     者读它（mup_site_import.py:10 记「Projects 在本机金样里为 0 行，建站不需要」），
#     所以空 project sheet 不是崩溃点。但它照样必须拦，拦的是**半声明的意图**：
#     sheet 在场=你声明了这一步，零数据行=它什么都不会产；Excel 里清空单元格比删掉
#     sheet 页容易得多，静默 skipped 会让人以为工程容器已经建出来了。
# 注意别照抄 chain_manifest 的 dependsOn：那里的板块键「project」同时盖住 project
# 与 site 两张 sheet（GUI 一个「新建工程项目」流程），它说的是板块依赖，不是 sheet
# 之间的消费关系。
CORE_CONTAINER_SHEETS = ("project", "site")

# sheet → 它这一行真需要的站点容器（缺失即报错，不看库）。weather 气候与 turbine
# 机型都是库内独立对象（不挂站点也不挂工程），site 自己也不依赖工程容器。
# terrain 的 site 需求是**条件**的，见 _row_containers（纯 --tif 全局地形不挂站点）。
CONTAINER_CONSUMERS: dict[str, tuple[str, ...]] = {
    "site": (),
    "terrain": ("site",),
    "weather": (),
    "turbine": (),
    "element": ("site",),
    "mapping": ("site",),
    "cfd": ("site",),
    "synthesis": ("site",),
    # export_result 不吃站点容器：site 列是 Vault 身份链的解析令牌（生产 LocalDB 只
    # SELECT + Vault 扫描），与 --db 副本库里有没有这个站点无关——导出输入来自 Vault。
    "export-result": (),
}

# Excel 里不允许出现的列名：这些面只归命令行/编排器控制。
RESERVED_COLUMNS = {"db", "apply", "json", "out-dir", "dry-run",
                    "danger-write-prod", "vault-root", "mup-dir"}

EXIT_OK = 0
EXIT_INPUT = 2      # Excel 解析/校验失败、生产库拒绝、无数据行
EXIT_CHAIN = 3      # 预检或某一步失败（停链）


# --- sheet schema（列名 = argparse 名；type: str/int/float/bool/path/enum） ----

def _col(ctype: str, required: bool = False, choices: Optional[tuple] = None,
         note: str = "") -> dict:
    return {"type": ctype, "required": required, "choices": choices, "note": note}


PROJECT_COLUMNS = {
    "name": _col("str", required=True,
                 note="工程名（dbo.Projects.Name，无唯一约束；同名默认拒，replace 仅限副本库）"),
    "access-level": _col("enum", choices=("public", "group", "private"),
                         note="0/1/2 枚举语义未经 GUI 验证（见 mup_project_import 文档）"),
    "latitude": _col("float"), "longitude": _col("float"),
    "replace": _col("bool", note="副本库内删除同名工程后重建"),
}

SITE_COLUMNS = {
    "name": _col("str", required=True, note="站点名（site/terrain/element/... 各 sheet 的 site 列都按它引用）"),
    "description": _col("str"),
    "case-name": _col("str", note="缺省 WT（与接口默认一致）"),
    "access-level": _col("enum", choices=("public", "group", "private")),
    "center-x": _col("float"), "center-y": _col("float"), "radius": _col("float"),
    "wkt-file": _col("path"),
    "replace": _col("bool", note="副本库内删除同名站点后重建"),
}

TERRAIN_COLUMNS = {
    "site": _col("str", note="挂载目标站点名；--mount-stream 行必填"),
    "mount-stream": _col("str", note="OGC 地形流目录名（NASADEM30m / oro:NASADEM / SRTM30m / SRTM90m_Meteodyn）"),
    "tif": _col("path", note="GeoTIFF 路径（全局库模式；与 mount-stream 二选一）"),
    "terrain-name": _col("str"), "target-epsg": _col("int"),
    "access-level": _col("int", choices=(0, 1, 2), note="仅 tif 模式（terrain 接口口径=整数）"),
    "description": _col("str"), "footprint-json": _col("path"),
    "mount-site": _col("bool", note="仅 tif+site：站点缺地形骨架行时同事务自建"),
    "case": _col("str"), "replace": _col("bool"), "require-peer": _col("bool"),
    "wkt-file": _col("path"), "center-x": _col("float"), "center-y": _col("float"),
    "allow-projection-overwrite": _col("bool"),
}

WEATHER_COLUMNS = {
    "name": _col("str", required=True, note="气象对象名；建议与 element sheet 的 mast label 同名（自动风向纽带）"),
    "tim": _col("path"), "tim-from": _col("str"),
    "source-db": _col("str", note="--tim-from 的源库（只读）；缺省=--db 本身，不读生产库"),
    "ti": _col("path"), "tisd": _col("path"),
    "height": _col("float", required=True), "lat": _col("float", required=True),
    "lon": _col("float", required=True), "elev": _col("float"),
    "access-level": _col("enum", choices=("public", "group", "private")),
    "owner-id": _col("str"), "require-freq": _col("bool"),
}

TURBINE_COLUMNS = {
    "wtg": _col("path", required=True), "name": _col("str", required=True),
    "version-name": _col("str", required=True),
    "model": _col("str"), "country": _col("str"), "description": _col("str"),
    "cost-by-kw": _col("float"), "currency": _col("str"),
    "blades": _col("int"), "power-control": _col("int"),
    "cert-norm": _col("int"), "wohler-exponent": _col("int"),
    "speed-class": _col("int"), "turbulence-class": _col("int"),
    "access-level": _col("int", choices=(0, 1, 2)),
    "air-density": _col("float"), "hub-height": _col("float"), "elevation": _col("float"),
    "golden-power": _col("path"), "golden-thrust": _col("path"),
}

ELEMENT_COLUMNS = {
    "kind": _col("enum", required=True, choices=("mast", "turbine", "result"),
                 note="决定进 --mast / --turbine / --result"),
    "label": _col("str", required=True),
    "x": _col("float", required=True), "y": _col("float", required=True),
    "z": _col("float", required=True, note="高度 m"),
    "site": _col("str"), "case": _col("str"), "config": _col("str"),
    "vp-hmin": _col("float"), "vp-hmax": _col("float"), "vp-step": _col("float"),
    "referential": _col("str"),
    "allow-unverified-result-point": _col("bool", note="kind=result 必须为 true（结果点判别值未经 MUP 验收）"),
}

MAPPING_COLUMNS = {
    "site": _col("str"),
    "nw-x": _col("float"), "nw-y": _col("float"),
    "se-x": _col("float"), "se-y": _col("float"),
    "x-min": _col("float"), "x-max": _col("float"),
    "y-min": _col("float"), "y-max": _col("float"),
    "height": _col("float"), "step": _col("float"), "label": _col("str"),
    "hz-coord-type": _col("int"), "config-name": _col("str"),
    "no-link": _col("bool"), "allow-no-reference-element": _col("bool"),
}

CFD_COLUMNS = {
    "site": _col("str"), "case": _col("str"),
    "directions": _col("str", note="如 0,22.5,45（或留空 + climatology 自动解析）"),
    "climatology": _col("str", note="气象对象名（不在 weather sheet 时只告警，接口自会兜底）"),
    "stability": _col("int", note="0-9，越界只告警（判据不在接口 argparse 面）"),
    "convergence-threshold": _col("str"), "min-h-res": _col("str"), "min-v-res": _col("str"),
    "exp-coef-h": _col("str"), "iterations": _col("str"), "threads": _col("str"),
    "convergence-monitoring": _col("str"),
    "auto-cvg": _col("enum", choices=("true", "false")),
    "force-all-iteration": _col("enum", choices=("true", "false")),
    "meso-micro-coupling": _col("str"),
    "turbulence-model": _col("str", note="KL/KEPS，其它值只告警"),
    "set": _col("str", note="k=v 对，分号分隔（如 kl_nfirst=10;kl_ratiomax=100）"),
    "atlas": _col("bool"), "allow-unverified-atlas": _col("bool"),
    "atlas-nb-micro-x": _col("int"), "atlas-nb-micro-y": _col("int"),
    "template-cfd": _col("str"), "job-priority": _col("str"),
    "allow-no-mapping": _col("bool"), "allow-missing-environment": _col("bool"),
    "allow-no-element": _col("bool"),
}

SYNTHESIS_COLUMNS = {
    "site": _col("str"), "case": _col("str"), "name": _col("str"), "description": _col("str"),
    "seed": _col("bool", note="true=表单直建首种子（--seed）；留空/false=必须给 clone-from"),
    "clone-from": _col("str"),
    "configuration": _col("str"), "stability": _col("int"),
    "density": _col("float"), "altitude": _col("float"), "sector-step": _col("float"),
    "height": _col("float"),
    "use-turbulence": _col("bool"), "compute-profiles": _col("bool"),
    "compute-wake": _col("bool"), "compute-curtailment": _col("bool"),
    "compute-temporal": _col("bool"),
    "compute-iec": _col("int", choices=(0, 1)),
    "compute-extreme-wind": _col("int", choices=(0, 1)),
    "reference-climatology": _col("str", note="--seed 必填"),
    "reference-element": _col("str"), "computation-id-from": _col("str"),
    "large-park-z0": _col("float"), "extreme-wind-reference": _col("str"),
    "wind-turbine-type": _col("str"),
}

# export_result（2026-11-08 数据层接入）：离线导出步，不调接口脚本（执行分支见
# _run_export_result_step）。列名对齐 mup_offline_export.export_case 的形参面。
# 行语义：只能指向 Vault 里已有真实计算产物（{CaseGUID}_synthesis_{n}.wrp）的项目——
# 数据层永不实跑综合，本链新建的站点不会有 .wrp，给它们配导出行只会得到 failed 停链。
EXPORT_COLUMNS = {
    "case": _col("str", note="CaseGUID 或站点名（Vault 身份链解析令牌，优先于 site 列）；"
                             "解析不到 → 该步 failed，不给唯一 Case 兜底"),
    "site": _col("str", note="case 列缺省时的解析令牌；再缺省走 default_site。"
                             "这是 Vault/生产 LocalDB 侧的身份链，不按 --db 副本库的 Sites 探"),
    "synthesis": _col("int", required=True, note="综合号（{CaseGUID}_synthesis_{n}.wrp 的 n）"),
    "output-dir": _col("path", required=True, note="五件套+manifest 落盘目录（相对路径固定按 Excel "
                                                   "所在目录还原，不随目录是否存在漂移）"),
    "name": _col("str", note="输出文件名前缀；缺省=解析令牌（与 GUI「输出名确认」同语义）；"
                             "不允许路径分隔符/盘符（防写出 output-dir）"),
    "context": _col("path", note="ExportContext JSON（工作簿元数据）；缺省走 LocalDB "
                                 "build_context 降级尝试（只读生产库，失败不阻断）"),
    "overwrite": _col("bool", note="输出已存在时是否覆盖（缺省拒，fail-closed）"),
}

SHEET_COLUMNS: dict[str, dict[str, dict]] = {
    "project": PROJECT_COLUMNS, "site": SITE_COLUMNS, "terrain": TERRAIN_COLUMNS,
    "weather": WEATHER_COLUMNS, "turbine": TURBINE_COLUMNS, "element": ELEMENT_COLUMNS,
    "mapping": MAPPING_COLUMNS, "cfd": CFD_COLUMNS, "synthesis": SYNTHESIS_COLUMNS,
    # sheet 键带连字符：parse_workbook 用 _norm_header 归一 sheet 名（下划线→连字符），
    # Excel 里叫 export_result / export-result 都会归一到这里；manifest 板块键仍是下划线。
    "export-result": EXPORT_COLUMNS,
}

BOOL_TRUE = {"true", "1", "yes", "y", "是"}
BOOL_FALSE = {"false", "0", "no", "n", "否"}


class BuildError(Exception):
    """fail-closed 输入错误（schema/校验/守卫），退出码 2。"""


# --- 解析 --------------------------------------------------------------------

def _norm_header(text: Any) -> str:
    """表头归一：去空白、小写、下划线→连字符（access_level ≡ access-level）。"""
    return str(text or "").strip().lower().replace("_", "-")


def _cell_str(value: Any) -> str:
    if value is None:
        return ""
    text = str(value).strip()
    return "" if text.lower() in {"none", "null"} else text


def _coerce(column: str, spec: dict, raw: Any, where: str) -> Any:
    """单格取值 + 类型转换；空值返回 None（走接口默认）。非法即抛 BuildError。"""
    if spec["type"] == "bool":
        text = _cell_str(raw).lower()
        if not text:
            return None
        if text in BOOL_TRUE:
            return True
        if text in BOOL_FALSE:
            return False
        raise BuildError("{} 列「{}」不是布尔（接受 true/false/1/0/是/否）: {!r}".format(
            where, column, raw))
    text = _cell_str(raw)
    if not text:
        if spec["required"]:
            raise BuildError("{} 必填列「{}」为空".format(where, column))
        return None
    if spec["type"] == "str":
        return text
    if spec["type"] == "enum":
        value = text.lower()
        if value not in spec["choices"]:
            raise BuildError("{} 列「{}」取值 {!r} 不在允许集合 {}".format(
                where, column, text, list(spec["choices"])))
        return value
    if spec["type"] == "int":
        try:
            value = int(float(text))
        except ValueError:
            raise BuildError("{} 列「{}」不是整数: {!r}".format(where, column, raw))
        if spec["choices"] and value not in spec["choices"]:
            raise BuildError("{} 列「{}」取值 {!r} 不在允许集合 {}".format(
                where, column, value, list(spec["choices"])))
        return value
    if spec["type"] == "float":
        try:
            return float(text)
        except ValueError:
            raise BuildError("{} 列「{}」不是数值: {!r}".format(where, column, raw))
    if spec["type"] == "path":
        return text
    raise BuildError("schema 内部错误：未知列类型 {}".format(spec["type"]))


def _resolve_path(raw: str, base_dirs: list[Path]) -> Path:
    """相对路径按 base_dirs（Excel 目录 → 仓库根）还原成**绝对路径**。

    必须绝对化：被调接口的子进程（weather 的 PowerShell/C# 宿主）按各自工作目录
    解析相对路径，编排器传相对路径会把歧义传染给下游。
    """
    candidate = Path(raw)
    if candidate.is_absolute():
        return candidate
    for base in base_dirs:
        resolved = base / candidate
        if resolved.exists():
            return resolved.resolve()
    return (base_dirs[-1] / candidate).resolve()


def _resolve_output_path(raw: str, base_dirs: list[Path]) -> Path:
    """输出路径（output-dir）的确定性还原：相对路径**固定**按 Excel 目录（base_dirs[0]）。

    不复用 `_resolve_path` 的存在性回退：输入路径几乎总已存在、按存在性挑基准是合理
    启发式；输出目录几乎总不存在，按存在性回退会让落点随「目录是否已建」在 Excel
    目录与仓库根之间漂移（复审 P2-1）。输出面必须是确定性的，否则五件套会静默写到
    用户找不到的位置。
    """
    candidate = Path(raw)
    if candidate.is_absolute():
        return candidate
    return (base_dirs[0] / candidate).resolve()


class _WorkbookTables(dict):
    """parse_workbook 的表集合：普通 dict（sheet → 数据行）+ 一个附加事实。

    `empty_sheets` = workbook 里**出现了**（有表头/有 sheet 页）但一行数据都没有的
    已知 sheet 名。G2 的 fail-closed 判据要用它区分两件完全不同的事：
      · sheet 缺失 = 用户有意只对库里既有对象补写某一步（既有 cfd-only / element-only
        用例就属这类）→ 交给既有探针闸与接口自身闸门；
      · sheet 在而空 = 队列声明了这一步却产不出容器 → 静态拦（站点容器空=下游真崩，
        工程容器空=半声明意图，两套话术见 core_container_gaps）。
    属性挂在 dict 子类上而不是给返回值扩一位：既有 `tables, warnings, base_dirs =
    parse_workbook(...)` 的调用面（含测试）零变化。传普通 dict 进来时按「无空 sheet
    信息」处理（validate_tables 用 getattr 兜底），不会凭空新增拦截。
    """

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.empty_sheets: set[str] = set()


def parse_workbook(excel_path: Path) -> tuple[dict[str, list[dict]], list[str], list[Path]]:
    """读 workbook → (tables, warnings, base_dirs)。tables 见 _WorkbookTables。

    只认 SHEET_ORDER 里的 10 个已知 sheet 名；表头行归一后与 SHEET_COLUMNS 对齐，
    数据行转成 {列名: 值, _row: 行号}。相对路径列后续按 base_dirs（Excel 目录 →
    仓库根）还原。
    """
    try:
        import openpyxl
    except ImportError as exc:  # pragma: no cover - 环境缺依赖
        raise BuildError("需要 openpyxl（requirements.txt 已含）：{}".format(exc))
    try:
        book = openpyxl.load_workbook(excel_path, read_only=True, data_only=True)
    except Exception as exc:
        raise BuildError("无法读取 Excel {}: {}".format(excel_path, exc))

    base_dirs = [excel_path.resolve().parent, BASE_DIR]
    tables: _WorkbookTables = _WorkbookTables((name, []) for name in SHEET_ORDER)
    warnings: list[str] = []
    for sheet_name in book.sheetnames:
        target = _norm_header(sheet_name)
        if target not in SHEET_COLUMNS:
            warnings.append("忽略未知 sheet「{}」".format(sheet_name))
            continue
        known = SHEET_COLUMNS[target]
        raw_rows = [list(r) for r in book[sheet_name].iter_rows(values_only=True)
                    if r is not None and any(v is not None and str(v).strip() != ""
                                             for v in r)]
        if not raw_rows:
            # sheet 在 workbook 里但连表头都没有一行非空文本：记进 empty_sheets，
            # 让 G2 静态校验看得见「这一步被声明了却产不出东西」。
            tables.empty_sheets.add(target)
            continue
        if len(raw_rows) < 2:
            # 只有表头行 = 「有表头、零数据行」，同样计入空容器（G2 的主场景）。
            tables.empty_sheets.add(target)
            continue
        headers = [_norm_header(v) for v in raw_rows[0]]
        for column in [h for h in headers if h in RESERVED_COLUMNS]:
            warnings.append("sheet「{}」列「{}」由命令行控制，Excel 不接受（已忽略）"
                            .format(sheet_name, column))
        for column in [h for h in headers if h and h not in known
                       and h not in RESERVED_COLUMNS]:
            warnings.append("sheet「{}」未知列「{}」（可能是拼写笔误，已忽略）"
                            .format(sheet_name, column))
        for index, raw in enumerate(raw_rows[1:], start=2):
            row: dict[str, Any] = {"_row": index}
            for column, value in zip(headers, raw):
                if column in known and column not in RESERVED_COLUMNS:
                    try:
                        row[column] = _coerce(column, known[column], value,
                                              "sheet「{}」第 {} 行".format(sheet_name, index))
                    except BuildError as exc:
                        # 单格错误收集进行内（validate_tables 统一上抛），不中断解析——
                        # 一次报全所有行列问题，而不是首个即停。
                        row.setdefault("_errors", []).append(str(exc))
            tables[target].append(row)
    book.close()
    return tables, warnings, base_dirs


# --- 校验 --------------------------------------------------------------------

def _fmt_num(value: Any) -> str:
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def _resolve_check_path(column: str, raw: Any, row: dict, base_dirs: list[Path],
                        errors: list[str], where: str) -> None:
    """path 列存在性硬校验（文件本体是输入材料，缺了后面接口也必失败）。"""
    path = _resolve_path(str(raw), base_dirs)
    if not path.is_file():
        errors.append("{} 列「{}」文件不存在: {}（相对路径按 Excel 目录/仓库根还原）"
                      .format(where, column, path))


def _row_containers(sheet: str, row: dict) -> tuple[str, ...]:
    """这一行落地需要哪些核心容器 sheet 先有数据行（G2 的按行判据①）。

    terrain 是唯一要分模式的：--tif 全局库模式只要不给 site/mount-site，产物不挂站点，
    缺 site 容器不算它的事；mount-stream 模式（必带 site）与 tif+site/tif+mount-site
    都要站点容器在场。其余 sheet 按 CONTAINER_CONSUMERS 直取。今天取值只会是
    「site」或空：dbo.Projects 没有行级消费者，它的空位走判据②（见 core_container_gaps）。
    """
    containers = tuple(CONTAINER_CONSUMERS.get(sheet, ()))
    if sheet == "terrain" and "site" in containers \
            and not row.get("mount-stream") \
            and not row.get("site") and not row.get("mount-site"):
        containers = tuple(item for item in containers if item != "site")
    return containers


def core_container_gaps(tables: dict[str, list[dict]],
                        empty_sheets: Any = None) -> list[str]:
    """G2：核心容器 sheet 有表头无数据行 → 静态 fail-closed 的报错清单。

    只认「sheet 在 workbook 里、却没有数据行」（parse_workbook 的 empty_sheets）。
    sheet 整张缺失**不在这里管**：那是「只对库里既有对象补写某一步」的合法用法
    （既有 cfd-only / element-only 工作簿即此类），交给 site 引用探针 + 接口自身闸门。

    两套判据两套话术（理由见 CONTAINER_CONSUMERS 上方注释）：
      ① 站点容器空 + 有行要挂它 → 逐行报，说的是真崩溃点（接口解析不到 Sites/Cases）；
      ② 工程容器空 + 本簿另有别的行要跑 → 汇总一条，报的是半声明的意图，不冒充崩溃点。
    """
    empties = set(empty_sheets if empty_sheets is not None
                  else getattr(tables, "empty_sheets", ()) or ())
    empties &= set(CORE_CONTAINER_SHEETS)
    if not empties:
        return []
    gaps: list[str] = []
    for sheet in SHEET_ORDER:
        for row in tables.get(sheet) or []:
            for container in _row_containers(sheet, row):
                if container not in empties or tables.get(container):
                    continue
                gaps.append("sheet「{}」第 {} 行要挂进站点容器，但核心容器 sheet「site」"
                            "在本工作簿里只有表头、没有数据行：site 步会被标 skipped，"
                            "下游到接口里才崩（按站点名解析不到 Sites/Cases）。请给"
                            "「site」补行，或整张删掉它（表示复用目标库已有站点）。"
                            .format(sheet, row["_row"]))
    if "project" in empties and not tables.get("project"):
        consumers = [name for name in SHEET_ORDER
                     if name != "project" and (tables.get(name) or [])]
        if consumers:
            gaps.append("核心容器 sheet「project」只有表头、没有数据行：project 步会被标 "
                        "skipped，本工作簿不会产出工程容器（dbo.Projects）。这不是下游"
                        "崩溃点（链上没有接口读 Projects，建站也不需要），但 sheet 在场就"
                        "是声明了这一步，空着跑完你会以为容器已经建好——补行，或整张删掉"
                        "「project」sheet 表示「这次不建工程容器」（本次有行的板块：{}）"
                        .format("、".join(consumers)))
    return gaps


def validate_tables(tables: dict[str, list[dict]], base_dirs: list[Path],
                    query_rows: Optional[Callable] = None,
                    db: Optional[str] = None) -> tuple[list[dict], list[str]]:
    """静态校验 + 跨 sheet 依赖检查（chain_manifest dependsOn 语义的 Excel 侧）。

    返回 (errors, warnings)。依赖规则：site 列引用的名字不在 site sheet →
    查 site_case_rows 只读探针；探针 missing → 拦截，unknown → 告警。

    G2（2026-11-06 缺口收口）：另加一条**不看库**的静态判据
    （core_container_gaps）——核心容器 sheet（project/site）在本工作簿里有表头却
    没有数据行、而下游 sheet 有行要消费它 → 直接报错停链。这一条不许靠 manifest
    dependsOn 的「队列更早位置有生产者」降级放行：那个降级的前提是生产者真会跑，
    容器 sheet 空时它是 skipped，前提是假的。两张容器的判据不同（站点容器按行拦、
    工程容器按「半声明意图」汇总拦），见 CONTAINER_CONSUMERS 上方注释。
    """
    errors: list[str] = []
    warnings: list[str] = []
    # 解析期收集的单格错误（类型/必填/枚举）先上抛，再做行级/跨 sheet 校验。
    for sheet_rows in tables.values():
        for row in sheet_rows:
            for message in row.get("_errors") or ():
                errors.append(message)
    # G2：核心容器空位（静态，先于一切库探针——库里有什么都不该让它放行）。
    errors.extend(core_container_gaps(tables))
    site_names = [row.get("name") for row in tables.get("site", []) if row.get("name")]
    default_site = site_names[0] if len(site_names) == 1 else None

    def _probe_site(name: str) -> str:
        """site_case_rows 探针 → ready/missing/unknown（无读通道时 unknown）。"""
        if query_rows is None or not db:
            return "unknown"
        results = sr.run_probe(query_rows, db, "site_case_rows", name)
        return results[0]["status"] if results else "unknown"

    # --- 逐 sheet 行内校验 ---
    for row in tables.get("project", []):
        where = "project 第 {} 行".format(row["_row"])
        if row.get("latitude") is not None and not -90 <= row["latitude"] <= 90:
            errors.append("{} latitude 超出 [-90,90]（接口同款硬约束）".format(where))
        if row.get("longitude") is not None and not -180 <= row["longitude"] <= 180:
            errors.append("{} longitude 超出 [-180,180]（接口同款硬约束）".format(where))

    for row in tables.get("site", []):
        where = "site 第 {} 行".format(row["_row"])
        if row.get("wkt-file"):
            _resolve_check_path("wkt-file", row["wkt-file"], row, base_dirs, errors, where)

    terrain_rows = tables.get("terrain", [])
    for row in terrain_rows:
        where = "terrain 第 {} 行".format(row["_row"])
        has_stream = bool(row.get("mount-stream"))
        has_tif = bool(row.get("tif"))
        if has_stream == has_tif:
            errors.append("{} --mount-stream 与 --tif 必须二选一".format(where))
            continue
        if has_stream and not row.get("site") and not default_site:
            errors.append("{} mount-stream 模式需要 site 列（site sheet 非单站点时不可省）".format(where))
        if has_stream and row.get("access-level") is not None:
            warnings.append("{} mount-stream 模式不支持 access-level 列（已忽略）".format(where))
        if has_tif:
            _resolve_check_path("tif", row["tif"], row, base_dirs, errors, where)
            if row.get("footprint-json"):
                _resolve_check_path("footprint-json", row["footprint-json"], row,
                                    base_dirs, errors, where)
            if row.get("mount-site") and not (row.get("site") or default_site):
                errors.append("{} tif+mount-site 需要 site 列".format(where))

    weather_rows = tables.get("weather", [])
    for row in weather_rows:
        where = "weather 第 {} 行".format(row["_row"])
        sources = [bool(row.get(key)) for key in ("tim", "tim-from", "ti", "tisd")]
        if not any(sources):
            errors.append("{} 至少提供 tim / tim-from / ti / tisd 之一（接口硬约束）".format(where))
        for key in ("tim", "ti", "tisd"):
            if row.get(key):
                _resolve_check_path(key, row[key], row, base_dirs, errors, where)
        if row.get("height") is not None and row["height"] <= 0:
            errors.append("{} height 必须为正数".format(where))
        if row.get("lat") is not None and not -90 <= row["lat"] <= 90:
            errors.append("{} lat 超出 [-90,90]".format(where))
        if row.get("lon") is not None and not -180 <= row["lon"] <= 180:
            errors.append("{} lon 超出 [-180,180]".format(where))
        if row.get("source-db") and is_prod_db(row["source-db"]):
            warnings.append("{} source-db 指向生产库：只读反查 .tim 属接口既有能力，"
                            "确认这是显式意图（编排器不会写它）".format(where))

    turbine_names: list[str] = []
    for row in tables.get("turbine", []):
        where = "turbine 第 {} 行".format(row["_row"])
        _resolve_check_path("wtg", row.get("wtg"), row, base_dirs, errors, where)
        if row.get("golden-power"):
            _resolve_check_path("golden-power", row["golden-power"], row, base_dirs, errors, where)
        if row.get("golden-thrust"):
            _resolve_check_path("golden-thrust", row["golden-thrust"], row, base_dirs, errors, where)
        if row.get("name"):
            turbine_names.append(row["name"])

    for row in tables.get("element", []):
        where = "element 第 {} 行".format(row["_row"])
        if row.get("kind") == "result" and not row.get("allow-unverified-result-point"):
            errors.append("{} kind=result 需要 allow-unverified-result-point=true"
                          "（结果点判别值 MTDElementPoint 属推断，显式确认后才可写）".format(where))

    for row in tables.get("mapping", []):
        where = "mapping 第 {} 行".format(row["_row"])
        corner = [row.get(k) is not None for k in ("nw-x", "nw-y", "se-x", "se-y")]
        bounds = [row.get(k) is not None for k in ("x-min", "x-max", "y-min", "y-max")]
        if any(corner) and any(bounds):
            errors.append("{} 角点式与范围式只能二选一".format(where))
        if not all(corner) and not all(bounds):
            errors.append("{} 角点式（nw/se 各 2 列）或范围式（min/max 各 2 列）必须给全一组".format(where))

    for row in tables.get("cfd", []):
        where = "cfd 第 {} 行".format(row["_row"])
        if row.get("stability") is not None and not 0 <= row["stability"] <= 9:
            warnings.append("{} stability={} 越出 ThermalStability 0-9（不硬拦，接口自会兜底）"
                            .format(where, row["stability"]))
        if row.get("turbulence-model") and str(row["turbulence-model"]).upper() \
                not in ("KL", "KEPS"):
            warnings.append("{} turbulence-model={!r} 不在 KL/KEPS（不硬拦）".format(
                where, row["turbulence-model"]))
        if row.get("climatology") and row["climatology"] not in \
                [r.get("name") for r in weather_rows]:
            warnings.append("{} climatology={!r} 不在 weather sheet（若库内已有该对象可忽略本告警）"
                            .format(where, row["climatology"]))

    for row in tables.get("synthesis", []):
        where = "synthesis 第 {} 行".format(row["_row"])
        if row.get("seed"):
            if not row.get("reference-climatology"):
                errors.append("{} seed=true 需要 reference-climatology（--seed 必填）".format(where))
        elif not row.get("clone-from"):
            errors.append("{} 非 seed 行必须给 clone-from（克隆通道）".format(where))
        if row.get("stability") is not None and not 0 <= row["stability"] <= 9:
            warnings.append("{} stability={} 越出 0-9（不硬拦）".format(where, row["stability"]))
        if row.get("wind-turbine-type") and row["wind-turbine-type"] not in turbine_names:
            warnings.append("{} wind-turbine-type={!r} 不在 turbine sheet（库内已有该机型可忽略）"
                            .format(where, row["wind-turbine-type"]))

    for row in tables.get("export-result", []):
        where = "export_result 第 {} 行".format(row["_row"])
        if not (row.get("case") or row.get("site") or default_site):
            errors.append("{} 的 Case 身份无法解析：case/site 列都为空，且 site sheet "
                          "不是恰好一个站点（可在 case 列直接给 CaseGUID）".format(where))
        if row.get("synthesis") is not None and row["synthesis"] < 1:
            errors.append("{} synthesis={} 必须 ≥1（Vault 产物命名 _synthesis_<n>.wrp）"
                          .format(where, row["synthesis"]))
        if row.get("context"):
            _resolve_check_path("context", row["context"], row, base_dirs, errors, where)
        name = str(row.get("name") or "").strip()
        if name and (Path(name).name != name or any(ch in name for ch in ("/", "\\", ":"))):
            errors.append("{} name={!r} 只能是文件名前缀（不允许路径分隔符/盘符，"
                          "防止五件套写出 output-dir）".format(where, row["name"]))
        if row.get("output-dir"):
            resolved = _resolve_output_path(str(row["output-dir"]), base_dirs)
            if resolved.exists() and not resolved.is_dir():
                errors.append("{} output-dir={} 已存在且不是目录（五件套落盘目录被文件占用）"
                              .format(where, resolved))

    # --- 命名唯一性 ---
    for sheet, key in (("project", "name"), ("site", "name"), ("weather", "name"),
                       ("turbine", "name")):
        seen: dict[str, int] = {}
        for row in tables.get(sheet, []):
            name = row.get(key)
            if not name:
                continue
            if name in seen:
                errors.append("{} 第 {} 行 {}={!r} 与第 {} 行重复（同名对象无二义写法）"
                              .format(sheet, row["_row"], key, name, seen[name]))
            seen[name] = row["_row"]

    # --- 跨 sheet 依赖（site 列引用）：不在 site sheet → 库探针定夺 ---
    for sheet in ("terrain", "element", "mapping", "cfd", "synthesis"):
        for row in tables.get(sheet, []):
            name = row.get("site")
            if not name:
                continue  # 缺省走 default_site / 接口自身解析，此处不管
            if name in site_names:
                continue
            status = _probe_site(str(name))
            if status == "missing":
                errors.append("{} 第 {} 行 site={!r} 不在 site sheet 且库内查不到"
                              "（Sites/Cases 探针 missing，依赖拦截）".format(sheet, row["_row"], name))
            elif status == "unknown":
                warnings.append("{} 第 {} 行 site={!r} 不在 site sheet，库内状态无法判定"
                                "（unknown 不拦：接口自身闸门仍会兜底）".format(sheet, row["_row"], name))

    # --- 缺省 site 列的可行性 ---
    multi_site = len(site_names) > 1
    for sheet in ("terrain", "mapping"):
        for row in tables.get(sheet, []):
            if not row.get("site") and not default_site:
                errors.append("{} 第 {} 行缺 site 列且 site sheet 不是恰好一个站点，无法缺省"
                              .format(sheet, row["_row"]))
    for row in tables.get("cfd", []):
        if not row.get("site") and not default_site:
            errors.append("cfd 第 {} 行缺 site 列且 site sheet 不是恰好一个站点（--site 必填）"
                          .format(row["_row"]))
    for row in tables.get("synthesis", []):
        if not row.get("site") and not default_site:
            errors.append("synthesis 第 {} 行缺 site 列且 site sheet 不是恰好一个站点"
                          .format(row["_row"]))
    if multi_site:
        warnings.append("site sheet 有 {} 个站点：非 site sheet 的 site 列全部显式指定才不缺省"
                        .format(len(site_names)))

    if not any(rows for rows in tables.values()):
        errors.append("workbook 没有任何数据行（{} 个板块 sheet 全空）".format(len(SHEET_ORDER)))

    return errors, warnings


# --- argv 组装（1:1 argparse 名；组装面里没有 --danger-write-prod / 发送计算面） ---

def _flag(argv: list[str], name: str, value: Any) -> None:
    if value is None or value == "":
        return
    argv.extend(["--" + name, str(value)])


def _flag_bool(argv: list[str], name: str, value: Any) -> None:
    if value:
        argv.append("--" + name)


def build_argv(sheet: str, rows: list[dict], db: str, apply: bool,
               default_site: Optional[str], base_dirs: list[Path],
               vault_root: Optional[str], mup_dir: Optional[str]) -> list[list[str]]:
    """sheet 数据行 → 若干条 CLI argv（element 按调用参数分组，其余每行一条）。"""
    calls: list[list[str]] = []

    def _site_of(row: dict) -> Optional[str]:
        return row.get("site") or default_site

    def _path(row: dict, column: str) -> Optional[str]:
        raw = row.get(column)
        return str(_resolve_path(str(raw), base_dirs)) if raw else None

    if sheet == "project":
        # P3-3 裁定：工程容器行（dbo.Projects 单行）由 mup_project_import 落地；
        # 每行一条调用，--latitude/--longitude 缺省 0.0（接口同款默认）。
        for row in rows:
            argv = ["--name", str(row["name"])]
            _flag(argv, "access-level", row.get("access-level"))
            if row.get("latitude") is not None:
                _flag(argv, "latitude", _fmt_num(row["latitude"]))
            if row.get("longitude") is not None:
                _flag(argv, "longitude", _fmt_num(row["longitude"]))
            _flag_bool(argv, "replace", row.get("replace"))
            calls.append(argv)

    elif sheet == "site":
        for row in rows:
            argv = ["--name", str(row["name"])]
            _flag(argv, "description", row.get("description"))
            _flag(argv, "case-name", row.get("case-name"))
            _flag(argv, "access-level", row.get("access-level"))
            _flag(argv, "center-x", row.get("center-x"))
            _flag(argv, "center-y", row.get("center-y"))
            _flag(argv, "radius", row.get("radius"))
            wkt = _path(row, "wkt-file")
            _flag(argv, "wkt-file", wkt)
            _flag_bool(argv, "replace", row.get("replace"))
            calls.append(argv)

    elif sheet == "terrain":
        for row in rows:
            if row.get("mount-stream"):
                argv = ["--mount-stream", str(row["mount-stream"])]
                _flag(argv, "site", _site_of(row))
                _flag(argv, "case", row.get("case"))
                _flag(argv, "wkt-file", _path(row, "wkt-file"))
                _flag(argv, "center-x", row.get("center-x"))
                _flag(argv, "center-y", row.get("center-y"))
                _flag_bool(argv, "mount-site", row.get("mount-site"))
                _flag_bool(argv, "replace", row.get("replace"))
                _flag_bool(argv, "require-peer", row.get("require-peer"))
                _flag_bool(argv, "allow-projection-overwrite",
                           row.get("allow-projection-overwrite"))
            else:
                argv = ["--tif", str(_resolve_path(str(row["tif"]), base_dirs))]
                _flag(argv, "site", _site_of(row))
                _flag(argv, "terrain-name", row.get("terrain-name"))
                _flag(argv, "target-epsg", row.get("target-epsg"))
                _flag(argv, "access-level", row.get("access-level"))
                _flag(argv, "description", row.get("description"))
                _flag(argv, "footprint-json", _path(row, "footprint-json"))
                _flag_bool(argv, "mount-site", row.get("mount-site"))
                _flag(argv, "case", row.get("case"))
                _flag_bool(argv, "replace", row.get("replace"))
                if vault_root:
                    _flag(argv, "vault-root", vault_root)
            calls.append(argv)

    elif sheet == "weather":
        for row in rows:
            argv = ["--name", str(row["name"]), "--height", _fmt_num(row["height"]),
                    "--lat", _fmt_num(row["lat"]), "--lon", _fmt_num(row["lon"])]
            _flag(argv, "elev", row.get("elev"))
            _flag(argv, "access-level", row.get("access-level"))
            _flag(argv, "owner-id", row.get("owner-id"))
            if row.get("tim"):
                _flag(argv, "tim", _path(row, "tim"))
            elif row.get("tim-from"):
                _flag(argv, "tim-from", row["tim-from"])
                # 缺省源库=目标副本库本身：编排默认连生产库的只读反查都不发生。
                _flag(argv, "source-db", row.get("source-db") or db)
            if row.get("ti"):
                _flag(argv, "ti", _path(row, "ti"))
            if row.get("tisd"):
                _flag(argv, "tisd", _path(row, "tisd"))
            _flag_bool(argv, "require-freq", row.get("require-freq"))
            if mup_dir:
                _flag(argv, "mup-dir", mup_dir)
            if vault_root:
                _flag(argv, "vault-root", vault_root)
            calls.append(argv)

    elif sheet == "turbine":
        for row in rows:
            argv = ["--wtg", str(_resolve_path(str(row["wtg"]), base_dirs)),
                    "--name", str(row["name"]), "--version-name", str(row["version-name"])]
            for column in ("model", "country", "description", "currency"):
                _flag(argv, column, row.get(column))
            for column in ("cost-by-kw", "air-density", "hub-height", "elevation"):
                _flag(argv, column, row.get(column))
            for column in ("blades", "power-control", "cert-norm", "wohler-exponent",
                           "speed-class", "turbulence-class", "access-level"):
                _flag(argv, column, row.get(column))
            _flag(argv, "golden-power", _path(row, "golden-power"))
            _flag(argv, "golden-thrust", _path(row, "golden-thrust"))
            calls.append(argv)

    elif sheet == "element":
        # 同 (site,case,config,vp-*,referential,allow-*) 的行合并进一次调用
        # （--mast/--turbine/--result 是 append 参数）。
        groups: dict[tuple, dict] = {}
        order: list[tuple] = []
        for row in rows:
            site = _site_of(row)
            key = (site, row.get("case"), row.get("config"),
                   row.get("vp-hmin"), row.get("vp-hmax"), row.get("vp-step"),
                   row.get("referential"), bool(row.get("allow-unverified-result-point")))
            if key not in groups:
                groups[key] = {"rows": []}
                order.append(key)
            groups[key]["rows"].append(row)
        for key in order:
            site, case, config, hmin, hmax, step, referential, allow_result = key
            argv: list[str] = []
            if site:
                _flag(argv, "site", site)
            _flag(argv, "case", case)
            _flag(argv, "config", config)
            for row in groups[key]["rows"]:
                point = "{},{},{},{}".format(row["label"], _fmt_num(row["x"]),
                                             _fmt_num(row["y"]), _fmt_num(row["z"]))
                kind = row["kind"]
                if kind == "mast":
                    _flag(argv, "mast", point)
                elif kind == "turbine":
                    _flag(argv, "turbine", point)
                else:
                    _flag(argv, "result", point)
            _flag(argv, "referential", referential)
            for name, value in (("vp-hmin", hmin), ("vp-hmax", hmax), ("vp-step", step)):
                _flag(argv, name, value)
            _flag_bool(argv, "allow-unverified-result-point", allow_result)
            calls.append(argv)

    elif sheet == "mapping":
        for row in rows:
            argv: list[str] = []
            _flag(argv, "site", _site_of(row))
            for column in ("nw-x", "nw-y", "se-x", "se-y",
                           "x-min", "x-max", "y-min", "y-max"):
                _flag(argv, column, row.get(column))
            _flag(argv, "height", row.get("height"))
            _flag(argv, "step", row.get("step"))
            _flag(argv, "label", row.get("label"))
            _flag(argv, "hz-coord-type", row.get("hz-coord-type"))
            _flag(argv, "config-name", row.get("config-name"))
            _flag_bool(argv, "no-link", row.get("no-link"))
            _flag_bool(argv, "allow-no-reference-element",
                       row.get("allow-no-reference-element"))
            calls.append(argv)

    elif sheet == "cfd":
        for row in rows:
            argv: list[str] = []
            _flag(argv, "site", _site_of(row))
            _flag(argv, "case", row.get("case"))
            _flag(argv, "directions", row.get("directions"))
            _flag(argv, "climatology", row.get("climatology"))
            _flag(argv, "stability", row.get("stability"))
            for column in ("convergence-threshold", "min-h-res", "min-v-res",
                           "exp-coef-h", "iterations", "threads",
                           "convergence-monitoring", "meso-micro-coupling",
                           "turbulence-model", "template-cfd", "job-priority"):
                _flag(argv, column, row.get(column))
            for column in ("auto-cvg", "force-all-iteration"):
                _flag(argv, column, row.get(column))
            for pair in str(row.get("set") or "").split(";"):
                if pair.strip():
                    _flag(argv, "set", pair.strip())
            _flag_bool(argv, "atlas", row.get("atlas"))
            _flag_bool(argv, "allow-unverified-atlas", row.get("allow-unverified-atlas"))
            _flag(argv, "atlas-nb-micro-x", row.get("atlas-nb-micro-x"))
            _flag(argv, "atlas-nb-micro-y", row.get("atlas-nb-micro-y"))
            _flag_bool(argv, "allow-no-mapping", row.get("allow-no-mapping"))
            _flag_bool(argv, "allow-missing-environment", row.get("allow-missing-environment"))
            _flag_bool(argv, "allow-no-element", row.get("allow-no-element"))
            calls.append(argv)

    elif sheet == "synthesis":
        for row in rows:
            argv: list[str] = []
            _flag(argv, "site", _site_of(row))
            _flag(argv, "case", row.get("case"))
            _flag(argv, "name", row.get("name"))
            _flag(argv, "description", row.get("description"))
            if row.get("seed"):
                argv.append("--seed")
            else:
                _flag(argv, "clone-from", row.get("clone-from"))
            _flag(argv, "configuration", row.get("configuration"))
            _flag(argv, "stability", row.get("stability"))
            for column in ("density", "altitude", "sector-step", "height",
                           "large-park-z0"):
                _flag(argv, column, row.get(column))
            for column in ("use-turbulence", "compute-profiles", "compute-wake",
                           "compute-curtailment", "compute-temporal"):
                _flag_bool(argv, column, row.get(column))
            _flag(argv, "compute-iec", row.get("compute-iec"))
            _flag(argv, "compute-extreme-wind", row.get("compute-extreme-wind"))
            _flag(argv, "reference-climatology", row.get("reference-climatology"))
            _flag(argv, "reference-element", row.get("reference-element"))
            _flag(argv, "computation-id-from", row.get("computation-id-from"))
            _flag(argv, "extreme-wind-reference", row.get("extreme-wind-reference"))
            _flag(argv, "wind-turbine-type", row.get("wind-turbine-type"))
            calls.append(argv)

    else:  # pragma: no cover - SHEET_ORDER 约束
        raise BuildError("未知 sheet {}".format(sheet))
    return calls


# --- 编排 --------------------------------------------------------------------

INTERFACE_SCRIPTS = {
    "project": "mup_project_import.py",
    "site": "mup_site_import.py",
    "terrain": "mup_terrain_import.py",
    "weather": "mup_weather_import.py",
    "turbine": "mup_turbine_import.py",
    "element": "mup_element_import.py",
    "mapping": "mup_mapping_import.py",
    "cfd": "mup_cfd_import.py",
    "synthesis": "mup_synthesis_import.py",
}


# 探针 SQL 里的非 ASCII 无 N 前缀字面量（sqlcmd 通道 varchar 丢码，见 _n_prefix_literals）
_NON_ASCII_LITERAL = re.compile(r"(?<![NnA-Za-z_])'([^'\n]*[^\x00-\x7f][^'\n]*)'")


def _n_prefix_literals(sql: str) -> str:
    """探针 SQL 的非 ASCII 字面量补 N 前缀（通道级修复，不改 SQL 形状）。

    探针 owner（mup_section_readiness._literal）产出无 N 前缀字面量：ASCII 站点名
    （DEMO/test）一直无恙；非 ASCII 站点名走 varchar 字面量被按库排序规则转码成
    '???' → 探针恒 0 行（本机实机复现）。这里对最终 SQL 只补 N 前缀；owner 侧修法
    （_literal 直接产出 N'...'）待上游采纳。含 '' 转义且带非 ASCII 的站点名不在
    覆盖面（会在 run_probe 里以 unknown/0 计数显形，不静默）。
    """
    return _NON_ASCII_LITERAL.sub(lambda m: "N" + m.group(0), sql)


def _run_interface(script: str, argv: list[str], work_dir: Path,
                   runner: Optional[Callable] = None) -> dict:
    """调一个接口 CLI（--json 出口），返回 {exit_code, ok, message, issues, raw}。

    runner 可注入（测试用）；生产实现 = subprocess + sys.executable，cwd 固定脚本
    目录（接口模块按同目录 import 兄弟模块）。
    """
    command = [sys.executable, str(BASE_DIR / script), *argv]
    if runner is not None:
        return runner(script, command, work_dir)
    work_dir.mkdir(parents=True, exist_ok=True)
    completed = subprocess.run(command, capture_output=True, cwd=str(BASE_DIR),
                               timeout=1800, check=False)
    stdout = completed.stdout.decode("utf-8", errors="replace")
    parsed: dict[str, Any] = {}
    try:
        parsed = json.loads(stdout)
    except ValueError:
        start, end = stdout.find("{"), stdout.rfind("}")
        if start >= 0 and end > start:
            try:
                parsed = json.loads(stdout[start:end + 1])
            except ValueError:
                parsed = {}
    ok = bool(parsed.get("ok")) and completed.returncode == 0
    return {"exit_code": completed.returncode, "ok": ok,
            "message": parsed.get("message") or stdout.strip()[-400:],
            "code": parsed.get("code", ""),
            "issues": parsed.get("issues") or [],
            "data": parsed.get("data") or {},
            "stderr": completed.stderr.decode("utf-8", errors="replace")[-2000:]}


def _looks_dependency_shaped(result: dict) -> bool:
    """接口失败是否「前置对象不在」形状（PRECONDITION=7 或报文指名不存在/找不到）。

    仅用于 dry-run 的 expected-dry-run 分类，且必须叠加 produced_earlier 才降级；
    apply 模式一律按真失败停链，不做任何报文猜测。
    """
    if result.get("exit_code") == 7:
        return True
    message = str(result.get("message") or "")
    return ("不存在" in message) or ("找不到" in message)


def _probe_needs_site(output_probe: str) -> bool:
    """探针是否含 site 作用域成员（复合探针展开后任一成员 scope=site 即算）。

    global/none 作用域探针与站点无关，逐站点重复跑同一 SQL 只会制造重复计数；
    只有 site 作用域探针才需要按站点遍历（G1）。
    """
    members = sr.COMPOSITE_PROBES.get(str(output_probe)) or [str(output_probe)]
    return any((sr.probe_spec(m) or {}).get("scope") == "site" for m in members)


def _probe_sites(output_probe: str, sheet: str, rows: list[dict],
                 default_site: Optional[str]) -> list[Optional[str]]:
    """写后探针应跑的站点清单（G1：多站点不再坍缩 None）。

    · 探针不含 site 作用域成员 → [default_site]，跑一次；
    · site sheet 的行本身就是站点：站点名在 name 列（该 sheet 没有 site 列，
      步前预检的 row_sites 口径在这里拿不到站点，写后核验必须另按 name 取）；
    · 其余 sheet 按各行 site 列解析、缺省走 default_site（与步前预检同构）；
    · 一行站点都解析不出 → [default_site]：单站点=现状（default_site 单一）；
      多站点下 default_site=None 时 scope=site 探针按 unknown 如实上报（不再静默 ok）。
    """
    if not _probe_needs_site(output_probe):
        return [default_site]
    if sheet == "site":
        sites = list(dict.fromkeys(str(row["name"]) for row in rows if row.get("name")))
        return sites or [default_site]
    sites = sorted({(row.get("site") or default_site) for row in rows} - {None})
    return sites or [default_site]


def _load_manifest() -> dict:
    """装载 chain_manifest，并把 `excelOnlySections` 并回 sections 的内存副本。

    G4（mapping 板块契约收口）：mapping 只有数据层写者、GUI 没有对应板块键，
    所以契约写在 manifest 的 `excelOnlySections` 里而不是 `sections`——那里被
    mup_input_contract.validate_chain_manifest 用 SIMPLE_SECTIONS 当白名单，
    多出来的板块键会被判**致命**「未知板块」，WT_Launcher 直接弹窗阻止运行。
    并回内存副本后，owner（mup_section_readiness.preflight_sections）看到的就是
    一个正常板块：dependsOn/readyProbe/outputProbe 全走既有语义，owner 侧零改动、
    零新抽象。落盘的 manifest 文件形状不动（只增一个顶层键）。
    """
    manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    sections = manifest.setdefault("sections", {})
    for key, spec in (manifest.get("excelOnlySections") or {}).items():
        if key in sections or not isinstance(spec, dict):
            continue  # GUI 板块同名时以 sections 为准（不让 excel 面覆盖绑定契约）
        sections[key] = spec
    return manifest


def _reask_blocking_at_real_sites(manifest: dict, chain_keys: list[str], db: str,
                                  tables: dict, blocking: list[dict],
                                  advisories: list[dict], reader: Callable,
                                  titles: dict,
                                  default_site: Optional[str]) -> tuple[list[dict], list[dict]]:
    """把「按 default_site 问错了对象」的 blocking 项按行上的真实站点重问一遍。

    只在**该板块每一行的站点都是库内既有站点**（不是本工作簿要造的站点）时才重问：
      · 要造的站点本来就还不存在，问它 missing 是正常语义（owner 的「更早生产者会产它」
        降级已经处理过这种情形），重问只会把真缺块洗白；
      · 库里既有站点的产物是静态可查的，按它问才是问对了问题。
    重问用同一份 chain_keys（依赖顺序不变 ⇒ 降级口径一字不变），只取该板块的结果：
      · 重问后不再 blocking → 撤销这一项，换成一条如实的提示（写清按哪个站点重问的）；
      · 重问后仍 blocking → 照拦（问题问对了，结论可信）。
    """
    if not blocking:
        return blocking, advisories
    created = {str(row.get("name") or "").strip()
               for row in tables.get("site") or [] if row.get("name")}
    # created/default_site 一律用调用方已经算好的口径（site_names[0]），这里只补一个
    # 「本工作簿会造的站点集合」判据，不重新推导缺省站点——两处推导不一致就是新坑。
    # 板块 → 它每一行解析出的站点（缺省走 default_site）；全是外部站点才允许重问。
    per_section: dict[str, list[str]] = {}
    external_only: dict[str, bool] = {}
    for sheet, section, _probe in CHAIN:
        if not section:
            continue
        for row in tables.get(sheet) or []:
            site = str(row.get("site") or "").strip() or (default_site or "")
            bucket = per_section.setdefault(section, [])
            if site and site not in bucket:
                bucket.append(site)
    for section, sites in per_section.items():
        external_only[section] = bool(sites) and all(
            site not in created for site in sites)

    cache: dict[str, tuple[list[dict], list[dict]]] = {}
    kept: list[dict] = []
    extra: list[dict] = list(advisories)
    for item in blocking:
        section = str(item.get("section") or "")
        if not external_only.get(section):
            kept.append(item)
            continue
        still_missing = False
        asked: list[str] = []
        for site in per_section[section]:
            if site not in cache:
                cache[site] = sr.preflight_sections(manifest, chain_keys, db, site,
                                                    reader, titles=titles)
            asked.append(site)
            if any(str(hit.get("section") or "") == section
                   for hit in cache[site][0]):
                still_missing = True
        if still_missing:
            kept.append(item)
            continue
        extra.append({"section": section, "kind": "retargeted", "probe": item.get("probe"),
                      "message": "板块「{}」的缺块判据是按队列站点问的（问错了对象）："
                                 "按行上引用的库内站点 {} 重问已 ready，放行（{}）".format(
                                     titles.get(section, section), "、".join(asked),
                                     item["message"][:120])})
    return kept, extra


def _rollback_artifact(result: dict, work_dir: Path) -> tuple[Optional[str], Optional[dict]]:
    """一次接口调用留下了什么回滚产物（G3：manifest 必须把每步路径记全）。

    接口负载里 `data.rollback` 的形状本来就不统一，这里一次收口：
      · 字符串路径（terrain/weather/element/mapping/cfd/synthesis 成功态）→ 直接用；
      · dict（写后校验失败、接口自己已经执行过 rollback）→ 记 auto_rollback，
        路径另从 out_dir/rollback.sql 取；
      · 缺失（project/site 两个接口的成功负载只报 out_dir）→ 按接口约定
        「rollback.sql 就落在 --out-dir 里」兜底推导，再退一步用编排器自己给的
        work_dir。两处都不存在 → 返回 None，调用方把这一步如实记进 rollback_gaps，不静默。
    """
    data = result.get("data") or {}
    auto: Optional[dict] = None
    raw = data.get("rollback")
    candidates: list[Path] = []
    if isinstance(raw, dict):
        auto = raw
    elif isinstance(raw, str) and raw.strip():
        candidates.append(Path(raw.strip()))
    if data.get("out_dir"):
        candidates.append(Path(str(data["out_dir"])) / "rollback.sql")
    candidates.append(Path(work_dir) / "rollback.sql")
    for candidate in candidates:
        try:
            if candidate.is_file():
                return str(candidate), auto
        except OSError:  # pragma: no cover - 路径非法/网络盘抖动，如实当成没找到
            continue
    return None, auto


# --- export_result 数据层执行分支（2026-11-08 接入） ---------------------------------
# 为什么不走 _run_interface：mup_offline_export.py 没有编排器约定的 --json ok 负载，
# 也没有接口脚本的 rollback.sql 面（导出只读 Vault/LocalDB、零库写）；该模块本轮只读
# 不改，故在编排层开专用分支，执行通道经 case_resolver / export_runner 注入（测试替身
# 同款接口，与 runner/query_rows 的注入习惯一致）。

def _default_case_resolver(case_token: str,
                           vault_root: Optional[str]) -> tuple[str, str]:
    """生产解析通道：mup_offline_export.resolve_case_prefix（站点名/GUID → Vault CaseGUID）。

    默认不启用「Vault 唯一 Case」兜底（fail-closed：多项目时绝不悄悄导错对象）；
    解析不到时把 note 带回给用户，并提示在 case 列直接给 CaseGUID。生产 LocalDB 只 SELECT。
    """
    import mup_offline_export
    return mup_offline_export.resolve_case_prefix(case_token, vault_root)


def _production_vault_root() -> Optional[Path]:
    """生产 vault 根（只读解析，mup_weather_import._prod_vault_root 同款链）。

    仅供 export 通道「--vault-root 不得指向生产 vault」守卫做路径比对，不做任何写
    动作；解析不出（未装 MUP / 无 local_*）返回 None，守卫随之不拦——没有生产 vault
    就不存在「指到它」这回事。
    """
    try:
        import mup_paths  # 复用既有解析链（env → ini → 盘符探测），不缓存
        base = mup_paths.vault_root(None) or mup_paths.newest_local(mup_paths.data_root())
        return Path(base) if base else None
    except Exception:  # noqa: BLE001 — 解析失败按「无生产 vault」处理，不拦正常导出
        return None


def _dry_run_export_check(job: dict) -> dict:
    """dry-run 的可导出性判据：.wrp 在场 + 命名/覆盖无冲突。只读 Vault，不落盘、不建目录。"""
    import mup_matrix_expander
    import mup_offline_export

    try:
        wrp_path = mup_matrix_expander.discover_wrp(
            case=job["case"], synthesis=int(job["synthesis"]),
            vault=job.get("vault_root"))
    except Exception as exc:  # noqa: BLE001 — MatrixExpandError 等统一回不明成功
        return {"ok": False, "exit_code": 2, "code": "export",
                "message": "可导出性检查失败：{}".format(exc)}
    names = mup_offline_export.build_output_names(job["name"], int(job["synthesis"]))
    out = Path(job["output_dir"])
    try:
        conflicts = [value for value in names.values() if (out / value).exists()]
    except OSError as exc:
        return {"ok": False, "exit_code": 2, "code": "export",
                "message": "输出目录不可判定：{}".format(exc)}
    if conflicts and not job.get("overwrite"):
        return {"ok": False, "exit_code": 2, "code": "export",
                "message": "apply 将被拒绝：输出目录已有同名文件 {}（给 overwrite=true 或换目录）"
                           .format("、".join(conflicts[:3]))}
    return {"ok": True, "exit_code": 0, "code": "export",
            "message": "dry-run：可导出性已核（{} 在场、命名/覆盖无冲突），未落盘"
                       .format(wrp_path.name)}


def _default_export_runner(job: dict) -> dict:
    """生产执行通道：apply 才调 mup_offline_export.export_case 落盘（dry-run 走 _dry_run_export_check）。

    context 缺省走 LocalDB build_context 降级尝试（与 GUI 离线导出同款语义：失败只降级
    不阻断，导出 manifest 自己会记 context_missing）。生产库只 SELECT。
    """
    import mup_offline_export

    if job.get("dry_run"):
        return _dry_run_export_check(job)

    context = job.get("context_path")
    context_note = ""
    if not context:
        try:
            import mup_context_db
            import mup_excel_export_p1
            build = mup_context_db.build_context(job["case"], int(job["synthesis"]))
            context = mup_excel_export_p1.ExportContext.from_dict(build.data)
            if build.missing:
                context_note = "；LocalDB 元数据缺 {} 项".format(len(build.missing))
        except Exception as exc:  # noqa: BLE001 — 元数据不可用只降级（GUI 同款）
            context = None
            context_note = "；LocalDB 元数据不可用（{}）".format(exc)
    try:
        result = mup_offline_export.export_case(
            job["output_dir"], case=job["case"], synthesis=int(job["synthesis"]),
            name=job["name"], context=context,
            overwrite=bool(job.get("overwrite")), vault=job.get("vault_root"))
    except Exception as exc:  # noqa: BLE001 — OfflineExportError/MatrixExpandError/ExportError/OSError 一律不明成功
        return {"ok": False, "exit_code": 2, "code": "export", "message": str(exc)}
    return {"ok": True, "exit_code": 0, "code": "export",
            "message": "五件套+manifest 已生成（{} 个文件）→ {}{}".format(
                len(result.files), job["output_dir"], context_note),
            "files": {key: str(path) for key, path in result.files.items()},
            "warnings": list(result.warnings)}


def _export_job_from_row(row: dict, default_site: Optional[str],
                         base_dirs: list[Path]) -> tuple[dict, Optional[str]]:
    """行 → 导出 job + 静态错误（None=可执行）。只读行内事实，不触库、不触 Vault。

    P3-R2（2026-11-08 复审）：name 净化不能只活在 validate_tables——本函数与
    _run_export_result_step 被直调时（测试/上层编排的合法用法）同样要 fail-closed，
    否则 "..\\..\\escape" 这类前缀会把五件套写出 output-dir（探针按同一拼接核验，
    发现不了）。判据与 validate_tables 同款（不允许路径分隔符/盘符、Path(name).name
    必须等于自身），对**生效名**（name 列缺省=解析令牌）再判一次。
    """
    case_token = str(row.get("case") or row.get("site") or default_site or "").strip()
    output_dir = row.get("output-dir")
    errors: list[str] = []
    if not case_token:
        errors.append("Case 身份无法解析：case/site 列都为空且无 default_site")
    if not output_dir:
        errors.append("output-dir 缺失（五件套落盘目录）")
    if row.get("synthesis") in (None, ""):
        errors.append("synthesis 缺失")
    name = str(row.get("name") or "").strip() or case_token
    if Path(name).name != name or any(ch in name for ch in ("/", "\\", ":")):
        errors.append("name={!r} 只能是文件名前缀（不允许路径分隔符/盘符，"
                      "防止五件套写出 output-dir）".format(name))
    if errors:
        return {}, "；".join(errors)
    context = row.get("context")
    return {
        "case_token": case_token,
        "synthesis": row["synthesis"],
        "name": name,
        "output_dir": str(_resolve_output_path(str(output_dir), base_dirs)),
        "context_path": str(_resolve_path(str(context), base_dirs)) if context else None,
        "overwrite": bool(row.get("overwrite")),
        "row": row["_row"],
    }, None


def _run_export_result_step(step: dict, rows: list[dict], *, db: str, apply: bool,
                            default_site: Optional[str], base_dirs: list[Path],
                            vault_root: Optional[str], reader: Callable,
                            output_probe: str, call_index: int,
                            export_runner: Optional[Callable],
                            case_resolver: Optional[Callable],
                            allow_production_vault_readonly: bool = False) -> list[dict]:
    """export_result 步的专用执行分支：填好 step，返回 rollback_plan 追加段。

    每行=一次导出：身份解析 fail-closed（resolve_case_prefix，不给唯一 Case 兜底）→
    dry-run 只判可导出性 / apply 真导出（export_case 落五件套+manifest）→ apply 成功后
    跑写后文件面探针（五件套+manifest 存在且 sha256 自洽）。任一行失败 → 步 failed
    停链（行=声明意图，不静默：G2 同哲学）。导出零库写 ⇒ 无 rollback.sql，rollback_plan
    记 no_db_writes 段（rollback_sequence 跳过），undo=删输出目录下的导出文件。
    """
    runner = export_runner or _default_export_runner
    resolver = case_resolver or _default_case_resolver
    rollback_entries: list[dict] = []
    # P3-9（2026-11-08 复审）：--vault-root 的帮助文案写着「不得指向生产 vault」，但
    # 此前只有 weather 的写通道有同款守卫（mup_weather_import 内），export 只读通道
    # 无任何代码兜——副本 vault 场景会把「读错源」静默落到生产 vault。与 weather 同款
    # resolve 后比对；命中即 fail-closed 拒跑本步（dry-run 同拒），确需只读导出时
    # 显式给 --allow-production-vault-readonly。
    if vault_root and not allow_production_vault_readonly:
        prod_root = _production_vault_root()
        try:
            same = bool(prod_root) and Path(vault_root).resolve() == prod_root.resolve()
        except OSError:  # pragma: no cover — 路径非法/盘不可达，按「不是生产 vault」放行
            same = False
        if same:
            step["status"] = "failed"
            step["reason"] = (
                "--vault-root={!r} 指向生产 vault（{}）：export 通道拒绝读生产源；"
                "如确需只读导出，请显式加 --allow-production-vault-readonly".format(
                    vault_root, prod_root))
            return rollback_entries
    for offset, row in enumerate(rows):
        order = call_index + offset + 1
        where = "export_result 第 {} 行".format(row["_row"])
        job, static_error = _export_job_from_row(row, default_site, base_dirs)
        if static_error:
            step["status"] = "failed"
            step["reason"] = "{}：{}".format(where, static_error)
            return rollback_entries  # 静态错误：本行没跑，后续行也无从谈起
        resolved, note = resolver(job["case_token"], vault_root)
        if not resolved:
            step["status"] = "failed"
            step["reason"] = ("{}：Case 身份解析失败 case_token={!r}（{}）——"
                              "可在 case 列直接给 CaseGUID".format(
                                  where, job["case_token"], note))
            return rollback_entries
        job["case"] = resolved
        # 协调者复核修复：--vault-root 必须随 job 进执行通道（export_case/discover_wrp
        # 的 vault= 形参），否则解析用副本 vault、取 .wrp 却回落到默认（生产）vault，
        # 与 CLI 帮助“export_result 的 .wrp 发现同源”相悖——副本 vault 场景会静默导错源。
        job["vault_root"] = vault_root
        job["dry_run"] = not apply
        result = runner(job)
        entry = {"job": {key: job[key] for key in
                         ("case_token", "case", "synthesis", "name", "output_dir",
                          "context_path", "overwrite", "dry_run", "vault_root")},
                 "exit_code": result.get("exit_code", 0 if result.get("ok") else 2),
                 "ok": bool(result.get("ok")), "code": "export",
                 "message": str(result.get("message") or ""),
                 "rollback": None}  # 导出无库写：没有 rollback.sql，undo=删输出文件
        if result.get("warnings"):
            entry["warnings"] = result["warnings"]
        step["calls"].append(entry)
        rollback_entries.append({
            "order": order, "sheet": "export-result", "section": step["section"],
            "mode": "apply" if apply else "dry-run", "db": db, "sql_path": None,
            "exists": False, "interface_ok": bool(result.get("ok")),
            "auto_rollback": None, "no_db_writes": True,
            "undo_hint": "文件面产物（五件套+manifest）在 {}：无 rollback.sql，"
                         "清理=删除该目录下的导出文件".format(job["output_dir"])})
        if not result.get("ok"):
            step["status"] = "failed"
            step["reason"] = "{}：导出失败——{}".format(where, entry["message"])
            return rollback_entries
        if apply:
            # 写后核验走注册表里的文件面探针（params=行级 output_dir/name/synthesis/case；
            # DB 探针不消费 params，reader 在此仅为签名统一）。
            probe_hits = sr.run_probe(reader, db, output_probe, None,
                                      params={"output_dir": job["output_dir"],
                                              "name": job["name"],
                                              "synthesis": job["synthesis"],
                                              "case": job["case"]})
            step["probes"].setdefault("output", []).extend(
                {"site": job["case_token"], "probe": hit["probe"],
                 "status": hit["status"], "count": hit["count"]}
                for hit in probe_hits)
            hard = [hit for hit in probe_hits
                    if hit["status"] == "missing" and not hit["soft"]]
            unknowns = [hit for hit in probe_hits if hit["status"] == "unknown"]
            if hard:
                step["status"] = "failed"
                step["reason"] = "{}：写后探针 missing——{}".format(
                    where, "；".join(hit["boundary"] or hit["label"] for hit in hard))
                return rollback_entries
            if unknowns:
                entry["probe_unknown"] = "；".join(
                    hit["boundary"] or hit["probe"] for hit in unknowns)
                # 与既有 DB 探针路径同语义：unknown 不拦，但 step.reason 必须如实留痕
                # （此前只写在 calls[].probe_unknown，报告顶层看不见——复审 P3-1）。
                step["reason"] = "写后探针 unknown（不拦）：{}".format(entry["probe_unknown"])
    step["status"] = "ok"
    return rollback_entries


def run_chain(excel_path: Path, db: str, apply: bool, out_dir: Path,
              vault_root: Optional[str] = None, mup_dir: Optional[str] = None,
              query_rows: Optional[Callable] = None,
              runner: Optional[Callable] = None,
              export_runner: Optional[Callable] = None,
              case_resolver: Optional[Callable] = None,
              allow_production_vault_readonly: bool = False) -> dict:
    """主编排：校验 → 全链预检 → 按序调接口 → 探针闸 → manifest。

    export_runner / case_resolver（2026-11-08）：export_result 步的执行与解析通道，
    生产实现见 _default_export_runner / _default_case_resolver，测试可注入替身。
    allow_production_vault_readonly（P3-9）：显式允许 export 步的 --vault-root 指向
    生产 vault（只读导出；缺省拒，fail-closed）。
    """
    mode = "apply" if apply else "dry-run"
    tables, parse_warnings, base_dirs = parse_workbook(excel_path)

    base_reader = query_rows or sr.default_query_rows

    def reader(db: str, sql: str) -> list:
        """只读读通道：探针 owner 通道 + 非 ASCII 字面量 N 前缀通道修复。"""
        return base_reader(db, _n_prefix_literals(sql))

    errors, warnings = validate_tables(tables, base_dirs, query_rows=reader, db=db)
    if errors:
        return {"ok": False, "mode": mode, "db": db, "excel": str(excel_path),
                "errors": errors, "warnings": parse_warnings + warnings,
                "steps": [], "stopped": "校验失败（fail-closed，未调任何接口）",
                "rollback_plan": [], "rollback_gaps": []}

    warnings = parse_warnings + warnings
    site_names = [row["name"] for row in tables["site"] if row.get("name")]
    default_site = site_names[0] if len(site_names) == 1 else None

    # 全链预检：keys 一次给全 → dependsOn 的「生产者在本队列更早位置」降级语义
    # 由 owner（mup_section_readiness）实现，编排器不重新解释依赖。
    # P3-3 后 project/site 两步同属 manifest 板块「project」——去重，避免同一板块
    # 被预检两遍出双份 blocking/advisory。
    manifest = _load_manifest()
    titles = {key: spec.get("title", key) for key, spec in manifest["sections"].items()}
    chain_keys = list(dict.fromkeys(
        section for sheet, section, _ in CHAIN if section and tables[sheet]))
    blocking, advisories = sr.preflight_sections(manifest, chain_keys, db,
                                                 default_site, reader, titles=titles)
    # 链级预检只按 default_site 问了一次。当同一个工作簿既建「本队列要造的站点」、
    # 又引用「库里已经存在的站点」（样例工作簿：新建站 + 综合行克隆 DEMO 的综合5）时，
    # 后者的判据会被问错对象——按新站查既有综合，必然 missing，于是整条链被拦在起跑线。
    # 修法（G5）：把 blocking 项按「该板块的行真正引用的库内站点」重问一遍（keys 仍是
    # 全链，dependsOn 的「更早生产者」降级语义一字不改），重问到 ready 就撤销该项、
    # 留下如实提示；重问仍 missing 就照拦。库内站点是否存在由 site_case_rows 自己判，
    # 不在这件事上加新抽象。
    blocking, advisories = _reask_blocking_at_real_sites(
        manifest, chain_keys, db, tables, blocking, advisories, reader, titles,
        default_site)
    for item in blocking:
        warnings.append("[预检-blocking] " + item["message"])
    for item in advisories:
        warnings.append("[预检-提示] " + item["message"])
    if blocking:
        return {"ok": False, "mode": mode, "db": db, "excel": str(excel_path),
                "errors": [], "warnings": warnings, "steps": [],
                "stopped": "全链预检 blocking（{} 项）——见 warnings 逐条边界".format(len(blocking)),
                "rollback_plan": [], "rollback_gaps": []}

    steps: list[dict] = []
    stopped: Optional[str] = None
    call_index = 0
    # G3：按执行顺序记录每一次调用留下的 rollback.sql（级联回滚吃这个序列，逆序跑）。
    rollback_plan: list[dict] = []
    rollback_gaps: list[str] = []
    # dry-run 专用：依赖「本 workbook 更早 sheet 将创建的对象」的步骤在 dry-run 里
    # 必然解析失败（库态不变），这不是编排错误——单列 expected-dry-run，不告失败。
    produced_earlier: set[str] = set()
    for sheet, section, output_probe in CHAIN:
        rows = tables.get(sheet) or []
        if not rows:
            steps.append({"sheet": sheet, "section": section, "rows": 0, "status": "skipped"})
            continue
        step: dict[str, Any] = {"sheet": sheet, "section": section, "rows": len(rows),
                                "status": "pending", "calls": [], "probes": {}}
        if apply and section:
            # 步前实时预检（apply 才有意义：dry-run 库态不变，全链预检已报过）。
            # 站点作用域探针一问一名（P2-1）：多站点交叉引用时不再把站点坍缩成 None——
            # 那会让全 site 探针 unknown→advisory→cfd 被真放行；改为逐站点各预检一遍，
            # 每条 argv 自己的 site 必须各自过闸，任一站点 blocking 即拦。
            row_sites = sorted({(row.get("site") or default_site) for row in rows} - {None})
            ready_blocking, ready_advisories = [], []
            for probe_site in (row_sites or [default_site]):
                blocking_i, advisories_i = sr.preflight_sections(
                    manifest, [section], db, probe_site, reader, titles=titles)
                ready_blocking.extend(blocking_i)
                ready_advisories.extend(advisories_i)
            step["probes"]["ready"] = [item["message"] for item in
                                       (ready_blocking + ready_advisories)]
            if ready_blocking:
                step["status"] = "failed"
                step["reason"] = "readyProbe blocking：" + ready_blocking[0]["message"]
                steps.append(step)
                stopped = "步骤 {} 就绪预检未过".format(sheet)
                break

        if sheet == "export-result":
            # 专用分支（不走 build_argv/_run_interface，理由见 CHAIN 注释与本文件头）。
            # 终末步：call_index 推进只为 rollback_plan 的 order 可读，不再有后续调用。
            rollback_plan.extend(_run_export_result_step(
                step, rows, db=db, apply=apply, default_site=default_site,
                base_dirs=base_dirs, vault_root=vault_root, reader=reader,
                output_probe=output_probe, call_index=call_index,
                export_runner=export_runner, case_resolver=case_resolver,
                allow_production_vault_readonly=allow_production_vault_readonly))
            call_index += len(rows)
            steps.append(step)
            if step["status"] == "ok":
                continue  # 导出不产库对象，不进 produced_earlier（它不是任何下游的生产者）
            if apply:
                stopped = ("步骤 {} 失败——停链（后续步骤未执行；导出无库写、无 rollback.sql，"
                           "undo=删除输出目录下的导出文件，见 steps[].calls[].job）".format(sheet))
                break
            continue

        argv_sets = build_argv(sheet, rows, db, apply, default_site, base_dirs,
                               vault_root, mup_dir)
        step_ok = True
        for argv in argv_sets:
            call_index += 1
            work_dir = out_dir / mode / "{}-{}".format(sheet, call_index)
            argv_full = [*argv, "--db", db, "--out-dir", str(work_dir), "--json"]
            if apply:
                argv_full.append("--apply")
            result = _run_interface(INTERFACE_SCRIPTS[sheet], argv_full, work_dir,
                                    runner=runner)
            entry = {"argv": argv_full, "exit_code": result["exit_code"],
                     "ok": result["ok"], "message": result["message"],
                     "code": result["code"]}
            if result.get("issues"):
                entry["issues"] = result["issues"]
            sql_path, auto_rollback = _rollback_artifact(result, work_dir)
            entry["rollback"] = sql_path  # None 也照样写出来：缺了要看得见，不静默
            if auto_rollback is not None:
                entry["auto_rollback"] = auto_rollback
            rollback_plan.append({"order": call_index, "sheet": sheet,
                                  "section": section, "mode": mode, "db": db,
                                  "sql_path": sql_path,
                                  "exists": bool(sql_path),
                                  "interface_ok": bool(result["ok"]),
                                  "auto_rollback": auto_rollback})
            # 缺口只记「这次调用真写了库、却找不到撤销面」。失败的调用没提交（或接口
            # 已经自己按 rollback.sql 撤过），把它算成缺口会在回滚时把整条序列卡死。
            if sql_path is None and apply and result["ok"]:
                rollback_gaps.append(
                    "第 {} 次调用（sheet={}）没有可定位的 rollback.sql：接口负载没报路径，"
                    "编排器给的 --out-dir 与接口自报 out_dir 里也没有该文件；"
                    "本步已写库的产物不能经 --rollback-manifest 自动清理，请手工处理"
                    .format(call_index, sheet))
            step["calls"].append(entry)
            if not result["ok"]:
                if not apply and _looks_dependency_shaped(result) and produced_earlier:
                    step["status"] = "expected-dry-run"
                    step["reason"] = ("接口解析不到前置对象（报文：{}）——dry-run 不写库，"
                                      "更早 sheet 将在 apply 模式按序创建"
                                      .format(result["message"][:80]))
                    step_ok = False
                    break
                step["status"] = "failed"
                step["reason"] = "接口退出码 {}：{}".format(result["exit_code"],
                                                          result["message"])
                step_ok = False
                break

        if step_ok and apply:
            # G1 写后探针逐站点（2026-11-06 批次A）：site 作用域探针按本 sheet 各行站点
            # 各跑一遍 output_probe——多站点工作簿曾把站点坍缩成 None（default_site=None），
            # scope=site 探针全 unknown，再被 elif any(unknown) 当 ok 放行，写后核验形同
            # 虚设；单站点保持 default_site 单一（行为不回归）。任一站点 missing 且非 soft
            # → failed；unknown 仍不硬拦（接口自身 verify 已过），但必须如实记入 reason，
            # 不再静默 ok。
            probe_hits: list[tuple[Optional[str], dict]] = []
            for probe_site in _probe_sites(output_probe, sheet, rows, default_site):
                for result_row in sr.run_probe(reader, db, output_probe, probe_site):
                    probe_hits.append((probe_site, result_row))
            step["probes"]["output"] = [
                {"site": site, "probe": r["probe"], "status": r["status"], "count": r["count"]}
                for site, r in probe_hits]
            hard_missing = [(site, r) for site, r in probe_hits
                            if r["status"] == "missing" and not r["soft"]]
            if hard_missing:
                step["status"] = "failed"
                step["reason"] = "写后探针 missing：{}".format("; ".join(
                    "[{}] {}".format(site, r["label"]) for site, r in hard_missing))
                step_ok = False
            else:
                unknowns = [(site, r) for site, r in probe_hits
                            if r["status"] == "unknown"]
                step["status"] = "ok"
                if unknowns:
                    step["reason"] = "写后探针 unknown（接口自身 verify 已过；不拦，见 probes）：{}".format(
                        "; ".join("[{}] {}".format(site, r["probe"])
                                  for site, r in unknowns))
        elif step_ok:
            step["status"] = "ok"
        steps.append(step)
        if step_ok:
            produced_earlier.add(sheet)
            continue
        if apply:
            stopped = ("步骤 {} 失败——停链（后续步骤未执行；每一步的 rollback.sql 见 "
                       "steps[].calls 与 rollback_plan，清理半途中断的副本库用 "
                       "`--rollback-manifest <manifest> --apply`）".format(sheet))
            break
        # dry-run：继续把后续步骤的静态图景跑完（各自独立 dry-run，互不写库）
    if not apply:
        genuine = [s for s in steps if s.get("status") == "failed"]
        if genuine:
            stopped = "dry-run 有 {} 个真实失败步骤（与前置缺对象无关），见 steps".format(len(genuine))
    else:
        genuine = []

    ok = stopped is None
    return {"ok": ok, "mode": mode, "db": db, "excel": str(excel_path),
            "errors": [], "warnings": warnings, "steps": steps,
            "stopped": stopped,
            # G3：级联回滚的输入。顺序=执行顺序（回滚时逆序跑），只含真跑过的调用。
            "rollback_plan": rollback_plan, "rollback_gaps": rollback_gaps}


# --- G3：级联回滚（把半途中断的副本库清干净） ------------------------------

def rollback_sequence(manifest_report: dict) -> tuple[list[dict], list[str]]:
    """从 excel_build_manifest.json 负载里取出「按执行顺序的回滚段落」。

    返回 (segments, gaps)。segments 每项 {order, sheet, mode, db, sql_path}，
    gaps 是「该步有写库动作但找不到 rollback.sql」的如实清单（不静默）。

    两条来源，新旧兼容：
      · `rollback_plan`（G3 起每次运行都写）；
      · 老 manifest 没这个键 → 退回 `steps[].calls[].rollback`，那是 G3 之前
        唯一被记下来的路径（project/site 两步当年根本没记）。
        老负载没有 per-call mode，用顶层 `mode` 当整次运行的口径：dry-run 的老
        manifest 一段都不撤（它没写库，照 rollback.sql 跑 DELETE 只会删掉既有对象）。
    筛选口径有两条，都为「清理」这件事本身可信：
      · 只保留 apply 段落——dry-run 不写库，回滚它没有意义（真去跑 dry-run 产物里的
        DELETE 反而会把库里既有对象删掉）；
      · apply 段落里没有 rollback.sql 路径的**不进序列**：那要么根本没写库（失败
        的调用），要么是无撤销面的写库。前者撤不到东西是正常的，后者转成 gaps 如实
        报。把它们当段落执行只会让整条逆序清理卡在一个空路径上，反而盖住真该撤的段。
    """
    gaps = list(manifest_report.get("rollback_gaps") or [])
    segments: list[dict] = []

    def _take(order: Any, sheet: Any, section: Any, mode: Any, db: Any,
              path: Any, wrote: bool) -> None:
        if str(mode or "apply") != "apply":
            return
        if path:
            segments.append({"order": order, "sheet": sheet, "section": section,
                             "mode": mode, "db": db, "sql_path": str(path)})
        elif wrote:
            gaps.append("第 {} 段（sheet={}）写了库却没有 rollback.sql 路径："
                        "这一段本工具撤不掉，请手工核对".format(order, sheet))

    plan = manifest_report.get("rollback_plan")
    if isinstance(plan, list) and plan:
        for item in plan:
            if item.get("no_db_writes"):
                continue  # export_result 等文件面调用：零库写、无 rollback.sql，无撤销面可记
            _take(item.get("order"), item.get("sheet"), item.get("section"),
                  item.get("mode", "apply"), item.get("db"), item.get("sql_path"),
                  bool(item.get("interface_ok", True)))
        return segments, gaps

    legacy_mode = str(manifest_report.get("mode") or "apply")
    for step in manifest_report.get("steps") or []:
        # 老 manifest 没有 per-call mode，也没有 per-call db：退回整次运行的口径。
        # 顶层 mode=dry-run 时必须一段都不撤——dry-run 也产 rollback.sql，但库里
        # 什么都没写，照文件跑 DELETE 反而会把库里既有对象删掉。
        for call in step.get("calls") or []:
            _take(len(segments) + 1, step.get("sheet"), step.get("section"),
                  call.get("mode") or legacy_mode,
                  call.get("db") or manifest_report.get("db"), call.get("rollback"),
                  bool(call.get("ok", True)))
    return segments, gaps


def run_rollback(manifest_path: Path, sql_runner: Optional[Callable] = None,
                 db: Optional[str] = None) -> dict:
    """按 excel_build_manifest.json **逆序**执行各步 rollback.sql（G3 一键清理）。

    语义与红线：
      · 目标库取 manifest 里的 `db`（可 --db 覆盖），必须过生产库硬拒 + 白名单两道
        守卫——回滚是写操作，不因「只是清理」放宽；
      · 段落 = rollback_sequence()，按 order **倒着**跑（FK 逆序：后建的先撤）；
      · 编排器逐字转发接口自产的 rollback.sql，不拼一条业务 SQL、不改一个字节；
      · 不假装原子：首个失败/缺文件即停，剩下的段落如实标 `not-run` 交人工；
      · 缺文件、空文件、执行失败都进 errors 上抛给调用方，退出码非 0。
    返回负载 {ok, mode:'rollback', db, manifest, segments(逆序执行序), stopped,
    gaps}，调用方（main）负责落盘 rollback_report.json。
    """
    try:
        report = json.loads(Path(manifest_path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return {"ok": False, "mode": "rollback", "db": db or "",
                "manifest": str(manifest_path), "segments": [],
                "errors": ["manifest 读取失败: {}".format(exc)], "stopped": "manifest 不可用"}
    if not isinstance(report, dict):
        return {"ok": False, "mode": "rollback", "db": db or "",
                "manifest": str(manifest_path), "segments": [],
                "errors": ["manifest 根节点必须是对象"], "stopped": "manifest 形状不对"}

    target_db = str(db or report.get("db") or "").strip()
    if not target_db:
        return {"ok": False, "mode": "rollback", "db": "", "manifest": str(manifest_path),
                "segments": [], "errors": ["manifest 里没有目标库名，且没给 --db"],
                "stopped": "目标库未知——拒绝回滚"}
    if is_prod_db(target_db):
        return {"ok": False, "mode": "rollback", "db": target_db,
                "manifest": str(manifest_path), "segments": [],
                "errors": ["生产库 {} 硬拒：回滚是写操作，只允许白名单副本库".format(target_db)],
                "stopped": "生产库拒绝"}
    if not apply_ok(target_db):
        return {"ok": False, "mode": "rollback", "db": target_db,
                "manifest": str(manifest_path), "segments": [],
                "errors": ["目标库 {} 不在白名单（须以 _verify/_test/_sandbox 结尾）".format(target_db)],
                "stopped": "白名单拒绝"}

    segments, gaps = rollback_sequence(report)
    runner = sql_runner or default_sql_runner
    executed: list[dict] = []
    stopped: Optional[str] = None
    for segment in reversed(segments):
        item = {"order": segment.get("order"), "sheet": segment.get("sheet"),
                "section": segment.get("section"), "db": target_db,
                "sql_path": segment.get("sql_path"), "status": "pending"}
        executed.append(item)
        path = segment.get("sql_path")
        if not path:
            item["status"] = "missing"
            item["message"] = "该步没有 rollback.sql 记录（见 manifest gaps），无法自动回滚"
            stopped = "第 {} 段（sheet={}）缺 rollback.sql 记录——停在这里".format(
                item["order"], item["sheet"])
            break
        try:
            sql = Path(path).read_text(encoding="utf-8")
        except (OSError, ValueError) as exc:
            item["status"] = "missing"
            item["message"] = "rollback.sql 读不到: {}（{}）".format(path, exc)
            stopped = "第 {} 段 rollback.sql 不可读——停在这里".format(item["order"])
            break
        if not sql.strip():
            # 空文件 = 该步本来就没有撤销面（例如零删除的计划）：如实记录，不算失败。
            item["status"] = "empty"
            item["message"] = "rollback.sql 是空文件，无需执行"
            continue
        result = runner(target_db, sql) or {}
        item["exit_code"] = result.get("exit_code")
        item["message"] = str(result.get("message") or "")[-500:]
        if result.get("ok"):
            item["status"] = "ok"
            continue
        item["status"] = "failed"
        stopped = "第 {} 段（sheet={}）rollback.sql 执行失败——停在这里，后续未跑".format(
            item["order"], item["sheet"])
        break
    if stopped:
        done = {e["order"] for e in executed}
        # 剩下的段落按同一逆序口径列出来（越靠后建的越该先撤），状态如实记 not-run。
        for segment in [s for s in reversed(segments) if s.get("order") not in done]:
            executed.append({"order": segment.get("order"), "sheet": segment.get("sheet"),
                             "section": segment.get("section"), "db": target_db,
                             "sql_path": segment.get("sql_path"), "status": "not-run",
                             "message": "前一段失败/缺文件，本段未执行（人工决定）"})
    errors = ["[{}] {}".format(e["order"], e.get("message") or e["status"])
              for e in executed if e["status"] in ("missing", "failed", "not-run")]
    errors.extend("[gap] " + text for text in gaps)
    return {"ok": stopped is None and not gaps, "mode": "rollback", "db": target_db,
            "manifest": str(manifest_path), "segments": executed,
            "errors": errors, "gaps": gaps, "stopped": stopped}


def default_sql_runner(db: str, sql: str) -> dict:
    """生产回滚执行通道：接口自己用的那条 sqlcmd 通道（mw._run_sql），原样转发。"""
    ok, out, err = mw._run_sql(db, sql, timeout=600)
    return {"ok": bool(ok), "exit_code": 0 if ok else 1,
            "message": (out or err or ("ok" if ok else "sqlcmd 失败"))[-500:]}


# --- CLI ---------------------------------------------------------------------

# --- 回滚 CLI（G3）：从 main() 分出去，主链入口的面不变 --------------------

def _rollback_entry(manifest_path: Path, apply: bool, db: Optional[str],
                    as_json: bool = False) -> int:
    """`--rollback-manifest`：默认只列逆序序列（不写库），加 --apply 才真执行。

    与主链同口径：默认干跑、--apply 才动库。这里「动库」= 按逆序执行接口自产的
    rollback.sql（DELETE 段），所以同样吃生产库硬拒 + 白名单两道守卫。
    `--json` 同样与主链同口径：成功路径的 stdout 只有一个 JSON 负载（脚本化调用用）。
    """
    if not manifest_path.is_file():
        print("[FAIL] manifest 不存在: {}".format(manifest_path))
        return EXIT_INPUT
    try:
        report = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        print("[FAIL] manifest 读取失败: {}".format(exc))
        return EXIT_INPUT
    if not isinstance(report, dict):
        print("[FAIL] manifest 根节点必须是对象")
        return EXIT_INPUT
    target_db = str(db or report.get("db") or "").strip()
    if not target_db:
        print("[FAIL] manifest 里没有目标库名，且没给 --db：拒绝回滚（不知道要清哪个库）")
        return EXIT_INPUT
    if is_prod_db(target_db):
        print("[FAIL] 生产库 {} 硬拒：回滚是写操作，只允许白名单副本库".format(target_db))
        return EXIT_INPUT
    if not apply_ok(target_db):
        print("[FAIL] 目标库 {} 不在白名单（须以 _verify/_test/_sandbox 结尾）".format(target_db))
        return EXIT_INPUT

    segments, gaps = rollback_sequence(report)
    if not segments:
        # 无段落但仍有 gap = 有写库动作却没有撤销面：这不是「无事可做」的成功。
        # --json 的 stdout 必须只有 JSON（脚本按退出码 + 负载判读，2026-11-06 复核修正）。
        if as_json:
            print(json.dumps({"ok": not gaps, "mode": "rollback", "dry_run": not apply,
                              "db": target_db, "manifest": str(manifest_path),
                              "segments": [], "gaps": gaps,
                              "stopped": None if not gaps else "存在无撤销面的写库段落"},
                             ensure_ascii=False, indent=2))
        else:
            print("[INFO] manifest {} 里没有 apply 段落可回滚（全是 dry-run/skipped）".format(
                manifest_path))
            for gap in gaps:
                print("[WARN] " + gap)
        return EXIT_CHAIN if gaps else EXIT_OK
    if not apply:
        # 默认（dry-run 口径）：只把逆序序列如实交出去，一条 SQL 都不执行。
        if as_json:
            print(json.dumps({"ok": True, "mode": "rollback", "dry_run": True,
                              "db": target_db, "manifest": str(manifest_path),
                              "segments": list(reversed(segments)), "gaps": gaps,
                              "stopped": None}, ensure_ascii=False, indent=2))
        else:
            print("[INFO] 逆序回滚序列（db={}，共 {} 段）：".format(target_db, len(segments)))
            for segment in reversed(segments):
                print("         {} <- {}  {}".format(
                    segment.get("order"), segment.get("sheet"),
                    segment.get("sql_path") or "（无 rollback.sql）"))
            for gap in gaps:
                print("[WARN] " + gap)
            print("[INFO] 未执行：加 --apply 才真按上面的序列跑 rollback.sql（写操作）")
        return EXIT_OK

    result = run_rollback(manifest_path, db=target_db)
    out_file = manifest_path.parent / "rollback_report.json"
    result["report_path"] = str(out_file)  # 落盘负载与 stdout JSON 同形状
    out_file.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    if as_json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return EXIT_OK if result["ok"] else EXIT_CHAIN
    for item in result["segments"]:
        print("         [{}] {} {} {}".format(
            item["status"], item.get("order"), item.get("sheet"),
            item.get("message") or ""))
    if result["ok"]:
        print("[OK] 级联回滚完成（{} 段）；报告: {}".format(len(result["segments"]), out_file))
        return EXIT_OK
    print("[FAIL] {}；报告: {}".format(result["stopped"] or "回滚未全部成功", out_file))
    for error in result["errors"]:
        print("[ERR] " + error)
    return EXIT_CHAIN


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Excel 驱动建站薄编排层：解析多 sheet Excel → 按序调既有 9 接口 CLI "
                    "+ export_result 离线导出。默认 dry-run；--apply 才落库且只接受 "
                    "*_verify/_test/_sandbox 副本库。")
    parser.add_argument("--excel", help="多 sheet 工作簿路径（跑链时必填）")
    parser.add_argument("--db", help="目标副本库（生产库 MUPLocalDb 硬拒；跑链时必填）")
    parser.add_argument("--apply", action="store_true",
                        help="真正按序写库（默认 dry-run：各接口只产 plan/rollback）")
    parser.add_argument("--rollback-manifest", metavar="MANIFEST.json",
                        help="G3 级联回滚：按 excel_build_manifest.json 的 rollback_plan "
                             "逆序执行各步 rollback.sql（默认只列序列，加 --apply 才执行）。"
                             "同样吃生产库硬拒 + 白名单守卫")
    parser.add_argument("--vault-root", help="副本 vault 根（weather/terrain-tif 与 "
                                             "export_result 的 .wrp 发现同源；不得指向生产 vault）")
    parser.add_argument("--allow-production-vault-readonly", action="store_true",
                        help="export_result 专用：显式允许 --vault-root 指向生产 vault"
                             "（导出只读；缺省 fail-closed 拒跑本步，防副本场景读错源）")
    parser.add_argument("--mup-dir", help="MUP 安装目录（weather 的 C# 宿主定位）")
    parser.add_argument("--out-dir", help="manifest 与各步 plan/rollback 产物目录")
    parser.add_argument("--json", action="store_true",
                        help="stdout 只输出完整 JSON 负载（跑链=excel_build_manifest；"
                             "--rollback-manifest=回滚序列/回滚报告）")
    args = parser.parse_args(argv)

    if args.rollback_manifest:
        return _rollback_entry(Path(args.rollback_manifest), apply=args.apply,
                               db=str(args.db).strip() if args.db else None,
                               as_json=args.json)

    if not args.excel or not args.db:
        parser.error("跑全链必须给 --excel 与 --db；只想清理半途中断的副本库请用 "
                     "--rollback-manifest <excel_build_manifest.json>")
    db = str(args.db).strip()
    if is_prod_db(db):
        print("[FAIL] 生产库 {} 硬拒（含 dry-run）：请先复制副本库，编排器只对副本操作".format(db))
        return EXIT_INPUT
    if args.apply and not apply_ok(db):
        print("[FAIL] --apply 目标库 {} 不在白名单（须以 _verify/_test/_sandbox 结尾）".format(db))
        return EXIT_INPUT

    excel_path = Path(args.excel)
    if not excel_path.is_file():
        print("[FAIL] Excel 不存在: {}".format(excel_path))
        return EXIT_INPUT
    out_dir = Path(args.out_dir) if args.out_dir else \
        Path(tempfile.gettempdir()) / "mup_excel_build" / excel_path.stem

    try:
        report = run_chain(excel_path, db, apply=args.apply, out_dir=out_dir,
                           vault_root=args.vault_root, mup_dir=args.mup_dir,
                           allow_production_vault_readonly=args.allow_production_vault_readonly)
    except BuildError as exc:
        print("[FAIL] {}".format(exc))
        return EXIT_INPUT

    report["out_dir"] = str(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    manifest_file = out_dir / "excel_build_manifest.json"
    manifest_file.write_text(json.dumps(report, ensure_ascii=False, indent=2),
                             encoding="utf-8")

    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print("[INFO] mode={} db={} excel={}".format(report["mode"], db, excel_path))
        for warning in report["warnings"]:
            print("[WARN] " + warning)
        for step in report["steps"]:
            print("[STEP] {:<10} rows={:<3} {}".format(
                step["sheet"], step.get("rows", 0), step.get("status", "")))
            for call in step.get("calls") or []:
                print("         [{}] {}".format(
                    "OK" if call["ok"] else "FAIL", call["message"]))
                if call.get("rollback"):
                    print("           rollback: " + call["rollback"])
            for kind, messages in (step.get("probes") or {}).items():
                for message in messages:
                    print("         probe[{}]: {}".format(kind, message))
            if step.get("reason"):
                print("         reason: " + step["reason"])
        for error in report["errors"]:
            print("[ERR] " + error)
        if report["stopped"]:
            print("[FAIL] " + report["stopped"])
        elif report["ok"]:
            print("[OK] 全链{}完成；manifest: {}".format(
                "写库" if args.apply else "dry-run", manifest_file))
    return EXIT_OK if report["ok"] else \
        (EXIT_INPUT if report["errors"] else EXIT_CHAIN)


if __name__ == "__main__":
    raise SystemExit(main())
