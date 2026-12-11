# encoding: utf-8
"""Excel 驱动建站 P0：薄编排层 mup_excel_build.py（全链脱 GUI 的入口）。

定位（2026-11-05 config-form survey §3.2①②③⑤ + zcode 蓝图 §3.2/§3.3）
--------------------------------------------------------------
用户给一份多 sheet Excel，本模块解析 → 校验 → **按序调既有接口 CLI**（14 步：11 个
接口步 + curtailment/large-park 两个综合作用域步，末步 export_result 走离线导出专用
通道，见下方 sheet 映射说明）→ 每步用 chain_manifest 的 readyProbe/outputProbe 做
就绪闸 → 汇总 manifest。

三条铁律（编排器自身的红线，先于各接口闸门）：
  · **零自写 SQL**：编排器对库的读只有 `mup_section_readiness` 的只读探针
    （SELECT COUNT(*)，探针 owner 语义不变）；业务 SQL 一律由被调接口自己产生。
    唯一写通道例外是 `--rollback-manifest`（G3 级联回滚）：它把**接口自己落盘的
    rollback.sql 原文**喂给接口同款执行通道（mup_weather_import._run_sql）逆序执行，
    编排器逐字转发、不拼一条业务 SQL、不改一个字节。
  · **生产库默认硬拒**：`--db` 命中生产库 MUPLocalDb（大小写不敏感）一律拒绝，连
    dry-run 也拒（规划用途请对副本库做）。确需对主库执行（CFD/综合发送只依赖主库，
    副本库走不通整链时）必须**显式**加 `--danger-write-prod`：同一授权透传给每一步
    写者，并允许链失败时自动回滚；不加时行为与以前逐字一致。`--apply` 对非生产库仍
    要求库名落在 *_verify/_test/_sandbox 白名单。守卫函数复用 mup_weather_import 的
    is_prod_db / apply_ok（mup_site_import 同款引用）。
    `--rollback-manifest` 同样吃这两道守卫（回滚是写操作，不因「只是清理」而放宽；
    对主库回滚也必须显式带 `--danger-write-prod`）。
  · **不触发计算**：argv 组装面只覆盖各接口「建对象/挂载」参数；发送计算面不存在于
    本模块，`--danger-write-prod` 只放行主库写入、不引入发送面。synthesis 固定走 --seed（表单直建首种子，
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
  terrain   → mup_terrain_import    （--mount-stream / --mount-geodata 站点挂载
                                     或 --tif 全局库）
  roughness → mup_roughness_import    （--source / --geodata 站点粗糙度挂载
                                       EnvironmentData+DataSource 三行；
                                       契约在 excelOnlySections.roughness）
  weather   → mup_weather_import    （tim/tim-from/TI/TISD）
  turbine   → mup_turbine_import    （.wtg → blob → 12 行 + item5 制造商/产能/轮毂高度行）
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
  config    → mup_element_import    （--config-name + 逐项 --element：按显式清单建
                                     用户自定义布局，如 Nomapping/Mapping。2026-11-26
                                     起排在 mapping 之后——绘图元素已由 mapping 步建好，
                                     所以 elements 列可以直接写它的 label；这正是 MUP
                                     GUI 的次序（布局从图上已有元素勾出来））
  cfd       → mup_cfd_import        （CFD 对象+参数快照；绝不发送计算）
  synthesis → mup_synthesis_import  （--seed 首种子表单直建）
  curtailment → mup_turbine_import  （--curtailment-json 分支，2026-11-10 接入）：
                一**行**=一条限功率规则（语义与接口一致：同一综合多行=多条规则，规则序=行序
                ⇒ 优先级缺省即行序）。接口吃的是**一个 JSON 文件**而不是逐行 flag，所以
                转译分两步：先按 analysis 分组（首次出现序），每组写一份临时 JSON
                （tempfile，UTF-8/ensure_ascii=False），再把该临时文件路径交给
                `--curtailment-json`；`--apply` 仍由编排器统一控制（sheet 里没有 apply 列）。
                P1-1（2026-11-13）：`rule-bind` 列给**单条规则**自己的风机集合（写进
                `rules[].bind_elements`），留空则继承组级 `bind`——组级 `bind` 仍必须组内一致。
  large-park → mup_largepark_import（2026-11-10 接入）：一**行**=一座综合的大风场配置，
                列名与接口 flag 同名（下划线→连字符直译）。该接口的 argparse **没有
                --out-dir 形参**（计划 SQL/回滚 SQL 只在 --json 负载里返回），所以编排器
                这一步不硬塞 --out-dir，而是把负载里的 rollback_sql **原文**落成
                work_dir/rollback.sql（见 _rollback_artifact 的 payload 分支），级联回滚
                仍有撤销面。Files.Path 由 MUP 在它自己的 local_<用户>_<GUID> 用户工作区
                下解析，所以只有这一步转发 `--mup-vault-root` → 它的 `--vault-root`；
                副本 `--vault-root` 不进来（weather/terrain-tif 的 argv 逐字不受影响）。
  export_result → 专用分支（2026-11-08 数据层接入，CHAIN 第 10 步）：不走 _run_interface
                ——没有接口脚本，执行通道是 mup_offline_export.export_case 从 Vault 的
                {CaseGUID}_synthesis_{n}.wrp 离线产所选产物+manifest（只读 Vault 与库，
                无库写 ⇒ 无 rollback.sql，回滚=删输出文件）。sheet 有行才跑：每行先
                resolve_case_prefix（Vault 身份链；身份查询走本链 `--db` 的只读通道，
                2026-12-02 起与本链写库同源）解析 Case，解析不到/
                discover_wrp 落空/输出已存在且未允许覆盖 → 该步 failed 停链（行=声明意图，
                不静默）；dry-run 只判可导出性不落盘。写后探针 export_result_outputs
                （mup_section_readiness 文件面探针）核所选产物+manifest 存在且 sha256 自洽。
"""
from __future__ import annotations

import argparse
import importlib
import io
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional

import mup_direction_grid as direction_grid  # 综合方向步长判据 owner（引擎只对 1° 自洽）
import mup_element_import as element_io  # 元素配置的只读预检/解析判据 owner
import mup_file_journal  # P0-3：写盘 journal（编排器按调用派生、链尾统一收口/撤销）
import mup_largepark_import as lp  # --mup-vault-root 判据的 owner 是写者的 looks_like_workspace
import mup_mapping_import as mapping_io  # 站内重叠网格（同图不同 Label）判据的 owner
import mup_matrix_expander as expander
import mup_project_import as project_io  # 工程容器同名/归属预检判据 owner
import mup_roughness_import as roughness_io  # 运行前预检：vault 落点/同名冲突的 owner
import mup_section_readiness as sr
import mup_site_import as site_io  # 站点同名/归属/从属预检判据 owner
import mup_terrain_import as terrain_io
import mup_turbine_import as turbine_io  # 机型同名预检/skip/replace 判据的 owner
import mup_vault_write as mvw  # 预检的只读 vault 探针（probe_file）
import mup_weather_import as mw  # G3 回滚执行通道：接口自己也用 mw._run_sql 跑 rollback.sql
from mup_weather_import import apply_ok, is_prod_db  # 生产库/白名单守卫的唯一口径
from wt_spatial_domain_calc import MIN_CORNER_MARGIN_M  # 计算域余量下限的 owner

BASE_DIR = Path(__file__).resolve().parent
MANIFEST_PATH = BASE_DIR / "chain_manifest.json"

# 编排序 = survey §3.3 v1+v2 顺序。section=manifest 板块键：
#   · 十个 sheet 现在全部有板块归属（G4 收口 mapping 悬空；export_result 2026-11-08
#     接入，板块键 export_result 同样在 GUI 绑定契约的 sections 白名单里）；GUI 绑定
#     契约的板块在 chain_manifest 的 `sections`，数据层独有的 `mapping` 在
#     `excelOnlySections`，装载时并回内存副本（见 _load_manifest）。
#   · 仍允许 None：表示「manifest 里没有这个板块」，此时不做板块预检、探针名直接
#     取 PROBES 键（owner 仍是 mup_section_readiness，不新增抽象）。2026-11-10 起
#     curtailment / large-park 两步就取 None（数据层独有、GUI 无绑定键，且本轮不改
#     chain_manifest 数据文件），见 CHAIN 里那两行上的注释。
CHAIN: list[tuple[str, Optional[str], str]] = [
    # (sheet, manifest 板块键(或 None), 该步写后 outputProbe 探针名)
    # P3-3 板块归属裁定：Projects 行（工程容器）与 Sites/Cases 行是同一 GUI「创建一个
    # 新建模」会话里的两件独立库事——project 步串最前先建容器，site 步照旧建站点。
    ("project", "project", "project_rows"),
    ("site", "project", "site_case_rows"),
    # 2026-11-19（顺序依赖波 T3）：terrain 步的**缺省**写后探针从全局目录表口径
    # （terrain_geodata_rows = dbo.GeoData 行数）换成站点作用域的 terrain_mounted
    # （Case_EnvironmentDatas→EnvironmentData→MTDSiteOrographyData）。
    # 但 terrain_geodata_rows 探针保留，按**行上的来源**分流（见 _terrain_row_probe）：
    #   · --mount-stream 只写挂载三行，不写 dbo.GeoData / dbo.Files
    #     → terrain_mounted（本行缺省值）；
    #   · --tif 一定写 dbo.Files + dbo.GeoData，site 只是可选附加挂载
    #     → terrain_geodata_rows（只数用户 tif 行，不数随软件发行的 OGC 目录行）。
    # 只挂一种口径会造成两类假失败：Geodata 被清空的库里 mount-stream 成功却判 failed；
    # 不带 site 的 --tif 全局导入被 terrain_mounted 判 failed。
    ("terrain", "terrain", "terrain_mounted"),
    ("roughness", "roughness", "roughness_mounted"),
    ("weather", "weather", "weather_climatology_rows"),
    ("turbine", "turbine", "turbine_type_rows"),
    ("element", "element", "element_point_rows"),
    # 2026-11-26（元素配置顺序波）：mapping 先、config 后——与 MUP 自己的次序一致：
    # GUI 里「布局/配置」是从图上现有元素勾出来的（绘图已在图上），MUP 的综合布局
    # 甚至由 MUPWRAAnalysisExplorerViewModel::CreateLayout 按「综合名」自动建，元素
    # 清单同样取自已有元素。数据层同理：绘图元素由 mapping 步建出后，config 步的
    # elements 列可以直接写它的 label（此前 config 在 mapping 之前，绘图只能靠
    # mapping 的 --config-name 事后追加进布局）。
    ("mapping", "mapping", "mapping_element_rows"),
    # section=None：元素配置不是 GUI 队列里的独立板块（配置由元素页的「配置/布局」
    # 对话框产），只为数据层建 Nomapping/Mapping 这类用户自定义布局；写后探针只证明
    # 「本案例有配置挂元素」，逐配置名单由写者校验。
    ("config", None, "configuration_elements_rows"),
    # 2026-11-19（顺序依赖波 T2/T3）：cfd 步写后探针接成复合 cfd_outputs
    # （cfd_object_rows + cfd_outputs_rows + cfd_computed_objects）——此前
    # cfd_outputs_rows 是「已注册但未接线」的死探针；comprehensive 步接成复合
    # synthesis_outputs（synthesis_seed_rows + synthesis_cfd_links_rows +
    # synthesis_mapping_input_rows + synthesis_mapping_type_rows，2026-11-24 追加绘图
    # 默认机型软探针）。
    ("cfd", "cfd", "cfd_outputs"),
    ("synthesis", "comprehensive", "synthesis_outputs"),
    # 2026-11-10 接入：两个**综合作用域**步（挂站点上的综合，不挂站点本身）。
    #   · section=None：chain_manifest 是数据文件，本轮不改它；这两个板块没有 GUI 绑定
    #     键（GUI 的 section 白名单里没有它们，写进 sections 会被 mup_input_contract 判
    #     致命）。None 的既有语义正是「manifest 里没有这个板块」⇒ 不做板块预检、探针名
    #     直接取 PROBES 键（owner 仍归 mup_section_readiness），不新增抽象。
    #   · 第三列是写后 outputProbe：两条新探针都是 params 驱动（按行上的 analysis 定位），
    #     见 mup_section_readiness.PROBES 里 curtailment_constraint_rows /
    #     largepark_wake_rows 的 boundary。大风场那条是复合探针（开关项硬判 + Files 项
    #     soft）。这两步排在 synthesis 之后：它们都要求综合（WRAAnalysis）已在库里存在。
    ("curtailment", None, "curtailment_constraint_rows"),
    ("large-park", None, "largepark_wake_rows"),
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

# --- 零行步骤的跳过分类（2026-11-26） -----------------------------------------
# 用户在向导里看到「四项跳过」时，旧报告只有一句「工作簿里没有该页或页为空」——
# 它把四种完全不同的处境混成一句话，用户无法判断哪些是缺页、哪些是本阶段不做、
# 哪些其实是前置缺失。skip_kind 是这条语义的唯一枚举（报告 steps[].skip_kind +
# Launcher 摘要都读它）：
#   · not_generated_by_fill —— 工作簿生成器（mup_project_excel_fill）按设计不产该页
#     （curtailment / large-park 在 DROPPED_SHEETS 里）：不是用户填错，本阶段这两项
#     需要在 MUP GUI 或数据层单独录入；
#   · not_declared —— 该页可手填、但本次工作簿没有声明（config / export-result）：
#     本步无需执行，不是预检失败；具体原因写进 reason；
#   · empty_page —— 页在、只有表头（parse_workbook 的 empty_sheets）：声明了却没数据行；
#   · precheck_blocked —— 零行但**只读前置预检**发现缺口（今天只有 export-result：
#     vault 不可达/输出目录不可用）。零行 ⇒ 本次不导出，所以不停链，但报告必须写明
#     「真导出前要先修什么」，不能留到以后才炸。
SKIP_KIND_NOT_GENERATED = "not_generated_by_fill"
SKIP_KIND_NOT_DECLARED = "not_declared"
SKIP_KIND_EMPTY_PAGE = "empty_page"
SKIP_KIND_PRECHECK_BLOCKED = "precheck_blocked"
SKIP_KINDS = (SKIP_KIND_NOT_GENERATED, SKIP_KIND_NOT_DECLARED,
              SKIP_KIND_EMPTY_PAGE, SKIP_KIND_PRECHECK_BLOCKED)

# 工作簿生成器按设计丢弃的页（mup_project_excel_fill.DROPPED_SHEETS 的只读镜像）。
# 不从 fill 模块 import：run_chain 不该为了「解释跳过」绑死在生成器的实现上；
# 这里是「跳过的业务语义」清单，生成器改了要同步（tests 里有断言钉住两者一致）。
# 2026-12-01：export-result 在标准版式下由生成器自动产出行，不再属于「按设计丢弃」；
# 单张综合（非标准版式）才整页删除，跳过语义仍按 not_declared 解释。
FILL_DROPPED_SHEETS = ("curtailment", "large-park")

# sheet → 它这一行真需要的站点容器（缺失即报错，不看库）。weather 气候与 turbine
# 机型都是库内独立对象（不挂站点也不挂工程），site 自己也不依赖工程容器。
# terrain 的 site 需求是**条件**的，见 _row_containers（纯 --tif 全局地形不挂站点）。
CONTAINER_CONSUMERS: dict[str, tuple[str, ...]] = {
    "site": (),
    "terrain": ("site",),
    "roughness": ("site",),
    "weather": (),
    "turbine": (),
    "element": ("site",),
    "config": ("site",),
    "mapping": ("site",),
    "cfd": ("site",),
    "synthesis": ("site",),
    # 这两个板块按**综合名**解析目标（WRAAnalysis 挂在 Case/Site 下），接口自己也按综合名
    # 反查站点——所以站点容器不在场时它们和 synthesis 一样是真崩点，按行拦（CONTAINER_CONSUMERS
    # 的唯一判据：这一行落地需不需要站点容器已建）。它们没有 site 列：站点走 default_site /
    # 接口的「唯一站点」解析，容器判据只看「site sheet 在不在场且有没有数据行」。
    "curtailment": ("site",),
    "large-park": ("site",),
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
    "epsg": _col("int", note="站点声明投影 EPSG（工程坐标系；写者按内置 CGCS2000 带前缀模板生成 MUP 目录同款 WKT，并校验中心坐标落在该带）；给了它就不用 wkt-file"),
}

TERRAIN_COLUMNS = {
    "site": _col("str", note="挂载目标站点名；--mount-stream 行必填"),
    "mount-stream": _col("str", note="OGC 地形流目录名（NASADEM30m / oro:NASADEM / SRTM30m / SRTM90m_Meteodyn）"),
    "tif": _col("path", note="GeoTIFF 路径（全局库模式；与 mount-stream / tiles 三选一）"),
    "terrain-name": _col("str"), "target-epsg": _col("int"),
    "access-level": _col("int", choices=(0, 1, 2), note="仅 tif 模式（terrain 接口口径=整数）"),
    "description": _col("str"), "footprint-json": _col("path"),
    "mount-site": _col("bool", note="仅 tif+site：站点缺地形骨架行时同事务自建"),
    "case": _col("str"), "replace": _col("bool"), "require-peer": _col("bool"),
    "wkt-file": _col("path"),
    "allow-projection-overwrite": _col("bool"),
    # 2026-11-16 多层叠加（厂商口径：实测在上 / 在线在下）：新列一律**追加在末尾**，
    # 保持既有模板/位置型调用方的列序稳定。
    "file-order-index": _col("int", note="FileOrderIndex：实测在上=较小、在线在下=较大（现网金样全 0）"),
    "stack": _col("bool", note="在既有地形挂载之外再挂一层（不删既有行；inference，未经 GUI 验收）"),
    "allow-duplicate-order": _col("bool", note="允许与既有行 FileOrderIndex 相同"),
    # 2026-11-16 分幅（tile）：新列一律**追加在末尾**。tiles 列本身仍是「按名声明」，
    # 不产出调用；要把分幅真正挂上站点，先用资料库扫描（mup_environment_library）确认
    # 它已登记到 dbo.GeoData，再在 geodata 列写条目名（多分幅=多行 + stack）。
    "tiles": _col("str", note="分幅名清单（逗号/中文逗号/分号分隔，如 n25_e085;n25_e090）；"
                              "按名声明，不产出调用；要挂载请先把条目写进 geodata 列"),
    "tile-deg": _col("int", note="分幅边长（度）；留空=5（地形口径）"),
    "area-latlon": _col("str", note="计算区域地理范围 minLat,minLon,maxLat,maxLon（用户填）；"
                                    "留空=分幅覆盖判定为 unknown"),
    # 2026-11-23 资料库扫描/选择：直接挂 dbo.GeoData 已有条目（OGC 或已登记文件）。
    # 与 mount-stream / tif / tiles 四选一；多分幅覆盖不全时多行并用 file-order-index。
    "geodata": _col("str", note="资料库条目（GeoData Id 或 Title，Nature=地形）；"
                                "与 mount-stream / tif / tiles 四选一，多分幅=多行"),
}

ROUGHNESS_COLUMNS = {
    "site": _col("str", note="挂载目标站点名（Sites.Name 或 Id）；单站点工作簿可留空，由 default_site 兜底"),
    "case": _col("str", note="Case Name 或 Cases.Id（站点下有多个 Case 时必填）"),
    "source": _col("str", note="粗糙度源名（如 ESA10m_2020 / rough:WC10_2020）；"
                               "与 geodata 二选一"),
    "index-file": _col("str", note="索引文件名（默认按官方 ini 的源↔文件配对解析）"),
    "unit": _col("str", note="单位：meter/feet/inch/mile 或 LengthUnit 数值（默认米=10000）"),
    "density": _col("str", note="森林密度：low/normal/high 或 1/2/3（默认中=2）"),
    "info-type": _col("str", note="数值信息：roughvalue/canopyheightvalue/code/index/rgb 或 0..4（默认 Index=3）"),
    "file-order-index": _col("int", note="FileOrderIndex（金样=0）"),
    "use-rasterization": _col("bool", note="写 UseRasterization=1（金样=0）"),
    "replace": _col("bool", note="站点已有粗糙度挂载时让位（旧三行删除，回滚脚本可还原）"),
    # 2026-11-15：新列一律**追加在末尾**，保持既有模板/位置型调用方的列序稳定。
    "allow-info-mismatch": _col("bool", note="豁免「数值信息 ↔ 索引文件族」一致性检查"
                                             "（粗糙度信息与站点不一致时放行；默认 false）"),
    # 2026-11-16 分幅（tile）：新列一律**追加在末尾**。tiles 列本身仍是「按名声明」，
    # 不产出调用；多分幅挂载走 geodata + stack（每层一行 EnvironmentData）。
    "tiles": _col("str", note="分幅名清单（逗号/中文逗号/分号分隔，如 N24E099;N24E100）；"
                              "按名声明，不产出调用；要挂载请先把条目写进 geodata 列"),
    "tile-deg": _col("int", note="分幅边长（度）；留空=3（粗糙度口径）"),
    "area-latlon": _col("str", note="计算区域地理范围 minLat,minLon,maxLat,maxLon（用户填）；"
                                    "留空=分幅覆盖判定为 unknown"),
    # 2026-11-23 资料库扫描/选择：直接挂 dbo.GeoData 已有条目（Nature=粗糙度）。
    # 文件型条目（MTDFileRoughness）＋ Index/Code/RGB 数值信息时必须给 index-file。
    "geodata": _col("str", note="资料库条目（GeoData Id 或 Title，Nature=粗糙度）；"
                                "与 source 二选一，多分幅=多行 + stack"),
    "stack": _col("bool", note="在既有粗糙度挂载之外再挂一层（不删既有行；分幅叠加用）"),
    # 2026-11-25 W15-A：项目本地粗糙度 tif 一次完成「登记进副本 vault + 挂载」。
    # 新列一律**追加在末尾**，保持既有模板/位置型调用方的列序稳定。
    "tif": _col("path", note="项目本地粗糙度 GeoTIFF（--tif：登记进副本 vault 并挂载；"
                             "与 source / geodata 三选一；必须配 site）"),
    "title": _col("str", note="tif 模式登记到 dbo.GeoData 的标题（默认=文件名去扩展名）"),
    "target-epsg": _col("int", note="tif 模式的登记投影（必须与 tif GeoKeys 一致；"
                                    "留空=4531，写者会拒绝不一致的投影）"),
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
    "ti-height": _col("float", note="--ti 挂到哪个高度（缺省第一层；写者校验必须是 height 之一）"),
    "tisd-height": _col("float", note="--tisd 挂到哪个高度（缺省第一层；写者校验必须是 height 之一）"),
    # 2026-11-12 多高度：新列一律**追加在末尾**，保持既有模板/位置型调用方的列序稳定。
    "mast-txt": _col("path", note="Windographer *-tim.txt；自动调 mup_tim_convert 转内部 .tim"
                                   "（多高度时序的唯一来源，与 tim/tim-from 互斥）"),
    "config-xml": _col("path", note="mast-txt 的按塔配置 XML（高度权威口径；仅 mast-txt 行有效）"),
    "missing": _col("enum", choices=("fail", "skip-record"),
                    note="mast-txt 缺测策略（默认 fail；仅 mast-txt 行有效）"),
    "encoding": _col("str", note="mast-txt 源文件编码（如 utf-8 / gb18030；留空=BOM/UTF-8/"
                                 "GB18030 自动识别；仅 mast-txt 行有效）"),
    "date-format": _col("str", note="mast-txt 日期格式（strptime 句法；缺省自动识别；仅 mast-txt 行有效）"),
    "extra-heights": _col("heights", note="额外测量高度（分号/逗号分隔，如 100;120）；"
                                          "主高度仍填 height，多高度时序必须配合 mast-txt"),
}

TURBINE_COLUMNS = {
    "wtg": _col("path", note="Windographer .wtg；同一 (name, version-name) 多行 = 同版本"
                            "多密度（一次 --curves-json 写完）。引用库内机型"
                            "（existing-type）时留空"),
    "name": _col("str", required=True),
    "version-name": _col("str", required=True),
    "model": _col("str"), "country": _col("str"), "description": _col("str"),
    "cost-by-kw": _col("float"), "currency": _col("str"),
    "blades": _col("int"), "power-control": _col("int"),
    "cert-norm": _col("int"), "wohler-exponent": _col("int"),
    "speed-class": _col("int"), "turbulence-class": _col("int"),
    "access-level": _col("int", choices=(0, 1, 2)),
    "air-density": _col("float"), "hub-height": _col("float"), "elevation": _col("float"),
    "golden-power": _col("path"), "golden-thrust": _col("path"),
    # 2026-11-15：新列一律**追加在末尾**，保持既有模板/位置型调用方的列序稳定。
    "owner-id": _col("str", note="库内所有权 Id（dbo.Identities.Id）；缺省按登录名"
                                 "（--owner-login / MUP_OWNER_LOGIN / 连接配置）解析，"
                                 "库里只有一个账号时用那个账号；多账号又没给登录名会 "
                                 "fail-closed（2026-11-27 前是取 TOP 1，写成了别人的账号）"),
    # 2026-11-26（W19）：同机型多性能曲线版本 + 直接选用库内机型。
    "on-existing": _col("enum", choices=turbine_io.TURBINE_ON_EXISTING_CHOICES,
                        note="同名机型已存在时本组首版本行的策略（缺省取"
                             "--turbine-on-existing）：fail=拒绝 / skip=沿用 / "
                             "replace=旧行改名归档后重建 / add-version=追加版本；"
                             "同名多行的第 2 个版本起自动 add-version"),
    "version-on-existing": _col("enum", choices=turbine_io.VERSION_ON_EXISTING_CHOICES,
                                note="add-version 时该版本名已有曲线行：fail=拒绝（缺省）"
                                     "/ skip=什么都不写"),
    "version-description": _col("str", note="版本级 Description（WTTypeVersion.Description）"),
    "existing-type": _col("str", note="直接选用库内机型名（此时 wtg 留空，只校验存在不写库）"),
    "existing-version": _col("str", note="直接选用库内版本名（缺省=version-name）"),
    "existing-type-id": _col("str", note="库内 WTType.Id（优先于名字，避免同名歧义）"),
    "existing-version-id": _col("str", note="库内 WTTypeVersion.Id（优先于名字）"),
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
    "pcm": _col("bool", note="为 mast/turbine 写入 Elements.PersistentComputationModel（零综合首种子必开）"),
    "ground-elevation": _col("float", note="地面高程 m（pcm=true 时每个 mast/turbine 必填）"),
    # 2026-11-16：新列一律**追加在末尾**，保持既有模板/位置型调用方的列序稳定。
    # 同一 (site,case,config) 组除了写元素，还可以顺带按显式清单建那个配置。
    "config-create": _col("bool", note="该行（或该组）是否顺带创建 config 指定的配置"
                                      "（额外一条「只建配置」调用，排在组内元素调用之后）"),
    "config-elements": _col("str", note="逗号分隔的元素 label 清单（同名跨类型时填元素 Id）；"
                                       "仅 config-create=true 生效，组内多行取并集、去重保序"),
}

MAPPING_COLUMNS = {
    "site": _col("str"),
    "nw-x": _col("float"), "nw-y": _col("float"),
    "se-x": _col("float"), "se-y": _col("float"),
    "x-min": _col("float"), "x-max": _col("float"),
    "y-min": _col("float"), "y-max": _col("float"),
    "height": _col("float", required=True,
                   note="绘图相对地表的高度（Quad_Origin_Z）=希望出图谱的高度，通常轮毂高"
                        "（美迪问答第12期）；没有跨项目默认值，缺了写者拒绝"),
    "step": _col("float"), "label": _col("str"),
    "hz-coord-type": _col("int"), "config-name": _col("str"),
    "no-link": _col("bool"), "allow-no-reference-element": _col("bool"),
}

# 2026-11-26（元素配置顺序波）：元素配置独立成步，排在 mapping **之后**
# （element → mapping → config → …）。理由两条：
#   ① 与 MUP 语义一致：GUI 的「布局」是把图上已有元素勾成清单（绘图必须先在图上），
#      MUP 自己的 MUPWRAAnalysisExplorerViewModel::CreateLayout 也按「综合名」从已有
#      ElementsId 建布局。库里 dbo.WRAAnalysis **没有**配置外键——布局按名字关联，
#      是展示/选取用的清单，不是归属。
#   ② CFD 读的永远是默认布局 `case.Elements`（IL：MTDCaseObject::get_Elements =
#      ElementsConfigurations.First(Name=="CaseElementConfiguration")），由 site 步建行、
#      element/mapping 步各自往里挂元素；自定义布局（Nomapping/Mapping）只在综合选取
#      或 GUI 展示时用到，所以它们的清单可以晚于绘图生成。
# 此前（2026-11-24）本步排在 mapping 之前，绘图只能靠 mapping 的 --config-name 事后
# 追加进布局：一份「Mapping 布局」的成员被拆在两个 sheet 上，用户按 GUI 习惯把绘图
# 写进 config.elements 反而会报「元素不存在」。
CONFIG_COLUMNS = {
    "site": _col("str", note="站点名（多站点工作簿必填）"),
    "case": _col("str", note="计算案例名（缺省 WT）"),
    "name": _col("str", required=True, note="配置名（如 Nomapping / Mapping）"),
    "elements": _col("str", required=True,
                     note="元素 label 清单（逗号/分号分隔；同名跨类型时填元素 Id）；"
                          "每个元素都必须已由 element 或 mapping sheet 建好"
                          "（本步在 mapping 之后）"),
    "replace": _col("bool", note="同名配置已存在时先删后建（旧行快照进回滚脚本）"),
}

CFD_COLUMNS = {
    "site": _col("str"), "case": _col("str"),
    "directions": _col("str", note="如 0,22,45（整数；写者只收 list[int]，小数会被拒。或留空 + climatology 自动解析）"),
    "climatology": _col("str", note="气象对象名（不在 weather sheet 时只告警，接口自会兜底）"),
    "stability": _col("int", note="0-9，越界只告警（判据不在接口 argparse 面）"),
    "convergence-threshold": _col("str"), "min-h-res": _col("str"), "min-v-res": _col("str"),
    "exp-coef-h": _col("str"), "iterations": _col("str"), "threads": _col("str"),
    "convergence-monitoring": _col("str"),
    "auto-cvg": _col("enum", choices=("true", "false")),
    "force-all-iteration": _col("enum", choices=("true", "false")),
    "meso-micro-coupling": _col("str"),
    "turbulence-model": _col("str", note="KL/KEPS（大小写不敏感，写库前统一规范化为 KL/KEPS）；"
                                         "白名单外值默认 fail-closed，需同行 allow-unknown-enum=true"),
    "set": _col("str", note="k=v 对，分号分隔（键必须以 DAS_ 或 NSParameters_ 开头，如 NSParameters_nfirst=10;DAS_NumberIterations=30；"
                            "键不在金样快照键集合里默认拒绝，需同行的 allow-unknown-params=true）"),
    "atlas": _col("bool"), "allow-unverified-atlas": _col("bool"),
    "allow-unknown-params": _col("bool", note="允许 set 列写金样键集合之外的参数键（MUP 未必读取；默认 false=fail-closed）"),
    "atlas-nb-micro-x": _col("int"), "atlas-nb-micro-y": _col("int"),
    "template-cfd": _col("str"), "job-priority": _col("str"),
    "allow-no-mapping": _col("bool"), "allow-missing-environment": _col("bool"),
    "allow-no-element": _col("bool"),
    # 2026-11-15：新列一律**追加在末尾**，保持既有模板/位置型调用方的列序稳定。
    "allow-unknown-enum": _col("bool", note="允许 turbulence-model 写 KL/KEPS 白名单之外的值"
                                            "（照写并记 plan note；默认 false=fail-closed）"),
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
    "clear-extreme-wind-reference": _col("bool", note="清空 ExtremeWindReference_Id"),
    "parallel-core": _col("int", note="并行核数（默认 1）"),
    "wake-mapping-computation": _col("int", choices=(0, 1), note="计算绘图尾流效应（0 或 1）"),
    "wake-large-park-computation": _col("int", choices=(0, 1), note="计算大风场尾流效应（0 或 1）"),
    "strong-wind-threshold": _col("float", note="强风阈值 m/s（默认 10.0）"),
    "rews-rotor-segments": _col("int", note="REWS 转子分段数（默认 10）"),
    "extreme-wind-type": _col("int", choices=(0, 1), note="极风速类型：0=平均风速(10分钟)，1=阵风(3秒)"),
    "extreme-wind-speed": _col("float", note="极风速 50年回归风速 m/s"),
    "extreme-wind-speed-100-years": _col("float", note="极风速 100年回归风速 m/s"),
    "iec-turbulence-method": _col("int", note="IEC 湍流方法（整数；留空继承克隆源，seed 取引擎默认 0）"),
    "iec-alpha-sigma": _col("float", note="IEC 默认 AlphaSigma（留空继承克隆源/dbo.Parameters 默认键；内网生产 0.25）"),
    "iec-turbulence-curtailment-coeff": _col("float", note="限功率条件下的湍流贡献系数（留空继承；软件默认 0）"),
    "turbulence-max-coeff": _col("float", note="最大湍流阈值系数（留空继承；软件默认 5）"),
    "turbulence-min-coeff": _col("float", note="最小湍流阈值系数（留空继承；软件默认 0.2）"),
    "turbulence-power-density-threshold": _col("float", note="功率密度湍流阈值（留空继承；软件默认 1.5）"),
    "matrix-dir-max": _col("float", note="矩阵风向最大值（必须 360；方向轴是完整圆盘）"),
    "matrix-dir-step": _col("float", note="矩阵风向步长（只能填 1；引擎方向网格只对 1° 自洽）"),
    "matrix-speed-max": _col("float", note="矩阵风速最大值（默认 60.0）"),
    "matrix-speed-min": _col("float", note="矩阵风速最小值（默认 0.1）"),
    "matrix-speed-step": _col("float", note="矩阵风速步长（默认 0.1）"),
    "weibull-method-mapping": _col("int", note="Weibull 方法(绘图)（默认 2）"),
    "weibull-method-points": _col("int", note="Weibull 方法(点)（默认 3）"),
    "params": _col("str", note="高级参数覆盖，格式 COL=value;COL=value（白名单数值/bit列）"),
    # 每塔映射（P1-2/P1-3 seed 侧，2026-11-13）：多条用 ; 分隔，格式 <元素 label|Id>=<值>
    # （temporal-elements 只有选择器一侧）。选择器/取值的合法性归写者（SynthesisSpec.validate
    # 与 build 阶段），这里只做「空项 fail-closed」与按单元格顺序搬运；仅 --seed 生效，
    # 元素缺失/重复/高度不在集合里由写者 fail-closed 并列出名字。
    "element-types": _col("str", note="每风机元素挂哪个机型，格式 元素=机型;元素=机型（如 W1=WT_A;W2=WT_B）；"
                                      "仅 --seed 生效，与 wind-turbine-type 互斥（写者判）"),
    "element-climatology": _col("str", note="每测风塔用哪份气象，格式 塔=气象 名|Id（参考塔可省略）；"
                                           "配置多塔而未给全时写者 fail-closed"),
    "element-height": _col("str", note="每测风塔选哪个气象高度（米），格式 塔=高度；"
                                      "该气象恰 1 个高度才可省"),
    "element-use-turbulence": _col("str", note="每塔显式覆盖 UseTurbulence，格式 塔=true|false（文本原样转发，写者判）"),
    "temporal-elements": _col("str", note="参与时序合成的塔，格式 塔1;塔2；仅 --compute-temporal 打开时有意义"),
    # P1-5 / P1-4（2026-11-13 接线）：列名=写者 flag 名，单元格文本原样转发（逗号/分号
    # 分隔都归写者解析）；空单元格不传任何 flag。方向格式、三参数同给、clone 源有组时
    # 禁止显式权重区等判定全部归写者 SynthesisSpec.validate 与 build 阶段，编排器不做
    # 第二套判定。这 4 列**不是 seed-only**：ignore-dirs 在 clone 也有效（与源忽略行取
    # 并集），weighting 三列在 clone 源无组时也可用。
    "extreme-wind-ignore-dirs": _col(
        "str", note="极风忽略方向（度，逗号/分号分隔；如 22.5,45）；仅在有效 "
                    "Global_ComputeExtremeWind=1 时写入，留空=不忽略"),
    "weighting-zone-name": _col(
        "str", note="信任系数/权重区组名（一期单组）；与 weighting-zone-weights / "
                    "weighting-zone-elements 必须同时给（写者判）"),
    "weighting-zone-weights": _col(
        "str", note="信任系数权重 塔=权重，逗号/分号分隔（如 M1=1,M2=0）；"
                    "文本原样转发，重复/非数值/负值归写者判"),
    "weighting-zone-elements": _col(
        "str", note="划入该信任系数组的元素，逗号/分号分隔（如 WT1,WT2）；"
                    "文本原样转发，存在性/重复归写者判"),
    # 2026-11-16：新列一律**追加在末尾**（样例表头也按此顺序只追加，不回退既有列）。
    "allow-no-cfd-result": _col(
        "bool", note="豁免「工况必须有完整 CFD 结果」门禁（默认 false）：刻意建空综合"
                     "做占位才用；结果登记探针读不到仍 fail-closed"),
    # 2026-11-19（计算完成等待，DB 状态面）：两步之间的**可选**运行期等待列。
    # 只有正数才生效；apply 时阻塞等待，dry-run 只记 skipped（不空等）。判据 owner 是
    # mup_compute_wait（只读 SELECT：CFDOutputs/ExecutionStatus/ErrorCode +
    # CFDResultFiles×Files 族数），与 Vault 文件面的 mup_completion_watch 分工见该模块
    # docstring。目标集合与综合写者链接 CFD 的口径一致（同 Case 的 DASCFDObject，
    # 可按本行 stability 过滤），避免把占位对象算进「等不完」的集合。
    "wait-cfd-timeout-min": _col(
        "float", note="apply 时在跑本步前等待该 Case 的 CFD 全部算完，最长 N 分钟"
                      "（留空=不等，沿用写者 9 族门禁）；超时/失败/取消均停链并给出逐对象状态"),
    "wait-cfd-poll-seconds": _col(
        "int", note="等待 CFD 的轮询间隔秒（默认 30，最小 1；只读 SELECT）"),
    # 2026-11-24（综合绘图默认机型，W12）：列名复数、写者 flag 名单数
    # （mapping-types → --mapping-type，可重复）。与 element-types 同一套搬运口径：
    # 编排器只拆项/trim/空项 fail-closed，绘图元素是否存在、重复、机型是否存在、
    # 多机型是否给全全归写者 SynthesisSpec.validate 与 build 阶段。仅 --seed 生效。
    "mapping-types": _col(
        "str", note="每绘图元素挂哪个默认机型，格式 绘图=机型;绘图=机型"
                    "（如 Mapping(1)=WT_A）；仅 --seed 生效；"
                    "单机型配置可留空由写者自动挂，多机型未给全写者 fail-closed"),
    # 2026-11-24（综合细节波）：风机元素机型快照的 S-N 曲线斜率。seed/clone 都有效，
    # 只改风机元素快照的认证行（绘图元素快照保持原值）；正数，写者 fail-closed。
    "wohler-exponent": _col(
        "float", note="风机元素机型快照的 Wohler 指数（正数；seed/clone 都有效）。"
                      "生产口径：综合1=m1 自建，综合2/3 克隆后分别改成 4/10"),
    # 2026-11-24（W14）：显式选择 seed 的 WRAWTType.Version。克隆行的版本来自克隆源，
    # 填了会被写者拒；留空保持 Name TOP1，多版本时写者 warning。
    "wt-type-version": _col(
        "str", note="seed 的机型版本（dbo.WTTypeVersion.Name 或 Id）；仅 --seed 有效。"
                    "留空=按 Name TOP1（多版本时告警）；clone 行不可填（版本来自克隆源）"),
    # 2026-11-29（W29-A4）：逐元素/逐绘图版本。列名复数、写者 flag 名单数
    # （element-version / mapping-version，可重复）；与 wt-type-version 同一套搬运
    # 口径：版本是否属于该元素所选机型由写者 fail-closed。
    "element-versions": _col(
        "str", note="每风机元素指定机型版本，格式 元素=版本;元素=版本"
                    "（版本=WTTypeVersion.Name 或 Id）；仅 --seed 生效；"
                    "未给出的元素沿用 wt-type-version；版本必须属于该元素所选机型"),
    "mapping-versions": _col(
        "str", note="每绘图元素指定默认机型版本，格式 绘图=版本;绘图=版本；仅 --seed 生效；"
                    "未给出的绘图沿用 wt-type-version；版本必须属于该绘图默认机型"),
}

# 这 9 列只在 --seed 路径被写者消费；克隆通道（如全链样例的 synthesis 行）用不到。
# P1-5/P1-4 的 4 列不是 seed-only，样例表头照常带齐（值留空）。
SEED_ONLY_MAPPING_COLUMNS = ("element-types", "element-climatology", "element-height",
                             "element-use-turbulence", "temporal-elements",
                             "mapping-types", "wt-type-version",
                             "element-versions", "mapping-versions")

# 2026-12-01（内网综合步）：seed=true 与 clone-from 同填时判为克隆，这些列是模板
# 第 2 行（样例 seed 行）继承来的残留，写者克隆路径一律 INPUT 拒，链内直接不传。
# height 不在写者 seed_only 里（克隆可用它覆盖源 SelectedHeight），但继承来的 80
# 是模板示例数值，按克隆语义「只改 Wohler」不保留——冲突裁决时一并忽略并告警。
SYNTHESIS_CONFLICT_CLONE_IGNORED = (
    "height", "reference-climatology", "reference-element",
    "computation-id-from", "extreme-wind-reference", "wind-turbine-type",
    "clear-extreme-wind-reference",
) + SEED_ONLY_MAPPING_COLUMNS


def synthesis_effective_channel(row: dict) -> tuple:
    """综合行实际通道 ``("seed" | "clone", conflict)``。

    旧版生成器（2026-12-01 前）经 `_write_workbook` 把模板第 2 行（样例 seed 行）的
    seed=TRUE / reference-climatology=M1 / height=80 默认值合并进每条克隆行，出现
    ``seed=true`` 与 ``clone-from`` 同填；编排器原先按 seed 单选，clone-from 被静默
    丢弃，行实际跑种子通道（多塔配置随后报「必须用 --element-climatology」）。

    裁决按「哪条通道有实质输入」：
      · 9 个 seed-only 映射列任一非空 → 种子（用户填了种子映射；写者不接受克隆
        行带这些列）；
      · 全空 → 克隆（clone-from 是显式意图，seed 与其它 seed-only 标量是模板继承）。
    冲突由 validate 以告警呈现，不静默。
    """
    seed = bool(row.get("seed"))
    clone = bool(row.get("clone-from"))
    if seed and clone:
        filled = any(row.get(column) for column in SEED_ONLY_MAPPING_COLUMNS)
        return ("seed" if filled else "clone", True)
    return ("seed" if seed else "clone", False)


def _parse_pair_text(raw: Any) -> Optional[list]:
    """``k=v;k=v`` 形单元格 -> ``[(k, v)]``；空、含空项或缺 ``=`` 返回 None。

    只用于链内的对齐判断；格式是否合法仍归写者的 INPUT 校验（本函数看不懂就
    返回 None，不替写者裁决，也不改写原值）。
    """
    text = str(raw or "").strip()
    if not text:
        return None
    pairs = []
    for token in text.split(";"):
        item = token.strip()
        if not item or "=" not in item:
            return None
        label, _, value = item.partition("=")
        label, value = label.strip(), value.strip()
        if not label or not value:
            return None
        pairs.append((label, value))
    return pairs or None


def synthesis_single_element_type(row: dict) -> Optional[str]:
    """种子行风机元素的唯一机型；混排或未指定返回 None。

    与写者口径一致：``--element-type`` 逐元素优先，未逐元素时回退
    ``--wind-turbine-type``。用于把「应用于绘图的风机类型」对齐到风机元素机型
    （2026-12-01 内网综合4：旧工作簿的 mapping 机型是库内同名搜索匹配的裸名，
    与 Case 实际导入机型不同，引擎建 WRA 块取不到 source 直接 NRE）。
    """
    pairs = _parse_pair_text(row.get("element-types"))
    if pairs:
        values = {value for _, value in pairs}
        return next(iter(values)) if len(values) == 1 else None
    return str(row.get("wind-turbine-type") or "").strip() or None


def synthesis_single_element_version(row: dict) -> Optional[str]:
    """种子行风机元素的唯一版本；版本不唯一或未指定返回 None。

    未逐元素给版本的沿用 ``wt-type-version``（与写者 ``_seed_wt_type`` 同一套
    回退）；版本是否属于该机型仍归写者 fail-closed。
    """
    default = str(row.get("wt-type-version") or "").strip() or None
    pairs = _parse_pair_text(row.get("element-types"))
    if not pairs:
        return default
    overrides = dict(_parse_pair_text(row.get("element-versions")) or [])
    versions = {overrides.get(label) or default for label, _ in pairs}
    return next(iter(versions)) if len(versions) == 1 else None


def _synthesis_source_row(row: dict, rows: Optional[list],
                          default_site: Optional[str] = None) -> Optional[dict]:
    """克隆行在同一工作簿里的克隆源行（按 name，要求站点/Case 兼容）。

    旧版生成器的冲突克隆行会从模板继承 ``configuration``（CaseElementConfiguration）
    与 ``wake-mapping-computation=1``，而克隆源（第一条 Nomapping 种子）用的是
    Nomapping。克隆源在本工作簿里时，链可以按源行把这两项对齐，旧工作簿无需手改
    （2026-12-01 内网「克隆源元素快照未覆盖所选配置」）。
    """
    name = str(row.get("clone-from") or "").strip()
    if not name:
        return None
    site = str(row.get("site") or default_site or "").strip()
    case = str(row.get("case") or "").strip()
    for other in rows or []:
        if other is row:
            continue
        if str(other.get("name") or "").strip() != name:
            continue
        other_site = str(other.get("site") or default_site or "").strip()
        other_case = str(other.get("case") or "").strip()
        if site and other_site and other_site != site:
            continue
        if case and other_case and other_case != case:
            continue
        return other
    return None

# curtailment（2026-11-10 接入）：一行=一条限功率规则。列名照抄 --curtailment-json
# 的 payload 键（analysis/bind_elements/rules[].*），condition 子对象的四个键平铺成
# 四列（datasense/operator/value_min/value_max）——Excel 里没有嵌套，接口侧按 group 重建。
# 规则语义（各模式对 power_value 的要求、Between 必须 value_max、logic 只能 none/and/or…）
# 的 owner 是写者 mup_turbine_import.CurtailmentRule.validate：编排器不复刻第二套判定，
# 只做「必填在不在」「分组怎么切」「临时 JSON 怎么落/清」三件事（判据只在产生它的边界判一次）。
# 空单元格 = 该键不写进 payload，由写者按自身缺省（priority=行序+1、datasense=wind_speed、
# operator=greater_than、logic=none）兜底——缺省值同样归写者所有。
CURTAILMENT_COLUMNS = {
    "analysis": _col("str", required=True,
                     note="目标综合名/序号/Id（写者按 WRAAnalysis.Name 解析）；同名的连续行=同一份规则集"),
    "bind": _col("str", note="组级默认绑定：机型名或 all；留空=all（同综合多行共享这一份 bind_elements，"
                             "组内不一致则强拒；逐规则覆盖用 rule-bind）"),
    "rule-bind": _col("str", note="规则级绑定（P1-1）：机型名或 all，只作用于本行这条规则；"
                                  "留空=继承组级 bind。同组不同规则可以各绑各的机型"),
    "name": _col("str", required=True, note="规则名（CurtailmentConstraints.Name）"),
    "priority": _col("int", note="规则优先级；留空=写者按行序（第 n 行 → n）"),
    "type": _col("str", note="CurtailmentType：wind/grid/noise/environmental/other（或 0..4）；留空=wind"),
    "mode": _col("str", note="操作模式：shutdown/power_limit/power_factor/new_curve（或 0..3）；留空=shutdown"),
    # 列名带连字符 = parse_workbook 归一后的键（_norm_header：下划线→连字符，Excel 里
    # 写 power_value / power-value 都落到同一个键）；payload 里的键由 build_argv 还原成
    # 接口的下划线形状（power_value 等），两侧形状各自属于各自的 owner。
    "power-value": _col("float", note="power_limit 填 kW；power_factor 填比例（0<x≤1）"),
    "new-curve-mode": _col("str", note="仅 mode=new_curve 需要"),
    "logic": _col("str", note="none/and/or（条件树形状）；留空=none"),
    "datasense": _col("str", note="触发量：wind_speed/ambient_ti/temperature/...；留空=wind_speed"),
    "operator": _col("str", note="比较符：greater_than/between/...；留空=greater_than"),
    "value-min": _col("float", note="条件阈值（between 的下界）"),
    "value-max": _col("float", note="between/not_between 的上界"),
    "hysteresis": _col("bool", note="是否启用迟滞区间；留空=不启用(False)"),
    "hysteresis-enter": _col("float", note="迟滞进入值（HysteresisValueEnter）"),
    "hysteresis-exit": _col("float", note="迟滞退出值（HysteresisValueExit）"),
    "description": _col("str"),
}

# large-park（2026-11-10 接入）：一行=一座综合的大风场配置。列名与 mup_largepark_import
# 的 argparse 名逐字对应（下划线→连字符直译，不经任何改名表）；同一个 flag 面里没有的
# 东西（--data-root 是本机安装路径、--vault-root 是 MUP 用户工作区、--apply/--db/--json
# 归命令行）都不进 schema。
# **不要把编排器的 --vault-root 转发给 large-park**：那是副本 vault（weather/terrain 的
# 输入源），而 Files.Path 由 MUP 在它自己的 local_<用户>_<GUID> 工作区下解析；写进副本
# vault 的场区文件编辑器读不到。这条决策不变，只是另开一个**不同名**的全局参数
# `--mup-vault-root`（MUP 用户工作区）转发成这步的 `--vault-root`；不给就不转发，写者
# 自行推断，多工作区机器上它照旧 fail-closed 要求人工指定。
# 两个名字必须各管各的：复用同名参数会把副本 vault 当工作区送进这一步。
# 多边形校验（单个 Polygon、≥4 点、首尾闭合、平面投影米制坐标）的 owner 是写者
# （mup_largepark_import 的 GeoJSON 校验），编排器只核「文件在不在」。
LARGEPARK_COLUMNS = {
    "analysis": _col("str", required=True,
                     note="目标综合名/序号/Id（写者按 WRAAnalysis.Name/SynthesisNumber 解析）"),
    "park-name": _col("str", note="场区名（WRAAnalysisLargeParkConfiguration）"),
    "h-mean": _col("float", note="平均轮毂高度 m"),
    "d-mean": _col("float", note="平均风轮直径 m"),
    "z0": _col("float", note="中尺度粗糙度 z0 m"),
    "h-start": _col("float", note="IBL 起始高度 m"),
    "ibl1": _col("float"), "ibl2": _col("float"),
    "thrust-curve": _col("str", note="推力曲线选择器（WTTypeCurve GUID/机型/版本）；留空=不传该 flag，"
                                     "由写者按综合现有推力曲线解析"),
    "polygon-geojson": _col("path", note="场区多边形 GeoJSON（站点平面投影米制坐标，首尾闭合单个 Polygon）"),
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
    "output-dir": _col("path", required=True, note="所选产物+manifest 落盘目录（相对路径固定按 Excel "
                                                   "所在目录还原，不随目录是否存在漂移）"),
    "name": _col("str", note="输出文件名前缀；缺省=解析令牌（与 GUI「输出名确认」同语义）；"
                             "不允许路径分隔符/冒号（含盘符）/Windows 非法字符（* ? \" < > |）"
                             "/控制字符/首尾空白（防写出 output-dir）"),
    "context": _col("path", note="ExportContext JSON（工作簿元数据）；缺省走 LocalDB "
                                 "build_context 降级尝试（只读生产库，失败不阻断）"),
    "overwrite": _col("bool", note="输出已存在时是否覆盖（缺省拒，fail-closed）"),
    "production-kind": _col("enum", choices=tuple(sorted(expander.PRODUCTION_KINDS)),
                            note="发电量口径：with_wake / with_curtailment / with_wake_and_curtailment / "
                                 "without_wake_and_curtailment；留空=写者默认 with_wake"),
    # 2026-11-14：freshness 门缺列的收口。写者 export_case 一直有 sent_at（给了才评
    # freshness，缺省只告警），但 Excel 面没这列 ⇒ 从 Excel 走永远不评估新鲜度。
    # 列值透传给 verify_artifact，格式（ISO-8601 / epoch）由其判定，给错值即 failed。
    "sent-at": _col("str", note="综合发送时间（ISO-8601 或 epoch 秒）；给了才评估 freshness 门，"
                                "留空=不评估（manifest 记 freshness gate not evaluated）"),
    # 2026-11-19（计算完成等待，DB 状态面）：导出前等待目标综合算完。留空=不等
    # （沿用既有导出校验：.wrp 发现不到即 failed）；正数才生效，dry-run 只记 skipped。
    "wait-synthesis-timeout-min": _col(
        "float", note="apply 时在导出前等待该 Case 下 synthesis 号对应的综合算完，"
                      "最长 N 分钟（留空=不等）；判据=WROutputs.ExecutionStatus=2 且 "
                      "ErrorCode 为空；超时/失败/取消均停链"),
    "wait-synthesis-poll-seconds": _col(
        "int", note="等待综合的轮询间隔秒（默认 30，最小 1；只读 SELECT）"),
    # 2026-11-23：新列一律追加在末尾（既定约定），保持既有模板/位置型调用方的列序稳定。
    "server-result": _col("bool", note="true=综合结果字节只在服务器库的 FTP vault 里：导出前先"
                                       "用 mup_result_fetch 的宿主 fetch 模式下载该综合的 .wrp 到 "
                                       "<output-dir>/_server_fetch/run-<id>/order-<n>（只读；不发写库 SQL；"
                                       "宿主失败/未回传全部文件时自动改走 Python FTP 直连并按 Size/Hash 复核），"
                                       "再按 wrp_path 解析所选产物；缺省 false=读本地 vault。"
                                       "vault 地址/凭据走连接配置环境变量，不写进工作簿"),
    # 2026-12-01：按综合角色选产物。留空=旧工作簿语义（五件套全导出，避免既有手工行
    # 升级后静默少产物）；全链自动生成的行显式写：综合1 → excel,iec,turbulence,
    # frequency；综合2/3 → excel,iec；综合4(Mapping) 不自动导出。
    "products": _col("str", note="逗号分隔的产物角色：excel,iec,turbulence,frequency,"
                                 "production（留空=五件套全导出；自动行按综合号显式写）"),
    # 2026-12-10（W67-B 复核 P1-1）：Surfer/云图产物。true 时 server-result 行的
    # fetch 会同时下载该综合的 .wrm（原链路固定 wrp_only=True，导致该功能永不触发）。
    "surfer": _col("bool", note="true=同时导出综合结果 Surfer .dat（需要服务器库/本地 "
                                "Vault 有该综合的 .wrm；与 .wrp 同批下载并校验综合号）"),
    "cloudmap": _col("bool", note="true=在 Surfer .dat 基础上渲染云图 PNG（PySide6 离屏；"
                                  "需项目目录内的风机/测风塔坐标；失败降级不阻断五件套）"),
}

SHEET_COLUMNS: dict[str, dict[str, dict]] = {
    "project": PROJECT_COLUMNS, "site": SITE_COLUMNS, "terrain": TERRAIN_COLUMNS,
    "roughness": ROUGHNESS_COLUMNS,
    "weather": WEATHER_COLUMNS, "turbine": TURBINE_COLUMNS, "element": ELEMENT_COLUMNS,
    # 2026-11-26：字典键序与 CHAIN 保持一致（列清单导出按本序编号 07/08/09）。
    "mapping": MAPPING_COLUMNS, "config": CONFIG_COLUMNS,
    "cfd": CFD_COLUMNS, "synthesis": SYNTHESIS_COLUMNS,
    # sheet 键带连字符：Excel 里叫 large_park / large-park 都归一到 "large-park"
    # （_norm_header 下划线→连字符；curtailment 无分隔符，两种写法本就同一个键）。
    "curtailment": CURTAILMENT_COLUMNS, "large-park": LARGEPARK_COLUMNS,
    # sheet 键带连字符：parse_workbook 用 _norm_header 归一 sheet 名（下划线→连字符），
    # Excel 里叫 export_result / export-result 都会归一到这里；manifest 板块键仍是下划线。
    "export-result": EXPORT_COLUMNS,
}

BOOL_TRUE = {"true", "1", "yes", "y", "是"}
BOOL_FALSE = {"false", "0", "no", "n", "否"}


class BuildError(Exception):
    """fail-closed 输入错误（schema/校验/守卫），退出码 2。"""


def _bind_key(value: Any) -> str:
    """`bind` 的语义比较键：去空白、大小写不敏感；`all` 是大小写不敏感的哨兵。

    写者 `_resolve_elements` 用 `bind.lower() == "all"` 判哨兵、用 SQL 的默认排序规则比机型名，
    编排器的组内一致性判据必须同口径，否则 `all`/`ALL` 混写会被误报冲突。
    """
    text = str(value or "").strip()
    return "all" if text.casefold() == "all" else text.casefold()


def _curtailment_bind_conflicts(analysis: str, group: list[dict]) -> list[str]:
    """同一综合的多行共享一个**组级** `bind_elements`：返回组内 bind 冲突说明（空 = 一致）。

    判据只在编排器成立（写者一次只收一份 payload，看不到跨行冲突），所以静态校验与
    `curtailment_payloads` 共用这一份实现，避免两处措辞/口径分叉。

    P1-1 起 `rule-bind` 是**逐规则**覆盖，组内各规则可以各绑各的机型，不受这条一致性
    约束；这里只管 `bind` 列本身（组级默认）。换句话说：
      · `bind` 组内必须一致（或全留空 → all），否则 fail-closed；
      · `rule-bind` 不参与一致性检查，冲突检查留给写者（每条规则各自解析元素集）。
    """
    if not group:
        return []
    first_row = group[0]
    first_bind = str(first_row.get("bind") or "").strip()
    first_key = _bind_key(first_bind)
    conflicts: list[str] = []
    for row in group[1:]:
        row_bind = str(row.get("bind") or "").strip()
        if not row_bind:
            continue
        row_key = _bind_key(row_bind)
        if first_key:
            if row_key != first_key:
                conflicts.append(
                    "curtailment 综合「{}」第 {} 行 bind「{}」与第 {} 行 bind「{}」冲突："
                    "同一综合所有规则共享同一个组级 bind_elements，组内必须一致；"
                    "要让某条规则绑不同机型，请用 rule-bind 列（逐规则覆盖）。"
                    .format(analysis, row.get("_row", "?"), row_bind,
                            first_row.get("_row", "?"), first_bind))
        elif row_key != "all":
            conflicts.append(
                "curtailment 综合「{}」第 {} 行 bind 留空（默认 all），但第 {} 行"
                "指定了 bind「{}」冲突：同一综合所有规则共享同一个组级 bind_elements，"
                "组内必须一致；要让某条规则绑不同机型，请用 rule-bind 列（逐规则覆盖）。"
                .format(analysis, first_row.get("_row", "?"),
                        row.get("_row", "?"), row_bind))
    return conflicts


def _split_element_list(text: Any) -> list[str]:
    """config-elements 单元格 → 元素标识清单（中英文逗号/分号都当分隔符）。

    去空白、丢空项（尾逗号/连续逗号不产生空 token）；label 里的空格是名字的一部分，
    所以不按空白切。去重与顺序语义归调用方（build_argv 组内并集）。
    """
    parts = re.split(r"[,，;；]", str(text or ""))
    return [part.strip() for part in parts if part.strip()]


# --- 分幅（tile）解析：名字 → 西南角 → 覆盖格子 --------------------------------
# 口径来源与限制（2026-11-16，用户裁定「Excel 里只做解析+校验」）：
#   · **分幅名形状与角点约定来自用户口述，仓内零证据**：生产代码与 docs 里搜不到
#     「分幅 / N24E099 / n25_e085」。粗糙度 3°×3°、地形 5°×5° 也是口述。
#     SRTM/NASADEM 的惯例是「角点取西南角、边长按整度」，本模块按该惯例落地——
#     这是 **inference，未经厂商确认**；不为了「更稳」再猜第二套约定（两种都认=都不认）。
#   · 数字取西南角：N24E099 覆盖纬度 [24,27)、经度 [99,102)（3° 粗糙度口径）。
#   · 这里只做形状推断：不挂载、不读库、不换算坐标系。本机没有 pyproj
#     （py -3.11 -c "import pyproj" → ModuleNotFoundError），mup_input_contract 的
#     （py -3.11 -c "import pyproj" → ModuleNotFoundError）；站点/绘图坐标是项目
#     投影（预览⑤ target EPSG）的米、分幅名是经纬度，**两者在仓内没有任何换算通路**。
#     ⇒「分幅是否覆盖计算区域」只能吃用户填的 area-latlon；没填就是 unknown。
TILE_NAME_PATTERNS = (
    # N24E099 / S24W099 —— 3° 粗糙度分幅口径
    (re.compile(r"^([NSns])(\d{2})([EWew])(\d{3})$"), "compact"),
    # n25_e085_nasadem —— 5° 地形分幅口径
    (re.compile(r"^([NSns])(\d{2})_([EWew])(\d{3})(?:_[A-Za-z0-9]+)*$"), "underscore"),
)

# 分幅边长（度）的缺省口径：粗糙度 3°、地形 5°（用户口述；tile-deg 列可逐行覆盖）。
ROUGHNESS_TILE_DEG = 3
TERRAIN_TILE_DEG = 5

# 缺失格坐标的上限。area-latlon 填成全球而 tile-deg=3 时缺格是 7200 个，全塞进
# 报告 JSON 单行就 ~110 KB——保留完整清单没有用处（人看的是「缺哪一片」），
# 所以报告只留前 TILE_MISSING_LIMIT 个 + `missing_count` 总数；校验报文更紧（8 个）。
# 覆盖结论不受影响：`coverage` 在截断之前就已定下。
TILE_MISSING_LIMIT = 50
TILE_MISSING_ERROR_LIMIT = 8


def _split_tile_list(text: Any) -> list[str]:
    """分幅名清单 → 名字列表。分隔符与 _split_element_list 一致（, ， ; ；）。

    去空白、丢空项（尾分隔符/连续分隔符不产生空 token）；**不做大小写归一**——
    保留用户原样，内网按名检索时大小写可能有意区分；判重时才按 upper 归一。
    单元格非空但这里返回空（只有分隔符）由校验层报错，不当「没填」。
    """
    parts = re.split(r"[,，;；]", str(text or ""))
    return [part.strip() for part in parts if part.strip()]


def _match_tile_name(name: Any) -> Optional[tuple[str, float, float]]:
    """名字 → (命名族, lat0, lon0)；不认识的形状返回 None。

    只认 TILE_NAME_PATTERNS 里的两个命名族。数字取西南角（inference，见上）。
    """
    text = str(name or "").strip()
    for pattern, family in TILE_NAME_PATTERNS:
        match = pattern.match(text)
        if match is None:
            continue
        lat = float(match.group(2))
        lon = float(match.group(4))
        if match.group(1).upper() == "S":
            lat = -lat
        if match.group(3).upper() == "W":
            lon = -lon
        return family, lat, lon
    return None


def parse_tile_name(name: str) -> Optional[tuple[float, float]]:
    """分幅名 → (lat0, lon0) 西南角；不认识的形状返回 None。

    **inference（未经厂商确认）**：数字取西南角（SRTM/NASADEM 惯例），边长由同一行
    的 tile-deg 给（留空取 3°/5° 口径缺省）。本函数只做形状识别——不校验取值范围、
    不读盘、不换算坐标系，也不推断文件名（分幅名此刻还没有路径）。
    """
    matched = _match_tile_name(name)
    if matched is None:
        return None
    return matched[1], matched[2]


def tile_bbox(lat0: float, lon0: float, size: float) -> tuple[float, float, float, float]:
    """→ (minLat, minLon, maxLat, maxLon)，半开区间 [lat0, lat0+size)。

    半开是刻意的：相邻分幅在边界上既不重叠也不留缝（[24,27) + [27,30)）。
    """
    size = float(size)
    return (float(lat0), float(lon0), float(lat0) + size, float(lon0) + size)


def _grid_key(lat: float, lon: float) -> tuple[float, float]:
    """格子键：坐标按 1e-9 取整，避免 0.1 这类边长的浮点乘法把同一格算成两格。"""
    return (round(float(lat), 9), round(float(lon), 9))


def tiles_cover_area(tiles: list[tuple[float, float]], size: float,
                     area: tuple[float, float, float, float]) -> dict:
    """按名字推出来的分幅是否覆盖 area。返回
    {"covered": bool, "missing": [(cell_lat, cell_lon), ...], "tiles_parsed": n}。

    做法：按 size 把 area 切成格子（floor(minLat/size) .. floor((maxLat-eps)/size)），
    逐格查是否在 tiles 集合里。eps=1e-9（落在分幅边界上的 area 不算多要一格）。
    `missing` 是格子西南角（与 parse_tile_name 同坐标口径），只有 area 合法时才有意义。

    注意：这是**从名字推出来的**覆盖，不是从文件内容推出来的——名字形状未知的名字
    根本进不来（调用方须把 unparsed 一起带上，不能让「推不出」冒充「不覆盖」）。
    """
    size = float(size)
    eps = 1e-9
    min_lat, min_lon, max_lat, max_lon = (float(value) for value in area)
    cell_lats = range(math.floor(min_lat / size), math.floor((max_lat - eps) / size) + 1)
    cell_lons = range(math.floor(min_lon / size), math.floor((max_lon - eps) / size) + 1)
    have = {_grid_key(lat, lon) for lat, lon in tiles}
    missing = [(lat * size, lon * size) for lat in cell_lats for lon in cell_lons
               if _grid_key(lat * size, lon * size) not in have]
    return {"covered": not missing, "missing": missing, "tiles_parsed": len(tiles)}


def _parse_area_latlon(text: Any) -> Optional[tuple[float, float, float, float]]:
    """`area-latlon` 单元格 → (minLat, minLon, maxLat, maxLon)；解析不出 4 个数返回 None。

    中英文逗号/分号/空白都作分隔符（与其它清单列同口径）。只解析形状——顺序
    （min<max）与取值范围（lat∈[-90,90]、lon∈[-180,180]）由校验层判。
    """
    tokens = [token for token in re.split(r"[,，;；\s]+", str(text or "").strip()) if token]
    if len(tokens) != 4:
        return None
    try:
        return tuple(float(token) for token in tokens)  # type: ignore[return-value]
    except ValueError:
        return None


def _area_latlon_ok(area: Optional[tuple[float, float, float, float]]) -> bool:
    """area 可用于覆盖判定：顺序成立且落在经纬度合法区间内。"""
    if area is None:
        return False
    min_lat, min_lon, max_lat, max_lon = area
    return (min_lat < max_lat and min_lon < max_lon
            and -90 <= min_lat <= 90 and -90 <= max_lat <= 90
            and -180 <= min_lon <= 180 and -180 <= max_lon <= 180)


def _tile_reading(row: dict, default_deg: int) -> dict:
    """分幅三列 → 一份只读读数（校验层与 tile_plan 共用，避免两处口径分叉）。

    coverage 三态（**unknown 不退化成 covered**）：
      · tiles 为空 / tile-deg 非法 / area-latlon 缺失或不可用 → unknown；
      · 已解析分幅把 area 全覆盖 → covered（多出来的无法解析名字不影响结论）；
      · 有空格且全部名字可解析 → not_covered；
      · 有空格且存在无法解析的名字 → unknown（那些名字可能正好补上空格，不能判死），
        此时 `missing` 仍列出已解析分幅留下的空格，但它不构成结论。
    """
    raw_tiles = row.get("tiles")
    text = "" if raw_tiles is None else str(raw_tiles).strip()
    names = _split_tile_list(text)
    parsed: list[tuple[float, float]] = []
    unparsed: list[str] = []
    for name in names:
        coords = parse_tile_name(name)
        if coords is None:
            unparsed.append(name)
        else:
            parsed.append(coords)
    deg = row.get("tile-deg")
    if deg is None:
        size: Optional[float] = default_deg
    elif isinstance(deg, (int, float)) and not isinstance(deg, bool) and deg > 0:
        size = deg
    else:
        size = None
    area = _parse_area_latlon(row.get("area-latlon"))
    coverage = "unknown"
    missing: list[tuple[float, float]] = []
    if text and size is not None and _area_latlon_ok(area):
        measured = tiles_cover_area(parsed, size, area)
        missing = list(measured["missing"])
        if not missing:
            coverage = "covered"
        elif not unparsed:
            coverage = "not_covered"
    return {"tiles_text": text, "names": names, "parsed": parsed,
            "unparsed": unparsed, "tile_deg": size, "area": area,
            "coverage": coverage, "missing": missing}


def _empty_tile_plan() -> dict[str, list[dict]]:
    """空的分幅清单，给「workbook 还没解析就停链」的路径（旧 manifest 残留等）。

    空清单 ≠ 用户没填：`tiles` 列根本没被读到。报告里 `stopped` 会说明停在哪一步。
    """
    return {"roughness": [], "terrain": []}


def build_tile_plan(tables: dict[str, list[dict]],
                    default_site: Optional[str] = None) -> dict[str, list[dict]]:
    """分幅清单 → 报告用 `tile_plan`（纯静态：不读库、不换算、不挂载）。

    只有 `tiles` 单元格非空的行才进清单——这就是「我填的分幅被读到了」的凭据。
    `coverage` 三态见 `_tile_reading`；用户没填 area-latlon 时是 unknown（不默认通过）。
    行里别的列（source / mount-stream / tif）一律不动：本函数只读 tiles 三列。

    `missing` 只留前 `TILE_MISSING_LIMIT` 个格坐标，`missing_count` 是未截断的总数
    （覆盖结论在截断前已定，两者不冲突）。`missing_count == len(missing)` 时没有截断。
    """
    plan: dict[str, list[dict]] = {"roughness": [], "terrain": []}
    for sheet, default_deg in (("roughness", ROUGHNESS_TILE_DEG),
                               ("terrain", TERRAIN_TILE_DEG)):
        for row in tables.get(sheet) or []:
            reading = _tile_reading(row, default_deg)
            if not reading["tiles_text"]:
                continue
            plan[sheet].append({
                "sheet": sheet,
                "row": row.get("_row"),
                "site": row.get("site") or default_site,
                "tiles": list(reading["names"]),
                "tile_deg": reading["tile_deg"],
                "area_latlon": list(reading["area"]) if reading["area"] else None,
                "coverage": reading["coverage"],
                "missing": [list(cell) for cell in reading["missing"][:TILE_MISSING_LIMIT]],
                "missing_count": len(reading["missing"]),
                "unparsed": list(reading["unparsed"]),
            })
    return plan


def _display_cell(value: Any) -> str:
    """静态校验报文里的当前值：布尔写 `true/false`，空值写「（留空）」。"""
    if value is None:
        return "（留空）"
    if isinstance(value, bool):
        return "true" if value else "false"
    return repr(value)


def _same_analysis_selector(left: Any, right: Any) -> bool:
    """综合选择器匹配：按写者 `_sql_name_or_id` 的 ASCII 口径精确比较名或 Id。

    synthesis.name 是新建综合名（str）；curtailment.analysis 也接受纯 ASCII
    GUID/序号。序号无法从工作簿行反推，因此只认显式 name/Id 字面量相等。
    """
    return str(left or "").strip() == str(right or "").strip()


def curtailment_switch_gaps(tables: dict[str, list[dict]],
                            assume_existing_analysis: bool = False
                            ) -> tuple[list[str], list[str]]:
    """P0-1 静态硬门：有规则就必须在同一工作簿里显式启用该综合的限功率计算。

    按 synthesis.name 精确匹配（兼容纯 ASCII Id 选择器）；库内序号是写后才确定的，
    工作簿里没有可核对的列，不能凭猜把规则挂到某一行综合上。逐个 analysis 报错，
    不因第一个失败掩盖其余。

    `assume_existing_analysis=True`（CLI `--assume-curtailment-enabled`）：调用方
    显式声明 curtailment 指向的是**库内既有综合**且其 `Global_ComputeCurtailment`
    已为 1，允许工作簿不给 synthesis 行；每个这样的 analysis 产出一条 warning，
    apply 模式下写后探针仍会复核开关。若工作簿**带了** synthesis 行，门照常要求
    该行 `compute-curtailment=true`：显式断言不覆盖工作簿内的显式 false。

    返回 `(errors, warnings)`。
    """
    groups: dict[str, list[dict]] = {}
    for row in tables.get("curtailment") or []:
        analysis = str(row.get("analysis") or "").strip()
        if analysis:
            groups.setdefault(analysis, []).append(row)
    synthesis_rows = tables.get("synthesis") or []

    errors: list[str] = []
    warnings: list[str] = []
    for analysis, rules in groups.items():
        matches = [row for row in synthesis_rows
                   if _same_analysis_selector(row.get("name"), analysis)]
        where = "curtailment 综合「{}」（规则 {} 行）".format(analysis, len(rules))
        if not matches:
            if assume_existing_analysis:
                warnings.append(
                    "{} 未提供 synthesis 行：按 --assume-curtailment-enabled 视为库内"
                    "既有综合；apply 模式的写后探针会复核 "
                    "Global_ComputeCurtailment=1，未启用则本步失败".format(where))
                continue
            errors.append(
                "{} 缺 synthesis 对应行：synthesis sheet 没有 name/Id={!r} 的行，"
                "无法确认 Global_ComputeCurtailment 已启用。该综合已在库内时，请先"
                "确认 GUI 已勾选「计算限功率」，再加 --assume-curtailment-enabled；"
                "若要在本工作簿新建综合，则必须补该综合的 synthesis 行"
                .format(where, analysis))
            continue
        if len(matches) > 1:
            errors.append(
                "{} 的 synthesis 对应行不唯一：name/Id={!r} 有 {} 行，"
                "无法确认该综合的 compute-curtailment".format(
                    where, analysis, len(matches)))
            continue
        row = matches[0]
        value = row.get("compute-curtailment")
        if value is not True:
            errors.append(
                "{} 的 synthesis 第 {} 行 compute-curtailment 当前值 {}，"
                "必须显式填 true/1/yes 才会启用计算并在 GUI 显示规则".format(
                    where, row.get("_row", "?"), _display_cell(value)))
    return errors, warnings


def _large_park_switch_gaps(tables: dict[str, list[dict]]) -> tuple[list[str], list[str]]:
    """大场开关与 large-park 写者步骤的静态对齐（W24，按既有裁决只 warning）。

    旧裁决（`docs/04-调研与对标/综合发送前置条件台账_20261118.md` 与
    《综合详细设置…20261126》P0）明确：UI/链前只提示，不因为「开了开关但没有
    large-park 行」阻断保存；硬阻断归 `mup_largepark_import.build_plan` 的
    PRECONDITION 与 apply 后的 `largepark_inputs_rows` 探针。这里不做第二次裁决。

    `params` 里的 `SpeedReductionModelPark_KForced` 是 `PARAM_PINS` 固定为 NULL 的
    Pin 列，写者拒绝 `--param` 覆盖；旧工作簿若仍带该 token，会在综合步 INPUT 失败。
    这是可静态判定的输入错误，直接拦在链开始前，而不是写一半才炸。
    """
    errors: list[str] = []
    warnings: list[str] = []
    park_rows = tables.get("large-park") or []
    setters = {str(row.get("analysis") or "").strip() for row in park_rows
               if str(row.get("analysis") or "").strip()}

    for row in tables.get("synthesis") or []:
        where = "synthesis 第 {} 行".format(row.get("_row", "?"))
        if row.get("wake-large-park-computation") == 1:
            name = str(row.get("name") or "").strip()
            if name not in setters:
                warnings.append(
                    "{} wake-large-park-computation=1 但本工作簿没有 analysis={!r} 的 "
                    "large-park 行；按 W24 既有裁决这是 warning 而非静态阻断——"
                    "large-park 写者会在写库前检查多边形 Files 与推力曲线，"
                    "apply 后 largepark_inputs_rows 探针复核；若场区已在库内，"
                    "确认后可用 data-layer 写入".format(where, name))
        for token in str(row.get("params") or "").split(";"):
            if token.strip().split("=", 1)[0].strip() == "SpeedReductionModelPark_KForced":
                errors.append(
                    "{} params 含 SpeedReductionModelPark_KForced（写者 PARAM_PINS "
                    "固定 NULL，禁止 --param 覆盖）；大风场不需要手工填 KForced，"
                    "请从 params 列删除该 token".format(where))
    return errors, warnings


# --- 解析 --------------------------------------------------------------------

def _norm_header(text: Any) -> str:
    """表头归一：去空白、小写、下划线→连字符（access_level ≡ access-level）。"""
    return str(text or "").strip().lower().replace("_", "-")


def _cell_str(value: Any) -> str:
    if value is None:
        return ""
    text = str(value).strip()
    return "" if text.lower() in {"none", "null"} else text


def element_pcm_gap(row: dict) -> Optional[str]:
    """element 行「pcm=true」的违规原因；None 表示合规。

    单一判据，Excel 路径（validate_tables）与项目文件夹路径（mup_folder_scan）共用：
      "result"                   —— 结果点没有计算点模型，不支持 pcm；
      "missing-ground-elevation" —— mast/turbine 声明了 pcm 却没给地面高程。
    只判「值在不在」，不判「值是不是本项目的实测值」——后者归生成侧（
    mup_project_excel_fill.build_rows 对无来源的风机显式清空），不在这里猜。
    """
    if not row.get("pcm"):
        return None
    if row.get("kind") == "result":
        return "result"
    if not _cell_str(row.get("ground-elevation")):
        return "missing-ground-elevation"
    return None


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
    if spec["type"] == "heights":
        # 多高度单元格：分号/逗号/中文标点/空白都作分隔符；逐项转 float。
        # 去重/顺序语义归写者 MastSpec.heights（owner），这里只负责解析。
        values: list[float] = []
        for part in re.split(r"[;,，；\s]+", text):
            if not part:
                continue
            try:
                values.append(float(part))
            except ValueError:
                raise BuildError("{} 列「{}」含非数值高度: {!r}".format(
                    where, column, part))
        if not values:
            raise BuildError("{} 列「{}」没有可解析的高度: {!r}".format(where, column, raw))
        return values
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

    只认 SHEET_ORDER 里的已知 sheet 名；表头行归一后与 SHEET_COLUMNS 对齐，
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
    都要站点容器在场。**只声明分幅**（tiles 有、mount-stream/tif 都没有）的行本轮
    不产出任何调用，同样不需要站点容器——用户顺手填的 site 是「这些分幅属于哪个站」
    的备忘，不是挂载目标。其余 sheet 按 CONTAINER_CONSUMERS 直取。今天取值只会是
    「site」或空：dbo.Projects 没有行级消费者，它的空位走判据②（见 core_container_gaps）。
    """
    containers = tuple(CONTAINER_CONSUMERS.get(sheet, ()))
    if sheet == "terrain" and row.get("tiles") \
            and not row.get("mount-stream") and not row.get("tif") \
            and not row.get("geodata"):
        containers = tuple(item for item in containers if item != "site")
    elif sheet == "terrain" and "site" in containers \
            and not row.get("mount-stream") and not row.get("geodata") \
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


# --- turbine 同名多行（W19：同机型多性能曲线版本；P1-11：版本内多密度）-------------
# 行键 = (name, version-name)。同名同版本多行 = 同一版本的 N 套密度曲线（一次调用写完，
# --curves-json）；同名不同版本 = 同一 WTType 下的多个版本，按行序依次
# 「首版本建型/归档重建（on-existing 策略）→ 后续版本 add-version」。
# 下面这些列属于**机型本体**（落进同一个 WTType/Design/Cert/Version 行），组内必须一致。
TURBINE_GROUP_COLUMNS = (
    "model", "country", "description", "cost-by-kw", "currency",
    "blades", "power-control", "cert-norm", "wohler-exponent",
    "speed-class", "turbulence-class", "access-level", "hub-height", "elevation",
    "golden-power", "golden-thrust",
    "owner-id", "existing-type", "existing-type-id",
)
# 同一版本内必须一致的列（一个版本只有一条 WTTypeVersion 行、一个引用版本名）。
# `on-existing` 不在此列：它是**首版本**的策略，第 2 个版本起固定 add-version。
TURBINE_VERSION_GROUP_COLUMNS = ("version-description", "version-on-existing",
                                  "existing-version", "existing-version-id")


def turbine_groups(rows: list[dict]) -> list[tuple[str, list[dict]]]:
    """turbine 行按 name 分组（序 = 首次出现序）。同名多行 = 同机型多曲线/多版本。"""
    groups: dict[str, list[dict]] = {}
    for row in rows:
        groups.setdefault(str(row.get("name") or "").strip(), []).append(row)
    return list(groups.items())


def turbine_version_groups(group: list[dict]) -> list[tuple[str, list[dict]]]:
    """同名机型内按 version-name 再分组（序 = 首次出现序，大小写不敏感）。

    返回 [(version_key, rows)]；version_key 取首行的原文（后续行大小写不一致时以首行为准，
    真正写库的版本名由写者按库内原文归一）。
    """
    subgroups: dict[str, list[dict]] = {}
    for row in group:
        key = str(row.get("version-name") or "").strip().casefold()
        subgroups.setdefault(key, []).append(row)
    return [(str(rows[0].get("version-name") or "").strip(), rows)
            for rows in subgroups.values()]


def _turbine_row_origin(row: dict) -> str:
    """冲突报错里的源文件（`wtg` 列，解析后为绝对路径；没有时返回空串）。

    2026-12-07 内网：报错只给行号时，操作员看到「同名机型/同密度出现 2 次」会以为
    是库里已有同名机型；实际是工作簿两行（常见于项目里同时放了 `机型_版本.wtg`
    与同名 `.txt` 源表）。带上源文件路径，才能直接指出该删/移走哪一份。
    """
    wtg = str(row.get("wtg") or "").strip()
    return wtg


def _turbine_row_labels(group: list[dict]) -> str:
    labels = []
    for row in group:
        origin = _turbine_row_origin(row)
        labels.append("第 {} 行{}".format(
            row.get("_row"), "（{}）".format(origin) if origin else ""))
    return "、".join(labels)


def _turbine_group_conflicts(name: str, group: list[dict]) -> list[str]:
    """同名多行的冲突判定（机型本体列不一致 / 版本内同密度重复 / 引用模式混用）。

    「同密度重复」只在**同一版本内**成立（手册 en p.71 §1.19.6：同一密度不能有多套
    功率+推力曲线）；不同版本可以同密度（MUP 按 `WTTypeCurve.Version` 过滤曲线，
    `GetPowerCurves`/`GetThrustCurves` 的 IL 证据见 mup_turbine_import 模块注释）。
    """
    errors: list[str] = []
    where = "工作簿 turbine 表机型「{}」（{}）".format(
        name, _turbine_row_labels(group))
    first = group[0]
    for column in TURBINE_GROUP_COLUMNS:
        values = {json.dumps(row.get(column), ensure_ascii=False, default=str) for row in group}
        if len(values) > 1:
            errors.append("{} 列「{}」取值不一致（{}）：同名多行属于同一个 WTType，"
                          "机型本体列必须一致".format(
                              where, column,
                              " / ".join(sorted(values))))
    ref_rows = [row for row in group if row.get("existing-type") or row.get("existing-version")]
    if ref_rows and len(ref_rows) != len(group):
        errors.append("{} 混用了「.wtg 建型」与「引用库内机型（existing-type）」两类行；"
                      "一个机型的行必须二选一（引用模式不写类型/曲线）".format(where))
    if ref_rows and (first.get("existing-type") or first.get("existing-version")):
        if len(turbine_version_groups(group)) > 1:
            errors.append("{} 引用库内机型时同一 name 只能有一行/一个版本"
                          "（引用不写任何行，多版本没有意义）".format(where))
    subgroups = turbine_version_groups(group)
    # 首版本的 on-existing 是整组策略：首版本组内必须一致（多密度行共享同一策略）。
    first_policies = {str(row.get("on-existing") or "").strip().lower()
                      for row in (subgroups[0][1] if subgroups else [])}
    if len(first_policies) > 1:
        errors.append("{} 首版本组内 on-existing 取值不一致（{}）".format(
            where, " / ".join(sorted(first_policies))))
    for index, (version, rows) in enumerate(subgroups):
        if index == 0:
            continue
        for row in rows:
            policy = str(row.get("on-existing") or "").strip().lower()
            if policy and policy != "add-version":
                errors.append(
                    "{} 第 {} 行属于第 {} 个版本「{}」，其 on-existing 必须留空或 "
                    "add-version（第 2 个版本起自动 add-version）".format(
                        where, row.get("_row"), index + 1, version))
    for version, rows in subgroups:
        vwhere = "{} 版本「{}」".format(where, version or "（空）")
        for column in TURBINE_VERSION_GROUP_COLUMNS:
            values = {json.dumps(row.get(column), ensure_ascii=False, default=str)
                      for row in rows}
            if len(values) > 1:
                errors.append("{} 列「{}」取值不一致（{}）：同一版本只有一条 "
                              "WTTypeVersion 行".format(
                                  vwhere, column, " / ".join(sorted(values))))
        seen: dict[float, int] = {}
        for row in rows:
            if row.get("air-density") is None:
                continue
            rho = float(row["air-density"])
            seen[rho] = seen.get(rho, 0) + 1
        for rho, count in sorted(seen.items()):
            if count > 1:
                sources = "；".join(
                    "第 {} 行 {}".format(
                        row.get("_row"),
                        _turbine_row_origin(row) or "（无源文件）")
                    for row in rows
                    if row.get("air-density") is not None
                    and float(row["air-density"]) == rho)
                errors.append("{} 空气密度 {} 出现 {} 次（{}）：同一版本内同密度多套曲线"
                              "厂商口径不支持（手册 §1.19.6），请每个密度只留一行".format(
                                  vwhere, rho, count, sources))
        if len(rows) > 1 and any(row.get("air-density") is None for row in rows):
            errors.append("{} 同版本多行必须每行填 air-density（留空时密度取自各 .wtg，"
                          "编排期无法判断是否撞密度）".format(vwhere))
    return errors


def _validate_tile_columns(row: dict, where: str, default_deg: int,
                           errors: list[str], warnings: list[str]) -> None:
    """分幅三列的行内静态校验（roughness/terrain 共用；纯静态，不读库）。

    判据分两层（**能推就推、推不出就如实说 unknown**）：
      · 名字本身脏——只有分隔符、像路径/含空白、归一化后重复 → error（用户笔误，
        留着它只会让内网检索静默落空）；
      · 名字形状不在已知命名族 → 只 warning：内网可能有别的命名族（本轮只见过
        用户口述的两族），硬拒会误杀合法清单；
      · 覆盖判定**只吃用户填的 area-latlon**：仓内没有项目投影↔经纬度换算通路
        （本机无 pyproj，站点坐标是米、分幅名是度），没填 = unknown，绝不默认通过；
        有无法解析的名字时覆盖判定不完整，同样只 warning（那些名字可能正好补上空格）。
    `default_deg` 是该 sheet 的缺省边长（粗糙度 3、地形 5）。
    """
    reading = _tile_reading(row, default_deg)
    names = reading["names"]
    filled_tiles = bool(reading["tiles_text"])

    if filled_tiles and not names:
        errors.append("{} 列「tiles」只有分隔符，没有任何分幅名".format(where))
    for name in names:
        if "/" in name or "\\" in name or any(char.isspace() for char in name):
            errors.append("{} 分幅名「{}」不能是路径或含空白".format(where, name))
    seen: dict[str, str] = {}
    duplicates: list[str] = []
    for name in names:
        key = name.upper()
        if key not in seen:
            seen[key] = name
        elif seen[key] not in duplicates:
            duplicates.append(seen[key])
    if duplicates:
        errors.append("{} 分幅名归一化后重复：{}（大小写不敏感）"
                      .format(where, "、".join(duplicates)))
    for name in reading["unparsed"]:
        warnings.append("{} 分幅名「{}」形状未知，无法从名字推断覆盖范围".format(where, name))

    # tile-deg 只在真的声明了分幅时才判：没有 tiles 时它不参与任何事（见判据表
    # 「tiles 为空 ⇒ 忽略 tile-deg」），不必拿一个本轮不生效的列去拦用户。
    if filled_tiles and row.get("tile-deg") is not None and reading["tile_deg"] is None:
        errors.append("{} 列「tile-deg」必须是正数（当前值 {}）"
                      .format(where, _display_cell(row.get("tile-deg"))))

    raw_area = row.get("area-latlon")
    filled_area = "" if raw_area is None else str(raw_area).strip()
    if filled_area and reading["area"] is None:
        errors.append("{} 列「area-latlon」解析不出 4 个数值: {!r}"
                      "（正确形状 minLat,minLon,maxLat,maxLon，例如 23.5,98.5,27.5,102.5）"
                      .format(where, raw_area))
    elif filled_area:
        min_lat, min_lon, max_lat, max_lon = reading["area"]
        if min_lat >= max_lat or min_lon >= max_lon:
            errors.append("{} 列「area-latlon」要求 minLat<maxLat 且 minLon<maxLon：{!r}"
                          .format(where, raw_area))
        elif not (-90 <= min_lat <= 90 and -90 <= max_lat <= 90
                  and -180 <= min_lon <= 180 and -180 <= max_lon <= 180):
            errors.append("{} 列「area-latlon」越界：纬度须在 [-90,90]、"
                          "经度须在 [-180,180]：{!r}".format(where, raw_area))

    if names and not filled_area:
        warnings.append("{} 未填 area-latlon，分幅覆盖判定为 unknown（不默认通过）"
                        .format(where))
    elif filled_area and not names:
        warnings.append("{} 填了 area-latlon 但没有分幅清单".format(where))

    if names and filled_area and reading["area"] is not None:
        total = len(names)
        unparsed = len(reading["unparsed"])
        if unparsed:
            warnings.append("{} 有 {}/{} 个分幅名无法推断范围，覆盖判定不完整"
                            .format(where, unparsed, total))
        elif reading["coverage"] == "not_covered":
            missing = reading["missing"]
            shown = "、".join("({},{})".format(_fmt_num(lat), _fmt_num(lon))
                              for lat, lon in missing[:TILE_MISSING_ERROR_LIMIT])
            tail = "" if len(missing) <= TILE_MISSING_ERROR_LIMIT \
                else "，…共 {} 个".format(len(missing))
            errors.append(
                "{} 分幅清单不覆盖 area-latlon：缺 {} 个格子（{}{}）；"
                "请补分幅或修正 area-latlon".format(where, len(missing), shown, tail))


def _validate_wait_columns(row: dict, where: str, timeout_col: str, poll_col: str,
                           errors: list[str]) -> None:
    """等待列的行内校验（只判值域；等待本身是只读动作，不碰库）。"""
    timeout = row.get(timeout_col)
    if timeout is not None and float(timeout) < 0:
        errors.append("{} {}={} 不能为负（留空=不等待）".format(where, timeout_col, timeout))
    poll = row.get(poll_col)
    if poll is not None and int(poll) < 1:
        errors.append("{} {}={} 必须 ≥1 秒".format(where, poll_col, poll))


def _wait_timeout_seconds(minutes) -> Optional[float]:
    """列值（分钟）→ 秒；None/非正数 = 不等待。类型已由 _coerce 保证，这里只兜底。"""
    if minutes is None:
        return None
    try:
        value = float(minutes)
    except (TypeError, ValueError):
        return None
    return value * 60.0 if value > 0 else None


def _synthesis_wait_specs(rows: list[dict], default_site: Optional[str]) -> list[dict]:
    """synthesis 行 → 去重后的 CFD 等待规格（同 case+stability 取最长超时）。

    case 列优先（GUID 或站点名，解析归 mup_compute_wait.resolve_case_id）；缺省用
    站点名（行 site 或 default_site）。目标无法确定的行在 validate_tables 已报错，
    这里静默跳过，不制造第二套判据。
    """
    specs: dict[tuple, dict] = {}
    for row in rows:
        timeout = _wait_timeout_seconds(row.get("wait-cfd-timeout-min"))
        if timeout is None:
            continue
        token = str(row.get("case") or row.get("site") or default_site or "").strip()
        if not token:
            continue
        key = (token, row.get("stability"))
        spec = specs.setdefault(key, {
            "case_token": token, "stability": row.get("stability"),
            "timeout_seconds": 0.0, "poll_seconds": None})
        spec["timeout_seconds"] = max(spec["timeout_seconds"], timeout)
        poll = row.get("wait-cfd-poll-seconds")
        if poll is not None:
            spec["poll_seconds"] = max(spec["poll_seconds"] or 0.0, float(poll))
    return list(specs.values())


def _default_wait_runner(**kwargs):
    """等待执行通道（延迟 import：mup_compute_wait 只被真正等待的行拉进来）。"""
    import mup_compute_wait as cw
    return cw.run_wait(**kwargs)


def _wait_summary(frame: dict) -> dict:
    """等待 frame → manifest 可序列化摘要（保留逐对象证据，内网排障靠它）。"""
    keys = ("ok", "kind", "status", "reason", "db", "caseToken", "caseId",
            "stability", "synthesis", "elapsedSeconds", "pollCount", "counts",
            "targets", "problems")
    return {key: frame.get(key) for key in keys if key in frame}


# --- 资料库 geodata 选择器校验（2026-11-23） ---------------------------------
# geodata 列写的是「资料库条目」：GeoData.Id 或 GeoData.Title。校验口径与
# mup_environment_library.resolve_entry 一致（同一份判据，不在这里另造一套）：
#   · 先按 Id 精确匹配（大小写不敏感）；匹配不到再按 Title 匹配；
#   · 命中多行 = 多义：硬错误，不静默取第一条；
#   · 命中的行既无 OGCStream_Id 也无 File_Id = 没有可挂载的来源：硬错误；
#   · 一条都匹配不到：硬错误，提示先扫描/导入。
#
# 读通道纪律：**每个 sheet 最多查一次**（terrain 一次 Nature=1、roughness 一次
# Nature=2），行内解析在内存里做，避免 N+1 打库。query_rows 为空（离线 dry-run）
# 或 db 为空：整段跳过，保持离线可用。

GEODATA_NATURE_TERRAIN = 1
GEODATA_NATURE_ROUGHNESS = 2
GEODATA_NATURE_LABEL = {GEODATA_NATURE_TERRAIN: "地形",
                        GEODATA_NATURE_ROUGHNESS: "粗糙度"}


def _geodata_catalog_sql(nature: int) -> str:
    """一次性拉某个类别的 GeoData 目录（Id / Title / 两个来源列 / FootprintJSON）。

    Title 是用户可输文本，必须走 sqlcmd 的文本净化口径（`|` → `¦`、去 CR/LF）：
    否则标题里的 `|` 会被 sqlcmd 当成分列符 → 整行错列 → 目录条目解析成错值
    （W6 已复现）。净化 helper 与 mup_environment_library.sql_text_expr 同源。
    FootprintJSON 也走同一净化通道：覆盖判定只认这份 WGS84 外框
    （`mup_environment_library.scan_db` 的口径；本机实测整段 242 B 级）。

    惰性导入：mup_environment_library 在导入链上位于 mup_section_readiness 之后，
    本模块顶层再导入它会把「Excel 构建 → 资料库扫描」的依赖方向拉成环，
    故此处在函数体内导入（每次调用一次，模块已被缓存，成本可忽略）。
    """
    from mup_environment_library import sql_text_expr
    return ("SELECT ISNULL(CAST(g.Id AS varchar(80)),''), {title}, "
            "ISNULL(CAST(g.OGCStream_Id AS varchar(80)),''), "
            "ISNULL(CAST(g.File_Id AS varchar(80)),''), {footprint} "
            "FROM dbo.GeoData g WHERE g.Nature = {nature} ORDER BY g.Title, g.Id;".format(
                title=sql_text_expr("g.Title"),
                footprint=sql_text_expr("g.FootprintJSON"),
                nature=int(nature)))


def _geodata_text(value: Any) -> str:
    """SQL 文本列归一：sqlcmd 的 NULL 字面量与真 NULL 都当空串。"""
    if value is None:
        return ""
    text = str(value).strip()
    return "" if text.upper() == "NULL" else text


def _geodata_selector_key(value: Any) -> str:
    """选择器归一：与目录 SQL 的净化口径一致（`|` → `¦`），忽略大小写与首尾空白。"""
    return str(value or "").strip().lower().replace("|", "¦")


def geodata_catalog(query_rows: Callable, db: str, nature: int) -> list[dict]:
    """一次查询 → 该类别的 GeoData 目录条目列表（纯逻辑，可注入假 query_rows 测）。

    `footprint_json` 是入库的 WGS84 外包框原文（`dbo.GeoData.FootprintJSON`）；
    没有/解析不了时为空串——覆盖判定必须把它当 unknown，不能当「已覆盖」。
    旧假读通道只吐 4 列时补空列，保持既有测试与老列形状可用。
    """
    rows = query_rows(db, _geodata_catalog_sql(nature))
    catalog: list[dict] = []
    for row in rows or []:
        cells = [_geodata_text(cell) for cell in list(row)]
        cells += [""] * (5 - len(cells))
        catalog.append({"id": cells[0], "title": cells[1],
                        "ogc_stream_id": cells[2], "file_id": cells[3],
                        "footprint_json": cells[4]})
    return catalog


def resolve_geodata_selector(catalog: list[dict], selector: str) -> tuple[str, dict, int]:
    """按 Id/Title 解析一条目录条目 → (状态, 条目, 命中行数)。

    状态：ok（命中且有可挂载来源）/ missing（库里没有）/ ambiguous（多义）/
    no-source（命中但既无 OGCStream_Id 也无 File_Id）。

    标题比较走**净化口径**（`|` → `¦`）：目录 SQL 走 sqlcmd 时必须净化，
    库里带 `|` 的标题在目录里是 `¦` 形态；人工在 Excel 里写原始标题也要能命中。
    """
    want = _geodata_selector_key(selector)
    if not want:
        return "missing", {}, 0
    exact = [e for e in catalog if _geodata_selector_key(e.get("id")) == want]
    if not exact:
        exact = [e for e in catalog if _geodata_selector_key(e.get("title")) == want]
    if len(exact) > 1:
        return "ambiguous", exact[0], len(exact)
    if not exact:
        return "missing", {}, 0
    entry = exact[0]
    if not (entry.get("ogc_stream_id") or entry.get("file_id")):
        return "no-source", entry, 1
    return "ok", entry, 1


_CREDENTIAL_RE = re.compile(
    r"(?i)\b(password|pwd|user\s*id|uid|username)\s*=\s*[^;,\s\"']+")


def _safe_error_text(exc: Any, limit: int = 300) -> str:
    """异常文本 → 可安全展示的一行（脱敏凭据 + 截断，不回显完整 SQL）。"""
    text = str(exc if exc is not None else "").strip()
    text = _CREDENTIAL_RE.sub(lambda m: "{}={}".format(m.group(1), "<REDACTED>"), text)
    text = text.replace("\r", " ").replace("\n", " ")
    if len(text) > limit:
        text = text[:limit] + "…"
    return text


def validate_geodata_selectors(rows: list[dict], sheet: str, nature: int,
                               query_rows: Optional[Callable], db: Optional[str],
                               errors: list, warnings: list) -> Optional[list[dict]]:
    """校验某 sheet 的 geodata 列（硬错误写进 errors，库不可达写进 warnings）。

    返回本次拉到的目录（同一 sheet 只查一次库）；离线/库不可达返回 None。
    调用方（roughness 覆盖判定）复用这份目录，避免第二次查库。
    """
    if query_rows is None or not db:
        return None
    wanted = [(row, str(row.get("geodata") or "").strip()) for row in rows or []]
    wanted = [(row, text) for row, text in wanted if text]
    if not wanted:
        return None
    label = GEODATA_NATURE_LABEL.get(int(nature), "资料")
    try:
        catalog = geodata_catalog(query_rows, db, nature)
    except Exception as exc:  # noqa: BLE001 —— 读不到库不等于条目不存在，不硬拦
        warnings.append("{} 资料库校验跳过：读不到 {} 的 GeoData 目录（{}）".format(
            sheet, label, _safe_error_text(exc)))
        return None
    for row, selector in wanted:
        where = "{} 第 {} 行".format(sheet, row.get("_row"))
        status, _entry, count = resolve_geodata_selector(catalog, selector)
        if status == "ok":
            continue
        if status == "missing":
            errors.append("{} geodata={!r}：资料库没有该条目，请先扫描/导入"
                          "（把已登记的条目名写进 geodata 列）".format(where, selector))
        elif status == "ambiguous":
            errors.append("{} geodata={!r}：资料库里有 {} 条同名条目，无法唯一解析，"
                          "请改用 GeoData.Id".format(where, selector, count))
        else:
            errors.append("{} geodata={!r}：命中的资料库行既无 OGCStream_Id 也无 "
                          "File_Id，没有可挂载的来源，请改选已登记的条目"
                          .format(where, selector))
    return catalog


def _validate_geodata_roughness_index(rows: list[dict],
                                      catalog: Optional[list[dict]],
                                      errors: list) -> None:
    """文件型粗糙度 + Index/Code/RGB 数值信息必须有对照表。

    写者 ``mup_roughness_import.build_plan`` 对「geodata 指向已登记文件」的
    条目不按官方 ini 自动配对，缺 ``--index-file`` 会直接 EXIT_INPUT。此前
    工作簿校验只检查 tif 模式，dry-run 放行、apply 才失败（内网 2026-12-08）。
    这里用同一份目录（``file_id`` 有、``ogc_stream_id`` 空 = 文件型）与写者
    同款的 info-type 语义提前拦下，错误文案指向可操作的修复位置。

    目录不可用（离线/库不可达）时 ``catalog`` 为 None：不凭猜测拦截，仍由
    写者在 apply 时 fail-closed。
    """
    if not catalog:
        return
    for row in rows or []:
        selector = str(row.get("geodata") or "").strip()
        if not selector or str(row.get("index-file") or "").strip():
            continue
        raw_info = str(row.get("info-type") or "index").strip()
        try:
            info = roughness_io._alias_int(
                raw_info, roughness_io.VALUE_INFORMATION, "数值信息")
        except (SystemExit, ValueError):
            # 未知 info-type 由写者的枚举校验报错；这里不重复造一套别名表。
            continue
        if roughness_io.INFO_TO_FILE_FAMILY.get(info) is None:
            # RoughValue / CanopyHeight 文件本身存直接值，不需要对照表。
            continue
        status, entry, _count = resolve_geodata_selector(catalog, selector)
        if status != "ok":
            continue   # 条目缺失/多义已由 validate_geodata_selectors 报错
        if not entry.get("file_id") or entry.get("ogc_stream_id"):
            continue   # OGC 源由写者按官方 ini 配对，不需要显式 index-file
        where = "roughness 第 {} 行".format(row.get("_row"))
        errors.append(
            "{} geodata={!r} 是文件型粗糙度（MTDFileRoughness），"
            "info-type={} 需要索引文件，但未给 index-file。请在「项目参数预览」"
            "⑤“粗糙度索引文件”填与源匹配的对照表（例如 ESA2020.txt），"
            "保存后会写进工作簿 index-file 列；若该文件本身存的是直接粗糙度值，"
            "请把 info-type 改为 roughvalue/canopyheightvalue。".format(
                where, selector, raw_info))


# 计算域口径与建站/预览②一致（Router = 1.2·√2·R + 2000 m；R = 站点内圈半径）。
_DOMAIN_ROUTER_FACTOR = 1.2 * math.sqrt(2.0)
_DOMAIN_MARGIN_M = 2000.0
_ROUGHNESS_COVERAGE_UNKNOWN_BASIS = (
    "unknown 不等于已覆盖：MUP Mapping 需要计算区域内每一处都有 surf")


def _num_cell(value: Any) -> Optional[float]:
    """单元格 → float；空/布尔/解析不了返回 None（不把脏值当 0）。"""
    if value is None or isinstance(value, bool):
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        return float(text)
    except (TypeError, ValueError):
        return None


def _mapping_rect_projected(tables: dict, site: str,
                            default_site: Optional[str]) -> Optional[tuple]:
    """该站点所有绘图行的投影外包框 (min_x, min_y, max_x, max_y)。

    多站点且绘图行没填 site 时跳过（不猜归属）；没有绘图行返回 None，
    调用方退回「中心 ± Router」。
    """
    xs: list[float] = []
    ys: list[float] = []
    for row in tables.get("mapping") or []:
        row_site = str(row.get("site") or "").strip()
        if not row_site:
            if default_site is None:
                continue
            row_site = default_site
        if row_site != site:
            continue
        nw_x, nw_y = _num_cell(row.get("nw-x")), _num_cell(row.get("nw-y"))
        se_x, se_y = _num_cell(row.get("se-x")), _num_cell(row.get("se-y"))
        if None in (nw_x, nw_y, se_x, se_y):
            continue
        xs.extend([nw_x, se_x])
        ys.extend([nw_y, se_y])
    if not xs:
        return None
    return (min(xs), min(ys), max(xs), max(ys))


def _db_site_geometry(query_rows: Callable, db: str, site: str) -> Optional[dict]:
    """库里既有站点的中心/半径/投影 WKT（只读；站点行缺几何时的兜底）。

    Projection 是库内文本、可能带换行：走 sql_text_expr 净化（折行变空格），
    否则 sqlcmd 的一行结果会被折行拆开、整行错列。
    """
    from mup_environment_library import sql_text_expr
    rows = query_rows(
        db,
        "SELECT CenterX, CenterY, ISNULL(Radius,0), " + sql_text_expr("Projection") +
        " FROM dbo.Sites WHERE " + mw._sql_name_or_id("Name", "Id", site) + ";")
    if not rows:
        return None
    cells = list(rows[0]) + [None] * (4 - len(list(rows[0])))
    return {"center_x": _num_cell(cells[0]), "center_y": _num_cell(cells[1]),
            "radius": _num_cell(cells[2]), "projection": str(cells[3] or "")}


def _wkt_domain_bbox(wkt: str, center_x: float, center_y: float, radius: float,
                     rect: Optional[tuple]) -> Optional[dict]:
    """站点 WKT（Transverse_Mercator）→ 计算域 WGS84 外框。

    与 `mup_environment_plan.domain_bbox` 同一矩形口径（绘图框优先，否则
    中心 ± Router）；反算复用 `mup_context_db.projected_to_geographic`（唯一入口）。
    """
    try:
        from mup_context_db import projected_to_geographic
    except Exception:  # noqa: BLE001 —— 纯校验环境里缺依赖时按 unknown
        return None
    if rect is not None:
        min_x, min_y, max_x, max_y = rect
    else:
        outer = _DOMAIN_ROUTER_FACTOR * float(radius) + _DOMAIN_MARGIN_M
        min_x, min_y = float(center_x) - outer, float(center_y) - outer
        max_x, max_y = float(center_x) + outer, float(center_y) + outer
    lons: list[float] = []
    lats: list[float] = []
    for x in (min_x, max_x):
        for y in (min_y, max_y):
            point = projected_to_geographic(wkt, x, y)
            if point is None:
                return None
            lons.append(float(point[0]))
            lats.append(float(point[1]))
    return {"west": min(lons), "south": min(lats),
            "east": max(lons), "north": max(lats)}


def _site_domain_bbox(tables: dict, site: str, default_site: Optional[str],
                      query_rows: Callable, db: str) -> tuple[Optional[dict], str]:
    """站点计算域 → (WGS84 外框, 无法核实的原因)。

    数据优先级：site 页（工作簿声明的中心/半径/epsg）> 库内 Sites 行
    （中心/半径/Projection WKT）。epsg 有内置模板族：换算与预览②同一套；
    只有 WKT 时走 `mup_context_db` 反算。两者都没有 = unknown（绝不默认通过）。
    """
    site_row = next((row for row in tables.get("site") or []
                     if str(row.get("name") or "").strip() == site), None)
    center_x = _num_cell(site_row.get("center-x")) if site_row else None
    center_y = _num_cell(site_row.get("center-y")) if site_row else None
    radius = _num_cell(site_row.get("radius")) if site_row else None
    epsg = None
    if site_row is not None and site_row.get("epsg") not in (None, ""):
        try:
            epsg = int(site_row.get("epsg"))
        except (TypeError, ValueError):
            epsg = None
    rect = _mapping_rect_projected(tables, site, default_site)
    projection = ""
    read_reason = ""
    if center_x is None or center_y is None or radius is None or epsg is None:
        try:
            db_geom = _db_site_geometry(query_rows, db, site)
        except Exception as exc:  # noqa: BLE001 —— 读不到库不等于覆盖失败
            db_geom = None
            read_reason = "库内站点投影读取失败（{}）".format(
                _safe_error_text(exc))
        if db_geom is not None:
            center_x = center_x if center_x is not None else db_geom["center_x"]
            center_y = center_y if center_y is not None else db_geom["center_y"]
            radius = radius if radius is not None else db_geom["radius"]
            projection = db_geom["projection"]
    if center_x is None or center_y is None or radius is None or radius <= 0:
        return None, (read_reason or
                      "站点「{}」缺计算域中心/内圈半径（site 页与库内都没有）"
                      .format(site))
    import mup_environment_plan as mep
    if epsg is not None:
        summary = {
            "domain_center_x": center_x, "domain_center_y": center_y,
            "domain_outer_radius": _DOMAIN_ROUTER_FACTOR * radius + _DOMAIN_MARGIN_M,
        }
        if rect is not None:
            summary.update({
                "domain_nw_x": rect[0], "domain_nw_y": rect[1],
                "domain_se_x": rect[2], "domain_se_y": rect[3],
            })
        plan = mep.domain_bbox(summary, epsg)
        if plan.get("bbox_wgs84") is None:
            return None, plan.get("note") or "EPSG:{} 无法换算 WGS84".format(epsg)
        return plan["bbox_wgs84"], ""
    if projection.strip():
        bbox = _wkt_domain_bbox(projection, center_x, center_y, radius, rect)
        if bbox is not None:
            return bbox, ""
        return None, "站点投影 WKT 不是可反算的 Transverse_Mercator"
    return None, (read_reason or
                  "站点「{}」缺 epsg/投影（site 页与库内都没有）".format(site))


def _roughness_layer_reading(row: dict, catalog: Optional[list[dict]],
                             base_dirs: list[Path]) -> dict:
    """一条粗糙度挂载行 → {"title", "bounds", "unknown", "skip"}（只读）。

    · geodata：复用同一次目录查询的 FootprintJSON（WGS84 外框）；
      条目本身解析失败（missing/ambiguous/no-source）由 selector 校验报硬错，
      这里 skip，不重复报、也不冒充 unknown。
    · tif：本项目/本地 tif 的 GeoKeys 范围（`mup_environment_plan.local_raster_bounds`
      与预览②同源）；读不出投影/范围 = unknown。
    · source：内置 OGC 源没有可查询 footprint = unknown（不阻断，但绝不当已覆盖）。
    """
    selector = str(row.get("geodata") or "").strip()
    if selector:
        if catalog is None:
            return {"title": selector, "bounds": None, "skip": False,
                    "unknown": "资料库目录不可读，无法核对条目范围"}
        status, entry, _count = resolve_geodata_selector(catalog, selector)
        if status != "ok":
            return {"title": selector, "bounds": None, "skip": True, "unknown": ""}
        title = str(entry.get("title") or entry.get("id") or selector)
        raw = str(entry.get("footprint_json") or "").strip()
        if not raw:
            return {"title": title, "bounds": None, "skip": False,
                    "unknown": "条目没有登记 FootprintJSON"}
        from mup_environment_library import parse_wgs84_bounds
        bounds = parse_wgs84_bounds(raw)
        if bounds is None:
            return {"title": title, "bounds": None, "skip": False,
                    "unknown": "FootprintJSON 解析不出 WGS84 外框"}
        return {"title": title, "bounds": bounds, "skip": False, "unknown": ""}
    tif = str(row.get("tif") or "").strip()
    if tif:
        import mup_environment_plan as mep
        epsg_default = 0
        if row.get("target-epsg") not in (None, ""):
            try:
                epsg_default = int(row.get("target-epsg"))
            except (TypeError, ValueError):
                epsg_default = 0
        resolved = _resolve_path(tif, base_dirs or [])
        bounds = mep.local_raster_bounds(str(resolved), epsg_default)
        if bounds is None:
            return {"title": os.path.basename(tif), "bounds": None, "skip": False,
                    "unknown": "本地 tif 读不出投影/范围（文件或 GeoKeys）"}
        return {"title": os.path.basename(tif), "bounds": bounds,
                "skip": False, "unknown": ""}
    return {"title": str(row.get("source") or ""), "bounds": None, "skip": False,
            "unknown": "内置 OGC 源没有可查询的 footprint"}


def _bbox_text(bounds: Optional[dict]) -> str:
    if not bounds:
        return "?"
    return "W{} E{} S{} N{}".format(
        _fmt_num(round(float(bounds["west"]), 4)),
        _fmt_num(round(float(bounds["east"]), 4)),
        _fmt_num(round(float(bounds["south"]), 4)),
        _fmt_num(round(float(bounds["north"]), 4)))


def validate_roughness_coverage(tables: dict, query_rows: Optional[Callable],
                                db: Optional[str], catalog: Optional[list[dict]],
                                base_dirs: list[Path],
                                errors: list, warnings: list) -> None:
    """粗糙度挂载层是否覆盖站点计算域（只读；覆盖判定的 owner 仍是
    `mup_environment_plan`，这里只做接线，不第二套几何）。

    为什么现在要拦：内网 2026-12-02 综合4 的失败不是 Python 配置问题，而是挂载的
    粗糙度层不覆盖计算区域（MUP GUI 也显示该区域没有粗糙度）→ 引擎
    `surf not available locally`，随后 `TransferTurbulence` 找不到 Y 值。这种失败要
    等到 Mapping 综合跑完才暴露，成本是数小时计算；输入期先按与预览②相同的
    计算域/FootprintJSON 口径核一遍。

    判定（**unknown 绝不当成已覆盖**）：
      · geodata 行：用资料库登记的外框；source 为空是设计口径（挂载来源在
        dbo.DataSource），不是缺配置；
      · tif 行：读 tif 自身 GeoKeys；
      · source 行：内置 OGC 源查不到 footprint → 不参与判定（与预览②一致；
        只有内置源的站点不刷警告，避免把「查不到」冒充「不覆盖」）；
      · 所有已知层并集完全覆盖计算域 → 通过；
      · 并集与计算域完全不相交（0%）→ **error**（这一刀下去必然是白算）；
      · 部分覆盖 → warning（缺口可能在未覆盖区让 Mapping 失败）；
      · 缺计算域/投影、或所有层都核实不了 → warning（不默认通过）。
    """
    if query_rows is None or not db:
        return
    site_names = [row.get("name") for row in tables.get("site") or []
                  if row.get("name")]
    default_site = site_names[0] if len(site_names) == 1 else None
    by_site: dict[str, list[dict]] = {}
    for row in tables.get("roughness") or []:
        kinds = (bool(row.get("source")), bool(row.get("geodata")),
                 bool(row.get("tif")))
        if sum(kinds) != 1:
            continue  # 三选一冲突已有硬错；不拿脏行做覆盖结论
        site = str(row.get("site") or default_site or "").strip()
        if not site:
            continue  # 缺 site 已有硬错
        by_site.setdefault(site, []).append(row)
    for site, rows in by_site.items():
        domain, reason = _site_domain_bbox(tables, site, default_site,
                                           query_rows, db)
        if domain is None:
            warnings.append(
                "粗糙度覆盖未核实（站点「{}」）：{}；{}（不会默认通过，"
                "请在预览②复核计算域与挂载层）".format(
                    site, reason, _ROUGHNESS_COVERAGE_UNKNOWN_BASIS))
            continue
        boxes: list[dict] = []
        labels: list[str] = []
        unknown: list[str] = []
        unknown_reasons: list[str] = []
        has_registered_layer = False
        for row in rows:
            if row.get("geodata") or row.get("tif"):
                has_registered_layer = True
            reading = _roughness_layer_reading(row, catalog, base_dirs)
            if reading["skip"]:
                continue
            labels.append(reading["title"])
            if reading["bounds"] is None:
                unknown.append(reading["title"])
                if reading["unknown"]:
                    unknown_reasons.append(reading["unknown"])
            else:
                boxes.append(reading["bounds"])
        if not labels:
            continue  # 所有挂载行都没能解析（selector 已报硬错）
        if not boxes:
            if not has_registered_layer:
                # 只有内置 OGC 源：预览②同样不声称覆盖（目录里没有它的
                # footprint），这里不把「查不到」冒充「不覆盖」，也不刷警告——
                # MUP 默认源是 GUI 的默认项，逐次 warning 只会淹没真问题。
                continue
            warnings.append(
                "粗糙度覆盖无法核实（站点「{}」）：{} 层挂载都没有可用的范围（{}）；"
                "{}".format(site, len(labels),
                            "；".join(unknown_reasons[:3]) or "unknown",
                            _ROUGHNESS_COVERAGE_UNKNOWN_BASIS))
            continue
        import mup_environment_plan as mep
        state = mep.coverage_state(domain, boxes)
        unknown_note = (
            "；另有 {} 层无法核实（{}），可能补上缺口".format(
                len(unknown), "、".join(unknown[:3]))
            if unknown else "")
        layers_text = "、".join(labels[:5])
        if state["state"] == "covers":
            continue
        domain_note = "计算域 {}；挂载层 {}".format(_bbox_text(domain), layers_text)
        if state["state"] == "outside":
            errors.append(
                "粗糙度挂载层不覆盖站点「{}」的计算范围（并集覆盖 0%）：{}。"
                "MUP Mapping 综合需要计算区域内每处都有 surf；该区域没有粗糙度时"
                "计算会报 surf not available locally，随后 TransferTurbulence "
                "找不到 Y 值。请换覆盖该区域的资料库条目/本地 tif（预览②的"
                "粗糙度覆盖条会显示同一结论）{}".format(
                    site, domain_note, unknown_note))
        else:
            warnings.append(
                "粗糙度挂载层只覆盖站点「{}」的计算范围约 {:.0f}%：{}。"
                "未覆盖区的 Mapping 综合可能报 surf not available locally；"
                "请补充覆盖缺口的分幅或换更大的条目{}".format(
                    site, (state.get("ratio") or 0.0) * 100.0,
                    domain_note, unknown_note))


def validate_drawing_margin(tables: dict, warnings: list[str]) -> None:
    """绘图框四角到站点内圆的余量低于建议值时提前提示（只读、不拦链）。

    余量 = site 页 Radius − max(四角到站点中心的距离，取该站所有 mapping 行并集)。
    MUP 的判据只有「四角 ≤ Radius、无容差」；余量为正的绘图框按引擎规则合法。
    但内网综合4 现场只有 19 m（计算域正方形按步长内缩取整产生），排障时反复被
    怀疑；用户 2026-12-03 口径：默认推导与提示都按 ≥200 m 留富余。

    unknown 处理：site 页缺中心/半径（既有站点重跑只写名字）→ 跳过，不猜；
    `mup_mapping_readiness` 在派发前还会用库里 Sites.Radius 再核一次。
    """
    site_names = [row.get("name") for row in tables.get("site") or []
                  if row.get("name")]
    default_site = site_names[0] if len(site_names) == 1 else None
    for site_row in tables.get("site") or []:
        site = str(site_row.get("name") or "").strip()
        if not site:
            continue
        center_x = _num_cell(site_row.get("center-x"))
        center_y = _num_cell(site_row.get("center-y"))
        radius = _num_cell(site_row.get("radius"))
        if None in (center_x, center_y, radius):
            continue  # 几何不全：不拿不完整数据下余量结论
        rect = _mapping_rect_projected(tables, site, default_site)
        if rect is None:
            continue  # 没有可归属的绘图行（或坐标不全）；写者会另行处理
        far = max(math.hypot(x - center_x, y - center_y)
                  for x in (rect[0], rect[2]) for y in (rect[1], rect[3]))
        margin = float(radius) - far
        if margin >= MIN_CORNER_MARGIN_M - 1e-6:
            continue
        if margin < 0:
            warnings.append(
                "站点「{}」的绘图框四角已超出内圆：最大角点 {:.1f} m > "
                "site 页 Radius {:.1f} m。MUP 会在绘图元素创建/高程阶段硬拒"
                "（IsInsideCircle 无容差）；本预检只提示，不改链序。".format(
                    site, far, float(radius)))
        else:
            warnings.append(
                "站点「{}」的绘图框四角离内圆仅 {:.1f} m（最大角点 {:.1f} m，"
                "Radius {:.1f} m），低于建议余量 {:.0f} m。几何仍合法（MUP 只按"
                "四角 ≤ Radius 判，无容差），但余量过小会让后续排障反复怀疑几何；"
                "建议重新推导计算域（默认已留 {:.0f} m）或加大 site 页 Radius。"
                .format(site, margin, far, float(radius), MIN_CORNER_MARGIN_M,
                        MIN_CORNER_MARGIN_M))


def _is_true(value: Any) -> bool:
    """布尔列的真值判定（解析层给 True/False/None，字符串也兼容）。"""
    if value is True:
        return True
    if isinstance(value, str):
        return value.strip().lower() in ("true", "1", "yes", "是")
    return False


def _validate_stack_rows(rows: list[dict], sheet: str, default_site: Optional[str],
                          is_mount_row, errors: list) -> None:
    """同一站点的第 2+ 行挂载必须 stack=true。

    不置 stack 的第二层挂载会与既有挂载**撞名**（EnvironmentData 名字相同），
    链要到写库阶段才以 name_exists 失败——用户看到的是写库失败，不是「这行少填了
    一个 stack」。这里提前拦，并给出修法：给本行加 stack=true（叠加一层），
    或把两行合并成一行。
    """
    counters: dict[str, int] = {}
    kind = "地形" if sheet == "terrain" else "粗糙度"
    for row in rows or []:
        if not is_mount_row(row):
            continue
        site = str(row.get("site") or default_site or "").strip()
        counters[site] = counters.get(site, 0) + 1
        if counters[site] < 2:
            continue
        if _is_true(row.get("stack")):
            continue
        where = "{} 第 {} 行".format(sheet, row.get("_row"))
        errors.append(
            "{} 是站点 {} 的第 {} 行{}挂载：必须置 stack=true（stack 列填 true，"
            "表示在既有挂载之外再挂一层）——不叠加就会与既有挂载撞名，"
            "链要到写库阶段才以 name_exists 失败；修法：给本行加 stack=true，"
            "或把两行合并成一行".format(
                where, site or "（未指定）", counters[site], kind))


# 综合配置默认名（与写者 mup_synthesis_import.DEFAULT_CONFIGURATION 同值）。
# 跨 sheet 提示只做**名字对账**，不导入写者模块（编排器不持有写者的配置解析）；
# 两处字面量一旦漂移，本提示会把「默认配置」误报成不一致——所以它只是提示，不拦链，
# 真正的判定（配置无绘图时 PRECONDITION）在写者。
SYNTHESIS_DEFAULT_CONFIGURATION = "CaseElementConfiguration"


def _effective_config_name(raw: Any) -> str:
    """配置名单元格 → 写者口径的有效配置名（空 = GUI「默认配置」）。"""
    return str(raw or "").strip() or SYNTHESIS_DEFAULT_CONFIGURATION


def _config_element_labels(tables: dict[str, list[dict]], site: str,
                           config: str, default_site: Optional[str]) -> Optional[set]:
    """config 页某布局的元素 label 集合；本工作簿没声明该配置 → None（判不了）。"""
    for row in tables.get("config") or []:
        row_site = str(row.get("site") or default_site or "").strip()
        if site and row_site and row_site != site:
            continue
        if _effective_config_name(row.get("name")) != config:
            continue
        return set(_split_element_list(row.get("elements")))
    return None


def _synthesis_mapping_config_warnings(tables: dict[str, list[dict]],
                                       default_site: Optional[str],
                                       warnings: list) -> None:
    """跨 sheet 静态提示（2026-11-24 W12）：本工作簿的绘图行是否承载本综合的配置。

    只回答「同一站点里，synthesis 行所选配置名下有没有 mapping 绘图行」这一件编排层
    事实；**不回答**「库里这个配置有没有绘图元素」「绘图元素是否存在/重复」「机型是否
    存在」「多机型映射是否给全」——那些判据归写者（mup_synthesis_import 的
    PRECONDITION / 集合校验）。所以这里只发**告警不拦链**：库内可能早就有同配置的
    绘图，编排器不能替写者下结论。

    归属口径（2026-11-26 起两条路都算「承载绘图」）：
      · mapping 行的站点 = site 列或工作簿唯一站点；解析不出站点（多站点且未填 site）
        的行整行跳过——不猜归属，免得把 A 站的绘图行算到 B 站头上。
      · 路径①（新）：config 页某个布局的 elements 里写了该站点绘图行的 label——
        这是 config 步排在 mapping 之后的新写法；
      · 路径②（旧/追加）：mapping 行的 config-name 指名该配置（写者对库内既有配置
        仍是这个语义）。
      · no-link=true 的行是「这次不把绘图挂进配置元素」的显式声明，不算承载绘图。
      · 配置名 = 单元格原值 trim；空 = 写者默认配置（CaseElementConfiguration）。
    """
    mapping_by_site: dict[str, list[tuple[Any, str]]] = {}
    mapping_labels_by_site: dict[str, set[str]] = {}
    for row in tables.get("mapping", []) or []:
        if row.get("no-link"):
            continue
        site = str(row.get("site") or default_site or "").strip()
        if not site:
            continue
        mapping_by_site.setdefault(site, []).append(
            (row.get("_row", "?"), _effective_config_name(row.get("config-name"))))
        label = str(row.get("label") or "").strip()
        if label:
            mapping_labels_by_site.setdefault(site, set()).add(label)

    def _config_rows_carry_drawing(site: str, config: str) -> bool:
        """config 页的该布局是否把本站在工作簿里声明的绘图 label 收进了清单。"""
        labels = mapping_labels_by_site.get(site) or set()
        if not labels:
            return False
        for crow in tables.get("config") or []:
            csite = str(crow.get("site") or default_site or "").strip()
            if csite and site and csite != site:
                continue
            if _effective_config_name(crow.get("name")) != config:
                continue
            if any(item in labels for item in _split_element_list(crow.get("elements"))):
                return True
        return False

    for row in tables.get("synthesis", []) or []:
        if synthesis_effective_channel(row)[0] != "seed":
            continue
        site = str(row.get("site") or default_site or "").strip()
        if not site:
            continue
        config = _effective_config_name(row.get("configuration"))
        where = "synthesis 第 {} 行".format(row.get("_row", "?"))
        # 只有显式要算绘图尾流（wake-mapping-computation=1）时，配置里「有没有绘图」
        # 才是写者会 fail-closed 的依赖；Nomapping 这类配置本来就不含绘图，开关=0
        # 时配置名不一致不是问题——不发噪声告警。
        if row.get("wake-mapping-computation") != 1:
            continue
        site_mapping = mapping_by_site.get(site) or []
        if not site_mapping:
            warnings.append(
                "{}（站点 {}，配置 {}）：本工作簿没有该站点的 mapping 绘图行，"
                "但 wake-mapping-computation=1——若所选配置库内也没有绘图元素，"
                "写者会以 PRECONDITION 停链；请补 mapping 行，或确认库内该配置"
                "已有绘图".format(where, site, config))
            continue
        if any(mapping_config == config for _row_no, mapping_config in site_mapping) \
                or _config_rows_carry_drawing(site, config):
            continue
        warnings.append(
            "{}（站点 {}，配置 {}）与 mapping 行的配置对不上（mapping 行 {}）——"
            "绘图不会进入本综合元素快照；若所选配置在库内另已有绘图可忽略本告警，"
            "否则写者会在配置无绘图时 fail-closed".format(
                where, site, config,
                "、".join("第 {} 行（配置 {}）".format(row_no, mapping_config)
                          for row_no, mapping_config in site_mapping)))


def _workbook_config_masts(tables: dict[str, list[dict]],
                           default_site: Optional[str]) -> dict:
    """工作簿可确认的「配置 → 测风塔标签」事实。

    config 页的 elements 清单 ∩ element 页 kind=mast 的 label。只有两边都由本工作簿
    声明时才可用：清单里用元素 Id（工作簿只有 label）或元素页缺该塔时对不上——
    这样的配置不出现在结果里，调用方退回「离线判不了」，不猜。

    返回 ``{(site, name): [(case, [mast, ...]), ...]}``。配置名在库里按 Case 作用，
    同一站点可能有同名不同 Case 的配置；case 由查找方按「精确匹配 → 无 case 行」
    取用，不合并两个 Case 的清单。
    """
    masts_by_site: dict[str, set[str]] = {}
    for row in tables.get("element", []) or []:
        if str(row.get("kind") or "").strip().lower() != "mast":
            continue
        label = str(row.get("label") or "").strip()
        if not label:
            continue
        site = str(row.get("site") or default_site or "").strip()
        masts_by_site.setdefault(site, set()).add(label)
    out: dict[tuple[str, str], list] = {}
    for row in tables.get("config", []) or []:
        name = str(row.get("name") or "").strip()
        if not name:
            continue
        site = str(row.get("site") or default_site or "").strip()
        case = str(row.get("case") or "").strip()
        known = masts_by_site.get(site) or set()
        masts = [item for item in _split_element_list(row.get("elements"))
                 if item in known]
        out.setdefault((site, name), []).append((case, masts))
    return out


def _pick_config_masts(entries: Optional[list], case: str) -> Optional[list]:
    """同名配置的多条工作簿声明里，取本 Case 可用的那一条（不合并）。"""
    entries = entries or []
    for entry_case, masts in entries:
        if entry_case and entry_case == case:
            return masts
    if case:
        return None
    for entry_case, masts in entries:
        if not entry_case:
            return masts
    return None


def _synthesis_seed_climatology_gaps(tables: dict[str, list[dict]],
                                     default_site: Optional[str],
                                     errors: list, warnings: list) -> None:
    """seed 行 + 工作簿可确认的多测风塔配置 → 必须逐塔给气象（离线判据）。

    2026-12-01 内网实测：seed 行的配置里有 2 座测风塔、element-climatology 为空，
    写者在综合步 fail-closed（「必须用 --element-climatology 给每座塔指定气象」）。
    这条判据只看**工作簿自己声明的事实**（config 页 elements ∩ element 页 mast），
    与写者口径一致但**不替写者下结论**：
      · 配置/元素对不上（库内配置可能含工作簿没列的元素）→ 只告警，不拦；
      · element-climatology 的键不是本配置测风塔 label（可能是元素 Id）→ 只告警；
      · 其余情况按写者规则拦：reference-element 给出时它以外每座塔都要覆盖；
        未给出时必须恰好省略一座（该座走 reference-climatology）。
    提前到 validate 阶段拦，是为了别让链先建库/等 CFD 几十分钟才在综合步报同一件事。
    """
    config_masts = _workbook_config_masts(tables, default_site)
    if not config_masts:
        return
    for row in tables.get("synthesis", []) or []:
        if synthesis_effective_channel(row)[0] != "seed":
            continue
        where = "synthesis 第 {} 行".format(row.get("_row", "?"))
        site = str(row.get("site") or default_site or "").strip()
        case = str(row.get("case") or "").strip()
        # 空配置 = 写者默认配置（与写者 DEFAULT_CONFIGURATION 同值）。
        config = _effective_config_name(row.get("configuration"))
        masts = _pick_config_masts(config_masts.get((site, config)), case)
        if not masts or len(masts) < 2:
            continue
        keys: list[str] = []
        for item in str(row.get("element-climatology") or "").split(";"):
            token = item.strip()
            if not token or "=" not in token:
                continue
            keys.append(token.split("=", 1)[0].strip())
        known = set(masts)
        stray = [key for key in keys if key not in known]
        if stray:
            warnings.append(
                "{}：element-climatology 的键 {} 不是本配置的测风塔标签（配置 {} 的"
                "测风塔：{}）——键可能是元素 Id，离线无法判定，由写者按库内配置复核"
                .format(where, "、".join(stray), config, "、".join(masts)))
            continue
        reference = str(row.get("reference-element") or "").strip()
        if reference and reference not in known:
            warnings.append(
                "{}：reference-element={!r} 不在本配置的测风塔标签（{}）里——可能"
                "是元素 Id，离线无法判定，由写者按库内配置复核".format(
                    where, reference, "、".join(masts)))
            continue
        covered = set(keys)
        if reference:
            missing = [mast for mast in masts
                       if mast not in covered and mast != reference]
            if missing:
                errors.append(
                    "{}：配置 {}（站点 {}）有 {} 座测风塔（{}），reference-element={}，"
                    "但 element-climatology 未覆盖：{}——seed 行必须逐塔指定气象"
                    "（一塔一气象，不靠名字猜）；请补 塔=气象（可照抄同配置的其它 "
                    "seed 行），或改用 clone-from".format(
                        where, config, site or "?", len(masts), "、".join(masts),
                        reference, "、".join(missing)))
            continue
        omitted = [mast for mast in masts if mast not in covered]
        if len(omitted) != 1:
            errors.append(
                "{}：配置 {}（站点 {}）有 {} 座测风塔（{}），element-climatology "
                "只覆盖 {}——seed 行必须逐塔指定气象（一塔一气象，不靠名字猜）；"
                "未给 reference-element 时必须恰好省略一座作参考塔（其气象取 "
                "reference-climatology）。请补 塔=气象（可照抄同配置的其它 seed 行），"
                "或改用 clone-from".format(
                    where, config, site or "?", len(masts), "、".join(masts),
                    "、".join(sorted(covered)) or "（空）"))


def validate_tables(tables: dict[str, list[dict]], base_dirs: list[Path],
                    query_rows: Optional[Callable] = None,
                    db: Optional[str] = None,
                    assume_curtailment_enabled: bool = False
                    ) -> tuple[list[dict], list[str]]:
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
    import mup_offline_export as _offline
    # 解析期收集的单格错误（类型/必填/枚举）先上抛，再做行级/跨 sheet 校验。
    for sheet_rows in tables.values():
        for row in sheet_rows:
            for message in row.get("_errors") or ():
                errors.append(message)
    # G2：核心容器空位（静态，先于一切库探针——库里有什么都不该让它放行）。
    errors.extend(core_container_gaps(tables))
    # P0-1：规则写了但综合开关没打开时，GUI 不显示规则；执行前逐综合拦下。
    # --assume-curtailment-enabled 只放行「不给 synthesis 行、指向库内既有综合」，
    # 显式 false 的 synthesis 行仍拒绝（见 curtailment_switch_gaps）。
    switch_errors, switch_warnings = curtailment_switch_gaps(
        tables, assume_existing_analysis=assume_curtailment_enabled)
    errors.extend(switch_errors)
    warnings.extend(switch_warnings)
    park_errors, park_warnings = _large_park_switch_gaps(tables)
    errors.extend(park_errors)
    warnings.extend(park_warnings)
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
        if row.get("epsg") is not None:
            if row.get("wkt-file"):
                errors.append("{} epsg 与 wkt-file 只能二选一（epsg 按内置模板生成 WKT）"
                              .format(where))
            elif terrain_io.build_prefixed_gk_wkt(row["epsg"]) is None:
                errors.append("{} EPSG:{} 不在内置模板族（CGCS2000 带前缀 3°/6°）；"
                              "请核实带号或改用 wkt-file".format(where, row["epsg"]))

    # --- config（元素配置）静态校验 ------------------------------------------------
    # 两条判据原来只活在 build_argv 里（BuildError 在链跑到本步才抛，并被队列级异常
    # 收敛成「队列级异常中止」）：输入问题该在校验期以清晰的 exit 2 报文拦住。
    # 只做**不看库**的判据（空清单/同作用域重名/与 element config-create 撞名）；
    # 「元素在不在库、同名配置是否已存在」归 mup_element_import.precheck_config（只读、
    # 单一 owner），在 run_chain 的运行前预检里跑。
    config_scope_names: dict[tuple, dict] = {}
    config_rows = tables.get("config", [])
    for row in config_rows:
        where = "config 第 {} 行".format(row["_row"])
        items = _split_element_list(row.get("elements"))
        if not items:
            errors.append("{} elements 为空：配置组成必须显式列出（Excel 面不建空配置）"
                          .format(where))
        scope = (str(row.get("site") or default_site or ""),
                 str(row.get("case") or element_io.DEFAULT_CASE_NAME),
                 str(row.get("name") or "").strip())
        other = config_scope_names.get(scope)
        if other is not None:
            errors.append("{} 与 config 第 {} 行是同一站点/案例下的同名配置「{}」："
                          "一个配置只能声明一行（同名配置会被第二个调用以 CONFLICT 拒）"
                          .format(where, other["_row"], scope[2]))
        else:
            config_scope_names[scope] = row
    # element 页的 config-create 也在建配置：与 config 页同作用域同名 = 第二次调用必 CONFLICT。
    for row in tables.get("element", []):
        if not row.get("config-create"):
            continue
        scope = (str(row.get("site") or default_site or ""),
                 str(row.get("case") or element_io.DEFAULT_CASE_NAME),
                 str(row.get("config") or "").strip())
        if scope in config_scope_names:
            errors.append(
                "element 第 {} 行 config-create=true 要建配置「{}」，与 config 第 {} 行的"
                "同名配置重复：两者都写 Configurations，第二个调用必 CONFLICT；"
                "请只在其中一处声明".format(
                    row["_row"], scope[2], config_scope_names[scope]["_row"]))

    terrain_rows = tables.get("terrain", [])
    for row in terrain_rows:
        where = "terrain 第 {} 行".format(row["_row"])
        # 分幅三列先校验：三选一冲突时 tiles 列自己的脏值也要一次报全（不靠 continue 吞）。
        _validate_tile_columns(row, where, TERRAIN_TILE_DEG, errors, warnings)
        has_stream = bool(row.get("mount-stream"))
        has_tif = bool(row.get("tif"))
        has_tiles = bool(row.get("tiles"))
        has_geodata = bool(row.get("geodata"))
        # 库内条目/流挂载与 tif 专属列互斥：mount-site 与 wkt-file 只属于 tif 模式，
        # 与 mount-stream / geodata 同给会让「谁来挂载」变成两套说法。
        if has_stream or has_geodata:
            if row.get("mount-site"):
                errors.append("{} mount-stream/geodata 模式不支持 mount-site 列"
                              "（该列只属于 tif 模式；库内条目的挂载由接口自己处理）"
                              .format(where))
            if row.get("wkt-file"):
                errors.append("{} mount-stream/geodata 模式不支持 wkt-file 列"
                              "（该列只属于 tif 模式）".format(where))
        # 2026-11-16 三选一 → 2026-11-23 四选一：geodata 是「库内已登记条目」，
        # 与 mount-stream（按流名）/ tif（本地文件导入）/ tiles（只声明）互斥。
        declared = sum(1 for flag in (has_stream, has_tif, has_tiles, has_geodata) if flag)
        if declared > 1:
            errors.append("{} --mount-stream / --tif / --mount-geodata(geodata 列) / tiles "
                          "必须四选一（同一行只能声明一种地形来源）".format(where))
            continue
        if declared == 0:
            errors.append("{} 缺地形来源：--mount-stream / --tif / geodata / tiles 必须给一个"
                          .format(where))
            continue
        if has_tiles:
            # 显式延期，不静默丢：分幅名此刻**还没有路径**。要把分幅真正挂上站点，
            # 请先用资料库扫描确认它已登记到 dbo.GeoData，再把条目名写进 geodata 列。
            warnings.append("{} 只声明了分幅，本轮不挂载（tiles 是按名声明；要挂载请把"
                            "已登记的条目名写进 geodata 列）".format(where))
        if (has_stream or has_geodata) and not row.get("site") and not default_site:
            errors.append("{} 库内条目/流挂载模式需要 site 列（site sheet 非单站点时不可省）"
                          .format(where))
        if (has_stream or has_geodata) and row.get("access-level") is not None:
            warnings.append("{} 库内条目/流挂载模式不支持 access-level 列（已忽略）".format(where))
        if has_tif:
            _resolve_check_path("tif", row["tif"], row, base_dirs, errors, where)
            if row.get("footprint-json"):
                _resolve_check_path("footprint-json", row["footprint-json"], row,
                                    base_dirs, errors, where)
            if row.get("mount-site") and not (row.get("site") or default_site):
                errors.append("{} tif+mount-site 需要 site 列".format(where))

    # 资料库条目校验（2026-11-23）：terrain 用 Nature=1，每个 sheet 只查一次库。
    validate_geodata_selectors(terrain_rows, "terrain", GEODATA_NATURE_TERRAIN,
                               query_rows, db, errors, warnings)

    roughness_rows = tables.get("roughness", [])
    for row in roughness_rows:
        where = "roughness 第 {} 行".format(row["_row"])
        if not (row.get("site") or default_site):
            errors.append("{} 必填列「site」为空".format(where))
        has_source = bool(row.get("source"))
        has_geodata = bool(row.get("geodata"))
        has_tif = bool(row.get("tif"))
        if sum((bool(has_source), bool(has_geodata), bool(has_tif))) != 1:
            errors.append("{} 「source」（OGC 源名）/「geodata」（资料库条目）/「tif」"
                          "（项目本地 GeoTIFF）必须三选一（恰好给一个）".format(where))
        if has_tif:
            _resolve_check_path("tif", row["tif"], row, base_dirs, errors, where)
            if not (row.get("site") or default_site):
                errors.append("{} tif 模式需要 site 列（登记+挂载的目标站点）".format(where))
            if row.get("target-epsg") is not None and row["target-epsg"] <= 0:
                errors.append("{} target-epsg 必须为正整数".format(where))
            # 文件型 + Index/Code/RGB 数值信息必须给对照表（写者同款硬约束，
            # 提前到工作簿校验，别等 apply 才拒）。
            info = str(row.get("info-type") or "").strip().lower()
            if info in ("2", "3", "4", "code", "index", "rgb", "代码", "索引") \
                    and not row.get("index-file"):
                errors.append("{} tif 模式 info-type={} 时必须给 index-file"
                              "（或改用 info-type=roughvalue/canopyheightvalue）".format(
                                  where, info))
        # 分幅只解析+校验+进报告：tiles 是按名声明；要挂载请用 geodata + stack 多行。
        _validate_tile_columns(row, where, ROUGHNESS_TILE_DEG, errors, warnings)

    # 资料库条目校验（2026-11-23）：roughness 用 Nature=2，同样只查一次库。
    # 同一份目录同时用来核「挂载层是否覆盖站点计算域」（2026-12-03）：
    # 综合4 的 surf not available locally 就是挂载层没覆盖计算区域，输入期拦下。
    roughness_catalog = validate_geodata_selectors(
        roughness_rows, "roughness", GEODATA_NATURE_ROUGHNESS,
        query_rows, db, errors, warnings)
    _validate_geodata_roughness_index(roughness_rows, roughness_catalog, errors)
    validate_roughness_coverage(
        tables, query_rows, db, roughness_catalog, base_dirs, errors, warnings)

    # 绘图框四角到内圆的余量低于 200 m 时提前提示（只 warning；几何合法性归写者）。
    validate_drawing_margin(tables, warnings)

    # 同一站点的第 2+ 行挂载必须 stack=true（否则写库阶段才以 name_exists 失败）。
    _validate_stack_rows(
        terrain_rows, "terrain", default_site,
        lambda row: (bool(row.get("mount-stream")) or bool(row.get("geodata"))
                     or (bool(row.get("tif")) and _is_true(row.get("mount-site")))),
        errors)
    _validate_stack_rows(
        roughness_rows, "roughness", default_site,
        lambda row: (bool(row.get("source")) or bool(row.get("geodata"))
                     or bool(row.get("tif"))),
        errors)

    weather_rows = tables.get("weather", [])
    for row in weather_rows:
        where = "weather 第 {} 行".format(row["_row"])
        sources = [bool(row.get(key))
                   for key in ("tim", "tim-from", "mast-txt", "ti", "tisd")]
        if not any(sources):
            errors.append("{} 至少提供 tim / tim-from / mast-txt / ti / tisd 之一"
                          "（接口硬约束）".format(where))
        for key in ("tim", "mast-txt", "config-xml", "ti", "tisd"):
            if row.get(key):
                _resolve_check_path(key, row[key], row, base_dirs, errors, where)
        if row.get("mast-txt") and (row.get("tim") or row.get("tim-from")):
            errors.append("{} mast-txt 与 tim/tim-from 只能有一个时序来源".format(where))
        if row.get("extra-heights") and (row.get("tim") or row.get("tim-from")):
            errors.append("{} 多高度时序必须用 mast-txt（一个内部 .tim 只含一个高度）".format(where))
        if not row.get("mast-txt"):
            for key in ("config-xml", "missing", "encoding", "date-format"):
                if row.get(key):
                    errors.append("{} 列「{}」只在 mast-txt 行有效（写者不会转发）".format(
                        where, key))
        for value in [row.get("height"), *(row.get("extra-heights") or [])]:
            if value is not None and value <= 0:
                errors.append("{} 高度必须为正数（{}）".format(where, value))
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
        reference_mode = bool(row.get("existing-type") or row.get("existing-type-id"))
        if not row.get("wtg") and not reference_mode:
            errors.append("{} 缺 wtg：建型/追加版本必须给 .wtg；直接选用库内机型请填 "
                          "existing-type（或 existing-type-id）".format(where))
        if row.get("wtg") and reference_mode:
            errors.append("{} wtg 与 existing-type 只能二选一（引用模式只校验库内机型存在，"
                          "不读 .wtg、不写行）".format(where))
        if reference_mode and not (row.get("existing-version") or row.get("version-name")):
            errors.append("{} 引用库内机型必须给版本名（existing-version 或 version-name）"
                          .format(where))
        if row.get("wtg"):
            _resolve_check_path("wtg", row.get("wtg"), row, base_dirs, errors, where)
        if row.get("golden-power"):
            _resolve_check_path("golden-power", row["golden-power"], row, base_dirs, errors, where)
        if row.get("golden-thrust"):
            _resolve_check_path("golden-thrust", row["golden-thrust"], row, base_dirs, errors, where)
        if row.get("name"):
            turbine_names.append(row["name"])
    for name, group in turbine_groups(tables.get("turbine", [])):
        if len(group) > 1:
            errors.extend(_turbine_group_conflicts(name, group))

    for row in tables.get("element", []):
        where = "element 第 {} 行".format(row["_row"])
        if row.get("kind") == "result" and not row.get("allow-unverified-result-point"):
            errors.append("{} kind=result 需要 allow-unverified-result-point=true"
                          "（结果点判别值 MTDElementPoint 属推断，显式确认后才可写）".format(where))
        pcm_gap = element_pcm_gap(row)
        if pcm_gap == "result":
            errors.append("{} kind=result 不支持 pcm=true（结果点无计算点模型）".format(where))
        elif pcm_gap == "missing-ground-elevation":
            errors.append("{} pcm=true 时每个 mast/turbine 必须填写 ground-elevation（地面高程）".format(where))
        # 2026-11-16：顺带建配置。配置组成必须显式列出（没有任何推导规则），Excel 面
        # 也不允许留空——「建个空配置」只能从 CLI 用 --allow-empty 显式表达。
        if row.get("config-create"):
            if not row.get("config"):
                errors.append("{} config-create=true 需要 config 列（要建的配置名）".format(where))
            if not _split_element_list(row.get("config-elements")):
                errors.append("{} config-create=true 需要 config-elements"
                              "（逗号分隔的元素 label；同名跨类型时填元素 Id）".format(where))
        elif row.get("config-elements"):
            warnings.append("{} 填了 config-elements 但 config-create 不是 true："
                            "该列不生效（不会建配置）".format(where))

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
            warnings.append("{} turbulence-model={!r} 不在 KL/KEPS 白名单"
                            "（写者默认 fail-closed，集合外值需同行 allow-unknown-enum=true）"
                            .format(where, row["turbulence-model"]))
        if row.get("climatology") and row["climatology"] not in \
                [r.get("name") for r in weather_rows]:
            warnings.append("{} climatology={!r} 不在 weather sheet（若库内已有该对象可忽略本告警；"
                            "名称还须与某座测风塔 label 相同）"
                            .format(where, row["climatology"]))
        # 2026-11-19（顺序依赖波 T4 / DECISIONS §二·4）：自动风向靠「气象对象名 == 测风塔
        # label」这条纽带（mup_cfd_import 的同名解析）。两个都没填 ⇒ 只能走这条纽带，
        # 对不上时写者会 exit 7，而报错文案不点名这条规则 ⇒ 这里提前点名。
        if not row.get("directions") and not row.get("climatology"):
            warnings.append("{} 未填 directions 也未填 climatology：自动风向要求库内气象对象名与"
                            "测风塔 label 相同（D4）；对不上将 exit 7".format(where))

    for row in tables.get("synthesis", []):
        where = "synthesis 第 {} 行".format(row["_row"])
        channel, conflict = synthesis_effective_channel(row)
        if conflict:
            # 2026-12-01（内网 synthesis 第 11 步失败复盘）：旧版生成器把模板第 2 行
            # （样例 seed 行）的 seed=TRUE / reference-climatology=M1 / height=80 继承进
            # 克隆行。按「哪条通道有实质输入」显式裁决并告警（不静默）：seed-only 映射
            # 已填 → 种子；全空 → 克隆（clone-from 是显式意图，其余是模板残留）。
            ignored = [column for column in SYNTHESIS_CONFLICT_CLONE_IGNORED
                       if row.get(column) is not None
                       and row.get(column) != "" and row.get(column) is not False]
            if channel == "seed":
                warnings.append("{} seed=true 与 clone-from 同时填写：seed-only 映射已填，"
                                "判为种子行，忽略 clone-from".format(where))
            else:
                detail = "（{}）".format(
                    "、".join("{}={!r}".format(column, row.get(column))
                             for column in ignored)) if ignored else ""
                source = _synthesis_source_row(
                    row, tables.get("synthesis"), default_site)
                if source is not None:
                    aligned = ("；configuration 与 wake-mapping-computation 按同工作簿"
                               "克隆源对齐（{}）".format(
                                   _effective_config_name(source.get("configuration"))))
                else:
                    aligned = "；克隆源不在本工作簿，无法核对 configuration 是否与源一致"
                warnings.append("{} seed=true 与 clone-from 同时填写（旧版生成器把模板 "
                                "seed 默认值继承进克隆行）：按 clone-from 判为克隆，"
                                "忽略 seed 及 seed-only 列{}{}".format(
                                    where, detail, aligned))
        if channel == "seed":
            if not row.get("reference-climatology"):
                errors.append("{} seed=true 需要 reference-climatology（--seed 必填）".format(where))
            # 2026-12-01（内网综合4）：单机型项目的「应用于绘图的风机类型」必须与
            # 风机元素机型一致；旧工作簿的 mapping-types 可能指向库内同名搜索匹配
            # 的另一个机型。链按元素唯一机型对齐（见 build_argv），这里显式告警。
            single_element_type = synthesis_single_element_type(row)
            mapping_pairs = _parse_pair_text(row.get("mapping-types"))
            if single_element_type and mapping_pairs:
                differing = ["{}={}".format(label, value)
                             for label, value in mapping_pairs
                             if value != single_element_type]
                if differing:
                    note = ""
                    version_pairs = _parse_pair_text(row.get("mapping-versions"))
                    if version_pairs:
                        single_version = synthesis_single_element_version(row)
                        if single_version:
                            note = "；mapping-versions 一并对齐到风机元素版本 {!r}".format(
                                single_version)
                        else:
                            note = ("；风机元素版本不唯一，mapping-versions 不传，"
                                    "由写者按对齐后的机型取版本")
                    warnings.append(
                        "{} mapping-types 的 {} 与风机元素唯一机型 {!r} 不一致：链会把"
                        "「应用于绘图的风机类型」对齐为风机机型（单机型项目两者必须一致）"
                        "{}；混排项目请逐绘图显式选择机型".format(
                            where, "、".join(differing), single_element_type, note))
        elif not row.get("clone-from"):
            errors.append("{} 非 seed 行必须给 clone-from（克隆通道）".format(where))
        if channel != "seed":
            # 结构性判据（2026-11-13 P2-2，owner 是编排器持有的 seed 列）：克隆行填了
            # 7 个 seed-only 映射列之一时写者必 INPUT 拒，这里提前到 validate 阶段报行号。
            # 只判「列归属」，不复制写者的重复/存在性/高度校验。错误语义沿用
            # mup_folder_scan 的 INVALID_METADATA（值存在但对该行种属无效），
            # 不是 MISSING_METADATA（那指必填值缺失）。
            filled = [column for column in SEED_ONLY_MAPPING_COLUMNS if row.get(column)]
            if filled:
                errors.append("{} 填了只在 seed 行有效的列：{}"
                              "（这些列仅 --seed 生效，克隆通道会被写者拒绝；"
                              "请留空或改 seed=true）".format(where, "、".join(filled)))
            elif not conflict:
                # 2026-12-01（内网第二处失败）：克隆行的配置必须与克隆源一致，否则写者
                # 以「克隆源元素快照未覆盖所选配置」停链。克隆源在本工作簿时，默认配置
                # 的行由链按源对齐（告警）；显式选了别的配置则离线比对 config 页元素
                # 清单，证明覆盖不了就报行号，判不了只告警。
                source = _synthesis_source_row(
                    row, tables.get("synthesis"), default_site)
                if source is not None:
                    site = str(row.get("site") or default_site or "").strip()
                    row_config = _effective_config_name(row.get("configuration"))
                    source_config = _effective_config_name(
                        source.get("configuration"))
                    if row_config == SYNTHESIS_DEFAULT_CONFIGURATION \
                            and source_config != row_config:
                        warnings.append("{} 克隆行未显式给 configuration（默认 {}），"
                                        "克隆源 {} 用的是 {}——已按同工作簿克隆源对齐"
                                        .format(where, row_config,
                                                source.get("name"), source_config))
                    elif row_config != source_config:
                        own = _config_element_labels(
                            tables, site, row_config, default_site)
                        src = _config_element_labels(
                            tables, site, source_config, default_site)
                        if own is not None and src is not None and not src >= own:
                            missing = sorted(own - src)
                            errors.append(
                                "{} 克隆行配置 {} 超出克隆源 {} 的配置 {}"
                                "（缺 {} 个元素：{}）——写者会报「克隆源元素快照未覆盖"
                                "所选配置」；请把 configuration 改成 {}，或换 clone-from"
                                .format(where, row_config, source.get("name"),
                                        source_config, len(missing),
                                        "、".join(missing) or "?", source_config))
                        else:
                            warnings.append("{} 克隆行配置 {} 与克隆源 {} 的配置 {} "
                                            "不同——离线无法判定源快照是否覆盖，"
                                            "写者按库内快照判定".format(
                                                where, row_config, source.get("name"),
                                                source_config))
        if row.get("stability") is not None and not 0 <= row["stability"] <= 9:
            warnings.append("{} stability={} 越出 0-9（不硬拦）".format(where, row["stability"]))
        if row.get("wind-turbine-type") and row["wind-turbine-type"] not in turbine_names:
            warnings.append("{} wind-turbine-type={!r} 不在 turbine sheet（库内已有该机型可忽略）"
                            .format(where, row["wind-turbine-type"]))
        # 2026-12-03（内网第 14 步综合计算失败取证）：方向轴必须是完整 360° 圆盘、
        # 步长 1°，非 360/非 1 会在集群算综合时失败（missing 351–360° 段 / AddValuesAtY）。
        # 留空是合法继承（克隆源/DB 默认键，写者与发送预检会再核）；显式值在这里就拦，
        # 避免把库建完、CFD 等完才在写者/发送步失败。判据 owner：mup_direction_grid。
        if row.get("matrix-dir-max") is not None:
            max_problem = direction_grid.direction_max_problem(row.get("matrix-dir-max"))
            if max_problem:
                errors.append("{} matrix-dir-max {}".format(where, max_problem))
        if row.get("matrix-dir-step") is not None:
            step_problem = direction_grid.direction_step_problem(row.get("matrix-dir-step"))
            if step_problem:
                errors.append("{} matrix-dir-step {}".format(where, step_problem))
        # 2026-11-19（顺序依赖波 T4 / DECISIONS §二·1·§五）：Excel 链只到数据层——
        # cfd 步只建对象、不发送计算，所以本步需要的「9 族齐套 CFD 结果」在链内**产不出来**，
        # 只能来自库内已算完的 CFD（或链外运行期发送）。这里把两种形态都点名：
        #   · 不豁免 → 若库内尚无已算完 CFD，写者会 exit 7（PRECONDITION）；
        #   · 豁免   → 刻意建占位卡，运行期发送/计算不可用。
        if row.get("allow-no-cfd-result"):
            warnings.append("{} 刻意建占位综合：该卡关联 CFD 未算完，运行期发送/计算不可用"
                            .format(where))
        else:
            warnings.append("{} 本步要求库内已有 9 族齐套 CFD 结果；Excel 链自身不发送计算"
                            "（cfd 步只建对象）⇒ 若库内尚无已算完 CFD，本步将 exit 7"
                            "（PRECONDITION）。仅为占位建卡请显式 allow-no-cfd-result=true"
                            .format(where))
        # 2026-11-19：等待列（可选）。设了超时就必须能确定目标 Case，否则等到超时才报
        # 「解析不到」是白等几小时。
        _validate_wait_columns(row, where, "wait-cfd-timeout-min",
                               "wait-cfd-poll-seconds", errors)
        if _wait_timeout_seconds(row.get("wait-cfd-timeout-min")) is not None \
                and not (row.get("case") or row.get("site") or default_site):
            errors.append("{} 设置了 wait-cfd-timeout-min 但目标 Case 无法确定："
                          "case/site 都为空且 site sheet 不是恰好一个站点".format(where))

    # 2026-11-24（W12 综合绘图默认机型）：跨 sheet 静态提示——本工作簿的 mapping
    # 绘图行是否落在本行所选配置名下。只提示（库内可能已有绘图），判据归写者。
    _synthesis_mapping_config_warnings(tables, default_site, warnings)
    # 2026-12-01（内网综合多塔失败）：seed 行 + 工作簿可确认的多测风塔配置 →
    # element-climatology 必须逐塔覆盖。提前拦在 validate，避免先建库/等 CFD
    # 几十分钟才在综合步撞写者 fail-closed。
    _synthesis_seed_climatology_gaps(tables, default_site, errors, warnings)

    # --- 综合作用域的两张 sheet（2026-11-10） -------------------------------------
    # 规则/参数语义（模式与 power_value 的搭配、Between 要 value_max、GeoJSON 的 Polygon
    # 形状与坐标系）owner 全在写者侧（mup_turbine_import.CurtailmentRule.validate、
    # mup_largepark_import 的 GeoJSON 校验）：编排器再判一遍就是第二套判据，两处漂移时
    # 谁都不该是权威。这里只补两条编排器独有的判据——
    #   ① 分组可读性：同一 analysis 的行被别的综合行隔开时，分组仍按首次出现序合并
    #      （规则序=行序，优先级缺省即序号），但那种写法几乎总是不小心的，如实告警；
    #   ② GeoJSON 是输入材料：文件不在，接口必失败，早报到文件面（_resolve_check_path 口径）。
    curtailment_rows = tables.get("curtailment", [])
    blocks: dict[str, list[int]] = {}
    previous: Optional[str] = None
    for row in curtailment_rows:
        name = str(row.get("analysis") or "").strip()
        if not name:
            continue
        if name != previous:
            blocks.setdefault(name, []).append(row["_row"])
            previous = name
    for name, starts in blocks.items():
        if len(starts) > 1:
            warnings.append("curtailment：analysis={!r} 的行被别的综合行隔开（第 {} 行各起一段）"
                            "——分组按 analysis 首次出现序合并、规则序仍按行序，优先级缺省取序号；"
                            "若这不是本意，请把同一综合的行排在一起"
                            .format(name, "、".join(str(start) for start in starts)))

    curtailment_groups: dict[str, list[dict]] = {}
    for row in curtailment_rows:
        name = str(row.get("analysis") or "").strip()
        if name:
            curtailment_groups.setdefault(name, []).append(row)
    for analysis_name, group in curtailment_groups.items():
        errors.extend(_curtailment_bind_conflicts(analysis_name, group))

    for row in tables.get("large-park", []):
        where = "large-park 第 {} 行".format(row["_row"])
        if row.get("polygon-geojson"):
            _resolve_check_path("polygon-geojson", row["polygon-geojson"], row, base_dirs,
                                errors, where)

    export_result_rows = tables.get("export-result", [])
    for row in export_result_rows:
        where = "export_result 第 {} 行".format(row["_row"])
        # 产物名单必须在写库前判：解析/执行时才发现拼错，站点、地形、综合都已建完，
        # 白付出整链成本。判据的 owner 仍是 output_roles_for_products（含 iec→excel
        # 依赖与未知产物），这里只做前置调用，不另维护规则。
        raw_products = row.get("products")
        if raw_products is not None and str(raw_products).strip() != "":
            products = [part.strip().lower()
                        for part in str(raw_products).split(",") if part.strip()]
            if not products:
                errors.append(
                    "{} products 非法：(空)（允许 {}；留空=按旧语义导出全部）".format(
                        where, ", ".join(_offline.PRODUCT_ROLES)))
            else:
                try:
                    _offline.output_roles_for_products(products)
                except _offline.OfflineExportError as exc:
                    errors.append("{} products 非法：{}".format(where, exc))
        if not (row.get("case") or row.get("site") or default_site):
            errors.append("{} 的 Case 身份无法解析：case/site 列都为空，且 site sheet "
                          "不是恰好一个站点（可在 case 列直接给 CaseGUID）".format(where))
        if row.get("synthesis") is not None and row["synthesis"] < 1:
            errors.append("{} synthesis={} 必须 ≥1（Vault 产物命名 _synthesis_<n>.wrp）"
                          .format(where, row["synthesis"]))
        if row.get("context"):
            _resolve_check_path("context", row["context"], row, base_dirs, errors, where)
        name = str(row.get("name") or "").strip()
        effective_name = name or str(
            row.get("case") or row.get("site") or default_site or "").strip()
        if effective_name:
            problem = _offline.output_prefix_error(effective_name)
            if problem:
                errors.append(
                    "{} name={!r}{} 不能作为导出文件名前缀：{}；请在该行 name 列"
                    "填一个合法前缀".format(
                        where, row.get("name"),
                        "（name 留空时用 case/site 令牌）" if not name else "",
                        problem))
        if row.get("output-dir"):
            resolved = _resolve_output_path(str(row["output-dir"]), base_dirs)
            if resolved.exists() and not resolved.is_dir():
                errors.append("{} output-dir={} 已存在且不是目录（产物落盘目录被文件占用）"
                              .format(where, resolved))
        _validate_wait_columns(row, where, "wait-synthesis-timeout-min",
                               "wait-synthesis-poll-seconds", errors)

    if export_result_rows and not any(
            str(row.get("products") or "").strip() for row in export_result_rows):
        # 旧工作簿没有 products 列（或整列留空）：执行时按五件套全导出。语义本身是
        # 兼容设计，但操作员若以为新列生效/只导 Excel+IEC，会多出一堆矩阵文件。
        warnings.append(
            "export-result 没有 products 值（旧工作簿缺列或整列为空）：本次按旧语义"
            "导出全部五件套（Excel/IEC/风频/湍流/发电量）；要裁剪产物请填 "
            "excel,iec 等，允许 " + ", ".join(_offline.PRODUCT_ROLES))

    # --- 命名唯一性 ---
    # turbine 的行键是 (name, air-density)：同名多行 = 同一机型的多套密度曲线（P1-11），
    # 所以不进这张表；「同名同密度」由 _turbine_group_conflicts 带厂商口径报错。
    for sheet, key in (("project", "name"), ("site", "name"), ("weather", "name")):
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
    for sheet in ("terrain", "roughness", "element", "mapping", "cfd", "synthesis"):
        for row in tables.get(sheet, []):
            name = row.get("site")
            if not name:
                continue  # 缺省走 default_site / 接口自身解析，此处不管
            if sheet == "terrain" and row.get("tiles") \
                    and not row.get("mount-stream") and not row.get("tif") \
                    and not row.get("geodata"):
                # 只声明分幅的行本轮不挂站点（不产出调用）：site 是「这些分幅属于
                # 哪个站」的备忘，不能拿站点解析闸去拦它——那会把一份合法的分幅
                # 声明判死。下轮读库按名检索时才真正需要站点身份。
                continue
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
    for sheet in ("terrain", "roughness", "mapping"):
        for row in tables.get(sheet, []):
            if sheet == "terrain" and row.get("tiles") \
                    and not row.get("mount-stream") and not row.get("tif") \
                    and not row.get("geodata"):
                # 只声明分幅的行本轮不产出任何调用（见 validate 的延期告警），
                # 也就不需要 site 缺省——否则多站点工作簿会被一条「无法缺省」
                # 拦死，而它根本没有要挂的目标。
                continue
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


# 三态布尔只发给写者面里用 argparse.BooleanOptionalAction 的 5 个开关（--no-* 与
# 「压根没传」可区分）；replace/mount-site 等没有 --no-* 的旗保持 _flag_bool，
# 绝不往那边发 --no-*（对方会以 unrecognized arguments 整步 exit 2）。
TRISTATE_BOOL_COLUMNS = ("use-turbulence", "compute-profiles", "compute-wake",
                         "compute-curtailment", "compute-temporal")


def _flag_tristate(argv: list[str], name: str, value: Any) -> None:
    """True → --x；False → --no-x；None/空 → 不传（三态：显式开/显式关/继承写者缺省）。

    取值必须来自 _coerce 的 bool 列解析（false → Python False，空 → None）；
    字符串原样传进来时按真值判（"false" 是 truthy），调用面不得绕过解析层。
    """
    if value is None or value == "":
        return
    argv.append("--" + name if value else "--no-" + name)


def curtailment_payloads(rows: list[dict]) -> list[dict]:
    """curtailment 行 → 每座综合一份 `--curtailment-json` payload（一份 = 一次调用）。

    分组键是 analysis，序=首次出现序：同一综合的多行合成一组（一行=一条规则，规则序
    就是行序 ⇒ 优先级缺省即序号，正是接口的语义），不同综合各成一组、各调一次。
    空单元格**不写进 payload**，让写者按自己的缺省兜底（priority=行序+1、datasense=
    wind_speed、operator=greater_than、logic=none）——缺省值归写者所有，编排器不复制。
    迟滞三列（hysteresis / hysteresis-enter / hysteresis-exit）仅在非空时写入 condition，
    其中 hysteresis=False 是显式布尔值，保留不略，只有 None 才省略。
    `bind_elements` 取该组第一行（若留空则为 'all'）；后续行可留空（继承首行）或填写与首行
    完全一致的值，若出现冲突的非空取值则 fail-closed 抛出 BuildError 拦截。

    P1-1（规则级绑定）：`rule-bind` 列非空时写进该规则的 `rules[].bind_elements`，只作用于
    这一条规则；留空则不写该键，写者按「规则值否则顶层值」继承组级 `bind_elements`。
    这样旧工作簿（没有 rule-bind 列）产出的 payload 与以前逐字一致。
    """
    groups: dict[str, list[dict]] = {}
    for row in rows:
        groups.setdefault(str(row.get("analysis") or "").strip(), []).append(row)
    payloads: list[dict] = []
    for analysis, group in groups.items():
        first_bind = str(group[0].get("bind") or "").strip()
        base_bind = first_bind if first_bind else "all"
        conflicts = _curtailment_bind_conflicts(analysis, group)
        if conflicts:
            raise BuildError("；".join(conflicts))

        rules: list[dict] = []
        for row in group:
            rule: dict[str, Any] = {"name": str(row.get("name") or "").strip()}
            # 表格列名是连字符形（解析后归一），payload 的键是接口的下划线形：
            # 只在这里做一次形状还原，别让两种形状往上下游继续传。
            for column in ("priority", "type", "mode", "power-value", "new-curve-mode",
                           "logic", "description"):
                if row.get(column) is not None:
                    rule[column.replace("-", "_")] = row[column]
            # 规则级绑定：空 = 不写该键（写者继承组级 bind_elements）。
            rule_bind = str(row.get("rule-bind") or "").strip()
            if rule_bind:
                rule["bind_elements"] = rule_bind
            condition = {column.replace("-", "_"): row[column] for column in
                         ("datasense", "operator", "value-min", "value-max",
                          "hysteresis", "hysteresis-enter", "hysteresis-exit")
                         if row.get(column) is not None}
            if condition:
                rule["condition"] = condition
            rules.append(rule)
        payloads.append({"analysis": analysis, "bind_elements": base_bind, "rules": rules})
    return payloads


def _write_payload_json(payload: dict, directory: Optional[Path], prefix: str) -> Path:
    """把一份 payload 写成临时 JSON（UTF-8，ensure_ascii=False）。

    落点由调用方给：run_chain 每个「吃文件」的 step 开一个 tempfile.mkdtemp，
    finally 里整目录删掉（临时文件的生命周期归它的 owner，不靠 GC）。调用方不给时
    自己开临时目录——那种调用面（只看 argv 形状）不清理，属测试/探查用法。
    """
    if directory is None:
        directory = tempfile.mkdtemp(prefix=prefix)
    base = Path(directory)
    base.mkdir(parents=True, exist_ok=True)
    handle = tempfile.NamedTemporaryFile(mode="w", suffix=".json", prefix=prefix,
                                         dir=str(base), delete=False, encoding="utf-8")
    with handle as stream:
        json.dump(payload, stream, ensure_ascii=False, indent=2)
    return Path(handle.name)


def _write_curtailment_json(payload: dict, directory: Optional[Path]) -> Path:
    """curtailment 规则集 JSON（一份 = 一次调用）。"""
    return _write_payload_json(payload, directory, "curtailment-")


def _flag_map(argv: list[str], flag: str, raw: Any, where: str, column: str) -> None:
    """`W1=WT_A;W2=WT_B` 形的多值单元格 → 重复 flag（`--flag W1=WT_A` × N）。

    拆分/trim 后的空项 fail-closed（静默跳过会把 `;;` 这类笔误吞成合法 argv）；
    重复/存在性/高度合法性归写者 SynthesisSpec.validate 与 build 阶段，这里不复刻。
    选择器两侧的格式（必须含 =）也是写者的 INPUT 校验，编排器只管搬运与顺序
    （argv 按单元格从左到右的顺序发，不重排）。
    """
    if raw is None or not str(raw).strip():
        return
    for token in str(raw).split(";"):
        item = token.strip()
        if not item:
            raise BuildError("{} 列「{}」含空项（分号分隔后不能为空）: {!r}".format(
                where, column, str(raw)))
        _flag(argv, flag, item)


def _turbine_spec_flags(argv: list[str], row: dict, base_dirs: list[Path]) -> None:
    """turbine 机型本体参数 -> flag（单行 argv 与同名多行的 --curves-json 共用一份转发）。

    同名多行时这些列由 _turbine_group_conflicts 保证组内一致，取首行即整组的值；
    air-density 不在这里——多行时它属于每条曲线（写在 --curves-json 的每项里）。
    """
    for column in ("model", "country", "description", "currency"):
        _flag(argv, column, row.get(column))
    for column in ("cost-by-kw", "hub-height", "elevation"):
        _flag(argv, column, row.get(column))
    for column in ("blades", "power-control", "cert-norm", "wohler-exponent",
                   "speed-class", "turbulence-class", "access-level"):
        _flag(argv, column, row.get(column))
    _flag(argv, "owner-id", row.get("owner-id"))
    _flag(argv, "golden-power", _resolve_path(str(row["golden-power"]), base_dirs)
          if row.get("golden-power") else None)
    _flag(argv, "golden-thrust", _resolve_path(str(row["golden-thrust"]), base_dirs)
          if row.get("golden-thrust") else None)


def build_argv(sheet: str, rows: list[dict], db: str, apply: bool,
               default_site: Optional[str], base_dirs: list[Path],
               vault_root: Optional[str], mup_dir: Optional[str],
               payload_dir: Optional[Path] = None,
               mup_vault_root: Optional[str] = None,
               vault_on_existing: Optional[str] = None,
               turbine_on_existing: Optional[str] = None) -> list[list[str]]:
    """sheet 数据行 → 若干条 CLI argv（element 按调用参数分组，其余每行一条）。

    `payload_dir`：只给「接口吃文件而不是 flag」的 sheet（今天= curtailment）用；临时
    JSON 落在这里，生命周期由调用方（run_chain）持有并在 finally 删除。
    `mup_vault_root`：MUP 用户工作区（`local_<用户>_<GUID>`，来自 `--mup-vault-root`），
    **只在 large-park 分支**转发成该接口的 `--vault-root`。与副本 vault `vault_root` 无关：
    weather/terrain-tif 的 argv 逐字不变（那两步的 owner 是副本 vault）。
    """
    calls: list[list[str]] = []
    # 下游写者（元素/绘图/配置/CFD/综合）没有删除重建路径：预检选了 skip（或覆盖请求
    # 降级）时按「沿用已存在对象」放行；缺省 fail 保持逐字不变的旧行为。
    downstream_skip = "skip" if vault_on_existing in ("skip", "replace") else ""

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
            _flag_bool(argv, "replace",
                       row["replace"] if "replace" in row
                       else vault_on_existing == "replace")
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
            _flag(argv, "epsg", row.get("epsg"))
            wkt = _path(row, "wkt-file")
            _flag(argv, "wkt-file", wkt)
            _flag_bool(argv, "replace",
                       row["replace"] if "replace" in row
                       else vault_on_existing == "replace")
            calls.append(argv)

    elif sheet == "terrain":
        for row in rows:
            if row.get("mount-stream") or row.get("geodata"):
                if row.get("geodata"):
                    argv = ["--mount-geodata", str(row["geodata"])]
                else:
                    argv = ["--mount-stream", str(row["mount-stream"])]
                _flag(argv, "site", _site_of(row))
                _flag(argv, "case", row.get("case"))
                _flag(argv, "wkt-file", _path(row, "wkt-file"))
                _flag_bool(argv, "mount-site", row.get("mount-site"))
                _flag_bool(argv, "replace", row.get("replace"))
                _flag_bool(argv, "require-peer", row.get("require-peer"))
                _flag_bool(argv, "allow-projection-overwrite",
                           row.get("allow-projection-overwrite"))
                _flag(argv, "file-order-index", row.get("file-order-index"))
                _flag_bool(argv, "stack", row.get("stack"))
                _flag_bool(argv, "allow-duplicate-order", row.get("allow-duplicate-order"))
            elif row.get("tif"):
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
                _flag(argv, "file-order-index", row.get("file-order-index"))
                _flag_bool(argv, "stack", row.get("stack"))
                _flag_bool(argv, "allow-duplicate-order", row.get("allow-duplicate-order"))
                if vault_root:
                    _flag(argv, "vault-root", vault_root)
                if vault_on_existing and vault_on_existing != "fail":
                    _flag(argv, "on-existing", vault_on_existing)
            else:
                # 只声明了分幅（或三列全空——validate_tables 已 fail-closed）⇒ 本轮
                # **不产出调用**。显式延期，不静默丢：地形写者要真实文件路径
                # （--tif + --vault-root），分幅名此刻还没有路径（等内网读库按名检索）；
                # 清单照样进报告 tile_plan，validate 也已发延期 warning。
                continue
            calls.append(argv)

    elif sheet == "roughness":
        for row in rows:
            argv: list[str] = []
            _flag(argv, "site", _site_of(row))
            _flag(argv, "case", row.get("case"))
            if row.get("tif"):
                # 本地 tif：写者 --tif 一步完成登记+挂载（登记要写副本 vault，
                # 所以必须带 --vault-root；rollback.sql 覆盖登记与挂载两段）。
                _flag(argv, "tif", str(_resolve_path(str(row["tif"]), base_dirs)))
                _flag(argv, "title", row.get("title"))
                _flag(argv, "target-epsg", row.get("target-epsg"))
                if vault_root:
                    _flag(argv, "vault-root", vault_root)
                if vault_on_existing and vault_on_existing != "fail":
                    _flag(argv, "on-existing", vault_on_existing)
            elif row.get("geodata"):
                _flag(argv, "geodata", row.get("geodata"))
            else:
                _flag(argv, "source", row.get("source"))
            _flag(argv, "index-file", row.get("index-file"))
            _flag(argv, "unit", row.get("unit"))
            _flag(argv, "density", row.get("density"))
            _flag(argv, "info-type", row.get("info-type"))
            _flag(argv, "file-order-index", row.get("file-order-index"))
            _flag_bool(argv, "use-rasterization", row.get("use-rasterization"))
            _flag_bool(argv, "replace", row.get("replace"))
            if (vault_on_existing == "replace" and not row.get("tif")
                    and not row.get("replace") and not row.get("stack")):
                # 链级「覆盖（重建）」：geodata/源行没有 --on-existing 通道，写者用
                # --replace 删旧挂载三行再建；行级 stack 是叠加意图，不抢。
                argv.append("--replace")
            _flag_bool(argv, "allow-info-mismatch", row.get("allow-info-mismatch"))
            _flag_bool(argv, "stack", row.get("stack"))
            calls.append(argv)

    elif sheet == "weather":
        for row in rows:
            argv = ["--name", str(row["name"])]
            # --height 可重复：主高度在前，extra-heights 逐层追加（写者按层位表建对象）。
            for value in [row["height"], *(row.get("extra-heights") or [])]:
                _flag(argv, "height", _fmt_num(value))
            _flag(argv, "lat", _fmt_num(row["lat"]))
            _flag(argv, "lon", _fmt_num(row["lon"]))
            _flag(argv, "elev", row.get("elev"))
            _flag(argv, "access-level", row.get("access-level"))
            _flag(argv, "owner-id", row.get("owner-id"))
            if row.get("mast-txt"):
                _flag(argv, "mast-txt", _path(row, "mast-txt"))
                _flag(argv, "config-xml", _path(row, "config-xml") if row.get("config-xml") else None)
                _flag(argv, "missing", row.get("missing"))
                _flag(argv, "encoding", row.get("encoding"))
                _flag(argv, "date-format", row.get("date-format"))
            elif row.get("tim"):
                _flag(argv, "tim", _path(row, "tim"))
            elif row.get("tim-from"):
                _flag(argv, "tim-from", row["tim-from"])
                # 缺省源库=目标副本库本身：编排默认连生产库的只读反查都不发生。
                _flag(argv, "source-db", row.get("source-db") or db)
            if row.get("ti"):
                _flag(argv, "ti", _path(row, "ti"))
            if row.get("tisd"):
                _flag(argv, "tisd", _path(row, "tisd"))
            if row.get("ti-height") is not None:
                _flag(argv, "ti-height", _fmt_num(row["ti-height"]))
            if row.get("tisd-height") is not None:
                _flag(argv, "tisd-height", _fmt_num(row["tisd-height"]))
            _flag_bool(argv, "require-freq", row.get("require-freq"))
            if mup_dir:
                _flag(argv, "mup-dir", mup_dir)
            if vault_root:
                _flag(argv, "vault-root", vault_root)
            calls.append(argv)

    elif sheet == "turbine":
        # W19 版式：name 分组 → version-name 再分组（行序 = 版本建立顺序）。
        #   · 引用模式（existing-type）：一次 --verify-existing，只校验存在、不写行；
        #   · 首个版本：单行 = --wtg（argv 与改动前逐字一致）；同版本多行 = --curves-json；
        #     策略取行 on-existing > 链级 --turbine-on-existing > fail；
        #   · 第 2 个版本起：--on-existing add-version（每个版本一次调用，自身可多密度）。
        for name, group in turbine_groups(rows):
            subgroups = turbine_version_groups(group)
            if len(group) > 1 or len(subgroups) > 1:
                conflicts = _turbine_group_conflicts(name, group)
                if conflicts:
                    raise BuildError("；".join(conflicts))
            for index, (version, sub) in enumerate(subgroups):
                first = sub[0]
                if first.get("existing-type") or first.get("existing-type-id"):
                    argv = ["--verify-existing"]
                    _flag(argv, "name", str(first.get("name") or ""))
                    _flag(argv, "version-name",
                          str(first.get("existing-version") or first.get("version-name") or ""))
                    _flag(argv, "existing-type", first.get("existing-type"))
                    _flag(argv, "existing-version", first.get("existing-version"))
                    _flag(argv, "existing-type-id", first.get("existing-type-id"))
                    _flag(argv, "existing-version-id", first.get("existing-version-id"))
                    calls.append(argv)
                    continue
                if len(sub) == 1:
                    argv = ["--wtg", str(_resolve_path(str(first["wtg"]), base_dirs)),
                            "--name", str(first["name"]),
                            "--version-name", version]
                    _flag(argv, "air-density", first.get("air-density"))
                else:
                    payload = {"curves": [
                        {"wtg": str(_resolve_path(str(row["wtg"]), base_dirs)),
                         "air-density": row.get("air-density"),
                         "version-name": version}
                        for row in sub]}
                    path = _write_payload_json(payload, payload_dir, "turbine-curves-")
                    argv = ["--curves-json", str(path), "--name", str(first["name"]),
                            "--version-name", version]
                _turbine_spec_flags(argv, first, base_dirs)
                _flag(argv, "version-description", first.get("version-description"))
                _flag(argv, "version-on-existing", first.get("version-on-existing"))
                if (index > 0 and turbine_on_existing == "skip"
                        and not str(first.get("version-on-existing") or "").strip()):
                    # 链级「沿用」下同名机型首版本被写者 SKIPPED，后续版本强制走
                    # add-version；既有版本曲线按 skip 保留、只补库内缺失版本，
                    # 避免「版本已存在曲线行」（--version-on-existing 缺省 fail）
                    # 把重跑卡在 turbine 步。
                    _flag(argv, "version-on-existing", "skip")
                policy = str(first.get("on-existing") or "").strip().lower() or (
                    turbine_on_existing if index == 0 else "add-version")
                if index > 0:
                    policy = "add-version"
                if policy and policy != "fail":
                    # 缺省 fail 不传，保持既有 argv 形状逐字不变（写者默认同名即拒）。
                    _flag(argv, "on-existing", policy)
                calls.append(argv)

    elif sheet == "element":
        # 同 (site,case,config,vp-*,referential,allow-*,pcm) 的行合并进一次调用
        # （--mast/--turbine/--result 是 append 参数）。
        groups: dict[tuple, dict] = {}
        order: list[tuple] = []
        for row in rows:
            site = _site_of(row)
            key = (site, row.get("case"), row.get("config"),
                   row.get("vp-hmin"), row.get("vp-hmax"), row.get("vp-step"),
                   row.get("referential"), bool(row.get("allow-unverified-result-point")),
                   bool(row.get("pcm")))
            if key not in groups:
                groups[key] = {"rows": []}
                order.append(key)
            groups[key]["rows"].append(row)
        for key in order:
            site, case, config, hmin, hmax, step, referential, allow_result, has_pcm = key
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
            if has_pcm:
                argv.append("--pcm")
                for row in groups[key]["rows"]:
                    if row["kind"] in ("mast", "turbine"):
                        ge = row.get("ground-elevation")
                        if ge is not None:
                            argv.extend(["--ground-elevation", "{}={}".format(row["label"], _fmt_num(ge))])
                        else:
                            raise BuildError("element 第 {} 行 pcm=true 必须给 ground-elevation".format(row["_row"]))
            _flag(argv, "on-existing", downstream_skip)
            calls.append(argv)

        # 2026-11-16：配置组成是**用户输入**，没有任何推导规则（同库里「Nomapping」
        # 可能不含绘图，「不带绘图」也可能只有 1 塔 + 6 机）。标了 config-create 的行把
        # config-elements 并起来（去重保序），额外产出一条只建配置的调用——元素必须
        # 先存在，否则写者的元素解析必然落空。
        #
        # 归组键只能是 (site, case, config)：上面的调用分组键还带 vp-* / referential /
        # allow-unverified-result-point / pcm，同一个配置的元素行很容易落在多个调用组里
        # （典型：mast 行填了 vp-*、turbine 行没填）。按调用组各发一条会（a）同名配置建
        # 两次，第二条必 CONFLICT；（b）第一组的配置调用排在自己的元素行之前，写者解析
        # 不到后面组的元素。所以这里单独归组，并统一排在**全部元素调用之后**。
        config_groups: dict[tuple, dict] = {}
        for row in rows:
            if not row.get("config-create"):
                continue
            site_key, case_key, config_key = _site_of(row), row.get("case"), row.get("config")
            if not config_key:
                raise BuildError(
                    "element 第 {} 行 config-create=true 但 config 列为空："
                    "要建的配置名走 config 列".format(row.get("_row", "?")))
            entry = config_groups.setdefault(
                (site_key, case_key, config_key), {"items": [], "rows": []})
            entry["rows"].append(row)
            for item in _split_element_list(row.get("config-elements")):
                if item not in entry["items"]:
                    entry["items"].append(item)
        for (site_key, case_key, config_key), entry in config_groups.items():
            if not entry["items"]:
                raise BuildError(
                    "element 第 {} 行 config-create=true 但 config-elements 为空："
                    "配置组成必须显式列出（Excel 面不建空配置）"
                    .format(entry["rows"][0].get("_row", "?")))
            config_argv: list[str] = []
            if site_key:
                _flag(config_argv, "site", site_key)
            _flag(config_argv, "case", case_key)
            _flag(config_argv, "config-name", config_key)
            for item in entry["items"]:
                _flag(config_argv, "element", item)
            if vault_on_existing == "replace":
                config_argv.append("--replace")
            else:
                _flag(config_argv, "on-existing", downstream_skip)
            calls.append(config_argv)

    elif sheet == "config":
        # 一行 = 一个用户自定义元素配置（Configurations + Configuration_Element）。
        # 走 mup_element_import 的 --config-name 分支（与写元素互斥）；元素清单必须由
        # Excel 显式给出，编排器不按类型推断。
        for row in rows:
            argv: list[str] = []
            _flag(argv, "site", _site_of(row))
            _flag(argv, "case", row.get("case"))
            _flag(argv, "config-name", row.get("name"))
            items = _split_element_list(row.get("elements"))
            if not items:
                raise BuildError(
                    "config 第 {} 行 elements 为空：配置组成必须显式列出"
                    .format(row.get("_row", "?")))
            for item in items:
                _flag(argv, "element", item)
            if row.get("replace") or vault_on_existing == "replace":
                argv.append("--replace")
            else:
                _flag(argv, "on-existing", downstream_skip)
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
            _flag(argv, "on-existing", downstream_skip)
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
            _flag_bool(argv, "allow-unknown-params", row.get("allow-unknown-params"))
            _flag_bool(argv, "allow-unknown-enum", row.get("allow-unknown-enum"))
            _flag(argv, "atlas-nb-micro-x", row.get("atlas-nb-micro-x"))
            _flag(argv, "atlas-nb-micro-y", row.get("atlas-nb-micro-y"))
            _flag_bool(argv, "allow-no-mapping", row.get("allow-no-mapping"))
            _flag_bool(argv, "allow-missing-environment", row.get("allow-missing-environment"))
            _flag_bool(argv, "allow-no-element", row.get("allow-no-element"))
            _flag(argv, "on-existing", downstream_skip)
            calls.append(argv)

    elif sheet == "synthesis":
        for row in rows:
            argv: list[str] = []
            channel, conflict = synthesis_effective_channel(row)
            if channel == "clone":
                source = _synthesis_source_row(row, rows, default_site)
                # 冲突继承行，或「手清了 seed 但仍留默认配置」的旧行：按同工作簿
                # 克隆源对齐 configuration / wake-mapping-computation。
                align = source is not None and (
                    conflict or _effective_config_name(row.get("configuration"))
                    == SYNTHESIS_DEFAULT_CONFIGURATION)
                if conflict or align:
                    row = dict(row)
                if conflict:
                    # 2026-12-01：旧版生成器继承形态裁决为克隆后，seed-only 列（含模板
                    # height=80）一律不传——写者克隆路径本就拒收 seed-only flag，传了只
                    # 会把「已裁决」变成写者 INPUT。validate 已按行号告警列出被忽略的值。
                    for column in SYNTHESIS_CONFLICT_CLONE_IGNORED:
                        row[column] = None
                if align:
                    # 克隆行必须与克隆源同一配置（标准版式 = Nomapping）；模板继承的
                    # CaseElementConfiguration 会让写者判「克隆源元素快照未覆盖所选
                    # 配置」。wake-mapping-computation 同理按源行取值（Nomapping 源不
                    # 算绘图；模板第 2 行的 1 是样例值）。
                    row["configuration"] = _effective_config_name(
                        source.get("configuration"))
                    row["wake-mapping-computation"] = source.get(
                        "wake-mapping-computation")
            _flag(argv, "site", _site_of(row))
            _flag(argv, "case", row.get("case"))
            _flag(argv, "name", row.get("name"))
            _flag(argv, "description", row.get("description"))
            if channel == "seed":
                argv.append("--seed")
            else:
                _flag(argv, "clone-from", row.get("clone-from"))
            _flag(argv, "configuration", row.get("configuration"))
            _flag(argv, "stability", row.get("stability"))
            for column in ("density", "altitude", "sector-step", "height",
                           "large-park-z0"):
                _flag(argv, column, row.get(column))
            for column in TRISTATE_BOOL_COLUMNS:
                _flag_tristate(argv, column, row.get(column))
            _flag(argv, "compute-iec", row.get("compute-iec"))
            _flag(argv, "compute-extreme-wind", row.get("compute-extreme-wind"))
            _flag(argv, "reference-climatology", row.get("reference-climatology"))
            _flag(argv, "reference-element", row.get("reference-element"))
            _flag(argv, "computation-id-from", row.get("computation-id-from"))
            _flag(argv, "extreme-wind-reference", row.get("extreme-wind-reference"))
            _flag(argv, "wind-turbine-type", row.get("wind-turbine-type"))
            _flag(argv, "wt-type-version", row.get("wt-type-version"))
            _flag_bool(argv, "clear-extreme-wind-reference", row.get("clear-extreme-wind-reference"))
            # 2026-11-16：结果文件门禁逃生口（列名=flag 名；false/空都不传）。
            _flag_bool(argv, "allow-no-cfd-result", row.get("allow-no-cfd-result"))
            # 每塔映射（P1-2/P1-3 seed 侧接线，2026-11-13）：列名复数、flag 名单数
            # （element-types → --element-type / temporal-elements → --temporal-element），
            # 其余两列列名=flag 名。空单元格不传任何 flag（走写者缺省）。
            where = "synthesis 第 {} 行".format(row.get("_row", "?"))
            _flag_map(argv, "element-type", row.get("element-types"),
                      where, "element-types")
            # 2026-12-01（内网综合4）：单机型项目的「应用于绘图的风机类型」必须与
            # 风机元素机型一致（写者只搬运 --mapping-type，不替调用方裁决）。旧工作
            # 簿的 mapping-types 可能是库内同名搜索匹配的另一个机型——引擎建 WRA 块
            # 取不到 source 直接 ArgumentNullException。这里按元素唯一机型对齐并让
            # validate 告警；混排（元素机型不唯一）原样下传，由人工逐绘图指定。
            single_type = synthesis_single_element_type(row) if channel == "seed" else None
            type_pairs = _parse_pair_text(row.get("mapping-types"))
            if single_type and type_pairs \
                    and any(value != single_type for _, value in type_pairs):
                row = dict(row)
                row["mapping-types"] = ";".join(
                    "{}={}".format(label, single_type) for label, _ in type_pairs)
                version_pairs = _parse_pair_text(row.get("mapping-versions"))
                if version_pairs:
                    single_version = synthesis_single_element_version(row)
                    if single_version:
                        row["mapping-versions"] = ";".join(
                            "{}={}".format(label, single_version)
                            for label, _ in version_pairs)
                    else:
                        # 版本不唯一：不传，写者按对齐后的机型取版本（TOP1），
                        # 与新版生成器同口径；留旧机型的版本只会让写者 fail-closed。
                        row["mapping-versions"] = None
            _flag_map(argv, "mapping-type", row.get("mapping-types"),
                      where, "mapping-types")
            # 2026-11-29（W29-A4 逐元素机型版本）：列名复数 → 写者 flag 单数可重复；
            # 版本归属（属于该元素所选机型）由写者 fail-closed。
            _flag_map(argv, "element-version", row.get("element-versions"),
                      where, "element-versions")
            _flag_map(argv, "mapping-version", row.get("mapping-versions"),
                      where, "mapping-versions")
            for column in ("element-climatology", "element-height",
                           "element-use-turbulence"):
                _flag_map(argv, column, row.get(column), where, column)
            _flag_map(argv, "temporal-element", row.get("temporal-elements"),
                      where, "temporal-elements")
            # P1-5 / P1-4（2026-11-13 接线）：列名=写者 flag 名，单元格文本原样转发
            # （不分号拆分、不归一逗号；--weighting-zone-* 的 append 语义接受一条含逗号
            # 的整串）。空单元格不传，方向/三参数同给/存在性全归写者判定。
            for column in ("extreme-wind-ignore-dirs", "weighting-zone-name",
                           "weighting-zone-weights", "weighting-zone-elements"):
                _flag(argv, column, row.get(column))
            for column in ("parallel-core", "wake-mapping-computation", "wake-large-park-computation",
                           "strong-wind-threshold", "rews-rotor-segments", "extreme-wind-type",
                           "extreme-wind-speed", "extreme-wind-speed-100-years",
                           "iec-turbulence-method", "iec-alpha-sigma",
                           "iec-turbulence-curtailment-coeff", "turbulence-max-coeff",
                           "turbulence-min-coeff", "turbulence-power-density-threshold",
                           "matrix-dir-max", "matrix-dir-step", "matrix-speed-max",
                           "matrix-speed-min", "matrix-speed-step",
                           "weibull-method-mapping", "weibull-method-points",
                           "wohler-exponent"):
                _flag(argv, column, row.get(column))
            raw_params = row.get("params")
            if raw_params is not None and str(raw_params).strip():
                for item in str(raw_params).split(";"):
                    token = item.strip()
                    if not token:
                        continue
                    if "=" not in token or not token.split("=", 1)[0].strip():
                        raise BuildError(
                            f"synthesis 第 {row.get('_row', '?')} 行 params 格式错误（必须为 COL=value）: {token}")
                    _flag(argv, "param", token)
            _flag(argv, "on-existing", downstream_skip)
            calls.append(argv)

    elif sheet == "curtailment":
        # 接口吃的是**一个 JSON 文件**（--curtailment-json）而不是逐行 flag：按 analysis
        # 分组，每组写一份临时 JSON、调一次。临时文件的清理归 run_chain（payload_dir 的
        # owner），这里只负责落盘 + 把路径接进 argv。
        for payload in curtailment_payloads(rows):
            path = _write_curtailment_json(payload, payload_dir)
            argv = ["--curtailment-json", str(path)]
            _flag(argv, "on-existing", downstream_skip)
            calls.append(argv)

    elif sheet == "large-park":
        # 一行=一座综合的大风场配置；列名与接口 flag 逐字同名（下划线→连字符），空单元格
        # 不传该 flag（thrust_curve 留空就是不传 --thrust-curve，让写者按综合现有曲线解析）。
        for row in rows:
            argv: list[str] = []
            _flag(argv, "analysis", row.get("analysis"))
            # 列名（解析后归一）= flag 名，逐个直译，不改名也不补默认值——缺省由接口
            # 自己的 argparse default 兜（h-mean=100.0 等），编排器不复制一套默认。
            for column in ("park-name", "h-mean", "d-mean", "z0", "h-start",
                           "ibl1", "ibl2", "thrust-curve"):
                _flag(argv, column, row.get(column))
            _flag(argv, "polygon-geojson", _path(row, "polygon-geojson"))
            # 只有这一步吃 MUP 用户工作区：Files.Path 由 MUP 在 local_* 下解析，副本
            # vault（weather/terrain 的输入源）写进去编辑器读不到。值为空就是「不转发」，
            # 由写者按 --data-root 自行推断（多工作区时它 fail-closed 要求人工指定）。
            _flag(argv, "vault-root", mup_vault_root)
            calls.append(argv)

    else:  # pragma: no cover - SHEET_ORDER 约束
        raise BuildError("未知 sheet {}".format(sheet))
    return calls


# --- 编排 --------------------------------------------------------------------

INTERFACE_SCRIPTS = {
    "project": "mup_project_import.py",
    "site": "mup_site_import.py",
    "terrain": "mup_terrain_import.py",
    "roughness": "mup_roughness_import.py",
    "weather": "mup_weather_import.py",
    "turbine": "mup_turbine_import.py",
    "element": "mup_element_import.py",
    "config": "mup_element_import.py",
    "mapping": "mup_mapping_import.py",
    "cfd": "mup_cfd_import.py",
    "synthesis": "mup_synthesis_import.py",
    # 2026-11-10：限功率复用 mup_turbine_import 的 --curtailment-json 分支（原
    # mup_curtailment_import.py 已删除，勿复活）；大风场是独立脚本。
    "curtailment": "mup_turbine_import.py",
    "large-park": "mup_largepark_import.py",
}

# 这些 sheet 的接口 argparse 面**没有 --out-dir**（mup_largepark_import 只收 --data-root /
# --vault-root，计划 SQL / 回滚 SQL 由 --json 负载返回）。编排器不硬塞对方会拒收的 flag（"unrecognized
# arguments" 会让整步 exit 2），这步的 rollback.sql 由 _rollback_artifact 从负载里的
# rollback_sql 原文落盘——逐字转发接口自己的文本，编排器不拼一条 SQL。
NO_OUT_DIR_SHEETS = {"large-park"}

# P0-3：会**写盘**（不止写库）的 sheet。它们的接口都吃 `--file-journal`，编排器按调用
# 传一份 journal 落在 work_dir 里：写盘前由写者记录（新建/覆盖 + 目标 sha256 + 备份），
# 写后校验失败时写者自己按 journal 撤；整条链失败时编排器（run_rollback）按同一份
# journal 撤前面已成功步骤写下的文件——这正是过去「回滚后留下 .tim/.tif/largePark.json
# 孤儿」的缺口。dry-run 不写盘，不传。
FILE_JOURNAL_SHEETS = ("terrain", "weather", "roughness", "large-park")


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


def _no_window_flag() -> int:
    """子进程不弹控制台窗口。

    GUI 启动时（pythonw，无控制台）每个接口调用都会弹一个黑框，一闪就消失；
    全链十几步 + 每步的 sqlcmd/PowerShell 子进程会让用户看到「一直在闪」。
    这只影响窗口可见性，不改子进程行为或输出。
    """
    return getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _stderr_summary(stderr_text: str, limit: int = 400) -> str:
    """子进程裸崩（没有 JSON 出口）时，用 stderr 末尾当失败原因。

    traceback 的最后一行是异常类型与消息，正是排障要的那句；stderr 为空时返回空串。
    """
    lines = [line.strip() for line in str(stderr_text or "").splitlines()
             if line.strip()]
    if not lines:
        return ""
    return lines[-1][-limit:]


# 进程内调度（W1-3）：同一 Python 进程按步调用接口模块的 main(argv)，省掉每步一次
# 解释器启动 + 模块导入。本机实测每个接口脚本冷启动约 0.31–0.34s（13 步 ≈ 4.2s），
# 且 mup_excel_build 启动时已 import 了 8/11 个接口模块，进程内调用直接复用。
# 调度方式由环境变量选择：
#   · "inprocess"（缺省）：进程内执行；CLI/子进程通道保留为兜底（MUP_CHAIN_DISPATCH=subprocess）。
#   · "subprocess"：旧行为（每步一个 python 子进程，硬超时 1800s），排障/隔离用。
# 取舍（必须如实记录）：进程内没有 1800s 的硬 kill——接口自身的 SQL 120/600s、
# PowerShell 300s 等超时仍在，但纯 Python 死循环只能由用户关闭程序。需要这条硬边界
# 时设 MUP_CHAIN_DISPATCH=subprocess。进程内还失去子进程级的内存/崩溃隔离：terrain
# 等大文件解析的 OOM 会直接终止调用进程。
CHAIN_DISPATCH_ENV = "MUP_CHAIN_DISPATCH"
CHAIN_DISPATCH_INPROCESS = "inprocess"
CHAIN_DISPATCH_SUBPROCESS = "subprocess"
CHAIN_DISPATCH_CHOICES = (CHAIN_DISPATCH_INPROCESS, CHAIN_DISPATCH_SUBPROCESS)

# 进程内只允许调用全链映射表里声明过的接口模块（不根据调用参数 import 任意模块）。
_INPROCESS_INTERFACE_MODULES = frozenset(
    Path(name).stem for name in INTERFACE_SCRIPTS.values())

# 接口模块 import 后长期驻留（缓存、子进程句柄）。os.environ 与 sys.stdout 都是
# 进程级状态：同一时刻只允许一个接口在进程内执行，兜住「同一进程并发跑两条链」的误用。
_INPROCESS_INTERFACE_LOCK = threading.RLock()


def _chain_dispatch_mode() -> str:
    """读取 MUP_CHAIN_DISPATCH：空白视为未设置；其他非法值 fail-closed 报错。"""
    raw = os.environ.get(CHAIN_DISPATCH_ENV)
    if raw is None or str(raw).strip() == "":
        return CHAIN_DISPATCH_INPROCESS
    value = str(raw).strip().lower()
    if value not in CHAIN_DISPATCH_CHOICES:
        raise ValueError("{} 只能是 {}（收到 {!r}）".format(
            CHAIN_DISPATCH_ENV, " / ".join(CHAIN_DISPATCH_CHOICES), raw))
    return value


class _ThreadCaptureStream(io.TextIOBase):
    """进程内接口的输出捕获：只收发起调用的线程，其他线程照常写原流。

    contextlib.redirect_stdout 是进程级的。GUI 里还有轮询/UI 线程会 print；把全局
    sys.stdout 直接换成 StringIO 会把它们的输出一起吞掉，甚至混进接口的 --json 出口
    导致解析失败。这里按线程 id 分流：执行接口的线程写 sink，其余线程透传。
    """

    def __init__(self, sink: io.StringIO, passthrough):
        self._sink = sink
        self._passthrough = passthrough
        self._owner_thread = threading.get_ident()

    @property
    def encoding(self):
        return "utf-8"

    @property
    def errors(self):
        return "replace"

    def writable(self) -> bool:
        return True

    def isatty(self) -> bool:
        return False

    def write(self, text):
        if threading.get_ident() == self._owner_thread:
            return self._sink.write(text)
        if self._passthrough is None:
            return len(text)
        return self._passthrough.write(text)

    def flush(self):
        if self._passthrough is not None:
            try:
                self._passthrough.flush()
            except Exception:  # noqa: BLE001 — 透传流已关闭时不得打断接口
                pass


def _interface_payload(exit_code: int, stdout: str, stderr_text: str) -> dict:
    """把接口的 --json 出口折成调用结果（父子进程两条通道共用同一份解析）。

    stdout 里可能有 JSON 之前的告警行；先整体解析，失败再截取首尾花括号之间的对象。
    """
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
    ok = bool(parsed.get("ok")) and exit_code == 0
    message = parsed.get("message") or stdout.strip()[-400:]
    if not str(message or "").strip() and exit_code != 0:
        # 裸崩：没有 JSON 出口时至少把 stderr 最后一行带出来，否则 manifest 里
        # 只剩「接口退出码 1：」，用户无法自诊断（2026-11-25 内网 terrain 实测）。
        message = _stderr_summary(stderr_text)
    return {"exit_code": exit_code, "ok": ok,
            "message": message,
            "code": parsed.get("code", ""),
            "issues": parsed.get("issues") or [],
            "data": parsed.get("data") or {},
            "stderr": stderr_text[-2000:]}


def _invoke_interface_main(module, argv: list[str],
                           extra_env: Optional[dict[str, str]] = None,
                           prog: str = "") -> tuple[int, str, str]:
    """同进程调用 module.main(argv)，返回 (exit_code, stdout, stderr)。

    · stdout/stderr 只捕获本线程（_ThreadCaptureStream），并发线程的输出透传；
    · extra_env 只在本调用期间生效，退出时逐键还原（含原本不存在的键）；
    · sys.argv[0] 临时指向接口脚本：argparse 的 prog/usage 报文与子进程通道同形
      （否则会写成启动器的名字），其余 argv 由 main(argv) 显式接收；
    · SystemExit 按 argparse/CLI 语义折成退出码；普通异常折成 exit_code=1 +
      traceback 进 stderr（与子进程裸崩同口径，报告才不会只剩一句「退出码 1」）；
    · KeyboardInterrupt 不吞：还原环境后继续抛，由 run_chain 的中断收口处理。
    """
    stdout_buffer = io.StringIO()
    stderr_buffer = io.StringIO()
    saved_env = {str(key): os.environ.get(str(key)) for key in (extra_env or {})}
    saved_stdout, saved_stderr = sys.stdout, sys.stderr
    saved_argv = sys.argv
    code: Any = 0
    try:
        for key, value in (extra_env or {}).items():
            os.environ[str(key)] = str(value)
        sys.argv = [prog or str(BASE_DIR / "mup_excel_build.py"), *argv]
        sys.stdout = _ThreadCaptureStream(stdout_buffer, saved_stdout)
        sys.stderr = _ThreadCaptureStream(stderr_buffer, saved_stderr)
        try:
            code = module.main(list(argv))
        except SystemExit as exc:
            raw = exc.code
            if raw is None:
                code = 0
            elif isinstance(raw, int):
                code = int(raw)
            else:
                code = 1
                stderr_buffer.write(str(raw) + "\n")
        except Exception:  # noqa: BLE001 — 接口崩溃折成失败回执，不打断队列收口
            code = 1
            stderr_buffer.write(traceback.format_exc())
    finally:
        sys.stdout, sys.stderr = saved_stdout, saved_stderr
        sys.argv = saved_argv
        for key, old in saved_env.items():
            if old is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = old
    if code is None:
        code = 0
    elif not isinstance(code, int):
        stderr_buffer.write("接口 main 返回了非整数退出码 {!r}\n".format(code))
        code = 1
    return int(code), stdout_buffer.getvalue(), stderr_buffer.getvalue()


def _run_interface_inprocess(script: str, argv: list[str], work_dir: Path,
                             extra_env: Optional[dict[str, str]] = None) -> dict:
    """进程内通道：import 全链映射表里的接口模块并调用 main(argv)。

    cwd 不随调用切换（进程级状态，改了会波及 GUI 其它线程）：接口按相对路径的
    缺省产物会落在调用方 cwd，而不是子进程通道固定的 BASE_DIR。全链的写盘接口
    都显式收 `--out-dir`（large-park 用 `--file-journal`），本链不受影响；直接
    调用 `_run_interface` 的调用方仍默认走 subprocess，不会遇到这个差异。
    """
    module_name = Path(script).stem
    if module_name not in _INPROCESS_INTERFACE_MODULES:
        return {"exit_code": 1, "ok": False,
                "message": "接口 {} 不在进程内调度白名单（INTERFACE_SCRIPTS）".format(
                    module_name),
                "code": "", "issues": [], "data": {}, "stderr": ""}
    work_dir.mkdir(parents=True, exist_ok=True)
    with _INPROCESS_INTERFACE_LOCK:
        base_dir = str(BASE_DIR)
        if base_dir not in sys.path:
            sys.path.insert(0, base_dir)
        try:
            module = importlib.import_module(module_name)
        except (Exception, SystemExit) as exc:  # noqa: BLE001
            return {"exit_code": 1, "ok": False,
                    "message": "接口模块导入失败（进程内调度）: {}: {}".format(
                        type(exc).__name__, exc),
                    "code": "", "issues": [], "data": {}, "stderr": ""}
        exit_code, stdout, stderr_text = _invoke_interface_main(
            module, argv, extra_env, prog=script)
    return _interface_payload(exit_code, stdout, stderr_text)


def _run_interface(script: str, argv: list[str], work_dir: Path,
                   runner: Optional[Callable] = None,
                   extra_env: Optional[dict[str, str]] = None,
                   dispatch: str = CHAIN_DISPATCH_SUBPROCESS) -> dict:
    """调一个接口 CLI（--json 出口），返回 {exit_code, ok, message, issues, stderr}。

    runner 可注入（测试用）；dispatch 决定生产通道：
      · subprocess（缺省，直接调用方的既有契约）：subprocess + sys.executable，
        cwd 固定脚本目录（接口模块按同目录 import 兄弟模块），硬超时 1800s；
      · inprocess：同进程调用接口模块的 main(argv)（run_chain 缺省走这条）。
    """
    if dispatch not in CHAIN_DISPATCH_CHOICES:
        raise ValueError("未知接口调度方式 {!r}（可选 {}）".format(
            dispatch, " / ".join(CHAIN_DISPATCH_CHOICES)))
    command = [sys.executable, str(BASE_DIR / script), *argv]
    if runner is not None:
        return runner(script, command, work_dir)
    if dispatch == CHAIN_DISPATCH_INPROCESS:
        return _run_interface_inprocess(script, argv, work_dir, extra_env)
    work_dir.mkdir(parents=True, exist_ok=True)
    # 子进程必须按 UTF-8 输出：接口的 --json 出口含中文（失败原因、站点名），而
    # Windows 控制台默认码页是 GBK。下面按 UTF-8 解码，两侧口径必须一致。
    # 不能只靠开发机 shell 里已有的 PYTHONUTF8=1 —— GUI 从资源管理器启动时没有它，
    # 实测会拿到 GBK 字节当 UTF-8 解 → 「接口退出码 2: ???：Night」这种乱码。
    child_env = os.environ.copy()
    child_env["PYTHONIOENCODING"] = "utf-8"
    child_env["PYTHONUTF8"] = "1"
    for key, value in (extra_env or {}).items():
        child_env[str(key)] = str(value)
    completed = subprocess.run(
        command, capture_output=True, cwd=str(BASE_DIR), timeout=1800, check=False,
        env=child_env, creationflags=_no_window_flag())
    stdout = completed.stdout.decode("utf-8", errors="replace")
    stderr_text = completed.stderr.decode("utf-8", errors="replace")
    return _interface_payload(completed.returncode, stdout, stderr_text)


def _verify_entry_payload(result: dict) -> dict:
    """把接口的写后校验证据收进 manifest 的调用条目。

    成功时保留 verify 明细；失败时保留 checks（逐项期望/实际）。链路与界面只显示
    message，完整证据必须落盘，否则“校验未通过”无法复核。
    """
    data = result.get("data") or {}
    payload = {}
    if isinstance(data.get("verify"), dict):
        payload["verify"] = data["verify"]
    if not result.get("ok") and data.get("checks"):
        payload["verify_checks"] = data["checks"]
    return payload


def _writer_call_warnings(data: dict) -> list:
    """写者 data 里「成功路径上也该让用户看见」的提示。

    来源：
      · weather 的 mast-txt 转换报告：自动按 GB18030 识别、XML SelectedEncoding
        与文件实际编码不符等；
      · 写者 data.warnings：成功路径上的降级/继承提示（如综合 TI/TISD 缺失时
        自动取消 UseTurbulence、克隆源 NULL 按默认值写入）；
      · 写者的 notes / plan.notes：大风场「选中的推力曲线不是密度曲线，GUI 会显示
        为空但计算仍用它」、CFD「--on-existing skip 沿用了哪几个风向」这类不改变
        成败、丢了用户就不知道的库内事实。
    """
    if not isinstance(data, dict):
        return []
    out: list = []
    seen = set()

    def _add(items):
        for item in items or []:
            text = str(item).strip()
            if text and text not in seen:
                seen.add(text)
                out.append(text)

    conv = data.get("mast_txt_conversion")
    if isinstance(conv, dict):
        _add(conv.get("warnings"))
    raw_warnings = data.get("warnings")
    if isinstance(raw_warnings, list):
        for item in raw_warnings:
            if isinstance(item, dict):
                _add([item.get("message") or ""])
            else:
                _add([item])
    if isinstance(data.get("notes"), list):
        _add(data["notes"])
    plan = data.get("plan")
    if isinstance(plan, dict) and isinstance(plan.get("notes"), list):
        _add(plan["notes"])
    return out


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


# 探针作用域是「综合」而不是「站点」的 sheet（2026-11-10）：这两个接口按综合名写库
# （WRAAnalysis 挂在 Case 下），行上没有 site 列，写后探针按行上的 analysis 逐个问。
# 判据不写在 sheet→探针的映射表里也不许猜：探针自己在 PROBES 里声明 params_required
# （scope="params"），这里只是把行上的 analysis 喂给它。
ANALYSIS_SCOPED_SHEETS = ("curtailment", "large-park")


def _terrain_row_probe(row: dict) -> Optional[str]:
    """terrain 行按**声明的来源**决定「写后该在库里看到什么」（P1 #3）。

    这是 terrain 独有的分模式判据，理由在两条写者通路上：

    · `--mount-stream` / `--mount-geodata` 只写站点挂载三行（EnvironmentData +
      DataSource + Case_EnvironmentDatas）；geodata 即使指向已登记文件也不写
      dbo.GeoData / dbo.Files（见 mup_terrain_import.StreamMountSpec）→ 断言
      `terrain_mounted`；
    · `--tif` 一定写全局库两行（Files + GeoData），带 `--site`/`--mount-site` 时
      追加挂载行 → 断言 `terrain_geodata_rows`（挂载行是附加产物，不是该模式的
      成功判据：不带 site 的全局库导入本来就没有挂载行）；
    · 只声明分幅的行本轮不产出调用（build_argv 直接 continue），没有写后断言可做
      → 返回 None，不跑探针（否则等于用一个必然 missing 的探针把延期判成失败）。
    """
    if row.get("mount-stream") or row.get("geodata"):
        return "terrain_mounted"
    if row.get("tif"):
        return "terrain_geodata_rows"
    return None


def _probe_targets(output_probe: str, sheet: str, rows: list[dict],
                   default_site: Optional[str]
                   ) -> list[tuple[str, Optional[str], Optional[dict]]]:
    """写后探针的 (探针名, 站点, params) 目标清单。

    · 综合作用域 sheet（curtailment / large-park）→ 每座综合一条 (None, {"analysis": 名})，
      序=首次出现序（与调用序同构，报告读起来按行序）；
    · terrain → 逐行按来源分模式取探针名（`_terrain_row_probe`）：mount-stream 与 tif
      两种模式在库里留下的对象不同，用同一个探针名必然把其中一种模式判成假失败；
    · 其余 → 沿用 G1 的站点口径（_probe_sites），探针名就是板块声明的 outputProbe。

    同一 (探针, 站点, params) 只留一条：多行指向同一站点时重复跑同一 SQL 只会
    把同一计数在报告里写两遍。
    """
    targets: list[tuple[str, Optional[str], Optional[dict]]] = []
    if sheet in ANALYSIS_SCOPED_SHEETS:
        names = list(dict.fromkeys(str(row.get("analysis") or "").strip()
                                   for row in rows if row.get("analysis")))
        targets = [(output_probe, None, {"analysis": name}) for name in names]
    elif sheet == "terrain":
        for row in rows:
            probe = _terrain_row_probe(row)
            if probe is None:
                continue
            for site in _probe_sites(probe, sheet, [row], default_site):
                targets.append((probe, site, None))
    else:
        targets = [(output_probe, site, None)
                   for site in _probe_sites(output_probe, sheet, rows, default_site)]
    seen: set[tuple] = set()
    unique: list[tuple[str, Optional[str], Optional[dict]]] = []
    for probe, site, params in targets:
        key = (probe, site, tuple(sorted((params or {}).items())))
        if key in seen:
            continue
        seen.add(key)
        unique.append((probe, site, params))
    return unique


def _probe_label(site: Optional[str], params: Optional[dict]) -> str:
    """探针命中项在报告里的作用域标签（综合作用域报综合名，站点作用域报站点名）。"""
    if params and params.get("analysis"):
        return "综合:{}".format(params["analysis"])
    return str(site)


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
                                  default_site: Optional[str],
                                  query_many: Optional[Callable] = None
                                  ) -> tuple[list[dict], list[dict]]:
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
                                                    reader, titles=titles,
                                                    query_many=query_many)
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


def _seed_pcm_gaps(tables: dict,
                   default_site: Optional[str]) -> list[tuple[str, str]]:
    """零综合 seed 行为什么凑不齐 PCM 键源：[(站点, 可读原因)]。

    编排器只搬事实：把 element 行缺什么直接写进 blocking 文案，操作员才能按
    元素名补高程/换地形，而不是只看到「同 Case 既有综合卡查不到」。
    """
    created_sites = {str(row.get("name") or "").strip()
                     for row in tables.get("site") or [] if row.get("name")}
    element_rows = tables.get("element") or []
    gaps: list[tuple[str, str]] = []
    for row in tables.get("synthesis") or []:
        if synthesis_effective_channel(row)[0] != "seed":
            continue
        site = str(row.get("site") or default_site or "").strip()
        if not site:
            gaps.append(("（未声明站点）",
                         "综合行没有 site，工作簿也没有唯一站点可兜底"))
            continue
        if site not in created_sites:
            gaps.append((site, "不在本次工作簿的 site 行（无法确认是新建站）"))
            continue
        site_elements = [r for r in element_rows
                         if str(r.get("site") or default_site or "").strip() == site]
        mast_turbines = [r for r in site_elements
                         if r.get("kind") in ("mast", "turbine")]
        if not mast_turbines:
            gaps.append((site, "没有 mast/turbine element 行"))
            continue
        bad: list[str] = []
        for element in mast_turbines:
            reasons = []
            if not bool(element.get("pcm")):
                reasons.append("pcm 未开")
            if element.get("ground-elevation") is None:
                reasons.append("缺地面高程")
            if reasons:
                bad.append("{}（{}）".format(
                    element.get("label") or "未命名", "、".join(reasons)))
        if bad:
            gaps.append((site, "element 未全部具备地面高程+pcm："
                         + "、".join(bad)))
    return gaps


def _terrain_sampling_hint(tables: dict) -> str:
    """零综合 seed 缺高程时，说明为什么生成器没采样到地面高程。

    地形行只有 geodata（资料库条目）时，生成器离线读不到像元——这不是用户漏填
    CFT 高程，而是选定的地形源没有本地文件；必须说清楚，否则会一直被引去改 CFT。
    """
    rows = tables.get("terrain") or []
    if not rows:
        return "本次工作簿没有地形行，生成器没有地面高程采样来源"
    if all(not str(row.get("tif") or "").strip() for row in rows):
        return ("本次地形全部来自资料库条目（geodata）；[文件] 条目构建时会经确认后"
                "只读取回 tif 采样（失败摘要会列出「资料库地形取回诊断 / 地面高程"
                "采样诊断」），[在线] OGC 流没有可下载文件。仍缺高程时，请提供一份"
                "覆盖全部机位的本地 DEM 仅用于采样（不改变挂载计划）")
    return ""


def _seed_gap_detail(tables: dict, gaps: list[tuple[str, str]],
                     fallback: str = "") -> str:
    # 标准版式有 -m1 与 -Mapping 两个 seed 行，元素缺口按站点算出来完全一样；
    # 逐进去重，避免同一个站点的长清单在阻断文案里重复两遍。
    seen: set[tuple[str, str]] = set()
    unique: list[tuple[str, str]] = []
    for site, reason in gaps:
        key = (site, reason)
        if key in seen:
            continue
        seen.add(key)
        unique.append((site, reason))
    detail = "；".join("站点「{}」{}".format(site, reason)
                      for site, reason in unique) or fallback
    hint = _terrain_sampling_hint(tables)
    return "{}。{}".format(detail, hint) if hint else detail


def _annotate_seed_blocking(blocking: list[dict], detail: str) -> list[dict]:
    """给 synthesis_seed_rows blocking 补上「为什么不能走 PCM 首种子」的边界。"""
    annotated: list[dict] = []
    for item in blocking:
        if (str(item.get("probe") or "") == "synthesis_seed_rows"
                and str(item.get("section") or "") == "comprehensive"):
            clone = dict(item)
            clone["message"] = (
                "{}。零综合首种子无法从零建卡：{}。请确认资料库 [文件] 地形已允许"
                "只读取回（见失败摘要「地形取回 / 高程采样诊断」），或提供覆盖全部机位的本地 DEM "
                "仅用于采样（不改变挂载计划），或补齐 CFT信息.txt 的测风塔高程后"
                "重新生成工作簿；也可以勾选「跳过综合分析」先完成其余环节".format(
                    str(item.get("message") or "").rstrip("。"), detail))
            annotated.append(clone)
        else:
            annotated.append(item)
    return annotated


def _downgrade_seed_pcm_blocking(tables: dict, blocking: list[dict],
                                 advisories: list[dict],
                                 default_site: Optional[str] = None,
                                 probe_site: Optional[str] = None
                                 ) -> tuple[list[dict], list[dict]]:
    """将「声明了 PCM 键源的零综合 seed 新站」的 synthesis_seed_rows blocking 降级为提示。

    有界规则（三条件缺一不可，否则保持原 blocking fail-closed）：
      1. synthesis 行 seed=true；
      2. 该 synthesis 行的 site/case 是本次工作簿 element 行覆盖的新站（created sites）；
      3. 该站全部 mast/turbine 元素行都声明 pcm=true 且有 ground-elevation（且至少有 1 个元素）。
    站点边界约束（P1-4）：
      若提供了 probe_site（或回退 default_site），非本链 seed+PCM 站点直接返回原 blocking。
    降不了级时把「缺什么」写进 blocking 文案（元素名 + 缺高程/未开 pcm）。
    """
    if not blocking:
        return blocking, advisories

    created_sites = {str(row.get("name") or "").strip()
                     for row in tables.get("site") or [] if row.get("name")}
    element_rows = tables.get("element") or []

    seed_pcm_sites: set[str] = set()
    for row in tables.get("synthesis") or []:
        if synthesis_effective_channel(row)[0] != "seed":
            continue
        site = str(row.get("site") or default_site or "").strip()
        if not site or site not in created_sites:
            continue
        site_elements = [r for r in element_rows
                         if str(r.get("site") or default_site or "").strip() == site]
        mast_turbines = [r for r in site_elements if r.get("kind") in ("mast", "turbine")]
        if not mast_turbines:
            continue
        all_pcm = all(bool(r.get("pcm")) and r.get("ground-elevation") is not None
                      for r in mast_turbines)
        if all_pcm:
            seed_pcm_sites.add(site)

    if not seed_pcm_sites:
        gaps = _seed_pcm_gaps(tables, default_site)
        if gaps:
            return _annotate_seed_blocking(
                blocking, _seed_gap_detail(tables, gaps)), advisories
        return blocking, advisories

    target_site = str(probe_site or default_site or "").strip()
    if not target_site:
        return _annotate_seed_blocking(
            blocking,
            "工作簿有多个站点，无法确定零综合目标站点；请在综合行显式填写 site"), advisories
    if target_site not in seed_pcm_sites:
        detail = _seed_gap_detail(
            tables, _seed_pcm_gaps(tables, default_site),
            fallback="站点「{}」未满足 PCM 键源".format(target_site))
        return _annotate_seed_blocking(blocking, detail), advisories

    kept: list[dict] = []
    extra: list[dict] = list(advisories)
    for item in blocking:
        probe = str(item.get("probe") or "")
        section = str(item.get("section") or "")
        if probe == "synthesis_seed_rows" and section == "comprehensive":
            extra.append({
                "section": section,
                "kind": "seed_pcm_downgrade",
                "probe": probe,
                "site": target_site,
                "message": (
                    "零综合 seed 将走 PCM 键源（本工作簿新站「{}」已声明 element pcm=true 与地面高程），"
                    "synthesis_seed_rows 由 blocking 降级为提示，由写者最终 fail-closed"
                    .format(target_site)
                ),
            })
        else:
            kept.append(item)
    return kept, extra


def _file_stamp(path: Path) -> Optional[tuple[int, int]]:
    """文件的 (mtime_ns, size)；不存在/不可读 → None。

    用于区分「这一次调用写的 rollback.sql」和「上一次运行留在同一目录里的」。
    比 mtime 与墙钟阈值比较可靠：文件系统时间戳的精度可能比 `time.time()` 粗，
    实测同一调用内写入的文件也可能比调用开始时刻再早零点几毫秒。
    """
    try:
        st = path.stat()
    except OSError:
        return None
    return (st.st_mtime_ns, st.st_size)


def _write_text_atomic(target: Path, text: str) -> None:
    """同目录临时文件 + fsync + os.replace：Ctrl-C 不会留下截断的 rollback.sql。

    截断文件比「没有文件」更危险：非空残片会被当作可执行 SQL 跑一半，空文件则被
    当成 empty 继续回滚，都会少撤一段且不报错。
    """
    target = Path(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=target.name + ".", suffix=".tmp",
                                    dir=str(target.parent))
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, target)
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


def _rollback_artifact(result: dict, work_dir: Path,
                       previous_rollback: Optional[tuple[int, int]] = None
                       ) -> tuple[Optional[str], Optional[dict]]:
    """一次接口调用留下了什么回滚产物（G3：manifest 必须把每步路径记全）。

    接口负载里 `data.rollback` 的形状本来就不统一，这里一次收口：
      · 负载自带 `data.plan.rollback_sql` 原文（large-park：该接口没有 --out-dir
        形参）→ **最先**处理：原文逐字落成 work_dir/rollback.sql 并返回。必须先于
        文件面候选，否则同一 out_dir 复跑时会命中上一次留下的旧 rollback.sql，
        manifest 就记到了过期撤销面（实测：第二份 payload 是 `-- second`，落盘仍
        是 `-- first`）；
      · 字符串路径（terrain/weather/element/mapping/cfd/synthesis 成功态）→ 直接用；
      · dict（写后校验失败、接口自己已经执行过 rollback）→ 记 auto_rollback，
        路径另从 out_dir/rollback.sql 取；
      · 缺失（project/site 两个接口的成功负载只报 out_dir）→ 按接口约定
        「rollback.sql 就落在 --out-dir 里」兜底推导，再退一步用编排器自己给的
        work_dir；
      · 文件面候选按 `previous_rollback` 过滤：out_dir/work_dir 会在同 stem 的两次运行
        之间复用。调用方在调用**前**用 `_file_stamp` 取一次 work_dir/rollback.sql 的
        (mtime_ns, size)，调用后若文件戳一字未变，就说明它是上一次运行留下的，
        不是这次调用的产物（`None` = 调用前文件不存在 → 现在的文件必然是新的）。
        全都没有 → 返回 None，调用方把这一步如实记进 rollback_gaps，不静默。
    """
    data = result.get("data") or {}
    auto: Optional[dict] = None
    raw = data.get("rollback")
    if isinstance(raw, dict):
        auto = raw
    # P2-1：weather/terrain/large-park 的写后失败负载把回滚结果放在
    # `data.db_rollback`（兼容字段 `data.auto_rollback`），不是 `data.rollback`。
    # 以前只认后者，payload 被丢成一句 message——这里原样保留给 manifest。
    if auto is None and isinstance(data.get("auto_rollback"), dict):
        auto = data["auto_rollback"]
    if auto is None and isinstance(data.get("db_rollback"), dict):
        auto = data["db_rollback"]

    plan = data.get("plan")
    text = plan.get("rollback_sql") if isinstance(plan, dict) else None
    if isinstance(text, str) and text.strip():
        target = Path(work_dir) / "rollback.sql"
        try:
            # 无条件覆盖（原子替换）：这个目录只保留**这次**调用的撤销面。
            _write_text_atomic(target, text)
        except OSError:  # pragma: no cover - 落盘失败：调用方照旧记 gap，不静默成功
            return None, auto
        return str(target), auto

    work_rollback = Path(work_dir) / "rollback.sql"
    candidates: list[Path] = []
    if isinstance(raw, str) and raw.strip():
        candidates.append(Path(raw.strip()))
    if data.get("out_dir"):
        candidates.append(Path(str(data["out_dir"])) / "rollback.sql")
    candidates.append(work_rollback)
    for candidate in candidates:
        try:
            if not candidate.is_file():
                continue
            # 「调用前就存在且一字未变」= 上一次运行的产物，不算这次调用的撤销面。
            # 只对编排器自己的 work_dir 面做这个判断：raw 路径是接口本次返回的。
            if (candidate == work_rollback and previous_rollback is not None
                    and _file_stamp(candidate) == previous_rollback):
                continue
            return str(candidate), auto
        except OSError:  # pragma: no cover - 路径非法/网络盘抖动，如实当成没找到
            continue
    return None, auto


# --- export_result 数据层执行分支（2026-11-08 接入） ---------------------------------
# 为什么不走 _run_interface：mup_offline_export.py 没有编排器约定的 --json ok 负载，
# 也没有接口脚本的 rollback.sql 面（导出只读 Vault/LocalDB、零库写）；该模块本轮只读
# 不改，故在编排层开专用分支，执行通道经 case_resolver / export_runner 注入（测试替身
# 同款接口，与 runner/query_rows 的注入习惯一致）。

def _target_db_case_resolver(db: str, reader: Callable):
    """生产解析通道：站点名/GUID → Vault CaseGUID，身份查询走**本链的目标库**。

    2026-12-02（内网）：全链把站点/Case 写进 ``--db`` 指定的库（内网是生产
    ``MUPDB``），导出步却按 ``mup_sql`` 的 LocalDB 环境变量解析身份，于是报
    「no LocalDB case matched <站点名>」——库里明明有。身份解析必须与本链写库同源：
    这里复用编排器已注入的只读 ``reader(db, sql)``。

    默认不启用「Vault 唯一 Case」兜底（fail-closed：多项目时绝不悄悄导错对象）；
    解析不到时把 note 带回给用户，并提示在 case 列直接给 CaseGUID。查询只 SELECT。
    """
    import mup_offline_export

    def _resolve(case_token: str,
                 vault_root: Optional[str]) -> tuple[str, str]:
        # 共享 diagnostics：身份链（mup_case_identity）分支不会把 diagnostics 往下传，
        # 查询失败原因只有落在这个字典里才拿得回来；否则「连不上库」会被报成
        # 「库里没有这个 Case」，把排查方向带偏。
        diagnostics: dict = {}
        query = mup_offline_export.db_reader_case_query(
            db, reader, diagnostics=diagnostics)
        resolved, note = mup_offline_export.resolve_case_prefix(
            case_token, vault_root, db_query_fn=query)
        if not resolved and diagnostics.get("db_error"):
            note = "{}（查询失败：{}）".format(note, diagnostics["db_error"])
        return resolved, note

    return _resolve


def _production_vault_root() -> Optional[Path]:
    """生产 vault 根（只读解析，与 mup_weather_import._prod_vault_root 同一口径）。

    仅供 export 通道「--vault-root 不得指向生产 vault」守卫做路径比对，不做任何写
    动作。解析口径归 mup_paths.production_vault_root()：按「有项目产物」识别并排除
    当前在用 vault，**不**按 mtime 取最新（换库首次登录会新建空 local_*，比生产 vault
    还新；按 mtime 会挑中它，守卫就永远不触发）。

    返回 None **只表示「认不出」**，不等于「没有生产 vault」。旧注释把两者当同一件事，
    于是守卫写成 `same = bool(prod_root) and ...`：认不出就静默放行（fail-open），
    客户端正指着生产 vault、本机只有这一个有产物的 vault 时，这条只读通道照样读生产源。
    判定统一走 mup_paths.copy_vault_verdict()（三态），认不出即 UNKNOWN 由调用方拒。
    """
    try:
        import mup_paths  # 复用唯一解析器，不缓存
        base = mup_paths.production_vault_root()
        return Path(base) if base else None
    except Exception:  # noqa: BLE001 — 解析失败按「认不出」处理（调用方 fail-closed）
        return None


def _default_fetch_runner(job: dict, fetch_dir: Path) -> dict:
    """服务器结果执行通道：dry-run 只读元数据；apply 走宿主 fetch + 大小/MD5 复核。

    返回 ``mup_result_fetch`` 同形状的 receipt 摘要（ok/exitCode/reason/
    files/warnings），apply 时另落 ``fetch_receipt.json`` 供审阅。FTP 地址与
    凭据只从连接配置的环境变量读（``MUP_SEND_VAULT_URI`` 等），不进工作簿。
    """
    import mup_result_fetch as mrf

    query = job.get("reader") or mrf._default_query
    db = job.get("db") or ""
    try:
        wra = mrf.resolve_wra(query, db, job["case"], int(job["synthesis"]))
    except Exception as exc:  # noqa: BLE001 — 只读查询失败 = 本步失败
        return {"ok": False, "exitCode": 2, "reason": "config_error",
                "warnings": ["服务器结果身份解析失败：{}".format(exc)], "files": []}
    if not wra:
        return {"ok": False, "exitCode": 2, "reason": "config_error",
                "warnings": ["case={!r} synthesis={} 在库里找不到 WRAAnalysis"
                             "（综合未发送/未落库，或库不对）".format(
                                 job["case"], job["synthesis"])],
                "files": []}

    if job.get("dry_run"):
        try:
            files = mrf.list_result_files(query, db, wra)
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "exitCode": 2, "reason": "config_error",
                    "warnings": ["服务器结果元数据查询失败：{}".format(exc)],
                    "files": []}
        wrps = [item for item in files
                if item.display_name.lower().endswith(".wrp")
                or item.remote_path.lower().endswith(".wrp")]
        if not wrps:
            return {"ok": False, "exitCode": 2, "reason": "config_error",
                    "warnings": ["WRAAnalysisResultFiles 里没有 .wrp：确认综合计算已完成"
                                 "（WROutputs.ExecutionStatus=2）或换 synthesis"],
                    "files": []}
        dead = [item for item in wrps if item.remote_status != 0]
        if dead:
            return {"ok": False, "exitCode": 2, "reason": "config_error",
                    "warnings": ["以下 .wrp 的 vault RemoteStatus 不是 Alive(0)：{}"
                                 .format("、".join("{}={}".format(
                                     item.display_name or item.file_id,
                                     item.remote_status) for item in dead))],
                    "files": [item.to_dict() for item in wrps]}
        return {"ok": True, "exitCode": 0, "reason": "ready", "wra": wra,
                "files": [item.to_dict() for item in wrps], "warnings": [],
                "dryRun": True}

    receipt = mrf.fetch_results(
        wra, db=db, out_dir=str(fetch_dir), wrp_only=True, overwrite=True,
        query=query)
    # 2026-12-10（W67-B 复核 P1-1）：Surfer/云图需要 .wrm，但主 fetch 固定
    # wrp_only=True；这里按行开关补一次定向下载，失败只记告警、不阻断五件套。
    if receipt.get("ok") and (job.get("include_surfer") or job.get("include_cloudmap")):
        try:
            wrm_receipt = mrf.fetch_results(
                wra, db=db, out_dir=str(fetch_dir), wrm_only=True, overwrite=True,
                query=query)
        except Exception as exc:  # noqa: BLE001 —— 可选产物，降级记账
            receipt.setdefault("warnings", []).append(
                "Surfer/云图所需 .wrm 下载异常，已降级跳过：{}".format(exc))
        else:
            known = {str(item.get("localPath") or "")
                     for item in receipt.get("files") or []}
            for item in wrm_receipt.get("files") or []:
                path = str(item.get("localPath") or "")
                if path and path not in known:
                    receipt.setdefault("files", []).append(item)
            receipt.setdefault("warnings", []).extend(
                wrm_receipt.get("warnings") or [])
            receipt["wrmFetch"] = {
                "ok": bool(wrm_receipt.get("ok")),
                "reason": wrm_receipt.get("reason") or "",
                "files": [item.get("displayName") or item.get("localPath")
                          for item in wrm_receipt.get("files") or []],
            }
    try:
        Path(fetch_dir).mkdir(parents=True, exist_ok=True)
        receipt_path = Path(fetch_dir) / "fetch_receipt.json"
        receipt_path.write_text(
            json.dumps(receipt, ensure_ascii=False, indent=2), encoding="utf-8")
        receipt["receiptPath"] = str(receipt_path)
    except OSError as exc:
        receipt.setdefault("warnings", []).append(
            "fetch receipt 落盘失败：{}".format(exc))
    return receipt


def _fetch_entry_summary(fetch: dict) -> dict:
    """fetch receipt → manifest 可序列化摘要（保留逐文件证据，路径/尺寸/哈希态）。"""
    files = []
    for record in fetch.get("files") or []:
        files.append({key: record.get(key) for key in
                      ("fileId", "displayName", "remoteStatus", "expectedSize",
                       "localPath", "localSize", "sizeStatus", "hashStatus",
                       "status", "error")})
    return {
        "ok": bool(fetch.get("ok")),
        "dryRun": bool(fetch.get("dryRun")),
        "reason": fetch.get("reason"),
        "wra": fetch.get("wra") or "",
        "receiptPath": fetch.get("receiptPath"),
        "files": files,
        "warnings": list(fetch.get("warnings") or []),
    }


def _pick_fetched_wrp(receipt: dict, synthesis: int) -> Path:
    """从 fetch receipt 的唯一 .wrp 里挑本次 synthesis 的那份（多份=拒绝）。"""
    candidates = []
    for record in receipt.get("files") or []:
        path = str(record.get("localPath") or "")
        if record.get("status") == "ok" and path.lower().endswith(".wrp"):
            candidates.append(Path(path))
    if len(candidates) > 1:
        suffix = "_synthesis_{}.wrp".format(int(synthesis)).lower()
        candidates = [path for path in candidates
                      if path.name.lower().endswith(suffix)]
    if len(candidates) == 1:
        return candidates[0]
    if not candidates:
        raise ValueError(
            "下载成功但没有 .wrp 可解析（结果文件只有 .wri？确认综合结果已回写）")
    raise ValueError(
        "下载到多份 .wrp，无法按 synthesis={} 唯一选择：{}".format(
            synthesis, "、".join(path.name for path in candidates)))


def _pick_fetched_wrm(receipt: dict, synthesis: int) -> tuple[Optional[Path], str]:
    """从 fetch receipt 挑本次 synthesis 的 .wrm（复核 P1-2：校验综合号）。

    返回 ``(path, note)``；拿不到时 path=None，note 说明原因（由调用方记告警，
    不阻断五件套）。文件末尾的综合号与请求不一致时拒绝——不允许把 S3 的
    .wrm 导出成 S4 的文件名。
    """
    candidates = []
    for record in receipt.get("files") or []:
        path = str(record.get("localPath") or "")
        if record.get("status") == "ok" and path.lower().endswith(".wrm"):
            candidates.append(Path(path))
    if not candidates:
        return None, "server fetch 未下载到 .wrm（确认该综合结果包含 .wrm 文件）"

    def _declared(path: Path) -> Optional[int]:
        suffix = path.stem.rsplit("_", 1)[-1]
        return int(suffix) if suffix.isdigit() else None

    matched = [path for path in candidates
               if _declared(path) in (None, int(synthesis))]
    if len(matched) == 1:
        return matched[0], ""
    if not matched:
        return None, "fetch 到的 .wrm 综合号与请求的 synthesis={} 不一致：{}".format(
            synthesis, "、".join(path.name for path in candidates))
    return None, "fetch 到多份 synthesis={} 的 .wrm，无法唯一选择：{}".format(
        synthesis, "、".join(path.name for path in matched))


def _dry_run_export_check(job: dict, fetch: Optional[dict] = None) -> dict:
    """dry-run 的可导出性判据：.wrp 在场 + 命名/覆盖无冲突。只读，不落盘、不建目录。

    ``server_result`` 行的 .wrp 在服务器 vault：``fetch`` 是
    ``_default_fetch_runner`` 的只读元数据结果，此时不再探本地 vault。
    """
    import mup_offline_export

    def _selected_names(synthesis):
        names = mup_offline_export.build_output_names(job["name"], int(synthesis))
        roles = mup_offline_export.output_roles_for_products(
            job.get("products"), synthesis) + ["manifest"]
        return {role: names[role] for role in roles}

    production_kind = job.get("production_kind") or "with_wake"
    if production_kind not in expander.PRODUCTION_KINDS:
        return {"ok": False, "exit_code": 2, "code": "export",
                "message": "production_kind={!r} 非法：必须是 {} 之一"
                           .format(production_kind, sorted(expander.PRODUCTION_KINDS))}

    if job.get("server_result"):
        names = _selected_names(int(job["synthesis"]))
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
        examples = "、".join(
            (item.get("displayName") or item.get("fileId") or "?")
            for item in (fetch or {}).get("files") or [])
        return {"ok": True, "exit_code": 0, "code": "export",
                "message": "dry-run：服务器结果元数据可下载（{} 个 .wrp：{}；未下载，"
                           "也未真正验证 FTP 通道——宿主 550 一类问题只会在 apply "
                           "暴露，失败时会自动改走 Python FTP 直连）；命名/覆盖无冲突"
                           .format(len((fetch or {}).get("files") or []), examples),
                "warnings": list((fetch or {}).get("warnings") or [])}

    try:
        wrp_path = expander.discover_wrp(
            case=job["case"], synthesis=int(job["synthesis"]),
            vault=job.get("vault_root"))
    except Exception as exc:  # noqa: BLE001 — MatrixExpandError 等统一回不明成功
        return {"ok": False, "exit_code": 2, "code": "export",
                "message": "可导出性检查失败：{}".format(exc)}
    names = _selected_names(int(job["synthesis"]))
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

    fetch = job.get("fetch")
    wrp_path = None
    if job.get("server_result"):
        # 下载/预检由编排步（_run_export_result_step）先走 fetch 通道并挂到
        # job["fetch"]；执行通道只消费结果。缺结果 = 内部接线错误，fail-closed。
        if not fetch:
            return {"ok": False, "exit_code": 2, "code": "export",
                    "message": "server-result 行缺少 fetch 结果（编排步未执行下载通道）"}
        if not fetch.get("ok"):
            detail = "；".join(str(item) for item in
                              (fetch.get("warnings") or [])[:3])
            return {"ok": False, "exit_code": 2, "code": "export",
                    "message": "服务器结果{}：{}".format(
                        "预检未通过" if job.get("dry_run") else "下载/复核失败",
                        detail or fetch.get("reason") or fetch.get("exitCode")),
                    "warnings": list(fetch.get("warnings") or [])}
        if not job.get("dry_run"):
            try:
                wrp_path = _pick_fetched_wrp(fetch, int(job["synthesis"]))
            except ValueError as exc:
                return {"ok": False, "exit_code": 2, "code": "export",
                        "message": str(exc)}

    if job.get("dry_run"):
        return _dry_run_export_check(job, fetch=fetch)

    surfer_wrm_path = job.get("surfer_wrm_path")
    surfer_wrm_note = ""
    if not surfer_wrm_path and fetch:
        # 复核 P1-2：按 synthesis 收窄并校验文件名末尾综合号，不再“取第一个”。
        picked, surfer_wrm_note = _pick_fetched_wrm(fetch, int(job["synthesis"]))
        if picked:
            surfer_wrm_path = str(picked)
    include_surfer = bool(job.get("include_surfer") or surfer_wrm_path)
    include_cloudmap = bool(job.get("include_cloudmap") or surfer_wrm_path)
    cloudmap_project_dir = job.get("project_dir")
    if not cloudmap_project_dir and job.get("output_dir"):
        out_parent = Path(job["output_dir"]).parent
        if (out_parent / "project.params.json").is_file() or (out_parent / "03-WT输入").is_dir():
            cloudmap_project_dir = str(out_parent)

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
        export_kwargs = dict(
            # 服务器结果行：wrp 已由宿主 fetch 落到 _server_fetch；本地行交给
            # export_case 按 case/vault 自行发现（wrp_path=None）。
            wrp_path=wrp_path,
            case=job["case"], synthesis=int(job["synthesis"]),
            name=job["name"], context=context,
            production_kind=job.get("production_kind") or "with_wake",
            # 2026-11-14：Excel 的 sent-at 列透传到 freshness 门（None=不评估）。
            sent_at=job.get("sent_at"),
            overwrite=bool(job.get("overwrite")), vault=job.get("vault_root"),
            include_excel="excel" in (job.get("products") or
                                      mup_offline_export.default_products_for_synthesis(
                                          job.get("synthesis") or 0)),
            include_iec="iec" in (job.get("products") or
                                  mup_offline_export.default_products_for_synthesis(
                                      job.get("synthesis") or 0)),
            include_frequency="frequency" in (job.get("products") or
                                              mup_offline_export.default_products_for_synthesis(
                                                  job.get("synthesis") or 0)),
            include_turbulence="turbulence" in (job.get("products") or
                                                mup_offline_export.default_products_for_synthesis(
                                                    job.get("synthesis") or 0)),
            include_production="production" in (job.get("products") or []),
            # P0-4：五件套+manifest 每次写盘前记进 journal（编排器派生的路径）；
            # 失败时由 run_chain 的自动回滚按段撤销，不再只靠局部 sweep。
            file_journal=job.get("file_journal"),
            journal_root=job.get("journal_root") or job["output_dir"],
        )
        if include_surfer or include_cloudmap or surfer_wrm_path:
            export_kwargs.update(
                surfer_wrm_path=surfer_wrm_path,
                include_surfer=include_surfer,
                include_cloudmap=include_cloudmap,
                cloudmap_project_dir=cloudmap_project_dir,
            )
        result = mup_offline_export.export_case(
            job["output_dir"],
            **export_kwargs,
        )
    except Exception as exc:  # noqa: BLE001 — OfflineExportError/MatrixExpandError/ExportError/OSError 一律不明成功
        return {"ok": False, "exit_code": 2, "code": "export", "message": str(exc)}
    warnings = list(result.warnings)
    if surfer_wrm_note:
        warnings.append("Surfer/云图未生成：{}".format(surfer_wrm_note))
    # 产物选择收窄时（例如从五件套改成只导 Excel），旧选择写下的文件仍留在输出
    # 目录里。导出步不删未选产物（删是用户的决定），但必须在报告里说清楚：它们
    # 不是本次结果，别被当成这一轮的交付物。
    try:
        all_names = mup_offline_export.build_output_names(
            job["name"], int(job["synthesis"]))
        produced = set(getattr(result, "files", {}) or {})
        stale = {
            role: str(Path(job["output_dir"]) / all_names[role])
            for role in ("frequency", "turbulence", "production", "synthesis", "iec")
            if role not in produced
            and (Path(job["output_dir"]) / all_names[role]).is_file()
        }
    except Exception:  # noqa: BLE001 —— 提示面不因命名/路径异常阻断导出
        stale = {}
    if stale:
        warnings.append(
            "输出目录里还有本次未选择的旧产物：{}。它们是上一次导出的文件，不是"
            "本次结果；导出步不会删除未选产物，保留或清理请人工决定。".format(
                "、".join(stale.values())))
    # 实际交付的产物清单：导出通道可能按数据面事实跳过某件（例如综合没算 IEC 时的
    # iec）。回执、消息与写后探针都按实际落盘核，不按请求清单核，避免「跳过了却报缺」。
    actual_products = mup_offline_export.products_for_output_roles(
        [role for role in result.files if role != "manifest"])
    message = "导出产物+manifest 已生成（{} 个文件，{}）→ {}{}".format(
        len(result.files),
        ",".join(actual_products),
        job["output_dir"], context_note)
    fetch_info = None
    if job.get("server_result") and fetch:
        record = next((item for item in fetch.get("files") or []
                       if item.get("status") == "ok"
                       and str(item.get("localPath") or "") == str(wrp_path)), None)
        if record is None:  # 多份 .wrp 时上面的路径匹配可能落空：退回首个成功项
            record = next((item for item in fetch.get("files") or []
                           if item.get("status") == "ok"), {})
        warnings.extend(fetch.get("warnings") or [])
        fetch_info = _fetch_entry_summary(fetch)
        message += "；服务器结果 {} → {}（{}B，hash={}）".format(
            fetch_info["wra"] or "?",
            record.get("displayName") or (Path(wrp_path).name if wrp_path else "?"),
            record.get("localSize"), record.get("hashStatus"))
    skipped = getattr(result, "skipped_products", None)
    payload = {"ok": True, "exit_code": 0, "code": "export",
               "message": message,
               "files": {key: str(path) for key, path in result.files.items()},
               "products": actual_products,
               "skipped_products": list(skipped) if isinstance(skipped, (list, tuple)) else [],
               "warnings": warnings}
    surfer_cm = getattr(result, "surfer_cloudmap", None)
    if isinstance(surfer_cm, dict) and surfer_cm:
        payload["surfer_cloudmap"] = surfer_cm
    if fetch_info is not None:
        payload["fetch"] = fetch_info
    return payload


def _export_job_from_row(row: dict, default_site: Optional[str],
                         base_dirs: list[Path]) -> tuple[dict, Optional[str]]:
    """行 → 导出 job + 静态错误（None=可执行）。只读行内事实，不触库、不触 Vault。

    P3-R2（2026-11-08 复审）：name 净化不能只活在 validate_tables——本函数与
    _run_export_result_step 被直调时（测试/上层编排的合法用法）同样要 fail-closed，
    否则 "..\\..\\escape" 这类前缀会把五件套写出 output-dir（探针按同一拼接核验，
    发现不了）。判据与 validate_tables 同款，两者都调用命名 owner
    (mup_offline_export.output_prefix_error)，对**生效名**（name 列缺省=解析令牌）
    再判一次。
    """
    case_token = str(row.get("case") or row.get("site") or default_site or "").strip()
    output_dir = row.get("output-dir")
    errors: list[str] = []
    if not case_token:
        errors.append("Case 身份无法解析：case/site 列都为空且无 default_site")
    if not output_dir:
        errors.append("output-dir 缺失（产物落盘目录）")
    if row.get("synthesis") in (None, ""):
        errors.append("synthesis 缺失")
    name = str(row.get("name") or "").strip() or case_token
    import mup_offline_export as _offline_names
    problem = _offline_names.output_prefix_error(name)
    if problem:
        errors.append("name={!r} 不能作为导出文件名前缀：{}；请在该行 name 列"
                      "填一个合法前缀".format(name, problem))
    raw_kind = row.get("production-kind") if "production-kind" in row else row.get("production_kind")
    if raw_kind is not None and str(raw_kind).strip() != "":
        kind_str = str(raw_kind).strip().lower()
        if kind_str not in expander.PRODUCTION_KINDS:
            errors.append("production-kind 取值 {!r} 不在允许集合 {}".format(
                raw_kind, sorted(expander.PRODUCTION_KINDS)))
        else:
            production_kind = kind_str
    else:
        production_kind = "with_wake"
    if errors:
        return {}, "；".join(errors)
    # 产物选择：行内 products 优先；留空保持旧工作簿语义（五件套全导出），
    # 避免手工维护的既有 export-result 行在升级后静默少产物。全链自动生成的行
    # 会显式写 products（综合1 四件套、综合2/3 Excel+IEC），不依赖这里的缺省。
    # 判据的唯一 owner 是 output_roles_for_products（含未知产物和 iec→excel 依赖），
    # 这里只把行边界错误翻译成中文，不另维护一份规则。
    import mup_offline_export as _offline
    raw_products = row.get("products")
    if raw_products is None or str(raw_products).strip() == "":
        products = list(_offline.PRODUCT_ROLES)
    else:
        products = [part.strip().lower() for part in str(raw_products).split(",")
                    if part.strip()]
        if not products:
            return {}, "products 非法：(空)（允许 {}）".format(
                ", ".join(_offline.PRODUCT_ROLES))
        try:
            _offline.output_roles_for_products(products)
        except _offline.OfflineExportError as exc:
            return {}, "products 非法：{}".format(exc)
    context = row.get("context")
    # sent-at 是 freshness 门的唯一输入：留空 ⇒ 门不评估（写者只告警，不伪造通过）。
    raw_sent_at = row.get("sent-at")
    sent_at = None
    if raw_sent_at is not None and str(raw_sent_at).strip() != "":
        sent_at = str(raw_sent_at).strip()
    return {
        "case_token": case_token,
        "synthesis": row["synthesis"],
        "name": name,
        "output_dir": str(_resolve_output_path(str(output_dir), base_dirs)),
        "context_path": str(_resolve_path(str(context), base_dirs)) if context else None,
        "production_kind": production_kind,
        "products": products,
        "overwrite": bool(row.get("overwrite")),
        # 2026-11-23：服务器库路径。true 时导出通道先下载 .wrp（宿主 fetch），
        # 再以 wrp_path 解析；false 时维持本地 vault 的既有发现逻辑。
        "server_result": bool(row.get("server-result")),
        # 2026-12-10（W67-B 复核 P1-1）：Surfer/云图随行开关；fetch 据此加下 .wrm。
        "include_surfer": bool(row.get("surfer")),
        "include_cloudmap": bool(row.get("cloudmap")),
        "sent_at": sent_at,
        # 2026-11-19：导出前的综合完成等待（可选；None/非正数=不等）。
        "wait_synthesis_timeout_min": row.get("wait-synthesis-timeout-min"),
        "wait_synthesis_poll_seconds": row.get("wait-synthesis-poll-seconds"),
        "row": row["_row"],
    }, None


def _run_export_result_step(step: dict, rows: list[dict], *, db: str, apply: bool,
                            default_site: Optional[str], base_dirs: list[Path],
                            vault_root: Optional[str], reader: Callable,
                            output_probe: str, call_index: int,
                            export_runner: Optional[Callable],
                            case_resolver: Optional[Callable],
                            allow_production_vault_readonly: bool = False,
                            out_dir: Optional[Path] = None,
                            run_id: str = "",
                            file_journals: Optional[list[Path]] = None,
                            rollback_plan_sink: Optional[list[dict]] = None,
                            in_flight_box: Optional[dict] = None,
                            wait_runner: Optional[Callable] = None,
                            fetch_runner: Optional[Callable] = None,
                            warnings_sink: Optional[list] = None,
                            synth_numbers: Optional[dict] = None,
                            declared_sites: Optional[set] = None,
                            manifest_callback: Optional[Callable[[Optional[dict]], None]] = None) -> list[dict]:
    """export_result 步的专用执行分支：填好 step，返回 rollback_plan 追加段。

    每行=一次导出：身份解析 fail-closed（resolve_case_prefix，不给唯一 Case 兜底）→
    dry-run 只判可导出性 / apply 真导出（export_case 落所选产物+manifest）→ apply 成功后
    跑写后文件面探针（所选产物+manifest 存在且 sha256 自洽）。任一行失败 → 步 failed
    停链（行=声明意图，不静默：G2 同哲学）。导出零库写 ⇒ 无 rollback.sql，rollback_plan
    记 no_db_writes 段（rollback_sequence 跳过），undo=删输出目录下的导出文件。

    P0-1（2026-11-13 复评）：每次运行生成一次性 run_id，journal 落在
    `export-<order>/files_journal-<run_id>.json`。固定文件名会让同一 out_dir 的
    第二次运行载入上一轮记录，失败回滚时把上一轮已成功交付的产物删掉。
    P0-2：`in_flight_box` 记录「已发起、未拿到结果」的导出调用；Ctrl-C 落在
    导出通道里时 run_chain 仍能拿到本次 journal 并按它撤文件。
    `rollback_plan_sink` / `file_journals`（可选）：边执行边登记，导出中途被中断时
    已完成的行不会从撤销面消失。

    `declared_sites`（2026-12-08 内网）：本工作簿 site 页声明的站点名集合。dry-run
    不写库，新建站的 Case 必然还查不到；当 export 行令牌命中这些声明站点时，把该行
    记成 expected-dry-run（apply 时 site 步会先创建），而不是判成真实失败。apply
    模式不降级：解析不到仍 fail-closed，避免把拼错的名字静默吞掉。
    """
    runner = export_runner or _default_export_runner
    resolver = case_resolver or _target_db_case_resolver(db, reader)
    rollback_entries: list[dict] = []
    declared = {str(item).strip() for item in (declared_sites or set())
                if str(item).strip()}
    deferred_rows: list[int] = []
    # P3-9（2026-11-08 复审）：--vault-root 的帮助文案写着「不得指向生产 vault」，但
    # 此前只有 weather 的写通道有同款守卫（mup_weather_import 内），export 只读通道
    # 无任何代码兜——副本 vault 场景会把「读错源」静默落到生产 vault。
    # 2026-11-17：判定收口到 mup_paths.copy_vault_verdict（三态）。旧写法
    # `same = bool(prod_root) and ...` 把「认不出生产参照」当成「不是生产 vault」，
    # 客户端正指着生产 vault 时守卫失效。export 是**只读**通道，这里不用
    # mw.copy_vault_guard（那个对生产库直接放行，是写者口径）：生产库导出本来就要读
    # 生产 vault，本守卫管的是「声明了副本却指到生产源」。
    if vault_root and not allow_production_vault_readonly:
        import mup_paths
        verdict, detail = mup_paths.copy_vault_verdict(
            vault_root, _production_vault_root())
        if verdict == mup_paths.VERDICT_IS_PROD:
            step["status"] = "failed"
            step["reason"] = (
                "--vault-root={!r} 指向生产 vault（{}）：export 通道拒绝读生产源；"
                "如确需只读导出，请显式加 --allow-production-vault-readonly".format(
                    vault_root, detail))
            return rollback_entries
        if verdict == mup_paths.VERDICT_UNKNOWN:
            step["status"] = "failed"
            step["reason"] = (
                "--vault-root={!r} 无法确认不是生产 vault（客户端数据根 {}）："
                "export 通道拒绝读生产源。请显式声明生产 vault：环境变量 "
                "MUP_PROD_VAULT_ROOT=<生产 vault 根>；如确需只读导出生产源，"
                "请显式加 --allow-production-vault-readonly".format(vault_root, detail))
            return rollback_entries
    for offset, row in enumerate(rows):
        order = call_index + offset + 1
        where = "export_result 第 {} 行".format(row["_row"])
        job, static_error = _export_job_from_row(row, default_site, base_dirs)
        if static_error:
            step["status"] = "failed"
            step["reason"] = "{}：{}".format(where, static_error)
            return rollback_entries  # 静态错误：本行没跑，后续行也无从谈起
        # 工作簿里的 synthesis 号是生成时的 1/2/3；Case 已有综合时写者从 max+1
        # 编号，照旧号会导出旧综合的 .wrp（文件名只带号，identity gate 不核名称）。
        # 本链 synthesis 步记录的「名称→实际号」是唯一可信绑定；只在名称精确
        # 匹配时改写，匹配不到保持原意（导出既有综合的合法用法）。
        bound = (synth_numbers or {}).get(job.get("name") or "")
        if isinstance(bound, int) and bound != job["synthesis"]:
            step.setdefault("notes", []).append(
                "{} name={!r}：工作簿综合号 {} 已按本链实际结果对齐为 #{}".format(
                    where, job.get("name"), job["synthesis"], bound))
            job["synthesis"] = bound
        resolved, note = resolver(job["case_token"], vault_root)
        if not resolved:
            if not apply and job["case_token"] in declared:
                # 新建站 dry-run：Case 在 apply 前尚不存在。工作簿 site 页会先创建
                # 它，故这里不是真实失败；留到 apply 再走同一解析通道。
                deferred_rows.append(row["_row"])
                step.setdefault("notes", []).append(
                    "{}：Case 尚不存在（{}）——本工作簿 site 页声明了该站点，"
                    "apply 时 site 步会先创建；dry-run 不写库，导出留到 apply".format(
                        where, note))
                continue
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
        # server-result 行：读通道与数据库随 job 进执行通道（dry-run 只读元数据，
        # apply 走 fetch；测试经 fetch_runner 注入假通道）。
        job["db"] = db
        job["reader"] = reader
        job["fetch_runner"] = fetch_runner
        # 2026-11-19（计算完成等待，DB 状态面）：导出前等目标综合算完（可选的
        # wait-synthesis-timeout-min 列）。等待是只读 SELECT，不是本链的「发送」——
        # 判据 owner = mup_compute_wait（WROutputs.ExecutionStatus=2 且 ErrorCode 空）。
        # dry-run 不空等：只记 skipped，保持「dry-run 快速判可执行性」的既有语义。
        wait_seconds = _wait_timeout_seconds(job.get("wait_synthesis_timeout_min"))
        if wait_seconds is not None:
            wait_record = {
                "kind": "synthesis", "caseToken": job["case"],
                "synthesis": job["synthesis"], "timeoutSeconds": wait_seconds,
            }
            if not apply:
                wait_record["skipped"] = "dry-run（等待只在 apply 生效）"
                step.setdefault("waits", []).append(wait_record)
            else:
                runner_wait = wait_runner or _default_wait_runner
                try:
                    frame = runner_wait(
                        db=db, kind="synthesis", case_token=job["case"],
                        synthesis=job["synthesis"], timeout_seconds=wait_seconds,
                        poll_seconds=job.get("wait_synthesis_poll_seconds"))
                except Exception as exc:  # noqa: BLE001 —— 等待通道失败=本步失败
                    step["status"] = "failed"
                    step["reason"] = "{}：等待综合计算完成失败——{}".format(where, exc)
                    return rollback_entries
                wait_record.update(_wait_summary(frame))
                step.setdefault("waits", []).append(wait_record)
                if not frame.get("ok"):
                    step["status"] = "failed"
                    step["reason"] = "{}：等待综合计算完成未通过——{}".format(
                        where, frame.get("reason") or frame.get("status"))
                    return rollback_entries
        # 2026-11-23：server-result 行先走 fetch 通道（dry-run 只读元数据；
        # apply 下载+复核）。通道失败在 runner 之前就停——不给自定义执行通道
        # 「没下到 wrp 也报成功」的机会。
        fetch_result: Optional[dict] = None
        if job.get("server_result"):
            runner_fetch = fetch_runner or _default_fetch_runner
            # 每行独立 fetch 目录：标准版式三条导出行同 output-dir，固定
            # `_server_fetch` 会让后一行覆盖前一行的 fetch_receipt.json 并截断
            # fetch_host.log，manifest 里的回执路径就指向了别人的证据。
            # 文件隔离（2026-12-08）：fetch 是导出中间件，落在链路中间件目录
            # （--out-dir）下；缺省（无 out_dir 的旧调用）才回落到 output-dir。
            fetch_base = Path(out_dir) if out_dir is not None \
                else Path(job["output_dir"])
            fetch_dir = fetch_base / "_server_fetch" / \
                "run-{}-order-{}".format(run_id or "na", order)
            try:
                fetch_result = runner_fetch(job, fetch_dir)
            except Exception as exc:  # noqa: BLE001 —— 通道异常=本步失败
                fetch_result = {"ok": False, "exitCode": 2,
                                "reason": "config_error",
                                "warnings": ["服务器结果通道异常：{}".format(exc)],
                                "files": []}
            job["fetch"] = fetch_result
            if not fetch_result.get("ok"):
                detail = "；".join(str(item) for item in
                                  (fetch_result.get("warnings") or [])[:3])
                step["status"] = "failed"
                step["reason"] = "{}：服务器结果{}——{}".format(
                    where,
                    "预检未通过" if not apply else "下载/复核失败",
                    detail or fetch_result.get("reason")
                    or fetch_result.get("exitCode"))
                return rollback_entries
        # P0-4：export-result 是零库写的纯文件段。每次导出派生独立 journal，
        # 所选产物+manifest 逐条记录；rollback_sequence 允许「无 SQL 的纯文件段」，
        # 失败时由 run_chain 的自动回滚只跑文件撤销。
        # P0-1：文件名带一次性 run_id——同一 --out-dir 的第二次运行不得复用上一轮
        # 的 journal（completed 的会被跳过，但上一轮失败/未收口的记录仍会误删旧产物）。
        call_journal: Optional[Path] = None
        if apply:
            journal_base = (Path(out_dir) if out_dir is not None
                            else Path(job["output_dir"]).parent)
            call_stamp = run_id or uuid.uuid4().hex[:8]
            call_journal = (journal_base / "apply" / "export-{}".format(order)
                            / "files_journal-{}.json".format(call_stamp))
            job["file_journal"] = str(call_journal)
            job["journal_root"] = str(Path(job["output_dir"]).resolve())
        # P0-2：导出通道被 Ctrl-C 打断时结果永远不会返回。先把「本次调用 + 它的
        # journal」交给 run_chain，中断分支才能把文件撤销面写进 rollback_plan。
        in_flight_manifest = {
            "order": order, "sheet": "export-result",
            "section": step["section"], "work_dir": str(job["output_dir"]),
            "argv": [], "file_journal": str(call_journal) if call_journal is not None else None,
        }
        if in_flight_box is not None:
            in_flight_box["current"] = {
                **in_flight_manifest,
                "prior_rollback": None, "prior_journal": None,
                "step": step, "export_journal_only": True,
            }
        if manifest_callback is not None:
            manifest_callback(in_flight_manifest)
        result = runner(job)
        # P1-1：in_flight 必须保留到撤销面**登记完成之后**再清空——否则 Ctrl-C
        # 落在「runner 已返回、journal 还没进 rollback_plan/file_journals」的窗口里，
        # 中断分支看不到这次导出，报告会误称无遗留。
        entry = {"job": {key: job[key] for key in
                         ("case_token", "case", "synthesis", "name", "output_dir",
                          "context_path", "production_kind", "products", "overwrite",
                          "dry_run", "vault_root", "sent_at", "server_result")},
                 "exit_code": result.get("exit_code", 0 if result.get("ok") else 2),
                 "ok": bool(result.get("ok")), "code": "export",
                 "message": str(result.get("message") or ""),
                 "rollback": None}  # 导出无库写：没有 rollback.sql，undo=删输出文件
        if result.get("products"):
            # 实际交付的产物（可能少于 job.products：例如 IEC 未计算时按事实跳过）
            entry["products_produced"] = list(result["products"])
        if result.get("skipped_products"):
            entry["products_skipped"] = list(result["skipped_products"])
        if job.get("server_result") and fetch_result:
            entry["fetch"] = result.get("fetch") or _fetch_entry_summary(fetch_result)
        if result.get("surfer_cloudmap"):
            entry["surfer_cloudmap"] = result["surfer_cloudmap"]
        if call_journal is not None:
            entry["file_journal"] = str(call_journal)
        if result.get("warnings"):
            entry["warnings"] = result["warnings"]
            # 成功路径上的提示（例如输出目录还留着本次未选择的旧产物）也要进报告
            # 顶层，不能只藏在 manifest 的 calls[].warnings 里。
            if warnings_sink is not None:
                warnings_sink.extend(
                    "{}：{}".format(where, str(item)) for item in result["warnings"])
        step["calls"].append(entry)
        rollback_entry = {
            "order": order, "sheet": "export-result", "section": step["section"],
            "mode": "apply" if apply else "dry-run", "db": db, "sql_path": None,
            "exists": False, "interface_ok": bool(result.get("ok")),
            "auto_rollback": None, "no_db_writes": True,
            "undo_hint": "文件面产物（所选产物+manifest）在 {}：无 rollback.sql，"
                         "清理=删除该目录下的导出文件".format(job["output_dir"])}
        if call_journal is not None:
            # 只在 journal 真落了盘时才记撤销面；同时把「预期路径」留在段里，
            # 没写盘也能看出这次调用本该有 journal。
            rollback_entry["file_journal_expected"] = str(call_journal)
            if call_journal.is_file():
                rollback_entry["file_journal"] = str(call_journal)
        rollback_entries.append(rollback_entry)
        if rollback_plan_sink is not None:
            rollback_plan_sink.append(rollback_entry)
        if call_journal is not None and file_journals is not None:
            # P0-1：成功链也要进 file_journals——链尾 _finalize_file_journals 才会
            # mark_completed()，否则成功交付的 journal 永远停在「可回滚」状态。
            if call_journal not in file_journals:
                file_journals.append(call_journal)
        # P1-9：撤销面（rollback_plan + file_journals）已登记，先落盘清空 in_flight，才允许清空内存 in_flight_box。
        if manifest_callback is not None:
            manifest_callback(None)
        if in_flight_box is not None:
            in_flight_box["current"] = None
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
                                              # 按实际交付的产物核（导出通道可能按数据面
                                              # 事实跳过 iec）；旧通道不回该字段时退回请求清单。
                                              "products": result.get("products") or job.get("products"),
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
    if deferred_rows:
        step["status"] = "expected-dry-run"
        step["reason"] = (
            "dry-run 不写库：{} 行 Case 尚不存在（工作簿 site 页将在 apply 时先创建"
            "站点/案例）；导出留到 apply 执行。".format(len(deferred_rows)))
        return rollback_entries
    step["status"] = "ok"
    return rollback_entries


def _recover_interrupted_artifact(
        in_flight: dict) -> tuple[Optional[str], Optional[str], Optional[bool]]:
    """从被打断调用的 work_dir 恢复撤销面，返回 (sql_path, file_path, file_created)。

    两条来源：
      · large-park 写者的 `--journal-path` 日志（写库/写盘**之前**落盘）：取其中
        rollback_sql 原文落到 work_dir/rollback.sql，并记下目标文件路径；
      · 接口自己先写 rollback.sql 再干活的情形：文件戳相对调用前发生变化才算本次产物。
    用文件戳而不是墙钟，理由同 `_file_stamp` 的 docstring（out_dir 会在同 stem 的
    多次运行间复用，旧文件不能当成本次撤销面）。
    """
    work_dir = Path(in_flight["work_dir"])
    sql_path: Optional[str] = None
    file_path: Optional[str] = None
    file_created: Optional[bool] = None

    journal = work_dir / "largepark_plan.json"
    stamp = _file_stamp(journal)
    if (in_flight.get("sheet") == "large-park" and stamp is not None
            and stamp != in_flight.get("prior_journal")):
        try:
            payload = json.loads(journal.read_text(encoding="utf-8"))
            plan = ((payload.get("data") or {}).get("plan") or {})
            text = plan.get("rollback_sql")
            if isinstance(text, str) and text.strip():
                target = work_dir / "rollback.sql"
                _write_text_atomic(target, text)
                sql_path = str(target)
            file_plan = plan.get("file_plan") or {}
            if file_plan.get("target_path"):
                file_path = str(file_plan["target_path"])
                if isinstance(payload.get("file_created"), bool):
                    file_created = payload["file_created"]
        except (OSError, ValueError):
            # 日志损坏：不猜内容，交给调用方按「无撤销面」如实报告。
            pass

    if sql_path is None:
        candidate = work_dir / "rollback.sql"
        stamp = _file_stamp(candidate)
        if stamp is not None and stamp != in_flight.get("prior_rollback"):
            sql_path = str(candidate)
    return sql_path, file_path, file_created


def _journal_rollback_outcome(rollback_summary: Optional[dict],
                              path: Path) -> Optional[dict]:
    """从自动回滚结果里找出某份 journal 的撤销结局（按真实路径比对）。"""
    if not isinstance(rollback_summary, dict):
        return None
    target = os.path.normcase(os.path.abspath(str(path)))
    for segment in rollback_summary.get("segments") or []:
        recorded = segment.get("file_journal")
        if not recorded:
            continue
        if os.path.normcase(os.path.abspath(str(recorded))) == target:
            return segment.get("file_journal_rollback") or {
                "ok": False, "journal": str(path), "error": "回滚段缺少 journal 结果"}
    return None


def _finalize_file_journals(journals: list[Path], ok: bool,
                            rollback_summary: Optional[dict] = None) -> list[dict]:
    """链尾收口写盘 journal（P0-3 / P0-2）。

    成功（`ok`）：逐个 mark_completed——journal 保留成审计面，之后即使有人误调
    rollback 也不会删掉已交付的产物。
    失败/中断：调用方已按逆序先跑 DB rollback.sql 再按 journal 撤文件
    （`rollback_summary`）；这里只如实转写每份 journal 的结局：
      · 撤销成功 → ok=True + rolled_back；
      · 撤销冲突/失败 → ok=False + unrevoked 明细；
      · 没被自动回滚覆盖 → ok=False + pending_rollback（绝不再用 ok=True 粉饰未清理）。
    journal 从未生成（写者一次都没写盘）不是错误：ok=True + skipped 如实说明。
    """
    report: list[dict] = []
    for path in journals:
        item: dict[str, Any] = {"journal": str(path), "exists": Path(path).is_file()}
        if not item["exists"]:
            # 写者一次都没写盘（或整步失败在写之前）：没有 journal 文件是正常的，
            # 不是错误——但要看得见，别让人以为收口成功了。
            item.update({"ok": True, "skipped": "journal 未生成（本次未写盘）"})
            report.append(item)
            continue
        if not ok:
            outcome = _journal_rollback_outcome(rollback_summary, path)
            if outcome is None:
                item.update({
                    "ok": False,
                    "pending_rollback": "链未成功且本次自动回滚未覆盖该 journal："
                                        "保留待 --rollback-manifest 或人工撤销",
                })
            else:
                item["rolled_back"] = bool(outcome.get("ok"))
                item["ok"] = bool(outcome.get("ok"))
                item["rollback"] = outcome
                if not outcome.get("ok"):
                    item["unrevoked"] = (list(outcome.get("conflicts") or [])
                                         + list(outcome.get("failed") or []))
            report.append(item)
            continue
        try:
            outcome = mup_file_journal.mark_journal_completed(path)
        except (mup_file_journal.FileJournalError, OSError) as exc:  # pragma: no cover
            outcome = {"ok": False, "journal": str(path), "error": str(exc)}
        item.update({key: value for key, value in outcome.items() if key != "journal"})
        report.append(item)
    return report


def _db_guard_error(db: str, apply: bool, allow_prod: bool) -> Optional[str]:
    """全链目标库守卫（main 与 run_chain 共用的唯一口径）。

    · 生产库：默认拒绝（含 dry-run）；只有显式 allow_prod（--danger-write-prod）才放行。
    · 非生产库：--apply 仍要求 *_verify/_test/_sandbox 白名单。
    返回 None=放行；返回字符串=拒绝原因。
    """
    if is_prod_db(db):
        if not allow_prod:
            return ("生产库 {} 默认硬拒（含 dry-run）：请先复制副本库；确需对主库执行时"
                    "显式加 --danger-write-prod（全链/回滚同一个开关）".format(db))
        return None
    if apply and not apply_ok(db):
        return "--apply 目标库 {} 不在白名单（须以 _verify/_test/_sandbox 结尾）".format(db)
    return None


def _ftp_vault_ident(uri) -> tuple:
    """FTP vault 比较用身份（host/port/user；忽略 scheme 大小写与尾斜杠）。"""
    from urllib.parse import urlsplit, unquote

    text = str(uri or "").strip()
    try:
        parts = urlsplit(text)
        port = parts.port or 21
        host = (parts.hostname or "").lower()
        user = unquote(parts.username or "")
    except ValueError:
        return (text.lower().rstrip("/"),)
    return (host, int(port), user)


def _configured_ftp_vault() -> str:
    """连接配置声明的 FTP vault URI（MUP_SEND_VAULT_URI / MUP_VAULT_URI）。"""
    for name in ("MUP_SEND_VAULT_URI", "MUP_VAULT_URI"):
        value = str(os.environ.get(name) or "").strip()
        if value.lower().startswith("ftp://"):
            return value
    return ""


def _prod_vault_guard(db: str, vault_root: Optional[str],
                      out_dir: Optional[Path] = None) -> Optional[str]:
    """主库写入时的 vault 配对检查：副本 vault 不能配生产库。

    MUP 只从它实际使用的生产 vault 读 Files.Path；把文件写进本次产物目录下的副本
    vault 会让站点在 MUP 里报文件不存在。能证明指错的两类直接拒：
      · vault 落在本次 --out-dir 之内（几乎一定是自动派生的副本 vault；调用方
        没有产物目录概念时 out_dir=None，跳过这一条）；
      · 显式声明了 MUP_PROD_VAULT_ROOT 且与给定路径不同。
    路径不在本机数据根内（如内网 UNC/D: 共享）时放行——那正是生产 vault 的常见形态。

    FTP vault 没有本地路径可比对：与连接配置声明的 FTP 地址（MUP_SEND_VAULT_URI /
    MUP_VAULT_URI）比较 host/port/user，不一致即拒；没有声明参照时放行
    （内网只有一个 FTP，写者的 SIZE 校核仍是最终事实）。
    """
    if not is_prod_db(db) or not vault_root:
        return None
    import mup_paths

    text = str(vault_root).strip()
    if text.lower().startswith("ftp://"):
        ref = _configured_ftp_vault()
        if ref and _ftp_vault_ident(ref) != _ftp_vault_ident(text):
            return ("主库写入时 --vault-root={!r} 与连接配置的 FTP vault {!r} 不一致；"
                    "MUP 只从它配置的 FTP vault 读文件，请填同一地址或修正连接配置"
                    .format(text, ref))
        return None

    def _norm(value) -> str:
        try:
            return os.path.normcase(os.path.realpath(str(value)))
        except OSError:
            return os.path.normcase(str(value))

    root = _norm(vault_root)
    out = _norm(out_dir) if out_dir else ""
    if out and mup_paths.is_under(root, out):
        return ("主库写入时 --vault-root={!r} 指向本次产物目录下的副本 vault，MUP 读不到"
                "那里的文件；请填 MUP 实际使用的生产 vault 根".format(str(vault_root)))
    prod_ref = os.environ.get(mup_paths.PROD_VAULT_ENV, "").strip()
    if prod_ref and _norm(prod_ref) != root:
        return ("主库写入时 --vault-root={!r} 与 {}={!r} 不一致；请填 MUP 实际使用的"
                "生产 vault 根，或修正该环境变量".format(
                    str(vault_root), mup_paths.PROD_VAULT_ENV, prod_ref))
    return None


def _auto_rollback_chain(report: dict, db: str,
                         sql_runner: Optional[Callable] = None,
                         allow_prod: bool = False) -> dict:
    """P0-2：链失败时按 rollback_plan 逆序执行既有回滚机制（先库后文件）。

    与 `run_rollback` 同一条实现（`_run_rollback_report`），只是不经过 manifest 文件：
    失败 report 还没落盘，却必须先把库/文件退回去。
    生产库只在显式 allow_prod（--danger-write-prod）下自动回滚；非白名单副本库一律
    不自动回滚（回滚是写操作，守卫不放宽），结果仍然结构化返回，由调用方置 ok=false。
    """
    base = {"mode": "rollback", "db": db, "manifest": "", "segments": [],
            "errors": [], "gaps": list(report.get("rollback_gaps") or []), "stopped": None}
    if is_prod_db(db) and not allow_prod:
        return dict(base, ok=False,
                    errors=["生产库 {} 默认拒绝自动回滚；如本次是显式主库执行，"
                            "重跑时带 --danger-write-prod".format(db)],
                    stopped="生产库拒绝")
    if not is_prod_db(db) and not apply_ok(db):
        return dict(base, ok=False,
                    errors=["目标库 {} 不在白名单（须以 _verify/_test/_sandbox 结尾）："
                            "拒绝自动回滚".format(db)],
                    stopped="白名单拒绝")
    try:
        return _run_rollback_report(report, db, sql_runner=sql_runner,
                                    manifest_path=None)
    except Exception as exc:  # noqa: BLE001 — 自动回滚失败必须变成可读报告
        return dict(base, ok=False,
                    errors=["自动回滚异常: {}".format(exc)],
                    stopped="自动回滚异常——可能仍有残留")


def _serialize_steps_for_manifest(steps: list[dict], current_step: Optional[dict] = None,
                                  warnings: Optional[list[str]] = None) -> list[dict]:
    """复制并序列化 steps 为纯 JSON 对象（避免引用/Path 影响）。"""
    all_steps = [s for s in steps]
    if current_step is not None and current_step not in all_steps:
        all_steps.append(current_step)
    try:
        return json.loads(json.dumps(all_steps, ensure_ascii=False, default=str))
    except Exception as exc:
        if warnings is not None:
            warnings.append(f"[WARN] steps 序列化降级: {exc}")
        degraded = []
        for s in all_steps:
            if isinstance(s, dict):
                degraded.append({"sheet": str(s.get("sheet", "")), "status": str(s.get("status", "")),
                                 "raw": str(s)})
            else:
                degraded.append({"raw": str(s)})
        return degraded


def _now_iso() -> str:
    """P2-3：统一时间口径——本地时区 ISO 8601（含 +HH:MM 偏移），秒精度。

    注意与归档备份文件名的口径不同：`excel_build_manifest.legacy-<UTC>.json`
    里的时间戳是 UTC（文件名不带偏移量，跨时区可排序）；manifest/report 正文里的
    时间字段一律走本函数（带本地偏移，人读时能对上墙钟）。
    """
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _detect_stale_manifest(manifest_path: Path, current_run_id: str) -> Optional[dict]:
    """检测目标目录是否已有正在运行的旧 manifest。

    返回：旧 running manifest 数据（dict）；内容不可解析时返回
    ``{"unparseable": True, "parse_error": ...}``（P2-5：不静默 fail-open，
    调用方据此加 warning 并走「先归档再写」）；无文件 / 可解析但非 running /
    run_id 相同返回 None。
    """
    if not manifest_path.is_file():
        return None
    try:
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return {"unparseable": True, "parse_error": str(exc)}
    if isinstance(data, dict) and data.get("status") == "running":
        if data.get("run_id") != current_run_id:
            return data
    return None


def _prior_dispatch_from_manifest(manifest_path: Path, db: str) -> dict:
    """上一轮 manifest 记录的派发事实（只认同库）；读不到/不同库按未派发处理。

    「已派发作业绝不自动回滚」是红线。续跑时本轮可能不重发（断点前已发过），只看
    本轮 compute_state 会误判成「没派发」而撤掉库对象，让上一轮仍在运行的作业
    失去归属。宁可把回滚留给人工确认，也不拿别的库/坏文件猜。
    """
    empty = {"cfd": False, "wra": False, "manifest": ""}
    try:
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return empty
    if not isinstance(data, dict) or str(data.get("db") or "") != str(db or ""):
        return empty
    compute = data.get("compute")
    jobs = (compute or {}).get("jobs") if isinstance(compute, dict) else None
    if not isinstance(jobs, dict):
        return empty
    return {
        "cfd": bool(jobs.get("cfd")),
        # mapping = 「跳过等待综合4 Mapping」交给后台宿主的作业，同样算派发过综合。
        "wra": bool(jobs.get("wra") or jobs.get("mapping")),
        "manifest": str(manifest_path),
    }


def _in_flight_gap_hint(old_in_flight: dict) -> str:
    """P2-3/P2-4：in_flight 调用不在自动回滚范围的提示——apply 的 hint 与 dry-run
    的 warning 共用同一段文案（两端口径一致）。

    null journal（manifest 未记路径）不给出 `mup_file_journal.rollback_journal(...)`
    的函数调用外形：没有路径就没有可执行入口，只会误导人工去找一个不存在的 journal。
    记了路径但写者尚未起跑时 journal 也可能还没落盘（实测存在这个窗口），所以提示里
    同时说明「文件不存在就只核对 work_dir」，不把函数调用当成必然可用的入口。
    """
    in_flight_work_dir = old_in_flight.get("work_dir") or "(manifest 未记 work_dir)"
    in_flight_journal = old_in_flight.get("file_journal")
    if in_flight_journal:
        file_face = (
            "文件面可用 `mup_file_journal.rollback_journal({})` 手工撤销"
            "（若该文件不存在，说明写者尚未落盘 journal，核对 work_dir 即可）".format(
                in_flight_journal))
    else:
        file_face = "manifest 未记 journal 路径，文件面无从手工撤销"
    return (
        "注意：in_flight 的那次调用**不在自动回滚范围**：请检查 {} 下的 rollback.sql；"
        "{}".format(in_flight_work_dir, file_face)
    )


def _judge_likely_completed(old_data: dict) -> tuple[bool, str]:
    """P1-1：判别残留 running manifest 是「可能已成功、仅终态未落盘」还是硬杀残留。

    判据（全部满足才判 likely_completed=true）：status==running、steps 非空、
    in_flight 为空、steps 全部 ok/skipped、stopped 为空。任一不满足即按硬杀残留
    对待（维持回滚指引）。
    """
    if old_data.get("status") != "running":
        return False, "status={!r} 不是 running".format(old_data.get("status"))
    if not old_data.get("steps"):
        # P2 #2：初始 running manifest 落盘后、任何步执行前被杀 → steps 为空，
        # 磁盘上没有任何已完成的证据，不得判 likely_completed（否则引导不回滚，
        # 残留的半途产物无人清理）。
        return False, "steps 为空（尚未执行任何步骤）"
    if old_data.get("in_flight") is not None:
        return False, "in_flight 非空（存在已发起、未拿到结果的调用）"
    bad_steps = [str(s.get("status"))
                 for s in (old_data.get("steps") or []) if isinstance(s, dict)
                 and s.get("status") not in ("ok", "skipped")]
    if bad_steps:
        return False, "steps 存在非 ok/skipped 状态（{}）".format(
            ", ".join(sorted(set(bad_steps))))
    if old_data.get("stopped"):
        return False, "stopped 非空：{}".format(str(old_data.get("stopped"))[:120])
    return True, "steps 全部 ok/skipped、无 in_flight、stopped 为空"


def _archive_previous_manifest(manifest_path: Path) -> Optional[Path]:
    """将既有终态 manifest 改名为带旧 run_id 的备份文件。返回备份路径或 None。"""
    if not manifest_path.is_file():
        return None
    try:
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    old_run_id = data.get("run_id") if isinstance(data, dict) else None
    if old_run_id:
        backup_name = f"excel_build_manifest.{old_run_id}.json"
    else:
        ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        backup_name = f"excel_build_manifest.legacy-{ts}.json"
    backup_path = manifest_path.parent / backup_name
    if backup_path.exists():
        backup_path = manifest_path.parent / f"{backup_name.rsplit('.', 1)[0]}-{uuid.uuid4().hex[:4]}.json"
    try:
        os.replace(manifest_path, backup_path)
        return backup_path
    except OSError:
        return None


def _mark_manifest_rolled_back(manifest_path: Path) -> bool:
    """P1-12 方案 C：--recover-stale 回滚成功后，把旧 running manifest 原地置为终态
    `rolled_back`（与 `--rollback-manifest --apply` 成功后的 P1 修复同一口径），
    随后交给 `_archive_previous_manifest` 改名归档。任何读写失败返回 False：
    调用方 fail-closed，旧 manifest 保持 running 不被破坏。"""
    try:
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return False
        data["status"] = "rolled_back"
        data["rolled_back_at"] = _now_iso()
        mup_file_journal.atomic_write_json(manifest_path, data)
        return True
    except Exception:  # noqa: BLE001 — 置终态失败必须 fail-closed，不能带病继续
        return False


VAULT_ON_EXISTING_CHOICES = ("fail", "skip", "replace")

_VAULT_MOUNT_REASON = (
    "站点挂载/资料库条目：本步不复制 vault 文件（源已在库内或为在线流），无同名覆盖面")
_WEATHER_REASON = (
    "气象 .tim 落点名由时间序列 GUID 生成（DATAFILES\\TIMESERIES\\<tsid>.tim），"
    "正常运行时不会与既有 vault 文件同名；库内重名由写者冲突检查拦截")


def _preflight_vault_targets(tables: dict, db: str, vault_root, base_dirs) -> dict:
    """运行前预检（只读）：本次会写进 vault 的文件是否已存在 + 库内同名冲突。

    落点与冲突判据全部来自写者 owner 的 probe_copy_target（不在这里重写
    DATAFILES 目录/标题口径）。返回值原样进报告，供 UI/人工决定 fail/skip/replace。
    """
    targets: list[dict] = []
    requires_vault = False
    error = None
    backend = None
    if not vault_root:
        error = "未提供目标 vault 根（--vault-root）：无法检查 vault 既有文件"
    else:
        try:
            backend = mvw.build(vault_root, require_dir=False)
        except mvw.VaultConfigError as exc:
            error = str(exc)

    def _probe(owner_module, path_text, title):
        path = _resolve_path(str(path_text), base_dirs)
        try:
            return owner_module.probe_copy_target(db, path, title, backend)
        except (mvw.VaultError, OSError, ValueError) as exc:
            return {"kind": owner_module.__name__, "title": title or str(path),
                    "checked": False, "error": str(exc), "exists": False}

    try:
        for row in tables.get("terrain") or []:
            if row.get("tif"):
                requires_vault = True
                if backend is None:
                    targets.append({"kind": "terrain", "checked": False,
                                    "title": row.get("terrain-name") or row.get("tif"),
                                    "reason": error, "exists": False})
                    continue
                targets.append(_probe(terrain_io, row["tif"], row.get("terrain-name")))
                targets[-1]["site"] = row.get("site") or ""
                targets[-1]["row_site"] = row.get("site") or ""
            else:
                targets.append({"kind": "terrain", "mode": "mount", "checked": False,
                                "title": row.get("terrain-name")
                                or row.get("geodata") or row.get("mount-stream") or "",
                                "reason": _VAULT_MOUNT_REASON, "exists": False})
        for row in tables.get("roughness") or []:
            if row.get("tif"):
                requires_vault = True
                if backend is None:
                    targets.append({"kind": "roughness", "checked": False,
                                    "title": row.get("title") or row.get("tif"),
                                    "reason": error, "exists": False})
                    continue
                targets.append(_probe(roughness_io, row["tif"], row.get("title")))
                targets[-1]["site"] = row.get("site") or ""
                targets[-1]["row_site"] = row.get("site") or ""
            else:
                targets.append({"kind": "roughness", "mode": "mount", "checked": False,
                                "title": row.get("title")
                                or row.get("geodata") or row.get("source") or "",
                                "reason": _VAULT_MOUNT_REASON, "exists": False})
        for row in tables.get("weather") or []:
            requires_vault = True
            targets.append({"kind": "weather", "mode": "timeseries", "checked": False,
                            "title": row.get("name") or "", "reason": _WEATHER_REASON,
                            "exists": False})
    finally:
        if backend is not None:
            backend.close()
    return {"checked": bool(error is None), "vault_root": str(vault_root or ""),
            "requires_vault": requires_vault, "targets": targets, "error": error}


def _evaluate_vault_preflight(report: dict, policy: str) -> tuple[list[str], list[str]]:
    """把预检事实按 policy 折成 (blocking, warnings)。

    库内同名登记与 vault 同名文件是两件事，分开裁决：
      · vault 文件：fail=停链；skip=沿用（大小/深校验须一致）；replace=journaled 覆盖；
      · 库内登记：fail=停链；skip=沿用既有行身份（写者/链级把本次权威值写回该行）；
        replace=刷新字节后沿用同一行（地形），或由链级沿用（粗糙度）。
    能沿用的事实由写者 probe 的 same-owner 判据给出（`reuse_ok`/`existing_skip_ok`），
    这里不重写判据。
    """
    blocking: list[str] = []
    warnings_out: list[str] = []
    if report.get("error") and report.get("requires_vault"):
        blocking.append("无法完成 vault 预检：{}".format(report["error"]))
        return blocking, warnings_out
    for target in report.get("targets") or []:
        label = "{}「{}」".format(target.get("kind"), target.get("title") or "")
        db_conflicts = list(target.get("db_conflicts") or [])
        # probe 会把「既有登记不能直接沿用」的合并原因追加在 db_conflicts 末尾；
        # 它已经不是冲突本身，而是可用性判据，避免在 fail 模式下重复报两遍。
        reuse_reason = str(target.get("reuse_reason") or "").strip()
        if reuse_reason and db_conflicts and db_conflicts[-1].endswith(reuse_reason):
            db_conflicts = db_conflicts[:-1]
        db_reuse = bool(target.get("reuse_ok", target.get("existing_skip_ok")))
        db_linked = bool(target.get("existing_linked_ok"))
        if db_conflicts:
            owner = str(target.get("existing_owner_login") or "").strip() or "登录名未知"
            owner_note = "归属 {}".format(owner)
            if policy == "fail":
                blocking.append(
                    "{}：库内已有同名/同路径登记（{}；{}）——请选择「跳过（沿用并接管"
                    "归属）」或「覆盖」后重跑，或取消本次写入（命令行等价："
                    "--vault-on-existing skip / replace）".format(
                        label, "；".join(db_conflicts), owner_note))
            elif policy == "skip":
                if not db_reuse:
                    blocking.append(
                        "{}：既有登记不能直接沿用（{}）。请选「覆盖」或先清理旧记录".format(
                            label, reuse_reason or "无法确认是同一份文件/同一条登记"))
                else:
                    warnings_out.append(
                        "预检：{} 沿用库内既有登记（{}，Id={}）——不新建 Files/GeoData；"
                        "OwnerId 接管为当前写入账号（旧值进回滚）".format(
                            label, owner_note,
                            target.get("existing_geodata_id")
                            or target.get("existing_file_id") or "?"))
            else:
                if not (db_linked or db_reuse):
                    blocking.append(
                        "{}：既有登记不能安全覆盖（{}）——请先清理旧记录".format(
                            label, reuse_reason or "登记形态不完整"))
                else:
                    warnings_out.append(
                        "预检：{} 覆盖后沿用同一行身份（{}），刷新 Hash/Size/Epsg 等"
                        "权威列；不属于本次字节的字段不重写".format(label, owner_note))
        for message in target.get("db_check_error") or []:
            blocking.append("{}：库内冲突检查失败（{}）".format(label, message))
        if target.get("error"):
            # 探测失败必须停链：checked=False 不代表「无需检查」，只代表没得出结论；
            # 放过它等于让写者拿着没验证过的 FTP/vault 假设去写（2026-11-25 内网
            # terrain 步裸崩的间接成因之一）。不适用对象用 reason 字段，不会命中这里。
            blocking.append("{}：探测失败（{}）".format(label, target["error"]))
        if target.get("exists"):
            uri = target.get("uri") or target.get("rel") or ""
            if policy == "fail":
                blocking.append(
                    "{}：vault 已有同名文件 {}——请选择「跳过上传」或「覆盖」后重跑，"
                    "或取消本次写入（命令行等价：--vault-on-existing skip / replace）"
                    .format(label, uri))
            elif policy == "skip":
                if not target.get("skip_ok"):
                    blocking.append(
                        "{}：既有 vault 文件 {} 与本次源文件大小不一致，不能跳过上传；"
                        "请选择「覆盖」或取消本次写入".format(label, uri))
                else:
                    warnings_out.append(
                        "预检：{} 跳过上传，沿用既有 vault 文件 {}".format(label, uri))
            else:
                warnings_out.append(
                    "预检：{} 将覆盖既有 vault 文件 {}（journal 备份旧字节，"
                    "失败可还原）".format(label, uri))
    return blocking, warnings_out


def _preflight_turbine_targets(tables: dict, db: str) -> dict:
    """运行前只读预检：turbine sheet 的机型名是否已在目标库内。

    判据 owner 是写者 `mup_turbine_import.probe_existing_type`（同名/可用性/
    skip_ok 同一份），编排器只搬事实，不复制 SQL 或第二套口径。
    W19 追加两项事实（都是**只读参考**，最终判定仍在写者）：
      · `planned_versions`：该机型本次要写的版本名（行序 = 版本建立顺序）；
      · `curve_versions`：库内曲线侧实际存在的 Version（MUP 版本选择的真值侧）。
    """
    targets: list[dict] = []
    for name, group in turbine_groups(tables.get("turbine") or []):
        facts = turbine_io.probe_existing_type(db, name)
        facts["planned_versions"] = [
            {"version": version, "reference": bool(sub[0].get("existing-type")
                                                  or sub[0].get("existing-type-id")),
             "rows": [row.get("_row") for row in sub]}
            for version, sub in turbine_version_groups(group)]
        if (facts.get("checked") and facts.get("exists")
                and not facts.get("duplicate")):
            try:
                facts["curve_versions"] = turbine_io.probe_curve_versions(
                    db, str(facts.get("power") or ""), str(facts.get("thrust") or "")
                ).get("versions") or []
            except Exception as exc:  # noqa: BLE001 —— 曲线版本只是参考事实
                facts["curve_version_error"] = str(exc)
        targets.append(facts)
    return {"checked": all(t.get("checked") for t in targets) if targets else True,
            "targets": targets}


def _evaluate_turbine_preflight(report: dict,
                                policy: str,
                                owner_login: str = "") -> tuple[list[str], list[str]]:
    """把机型同名事实按 policy 折成 (blocking, warnings)。

    fail：命中即停链（选跳过/覆盖后带 policy 重跑）；
    skip：仅当库内机型四类子对象齐全且曲线非空时可沿用；
    replace：旧行改名归档后重建（旧 Id/既有引用保留），同名行不唯一时拒绝；
    归属不属于当前登录时，replace 是「换到自己名下」的路径，skip 则保持他人归属
    （GUI 里仍可能看不见），warning 里必须写明。
    """
    blocking: list[str] = []
    warnings_out: list[str] = []
    if policy not in turbine_io.TURBINE_ON_EXISTING_CHOICES:
        blocking.append("--turbine-on-existing 只能是 {}（收到 {!r}）".format(
            "/".join(turbine_io.TURBINE_ON_EXISTING_CHOICES), policy))
        return blocking, warnings_out
    for target in report.get("targets") or []:
        name = str(target.get("name") or "")
        label = "机型「{}」".format(name)
        planned = [str(item.get("version") or "")
                   for item in target.get("planned_versions") or []
                   if not item.get("reference")]
        reference_versions = [str(item.get("version") or "")
                              for item in target.get("planned_versions") or []
                              if item.get("reference")]
        known_curves = {str(item).strip().casefold()
                        for item in target.get("curve_versions") or []}
        if not target.get("checked", True):
            blocking.append("{}：同名预检失败（{}）".format(
                label, target.get("error") or "unknown"))
            continue
        if not target.get("exists"):
            if reference_versions:
                blocking.append(
                    "{}：引用模式要求库内已有该机型/版本（{}），但目标库没有这个名字"
                    .format(label, "、".join(reference_versions)))
            elif planned and len(planned) > 1:
                warnings_out.append(
                    "预检：{} 库内不存在，将按行序先建型（版本 {}）再逐版本 "
                    "add-version（{}）".format(
                        label, planned[0], "、".join(planned[1:])))
            continue
        ident = str(target.get("id") or "")
        owner_login_existing = str(target.get("owner_login") or "").strip()
        owner_note = "，归属 {}".format(owner_login_existing or "登录名未知")
        if owner_login and owner_login_existing and owner_login_existing != owner_login:
            owner_note += "（skip 不会改变归属，GUI 里可能看不见；要换到当前账号请选覆盖重建）"
        if target.get("duplicate"):
            blocking.append("{}：{}".format(
                label, target.get("reason") or "同名行不唯一"))
            continue
        if target.get("curve_version_error"):
            warnings_out.append(
                "预检：{} 曲线版本事实读取失败（{}）；版本名是否重复由写者最终判定"
                .format(label, target.get("curve_version_error")))
        clash = [version for version in planned
                 if str(version).strip().casefold() in known_curves]
        if clash:
            warnings_out.append(
                "预检：{} 已存在同名曲线版本（{}）——写者会按 --version-on-existing "
                "（缺省 fail）拒绝该版本；如需重写请先删除旧版本曲线或换版本名".format(
                    label, "、".join(clash)))
        if reference_versions:
            if not target.get("skip_ok"):
                blocking.append(
                    "{}：库内同名机型不能直接引用（{}）".format(
                        label, target.get("reason") or "类型级子树不完整"))
            else:
                missing = [version for version in reference_versions
                           if str(version).strip().casefold() not in known_curves]
                if missing:
                    blocking.append(
                        "{}：引用版本 {} 在曲线侧不存在（库内曲线版本：{}）——引用模式"
                        "只校验存在，不会补写曲线".format(
                            label, "、".join(missing),
                            "、".join(target.get("curve_versions") or []) or "（无）"))
                else:
                    warnings_out.append(
                        "预检：{} 直接选用库内机型（Id={}，版本 {}；不写任何行）".format(
                            label, ident, "、".join(reference_versions)))
            # 引用模式不写行：后面的 on-existing 策略与它无关。
            continue
        if policy == "fail":
            blocking.append(
                "{}：库内已有同名机型（Id={}）——请选择「跳过导入（沿用库内机型）」或"
                "「覆盖重建（旧行改名归档后重建）」或「追加版本（add-version）」，"
                "或取消本次写入（命令行等价：--turbine-on-existing skip / replace / "
                "add-version）".format(label, ident))
        elif policy == "add-version":
            if not target.get("skip_ok"):
                blocking.append(
                    "{}：库内同名机型不能安全追加版本（{}）——请选择「覆盖重建」或取消本次写入"
                    .format(label, target.get("reason") or "类型级子树不完整"))
            else:
                versions_text = "、".join(planned) or "（未给版本名）"
                warnings_out.append(
                    "预检：{} 已存在（Id={}），按 add-version 追加版本 {}（既有 power/thrust "
                    "集合里写 Version=<版本名> 的 2×N 条曲线 + 缺失的版本元数据行）；"
                    "既有曲线版本：{}{}".format(
                        label, ident, versions_text,
                        "、".join(target.get("curve_versions") or []) or "（无）",
                        owner_note))
        elif policy == "skip":
            if not target.get("skip_ok"):
                blocking.append(
                    "{}：库内同名机型不能直接沿用（{}）——请选择「覆盖重建」或取消本次写入"
                    .format(label, target.get("reason") or "无法确认可用性"))
            else:
                warnings_out.append(
                    "预检：{} 跳过导入，沿用库内既有数据（Id={}，版本 {} 个，"
                    "功率/推力曲线 {} / {} 条{}）".format(
                        label, ident, int(target.get("version_count") or 0),
                        int(target.get("power_curve_rows") or 0),
                        int(target.get("thrust_curve_rows") or 0), owner_note))
        else:
            warnings_out.append(
                "预检：{} 将把旧行改名归档（~old-<8hex>）后用本次 .wtg 重建同名机型"
                "（新行归属当前写入账号 {}）；旧行 Id={} 与既有引用保留{}".format(
                    label, owner_login or "?", ident, owner_note))
    return blocking, warnings_out


def _preflight_object_targets(tables: dict, db: str) -> dict:
    """运行前只读预检：project/site/weather 三类「按名定位」的容器对象是否已存在。

    判据 owner 分别是各自的写者（probe_existing_target）；编排器只搬事实。
    这三类对象没有「vault 同名文件」维度，却同样会让重跑第一步就 CONFLICT；
    把它们纳入同一份预检/决策，是「已有对象可跳过」的前提。
    """
    targets: list[dict] = []
    for row in tables.get("project") or []:
        targets.append(project_io.probe_existing_target(db, row.get("name")))
    for row in tables.get("site") or []:
        targets.append(site_io.probe_existing_target(db, row.get("name")))
    for row in tables.get("weather") or []:
        targets.append(mw.probe_existing_target(db, row.get("name")))
    return {"checked": all(t.get("checked") for t in targets) if targets else True,
            "targets": targets}


def _evaluate_object_preflight(report: dict, policy: str,
                               owner_login: str = "") -> tuple[list[str], list[str]]:
    """把容器对象同名事实按 policy 折成 (blocking, warnings)。

    与 vault/机型预检同一套三类处置：
      · fail：命中即停链，让操作员明确选择；
      · skip：沿用既有对象（链级不调用写者），并把 OwnerId 接管到当前写入账号
        （否则私有对象在当前登录的 GUI 里仍然看不见）；
      · replace：能安全删除重建的（project/site 无从属）交给写者 --replace；
        不能删除重建的（weather/roughness、或有从属的 project/site）按 skip 沿用，
        并在预检里说明「覆盖请求已降级为沿用」。
    """
    blocking: list[str] = []
    warnings_out: list[str] = []
    if policy not in VAULT_ON_EXISTING_CHOICES:
        blocking.append("--vault-on-existing 只能是 {}（收到 {!r}）".format(
            "/".join(VAULT_ON_EXISTING_CHOICES), policy))
        return blocking, warnings_out
    kind_label = {"project": "工程", "site": "站点", "weather": "气象对象"}
    for target in report.get("targets") or []:
        kind = str(target.get("kind") or "")
        label = "{}{}「{}」".format(
            kind_label.get(kind, kind), "", target.get("name") or "")
        if not target.get("checked"):
            blocking.append("{}：同名预检失败（{}）".format(
                label, target.get("reason") or "unknown"))
            continue
        if not target.get("exists"):
            continue
        ident = str(target.get("id") or "")
        owner = str(target.get("owner_login") or "").strip() or "登录名未知"
        owner_note = "归属 {}（Id={}）".format(owner, target.get("owner_id") or "?")
        mismatch = bool(owner_login) and str(target.get("owner_login") or "") != owner_login
        if target.get("duplicate"):
            blocking.append("{}：{}——请先清理重复行或改用其它名称".format(
                label, target.get("reason") or "同名行不唯一"))
            continue
        if policy == "fail":
            blocking.append(
                "{}：库内已有同名对象（Id={}，{}）——请选择「跳过（沿用并接管归属）」"
                "或「覆盖/重建」后重跑，或取消本次写入（命令行等价："
                "--vault-on-existing skip / replace）".format(label, ident, owner_note))
            continue
        if policy == "replace" and target.get("replace_ok"):
            warnings_out.append(
                "预检：{} 将按覆盖重建处理（旧行删除后按本次数据重写，{}）".format(
                    label, owner_note))
            continue
        if not target.get("skip_ok"):
            blocking.append("{}：既有对象不能直接沿用（{}）".format(
                label, target.get("reason") or "可用性未确认"))
            continue
        takeover = ("；OwnerId 将接管为当前写入账号 {}（旧值进 rollback.sql）".format(
            owner_login) if mismatch else "")
        if policy == "replace":
            warnings_out.append(
                "预检：{} 不支持/不能删除重建，本次按「沿用」处理（Id={}，{}{}）".format(
                    label, ident, owner_note, takeover))
        else:
            warnings_out.append(
                "预检：{} 已存在（Id={}，{}），按跳过沿用、不重复创建{}".format(
                    label, ident, owner_note, takeover))
    return blocking, warnings_out


def _preflight_compute_targets(tables: dict, db: str,
                               default_site: Optional[str] = None) -> dict:
    """只读：本工作簿将建的 CFD / 综合对象在目标库里建到哪了、算完没有。

    纯提示面（不参与 skip/replace 决策、不阻断）：重跑时让人一眼看到
    「CFD 16 个已算完 16」「综合 4 个未算」这类事实，避免把已算完的当没算。
    状态解释归 mup_compute_wait（与计算等待门同一口径，ErrorCode 空串=无错误）；
    站点/工况解析沿用写者 mup_cfd_import._site_and_case（多工况必须显式 case，
    fail-closed），编排层不复制第二套解析。
    """
    groups: dict[tuple, dict] = {}

    def _group(site, case) -> dict:
        key = (str(site or ""), str(case or ""))
        return groups.setdefault(key, {
            "site": key[0], "case": key[1],
            "cfdExpected": 0, "cfdAuto": False, "synthesisExpected": 0,
        })

    for row in tables.get("cfd") or []:
        g = _group(row.get("site") or default_site, row.get("case"))
        dirs = str(row.get("directions") or "").strip()
        count = len([t for t in re.split(r"[,\s，]+", dirs) if t.strip()]) if dirs else 0
        if count:
            g["cfdExpected"] += count
        else:
            g["cfdAuto"] = True
    for row in tables.get("synthesis") or []:
        _group(row.get("site") or default_site,
               row.get("case"))["synthesisExpected"] += 1
    report: dict = {"checked": True, "groups": [], "reason": ""}
    try:
        import mup_compute_wait as wait_io
    except Exception as exc:  # noqa: BLE001 —— 状态面不可用不得阻断预检
        return {"checked": False, "groups": [],
                "reason": "计算状态模块不可用: {}".format(exc)}
    for g in groups.values():
        if not g["site"]:
            g["status"] = {"ok": False, "reason": "没有站点名，无法定位 Case"}
        else:
            try:
                g["status"] = wait_io.case_status_snapshot(
                    db, g["site"], g["case"] or None)
            except Exception as exc:  # noqa: BLE001 —— 预检摘要只作提示
                g["status"] = {"ok": False, "reason": str(exc)}
        report["groups"].append(g)
    report["checked"] = all(bool((g.get("status") or {}).get("ok"))
                            for g in report["groups"]) if report["groups"] else True
    return report


_COMPUTE_STATE_LABELS = (
    ("done", "已算完"), ("gaps", "算完但输出块不全"), ("running", "运行中"),
    ("pending", "未算"), ("unknown", "状态未知"), ("failed", "失败"),
    ("cancelled", "已取消"), ("bad_outputs", "输出块缺失"),
)


def format_compute_status_lines(report: Optional[dict]) -> list[str]:
    """把 _preflight_compute_targets 的结论折成人读行（预检告警与对话框共用一套口径）。

    只描述事实（已建/已算完/未算完/计划建几个），不构成阻断；读不到状态时明说
    「只做提示」，不让操作员误以为预检替他判了能不能跑。
    """
    if not report:
        return []
    if not report.get("checked") and not report.get("groups"):
        return ["计算状态读取未完成（{}）——只做提示，不影响本次处置".format(
            report.get("reason") or "unknown")]
    lines: list[str] = []
    for g in report.get("groups") or []:
        status = g.get("status") or {}
        who = g.get("site") or "?"
        if g.get("case"):
            who += " / 工况 " + str(g["case"])
        elif status.get("ok") and status.get("caseName"):
            # 工况列留空时由写者同款解析按站点定位；把解析到的工况标出来，
            # 免得「站点」与「站点 / 工况 X」两行看着像重复。
            who += " / 工况 {}（按站点自动解析）".format(status["caseName"])
        if not status.get("ok"):
            lines.append("「{}」：计算现状读取失败（{}）——只做提示，不影响处置"
                         .format(who, status.get("reason") or "unknown"))
            continue
        planned = []
        if g.get("cfdExpected"):
            planned.append("CFD {} 个".format(g["cfdExpected"]))
        elif g.get("cfdAuto"):
            planned.append("CFD 按自动风向（数量待解析）")
        if g.get("synthesisExpected"):
            planned.append("综合 {} 个".format(g["synthesisExpected"]))
        plan_text = "；本工作簿计划建 " + "、".join(planned) if planned else ""
        parts = []
        for key, title in (("cfd", "CFD"), ("synthesis", "综合")):
            info = status.get(key) or {}
            total = int(info.get("objects") or 0)
            if not total:
                parts.append("{} 库内尚未建立".format(title))
                continue
            counts = info.get("counts") or {}
            detail = "、".join("{} {}".format(label, counts.get(state, 0))
                              for state, label in _COMPUTE_STATE_LABELS
                              if counts.get(state, 0))
            parts.append("{} 库内已建 {} 个（{}）".format(title, total, detail or "无明细"))
            if key == "cfd" and counts.get("done", 0) < total:
                parts.append("CFD 还有 {} 个未算完（发送综合前必须全部算完）".format(
                    total - int(counts.get("done", 0))))
        lines.append("「{}」：{}{}".format(who, "；".join(parts), plan_text))
    return lines


def _object_reuse_gaps(tables: dict, report: dict, policy: str,
                       reuse_steps: dict) -> list[str]:
    """同一个 sheet 里「既有可沿用行」与「新建/不可重建行」混排 → 预检期停链。

    写者面没有「部分沿用」：project/site 的 skip 只会在同名冲突处报错，weather
    根本没有重建路径。链级沿用只能整表接管；所以混排必须在写任何行之前讲清楚，
    不能等链跑到中段才失败（那时前面步骤已经写了库）。
    """
    gaps: list[str] = []
    if policy not in ("skip", "replace"):
        return gaps
    kind_label = {"project": "工程", "site": "站点", "weather": "气象对象"}
    by_kind: dict[str, list[dict]] = {}
    for target in report.get("targets") or []:
        if target.get("checked") and target.get("exists") and not target.get("duplicate"):
            by_kind.setdefault(str(target.get("kind") or ""), []).append(target)
    for sheet, kind in (("project", "project"), ("site", "site"),
                        ("weather", "weather")):
        if not tables.get(sheet) or not by_kind.get(kind):
            continue
        if sheet in reuse_steps:
            continue
        rows_by_name = {str(r.get("name") or "") for r in tables.get(sheet) or []}
        names = [str(t.get("name") or "") for t in by_kind[kind]]
        if any(name not in rows_by_name for name in names):
            continue  # 预检对象与本次表不匹配（理论上不会发生），交给写者二次断言
        blocking_existing = [t for t in by_kind[kind]
                             if policy == "skip" or not t.get("replace_ok")]
        if not blocking_existing:
            continue  # replace 且全部可安全重建 → 写者逐行 --replace
        gaps.append(
            "{}：同名既有对象与新建对象混排（或既有对象不能安全重建），"
            "写者不支持「部分{}」——请把既有对象行单独成表分批跑，或改用其它名称后重跑"
            .format(kind_label.get(kind, kind),
                    "沿用" if policy == "skip" else "覆盖"))
    return gaps


def _turbine_takeover(turbine_report: dict, owner_id: str,
                      owner_login: str) -> Optional[dict]:
    """机型按 skip 沿用后，把 OwnerId 接管到当前写入账号（旧值进回滚）。

    机型写者的 skip 在解析 .wtg 之前就返回，链级它是唯一能补归属的地方；不补的话
    旧运行留下的私有机型在新登录的 GUI 里仍然看不见（与 project/site/weather/
    地形/粗糙度的 skip 语义对齐）。
    """
    if not owner_id:
        return None
    stmts: list[str] = []
    rollback: list[str] = []
    warnings_out: list[str] = []
    for target in turbine_report.get("targets") or []:
        if not (target.get("checked") and target.get("exists")
                and not target.get("duplicate") and target.get("skip_ok")):
            continue
        old_owner = str(target.get("owner_id") or "")
        if old_owner == owner_id:
            continue
        ident = str(target.get("id") or "")
        if not ident:
            continue
        stmts.append("UPDATE dbo.WTType SET OwnerId={} WHERE Id={};".format(
            mw._sql_literal(owner_id), mw._sql_literal(ident)))
        rollback.append("UPDATE dbo.WTType SET OwnerId={} WHERE Id={};".format(
            mw._sql_literal(old_owner), mw._sql_literal(ident)))
        warnings_out.append(
            "沿用机型「{}」：OwnerId 由 {} 接管为 {}（原值进 rollback.sql）".format(
                target.get("name"), target.get("owner_login") or old_owner or "?",
                owner_login or owner_id))
    if not stmts:
        return None
    return {"stmts": stmts, "rollback": rollback, "warnings": warnings_out}


def _build_reuse_steps(tables: dict, db: str, policy: str,
                       owner_id: str, owner_login: str,
                       object_report: dict, vault_report: dict,
                       default_site: Optional[str],
                       blockers: Optional[list[str]] = None) -> dict:
    """链级 skip 的执行计划：哪些 sheet 直接沿用既有对象、要补哪些归属/投影修正。

    只覆盖「写者没有自己的沿用路径」的三类容器（project/site/weather）与粗糙度；
    地形由写者自己 adopt（还要刷新 Epsg/Footprint 与挂载），机型写者本来支持 skip。
    ``blockers`` 非空时收「沿用无法确认」的原因：站点已有粗糙度挂载但与工作簿不同源
    （或探测失败），在预检期就停链，不让链跑到粗糙度步才撞写者冲突闸门。
    返回 {sheet: {"stmts": [...], "rollback": [...], "reason": str, "warnings": [...]}}。
    """
    reuse: dict[str, dict] = {}
    if policy not in ("skip", "replace"):
        return reuse
    by_key = {(str(t.get("kind")), str(t.get("name"))): t
              for t in object_report.get("targets") or []}
    specs = (("project", "project"), ("site", "site"), ("weather", "weather"))
    for sheet, kind in specs:
        rows = tables.get(sheet) or []
        if not rows:
            continue
        chosen: list[tuple[dict, dict]] = []
        usable = True
        for row in rows:
            target = by_key.get((kind, str(row.get("name") or "")))
            if not target or not target.get("exists") or target.get("duplicate") \
                    or not target.get("skip_ok"):
                usable = False
                break
            if policy == "replace" and target.get("replace_ok"):
                # 能安全删除重建的交给写者，链级不抢（保留写者的依赖二次断言）。
                usable = False
                break
            chosen.append((row, target))
        if not usable:
            continue
        stmts: list[str] = []
        rollback: list[str] = []
        warnings_out: list[str] = []
        table = {"project": "dbo.Projects", "site": "dbo.Sites",
                 "weather": "dbo.Climatologies"}[sheet]
        for row, target in chosen:
            ident = str(target.get("id") or "")
            if not ident:
                usable = False
                break
            if owner_id and str(target.get("owner_id") or "") != owner_id:
                stmts.append("UPDATE {} SET OwnerId={} WHERE Id={};".format(
                    table, mw._sql_literal(owner_id), mw._sql_literal(ident)))
                rollback.append("UPDATE {} SET OwnerId={} WHERE Id={};".format(
                    table, mw._sql_literal(target.get("owner_id") or ""),
                    mw._sql_literal(ident)))
                warnings_out.append(
                    "沿用 {}「{}」：OwnerId 由 {} 接管为 {}（原值进 rollback.sql）".format(
                        kind, target.get("name"), target.get("owner_login")
                        or target.get("owner_id") or "?", owner_login or owner_id))
            if sheet == "project":
                lat, lon = row.get("latitude"), row.get("longitude")
                if lat is not None and lon is not None:
                    new_lat, new_lon = float(lat), float(lon)
                    old_lat = target.get("latitude")
                    old_lon = target.get("longitude")
                    if old_lat is None or old_lon is None \
                            or abs(new_lat - old_lat) > 1e-9 \
                            or abs(new_lon - old_lon) > 1e-9:
                        stmts.append(
                            "UPDATE dbo.Projects SET Latitude={},Longitude={} WHERE Id={};"
                            .format(new_lat, new_lon, mw._sql_literal(ident)))
                        if old_lat is not None and old_lon is not None:
                            rollback.append(
                                "UPDATE dbo.Projects SET Latitude={},Longitude={} WHERE Id={};"
                                .format(old_lat, old_lon, mw._sql_literal(ident)))
                        warnings_out.append(
                            "沿用工程「{}」：经纬度刷新为本次项目参数 ({}, {})".format(
                                target.get("name"), new_lat, new_lon))
            if sheet == "site":
                epsg = row.get("epsg")
                wkt = terrain_io.build_prefixed_gk_wkt(int(epsg)) \
                    if epsg not in (None, "") else None
                if wkt and str(target.get("projection") or "") != wkt:
                    stmts.append(
                        "UPDATE dbo.Sites SET Projection=" + mw._sql_text(wkt) +
                        " WHERE Id=" + mw._sql_literal(ident) + ";")
                    old_proj = str(target.get("projection") or "")
                    old_sql = (mw._sql_text(old_proj)
                               if old_proj.strip() and old_proj.strip().upper() != "NULL"
                               else "NULL")
                    rollback.append("UPDATE dbo.Sites SET Projection=" + old_sql +
                                    " WHERE Id=" + mw._sql_literal(ident) + ";")
                    warnings_out.append(
                        "沿用站点「{}」：投影按本次 EPSG:{} 修正（原 WKT 进 rollback.sql）"
                        .format(target.get("name"), epsg))
        if not usable:
            continue
        reuse[sheet] = {
            "stmts": stmts, "rollback": rollback,
            "reason": "库内已有同名对象，按 {} 沿用（不新建；{}）".format(
                "跳过" if policy == "skip" else "覆盖请求降级为沿用",
                "、".join("{}={}".format(r.get("name"), by_key[(
                    kind, str(r.get("name") or ""))].get("id")) for r, _ in chosen)),
            "warnings": warnings_out,
        }
    # 粗糙度：写者没有库内沿用路径；链级沿用前必须确认站点已挂着同一条 File。
    # 2026-12-01：除 --tif 行外，--geodata 行（库内已登记条目、内网常见形态）
    # 也走同一条判据；数据文件/对照表/单位/密度/数值信息全部一致才算「同源已挂载」，
    # 任何一项明确不一致都保持 fail-closed（交给写者的冲突闸门讲清楚）。
    rough_rows = tables.get("roughness") or []
    if rough_rows:
        vault_targets = [t for t in (vault_report.get("targets") or [])
                         if t.get("kind") == "roughness" and t.get("tif_ok", True)]
        by_title = {str(t.get("title") or ""): t for t in vault_targets
                    if t.get("existing_exists")}
        chosen: list[dict] = []
        usable = True
        for row in rough_rows:
            site = row.get("site") or default_site
            if row.get("tif"):
                title = str(row.get("title") or Path(str(row["tif"])).stem)
                target = by_title.get(title)
                if not target or not target.get("existing_skip_ok"):
                    usable = False
                    break
                mount = roughness_io.existing_file_mount(
                    db, str(target.get("existing_file_id") or ""), str(site or ""),
                    case=row.get("case"), verify_case=True)
                if not mount.get("checked") or not mount.get("mounted"):
                    if blockers is not None and (not mount.get("checked")
                                                 or mount.get("site_has_mount")):
                        blockers.append(
                            "粗糙度沿用无法确认（tif）：站点「{}」{}；请改选"
                            "「覆盖（重建）」/「失败」或修正后重跑".format(
                                site or "?",
                                ("已有粗糙度挂载但未通过本 Case 确认——"
                                 + (mount.get("reason") or "unknown"))
                                if mount.get("checked") else
                                ("挂载探测失败——" + (mount.get("reason") or "unknown"))))
                    usable = False
                    break
                chosen.append({
                    "title": title,
                    "geodata_id": str(target.get("existing_geodata_id") or ""),
                    "owner_id": str(target.get("existing_owner_id") or ""),
                    "owner_login": str(target.get("existing_owner_login") or ""),
                    "env_id": str(mount.get("env_id") or ""),
                    "note": "",
                })
            elif row.get("geodata"):
                probe = roughness_io.existing_geodata_mount(
                    db, str(row["geodata"]), row.get("index-file"), str(site or ""),
                    info_type=row.get("info-type"), unit=row.get("unit"),
                    density=row.get("density"), case=row.get("case"),
                    allow_info_mismatch=row.get("allow-info-mismatch"))
                if not probe.get("checked") or not probe.get("equivalent"):
                    if blockers is not None and (not probe.get("checked")
                                                 or probe.get("mounted")
                                                 or probe.get("site_has_mount")):
                        blockers.append(
                            "粗糙度沿用无法确认同源：站点「{}」{}；请改选"
                            "「覆盖（重建）」/「失败」或修正工作簿后重跑".format(
                                site or "?",
                                ("已有的粗糙度挂载与本次不一致——"
                                 + (probe.get("reason") or "unknown"))
                                if probe.get("checked") else
                                ("挂载探测失败——" + (probe.get("reason") or "unknown"))))
                    usable = False
                    break
                chosen.append({
                    "title": str(probe.get("geodata_title") or row["geodata"]),
                    "geodata_id": str(probe.get("geodata_id") or ""),
                    "owner_id": str(probe.get("owner_id") or ""),
                    "owner_login": "",
                    "env_id": str(probe.get("env_id") or ""),
                    "note": str(probe.get("note") or ""),
                })
            else:
                # OGC 源（--source）不在链级沿用覆盖内：让写者的冲突闸门把话讲清楚。
                usable = False
                break
        if usable and chosen:
            stmts: list[str] = []
            rollback: list[str] = []
            warnings_out: list[str] = []
            for item in chosen:
                if item["note"]:
                    warnings_out.append(item["note"])
                gid = item["geodata_id"]
                if not gid:
                    continue
                if owner_id and item["owner_id"] != owner_id:
                    old_sql = (mw._sql_literal(item["owner_id"])
                               if item["owner_id"] else "NULL")
                    stmts.append("UPDATE dbo.GeoData SET OwnerId={} WHERE Id={};".format(
                        mw._sql_literal(owner_id), mw._sql_literal(gid)))
                    rollback.append("UPDATE dbo.GeoData SET OwnerId={} WHERE Id={};".format(
                        old_sql, mw._sql_literal(gid)))
                    warnings_out.append(
                        "沿用粗糙度「{}」：OwnerId 由 {} 接管为 {}".format(
                            item["title"], item["owner_login"] or item["owner_id"] or "?",
                            owner_login or owner_id))
            reuse["roughness"] = {
                "stmts": stmts, "rollback": rollback,
                "reason": ("库内已有同源粗糙度登记且站点已挂载（EnvironmentData={}），"
                           "按{}沿用（不新建/不重复挂载）").format(
                    chosen[0]["env_id"] or "?",
                    "跳过" if policy == "skip" else "覆盖请求降级为沿用"),
                "warnings": warnings_out,
            }
    return reuse


def _site_declared_in_workbook(tables: dict, site: str) -> bool:
    """本工作簿 site 页是否声明了该站点（apply 时 site 步会在下游步之前创建它）。"""
    name = str(site or "").strip()
    if not name:
        return False
    return any(str(row.get("name") or "").strip() == name
               for row in tables.get("site") or [])


def _declared_element_labels(tables: dict, site: str, case: str,
                             default_site: Optional[str]) -> dict[str, int]:
    """本工作簿会建的元素 label → 出现次数（同站点/同案例口径，与写者解析作用域一致）。

    预检用：dry-run 不写库，更早步骤的产物当刻不在库里；只要本工作簿声明了该
    label，就把它归入「待更早步骤创建」而不是「缺元素」。两个来源：
      · element sheet 的 mast/turbine/result 行；
      · mapping sheet 的绘图行（2026-11-26 起 mapping 排在 config 之前，绘图 label
        可以直接写进 config.elements——这正是 MUP GUI 的次序）。
    同 label 出现两次说明工作簿自己就有歧义（写者按同名跨类型拒），预检据此报 blocking。
    """
    counts: dict[str, int] = {}
    wanted_case = str(case or element_io.DEFAULT_CASE_NAME)
    for row in tables.get("element") or []:
        row_site = str(row.get("site") or default_site or "")
        if site and row_site and row_site != site:
            continue
        if str(row.get("case") or element_io.DEFAULT_CASE_NAME) != wanted_case:
            continue
        label = str(row.get("label") or "").strip()
        if label:
            counts[label] = counts.get(label, 0) + 1
    # mapping 没有 case 列：绘图行按站点作用域归属，落进该站点的默认案例（与
    # mup_mapping_import 的站点→案例解析同口径）。
    for row in tables.get("mapping") or []:
        row_site = str(row.get("site") or default_site or "")
        if site and row_site and row_site != site:
            continue
        label = str(row.get("label") or "").strip()
        if label:
            counts[label] = counts.get(label, 0) + 1
    return counts


def _config_step_precheck(tables: dict, db: str,
                          default_site: Optional[str],
                          reader: Optional[Callable] = None,
                          on_existing: str = "fail") -> dict:
    """config 步的只读运行前预检（0 行也跑：给出「为什么没有行」的业务解释）。

    判据 owner 是 `mup_element_import.precheck_config`（与写者 `build_config_plan`
    共用解析/冲突判据）；编排器只负责把工作簿侧事实喂进去、把 blocking 汇总成链级
    预检项。全程只读：不写库、不写盘、不发计算。
    """
    rows = tables.get("config") or []
    report: dict = {
        "step": "config", "rows": len(rows), "status": "no_rows",
        "ok": True, "blocking": [], "warnings": [], "items": [],
        "preview": [],
        "created_configs": [], "skip_kind": "", "reason": "",
    }
    if not rows:
        return report
    for row in rows:
        site = str(row.get("site") or default_site or "")
        case = str(row.get("case") or element_io.DEFAULT_CASE_NAME)
        name = str(row.get("name") or "").strip()
        labels = _declared_element_labels(tables, site, case, default_site)
        # 同 label 出现多次：工作簿自己就分不清是哪一个元素（写者按同名跨类型拒）。
        ambiguous_local = {label for label, count in labels.items() if count > 1}
        replace = bool(row.get("replace")) or on_existing == "replace"
        try:
            item = element_io.precheck_config(
                db, name, _split_element_list(row.get("elements")),
                site=site or None, case=case, replace=replace,
                declared_element_keys=[label for label in labels if label not in ambiguous_local],
                site_will_be_created=_site_declared_in_workbook(tables, site),
                query_rows=reader, on_existing=on_existing)
        except Exception as exc:  # noqa: BLE001 — 预检自身异常不得打断链（写者会再判）
            item = {"step": "config", "config_name": name, "site": site, "case": case,
                    "ok": True, "blocking": [], "notes": [], "status": "unknown",
                    "existing_behavior": "unknown", "resolved_elements": [],
                    "pending_elements": [], "missing_elements": [],
                    "ambiguous_elements": [], "duplicated_elements": [],
                    "existing_config_ids": [],
                    "message": "预检未完成：{}（写者会在本步再判）".format(exc)}
        item["row"] = row.get("_row")
        item["scope"] = {"site": site, "case": case}
        for label in sorted(ambiguous_local):
            item["blocking"].append(
                "元素 label「{}」在 element 页出现 {} 次（同站点/同案例）：同名跨类型"
                "无法自动定位，请在 elements 列改填元素 Id 或先在 element 页消歧"
                .format(label, labels[label]))
            item["ok"] = False
            if item.get("status") != "blocked":
                item["status"] = "blocked"
                item["message"] = "；".join(item["blocking"])
        report["items"].append(item)
        # 预检没完成（读库失败/自身异常）时预览必须是未知（None），不能把「没算出来」
        # 显示成 0 个元素、无绘图——下游会误判配置内容。
        unknown = item.get("status") == "unknown"
        report["preview"].append({
            "row": row.get("_row"), "config_name": name, "site": site, "case": case,
            "element_count": None if unknown else len(item.get("resolved_elements") or []),
            "element_counts": None if unknown else dict(item.get("element_counts") or {}),
            "contains_mapping": None if unknown else bool(item.get("contains_mapping")),
            "existing_behavior": item.get("existing_behavior"),
            "existing_diff": item.get("existing_diff"),
        })
        if item.get("existing_diff") and item.get("existing_behavior") == "replace":
            d = item["existing_diff"]
            report["warnings"].append(
                "config 第 {} 行「{}」replace 将先删后建：库内 {} 个 → 本次 {} 个"
                "（新增 {}、移除 {}、保持 {}）".format(
                    row.get("_row"), name, d["old_count"], d["new_count"],
                    len(d["added"]), len(d["removed"]), d["same_count"]))
        if name:
            report["created_configs"].append(
                {"site": site, "name": name, "row": row.get("_row")})
        report["blocking"].extend(
            "config 第 {} 行：{}".format(row.get("_row"), message)
            for message in item["blocking"])
        report["warnings"].extend(item.get("notes") or [])
        # 未给 case 且 site 页声明了非默认案例：写者按 WT 建，mapping 按站点案例解析，
        # 两处可能对不上——提前提示（不拦，写者会给出更具体的拒绝）。
        if not row.get("case"):
            site_row = next((item for item in tables.get("site") or []
                             if str(item.get("name") or "").strip() == site), None)
            declared_case = str((site_row or {}).get("case-name") or "").strip()
            if declared_case and declared_case != element_io.DEFAULT_CASE_NAME:
                report["warnings"].append(
                    "config 第 {} 行未给 case：写者默认案例 {}，而 site 页声明的是 {}"
                    "——请显式填 case 列".format(
                        row.get("_row"), element_io.DEFAULT_CASE_NAME, declared_case))
    # 同名配置冲突单独结一张表：总控台据此把「跳过/覆盖」选择摆到本次失败之前，
    # 而不是让操作员删 config 行或带 replace 盲重跑。判据仍来自 precheck_config。
    report["collisions"] = []
    for item in report["items"]:
        if not item.get("blocking") or not item.get("existing_config_ids"):
            continue
        scope = item.get("scope") or {}
        report["collisions"].append({
            "row": item.get("row"),
            "config_name": item.get("config_name") or "",
            "site": scope.get("site") or "",
            "case": scope.get("case") or "",
            "existing_ids": [str(i) for i in item.get("existing_config_ids") or []],
            "existing_diff": item.get("existing_diff"),
            "skip_ok": bool(item.get("skip_ok")),
            "replace_ok": bool(item.get("replace_ok")),
            "message": "；".join(item.get("blocking") or []),
        })
    report["ok"] = not report["blocking"]
    any_pending = any(item.get("status") == "pending" for item in report["items"])
    any_unknown = any(item.get("status") == "unknown" for item in report["items"])
    report["status"] = ("blocked" if report["blocking"]
                        else ("pending" if any_pending
                              else ("unknown" if any_unknown else "ready")))
    report["message"] = ("全部 {} 行配置通过只读预检".format(len(rows))
                         if report["ok"] else "；".join(report["blocking"]))
    if report["ok"] and any_pending:
        report["message"] += "（部分元素待本链更早的 element 步创建；dry-run 不写库）"
    elif report["ok"] and any_unknown:
        report["message"] += "（读通道未完成，预检不阻断；写者会在本步再判）"
    return report


def _mapping_config_ref_prechecks(tables: dict, db: str, default_site: Optional[str],
                                  created_configs: list[dict],
                                  reader: Optional[Callable] = None
                                  ) -> tuple[list[str], list[str], list[dict]]:
    """mapping 页 `config-name` 的交叉一致性预检 → (blocking, warnings, items)。

    写者 `mup_mapping_import` 在 link_configuration=True 时调
    `mup_element_import._require_config` **fail-closed**：配置不存在 ⇒ 本步失败。
    旧编排器只在 mapping 步才暴露这条——apply 时 element/config 步已经写过库，用户
    看到的是链中段失败。这里提前到运行前预检：
      · 本工作簿 element config-create 会建的配置 ⇒ 通过（element 步仍在 mapping 之前）；
      · **config 页会建的配置 ⇒ 本行阻塞**（2026-11-26 起 config 排在 mapping 之后，
        绘图步跑时它还不存在）。旧工作簿要迁移：把绘图 label 写进该配置的 elements
        列，并删掉 mapping 的 config-name（或者改成库内已有配置名）；
      · site 页声明的新站点 + 默认配置 CaseElementConfiguration ⇒ site 步创建，通过；
      · 其余 → 只读查库（owner `precheck_mapping_config`）：存在则「沿用库内配置」，
        不存在即 blocking 并点名 mapping 行；
      · 判不了（站点/案例不在库、读库失败）⇒ 提示不拦（不把 unknown 升级成缺配置）。
    """
    blocking: list[str] = []
    warnings: list[str] = []
    items: list[dict] = []
    created = {(str(item.get("site") or "").casefold(),
                str(item.get("name") or "").casefold())
               for item in created_configs or []}
    for row in tables.get("mapping") or []:
        name = str(row.get("config-name") or "").strip() or element_io.DEFAULT_CONFIG_NAME
        if row.get("no-link"):
            items.append({"row": row.get("_row"), "config_name": name,
                          "decision": "no-link", "message": "no-link=true：本行不挂配置"})
            continue
        site = str(row.get("site") or default_site or "")
        site_row = next((item for item in tables.get("site") or []
                         if str(item.get("name") or "").strip() == site), None)
        case = str((site_row or {}).get("case-name") or "").strip() \
            or element_io.DEFAULT_CASE_NAME
        key = (site.casefold(), name.casefold())
        if key in created:
            # 2026-11-26：config 步排在 mapping 之后，所以本工作簿 config 页要建的配置
            # 在绘图步跑时还不存在 —— 写者的 _require_config 会拒。旧工作簿（生成器
            # 2026-11-25 及更早版本会写 mapping.config-name=Mapping）必须迁移。
            items.append({"row": row.get("_row"), "config_name": name,
                          "decision": "created-after-mapping",
                          "message": "该配置由本工作簿 config 步创建，但 config 现在排在 "
                                     "mapping 之后"})
            if not str(row.get("label") or "").strip():
                blocking.append(
                    "mapping 第 {} 行 config-name「{}」由本工作簿 config 步创建，但本行"
                    "没有 label：新顺序下 config 步要用绘图元素的 label 才能把它写进该"
                    "配置。修法：给本行填 label，并把该 label 加进 config 页「{}」的 "
                    "elements 列".format(row.get("_row"), name, name))
            else:
                blocking.append(
                    "mapping 第 {} 行 config-name「{}」由本工作簿 config 步创建——2026-11-26 "
                    "起 config 排在 mapping 之后，绘图步跑时该配置还不存在（写者 "
                    "--config-name 缺配置即拒）。修法：把绘图 label「{}」加进 config 页"
                    "「{}」的 elements 列，并删掉本行的 config-name（留空＝挂默认配置）"
                    "；新版工作簿生成器已自动这样生成".format(
                        row.get("_row"), name, row.get("label"), name))
            continue
        if (name.casefold() == element_io.DEFAULT_CONFIG_NAME.casefold()
                and _site_declared_in_workbook(tables, site)):
            items.append({"row": row.get("_row"), "config_name": name,
                          "decision": "site-default-config",
                          "message": "site 步会为新建站点创建默认配置"})
            continue
        try:
            facts = element_io.precheck_mapping_config(
                db, name, site=site or None, case=case, query_rows=reader)
        except Exception as exc:  # noqa: BLE001 — 预检自身异常不得打断链
            facts = {"config_name": name, "checked": False, "exists": None,
                     "config_ids": [], "available": "",
                     "error": "预检未完成：{}".format(exc),
                     "message": "预检未完成：{}".format(exc)}
        item = {"row": row.get("_row"), "config_name": name}
        item.update(facts)
        items.append(item)
        if not facts.get("checked"):
            warnings.append(
                "mapping 第 {} 行 config-name「{}」：无法预检（{}）——写者会在本步再判"
                .format(row.get("_row"), name, facts.get("error") or "unknown"))
            continue
        if facts.get("exists"):
            warnings.append(
                "mapping 第 {} 行 config-name「{}」：沿用库内既有配置".format(
                    row.get("_row"), name))
            continue
        blocking.append(
            "mapping 第 {} 行 config-name「{}」在目标案例里不存在（{}）；本工作簿既没有 "
            "config 页行、也没有 element config-create 声明要建它——绘图步会 fail-closed "
            "（mup_mapping_import 用 --config-name 挂配置，缺配置即拒）。"
            "修法：给 config 页补一行「{}」，或在该行加 no-link=true（明确只写绘图元素），"
            "或改填库内已有配置名".format(
                row.get("_row"), name, facts.get("message") or "库内查无此配置", name))
    return blocking, warnings, items


def _mapping_same_location_prechecks(tables: dict, db: str, default_site: Optional[str],
                                     reader: Optional[Callable] = None,
                                     on_existing: str = "fail"
                                     ) -> tuple[list[str], list[str], list[dict]]:
    """mapping 行「站内已有同图（坐标+高度完全相同）但 Label 不同」的只读预检。

    2026-12-02 内网：重跑时 GUI/早期命名的 ``Mapping1`` 与工作簿的 ``Mapping(1)``
    被写者当成两张图（旧查重只比 Label），于是又建出一个重叠网格；MUP 判「两个
    坐标相同的绘图必须有不同的绘图高度」，综合按元素 Id 找 CFD 结果也只命中一张
    （另一张的 Surf 不存在 → source=null）。判据 owner 是写者
    ``mup_mapping_import.same_location_drawings``（复用其 _same_quad：HZ 类型、
    原点、两条边、步数、步长、高度全等），编排器不重新解释几何。

    · 站内已有多张同图 → 总是 blocking（写者 skip 也只会 CONFLICT：无法确定沿用谁）；
    · 恰好一张、Label 与工作簿不同 → ``skip`` 时只提示「将沿用该行」（label 留空保留
      原名，给了不同 label 才改名），``fail`` 时 blocking（写者会 CONFLICT，且此时
      前置步骤已写过库）；
    · 判不了（站点不在库、读库失败、行缺几何）⇒ 只提示，不把 unknown 升级成冲突。
    """
    blocking: list[str] = []
    warnings: list[str] = []
    items: list[dict] = []
    for row in tables.get("mapping") or []:
        site = str(row.get("site") or default_site or "").strip()
        label = str(row.get("label") or "").strip()
        item = {"kind": "same-location", "row": row.get("_row"),
                "site": site, "label": label}
        items.append(item)
        if not site:
            item.update({"decision": "no-site", "checked": False})
            continue
        try:
            spec = mapping_io.MappingSpec.from_row(row, site=site)
        except (TypeError, ValueError) as exc:
            item.update({"decision": "incomplete", "checked": False,
                         "error": "坐标不可解析：{}".format(exc)})
            continue
        if spec is None:
            item.update({"decision": "incomplete", "checked": False,
                         "error": "行缺绘图几何或高度，写者会在 mapping 步报输入不合法"})
            continue
        try:
            site_row, _res = mapping_io._resolve_site(db, site, query_rows=reader)
        except Exception as exc:  # noqa: BLE001 — 预检自身异常不得打断链
            item.update({"decision": "unknown", "checked": False,
                         "error": "站点解析失败：{}".format(exc)})
            warnings.append(
                "mapping 第 {} 行：站内重叠网格预检未完成（站点解析失败：{}）——"
                "写者会在 mapping 步再判".format(row.get("_row"), exc))
            continue
        if site_row is None:
            item.update({"decision": "site-not-in-db", "checked": False})
            if _site_declared_in_workbook(tables, site):
                continue      # site 步会新建本站：库里没有旧绘图可言
            warnings.append(
                "mapping 第 {} 行：站内重叠网格预检未完成（目标库里找不到站点「{}」）"
                .format(row.get("_row"), site))
            continue
        try:
            same = mapping_io.same_location_drawings(
                db, site_row["id"], spec, query_rows=reader)
        except Exception as exc:  # noqa: BLE001
            item.update({"decision": "unknown", "checked": False,
                         "error": "读站内绘图失败：{}".format(exc)})
            warnings.append(
                "mapping 第 {} 行：站内重叠网格预检未完成（读绘图几何失败：{}）——"
                "写者会在 mapping 步再判".format(row.get("_row"), exc))
            continue
        item.update({"checked": True, "same_location": same,
                     "on_existing": on_existing})
        if not same:
            item["decision"] = "ok"
            continue
        listing = "、".join("「{}」({})".format(entry["label"] or "(未命名)", entry["id"])
                           for entry in same)
        if len(same) > 1:
            item["decision"] = "multiple-overlapping"
            blocking.append(
                "mapping 第 {} 行：站内已有 {} 张坐标与高度完全相同的绘图：{}。MUP 判"
                "它们重叠冲突（坐标相同的绘图必须有不同的绘图高度），综合按元素 Id 找 "
                "CFD 结果也只命中其中一张（另一张的 Surf 不存在 → source=null）。"
                "先删掉多余的、只留 CFD 结果里那张（见 send-mapping 的 "
                "surf_element_ids），再重跑".format(row.get("_row"), len(same), listing))
            continue
        adopt = same[0]
        if label and adopt["label"] == label:
            item["decision"] = "same-label"   # 同名同图：写者 skip/update 自己处理
            continue
        wanted = label or "(留空=保留原名)"
        if on_existing == "skip":
            item["decision"] = "will-adopt"
            warnings.append(
                "mapping 第 {} 行：站内已有坐标与高度完全相同的绘图「{}」({})，Label 与"
                "工作簿要建的「{}」不同——绘图步会沿用它（本行 label 留空则保留原名，"
                "给了不同 label 才改名；不新建重叠网格，旧值/原名进 rollback.sql）。"
                "若那张图正是 CFD 结果里的绘图，这就是期望行为".format(
                    row.get("_row"), adopt["label"] or "(未命名)", adopt["id"], wanted))
            continue
        item["decision"] = "conflict"
        blocking.append(
            "mapping 第 {} 行：站内已有坐标与高度完全相同的绘图「{}」({})，只是 Label 与"
            "工作簿要建的「{}」不同——绘图步会 CONFLICT（新建就是第二张重叠网格）。"
            "修法：① 把本行 label 改成「{}」沿用同一张图，或用 --vault-on-existing skip "
            "让写者沿用它；② 确实要第二张图就把高度或范围改开".format(
                row.get("_row"), adopt["label"] or "(未命名)", adopt["id"], wanted,
                adopt["label"] or "(留空)"))
    return blocking, warnings, items


def _nearest_existing_dir(path: Path) -> Optional[Path]:
    current = path
    while True:
        try:
            if current.exists():
                return current
        except OSError:
            return None
        parent = current.parent
        if parent == current:
            return None
        current = parent


def _check_output_dir(path_text: str, apply: bool) -> dict:
    """只读判「导出输出/下载目录」是否可用。

    dry-run 只判「存在且是目录」或「父链可创建」（不写任何探测文件）；apply 才用
    临时文件探可写性并立即删除（任务口径允许的写探测；不写 vault、不写库）。
    """
    text = str(path_text or "").strip()
    if not text:
        return {"ok": False, "detail": "输出目录为空（output-dir 缺失）"}
    path = Path(text)
    try:
        exists = path.exists()
    except OSError as exc:
        return {"ok": False, "detail": "输出目录不可访问：{}（{}）".format(text, exc)}
    if exists:
        if not path.is_dir():
            return {"ok": False, "detail": "输出目录路径存在但不是目录：{}".format(text)}
        if apply:
            try:
                import tempfile as _tempfile
                with _tempfile.NamedTemporaryFile(dir=str(path), prefix=".wt_probe_",
                                                  delete=True):
                    pass
            except OSError as exc:
                return {"ok": False, "detail": "输出目录不可写：{}（{}）".format(text, exc)}
            return {"ok": True, "detail": "目录存在且可写：{}".format(text)}
        return {"ok": True, "detail": "目录存在（dry-run 不写探测文件）：{}".format(text)}
    anchor = _nearest_existing_dir(path)
    if anchor is None or not anchor.is_dir():
        return {"ok": False,
                "detail": "输出目录及其父链都不可用（写者 apply 时会创建目录，但父链不成立）：{}"
                          .format(text)}
    return {"ok": True,
            "detail": "目录尚不存在，父目录可用（写者 apply 时创建）：{}".format(text)}


def _same_path(left, right) -> bool:
    """两段路径是否指向同一目录（大小写不敏感平台按 normcase 收敛）。"""
    try:
        return os.path.normcase(os.path.abspath(str(left))) == \
            os.path.normcase(os.path.abspath(str(right)))
    except (OSError, ValueError):
        return False


def _output_dirs_mixing(out_dir, output_dirs: list[str]) -> list[str]:
    """返回与链路中间件目录相同的导出目录清单（文件隔离报错用）。

    判据只比目录身份，不看文件名：链路中间件（manifest/计划/回滚/work dirs/
    发送回执/导出 journal+fetch）与导出交付物落在同一目录就是混放。
    """
    if out_dir is None:
        return []
    seen: list[str] = []
    for dir_text in output_dirs or ():
        if not str(dir_text or "").strip():
            continue
        if _same_path(out_dir, dir_text) and str(dir_text) not in seen:
            seen.append(str(dir_text))
    return seen


def _export_step_precheck(rows: list[dict], *, db: str, vault_root,
                          out_dir: Path, apply: bool, default_site: Optional[str],
                          base_dirs: list[Path],
                          allow_production_vault_readonly: bool,
                          page_empty: bool = False) -> dict:
    """export-result 步的只读前置预检（0 行也跑）。

    0 行时工作簿没有 output-dir/case/synthesis 可读，预检给「能查的都查了」的结论：
      · vault：可接通？生产 vault 只读守卫口径不变（copy_vault_verdict，不改判据）；
      · 输出目录：用本次 `--out-dir`（产物目录）判存在/可创建/（apply 才）可写；
      · Case：无导出行 ⇒ 无令牌可解析，如实记「不适用」而不是判失败；
      · server-result：无导出行 ⇒ 不适用。
    有行时只做静态行解析 + vault/目录事实，身份链仍归本步执行通道（fail-closed）。
    """
    rows_state = "导出结果页只有表头、没有数据行" if page_empty         else "本工作簿未声明导出结果行"
    report: dict = {
        "step": "export-result", "rows": len(rows), "ok": True, "status": "ready",
        "checks": [], "blocking": [], "notes": [], "vault": {},
        "output_dirs": [], "cases": [], "server_result_rows": 0, "reason": "",
    }

    # --- vault ------------------------------------------------------------------
    vault_check: dict = {"name": "vault", "ok": None, "detail": ""}
    if not vault_root:
        vault_check["detail"] = ("未提供 vault 根（--vault-root）：本次无导出行时不检查；"
                                 "加了导出行时写者会以「缺少 vault 根」拒绝")
    else:
        verdict_name = "ok"
        if not allow_production_vault_readonly:
            try:
                import mup_paths
                verdict, detail = mup_paths.copy_vault_verdict(
                    vault_root, _production_vault_root())
            except Exception as exc:  # noqa: BLE001 — 预检自身的判定失败不得打断链
                verdict, detail = "unknown-error", str(exc)
            if verdict != "ok":
                verdict_name = "prod-guard"
                vault_check["ok"] = False
                vault_check["detail"] = (
                    "vault 指向/无法证明不是生产 vault（{}）；真导出会被 export 通道拒绝"
                    "（如确需只读导出生产源，显式加 --allow-production-vault-readonly）"
                    .format(detail or verdict))
        if vault_check["ok"] is None:
            if mvw.is_ftp_uri(str(vault_root)):
                backend = None
                try:
                    backend = mvw.build(vault_root, require_dir=False)
                    probed = mvw.probe_exists(backend, ".wt_export_precheck_probe")
                    if probed.get("error"):
                        vault_check["ok"] = False
                        vault_check["detail"] = "vault 不可达（FTP：{}）".format(
                            probed["error"])
                    else:
                        vault_check["ok"] = True
                        vault_check["detail"] = "vault 可接通（FTP：{}）".format(
                            probed.get("uri") or vault_root)
                except (mvw.VaultError, OSError) as exc:
                    vault_check["ok"] = False
                    vault_check["detail"] = "vault 不可达（FTP 配置/连接失败：{}）".format(exc)
                finally:
                    if backend is not None:
                        try:
                            backend.close()
                        except Exception:  # noqa: BLE001 — 关闭失败不改变结论
                            pass
            else:
                try:
                    is_dir = Path(str(vault_root)).is_dir()
                except OSError:
                    is_dir = False
                vault_check["ok"] = bool(is_dir)
                vault_check["detail"] = (
                    "vault 目录存在：{}".format(vault_root) if is_dir
                    else "vault 不可达：本地 vault 目录不存在或不可访问：{}".format(vault_root))
        report["vault"] = {"root": str(vault_root), "guard": verdict_name,
                           "ok": vault_check["ok"], "detail": vault_check["detail"]}
    report["checks"].append(vault_check)

    # --- 输出目录 ---------------------------------------------------------------
    output_dirs: list[str] = []
    if rows:
        for row in rows:
            job, static_error = _export_job_from_row(row, default_site, base_dirs)
            if static_error:
                report["notes"].append(
                    "export-result 第 {} 行静态解析失败（本步会 fail-closed）：{}".format(
                        row.get("_row"), static_error))
                continue
            output_dirs.append(str(job["output_dir"]))
            report["cases"].append({"row": row.get("_row"),
                                    "case_token": job["case_token"]})
            if job.get("server_result"):
                report["server_result_rows"] += 1
    else:
        output_dirs.append(str(out_dir))
    seen_dirs: set[str] = set()
    for dir_text in output_dirs:
        if dir_text in seen_dirs:
            continue
        seen_dirs.add(dir_text)
        dir_check = {"name": "output-dir", "path": dir_text}
        dir_check.update(_check_output_dir(dir_text, apply))
        report["checks"].append(dir_check)
        report["output_dirs"].append(dir_text)

    # --- 文件隔离（2026-12-08 用户口径）-----------------------------------------
    # 链路中间件（manifest/计划/回滚/work dirs/发送回执/导出 journal+fetch）落在
    # `--out-dir`；导出交付物落在各行 output-dir。两者相同 ⇒ 中间件会和综合结果
    # 混放。不做静默纠正（用户的 output-dir 是显式选择），但必须把话说清楚。
    mixing = _output_dirs_mixing(out_dir, output_dirs)
    if mixing:
        report["checks"].append({
            "name": "file-isolation", "ok": None,
            "detail": ("导出目录与链路中间件目录相同：{}。导出物会落在这个目录根，"
                       "manifest/_server_fetch/apply 等中间件也会落在这里，两类文件"
                       "仍会混放；GUI 全链已自动把它们分开（交付目录 vs "
                       "`<交付目录>/_链路中间`），CLI 请给导出行的 output-dir 一个"
                       "独立目录，或把 --out-dir 指到中间件目录。".format("；".join(mixing)))})
        report["notes"].append(
            "导出目录与链路中间件目录相同（{}）：本次不拦，但文件会混放，"
            "请改用独立的交付目录。".format("；".join(mixing)))

    # --- Case / server-result 通道 ----------------------------------------------
    if rows:
        report["checks"].append({
            "name": "case", "ok": None,
            "detail": "已静态解析出 {} 个 Case 令牌；身份链解析（resolve_case_prefix，"
                      "多 Case 不给兜底）归本步执行通道".format(len(report["cases"]))})
        report["checks"].append({
            "name": "server-result", "ok": None,
            "detail": ("{} 行声明 server-result：dry-run 只读元数据，apply 经宿主 fetch "
                       "下载到 <out-dir>/_server_fetch（链路中间件目录；无 --out-dir "
                       "时回落到各输出目录）".format(
                           report["server_result_rows"]))
            if report["server_result_rows"] else "本工作簿没有 server-result 行"})
    else:
        report["checks"].append({
            "name": "case", "ok": None,
            "detail": "{}：无 Case 令牌可解析（不适用，不是失败）".format(rows_state)})
        report["checks"].append({
            "name": "server-result", "ok": None,
            "detail": "{}：服务器结果通道不适用".format(rows_state)})

    # --- 结论 -------------------------------------------------------------------
    failing = [check for check in report["checks"] if check.get("ok") is False]
    if rows:
        # 有行：本步自己 fail-closed，预检只报事实，不改链语义（既有 dry-run/apply 契约）。
        report["ok"] = not failing
        report["status"] = "ready" if report["ok"] else "attention"
        report["reason"] = (
            "导出前置预检通过（{} 行）".format(len(rows)) if report["ok"]
            else "导出前置预检发现问题（本步执行时会 fail-closed）：" + "；".join(
                str(check.get("detail") or "") for check in failing))
        return report
    if failing:
        report["ok"] = False
        report["status"] = "precheck_blocked"
        report["blocking"] = [str(check.get("detail") or "") for check in failing]
        report["reason"] = (
            "导出前置预检未通过：{}。{}，本次不导出（不是链失败）；"
            "但真导出前必须先修好上述前置，否则到导出时才会失败。".format(
                "；".join(report["blocking"]), rows_state))
        return report
    report["ok"] = True
    report["status"] = "ready"
    report["reason"] = (
        "导出前置预检通过（{}；输出目录：{}；无导出行 ⇒ 无 Case 可解析）。"
        "{}，本次不导出；需要导出请在 Simple 模式的「导出计算结果」"
        "里执行，或给工作簿补 export-result 行后重跑。".format(
            report["vault"].get("detail") or "vault 未提供",
            "；".join(report["output_dirs"]) or "（无）", rows_state))
    return report


def _skip_kind_for(sheet: str, empty_sheets) -> str:
    """零行步骤的 skip_kind：页在但空 / 生成器按设计不产 / 本工作簿没声明。

    判据只用 parse_workbook 的事实（empty_sheets）与生成器的既定行为清单，
    不猜库态。export-result 归 `not_declared`：用户要看到的重点是「本工作簿没声明
    导出行」（reason 里再说明生成器按设计不产该页），与「本阶段不做」的
    curtailment/large-park 区分开。
    """
    if sheet in set(empty_sheets or ()):
        return SKIP_KIND_EMPTY_PAGE
    if sheet in FILL_DROPPED_SHEETS:
        return SKIP_KIND_NOT_GENERATED
    return SKIP_KIND_NOT_DECLARED


def _skip_reason(sheet: str, skip_kind: str, tables: dict,
                 default_site: Optional[str]) -> str:
    """零行步骤的业务解释（唯一文案 owner；Launcher/报告都读 steps[].reason）。

    旧文案「工作簿里没有该页或页为空」被删除：它把「本阶段不做」「没声明」
    「声明了但空着」混为一谈，用户无法据此决定下一步。
    """
    page_state = "只有表头、没有数据行" if skip_kind == SKIP_KIND_EMPTY_PAGE \
        else "未声明该页"
    if sheet in ("curtailment", "large-park"):
        what = "限功率" if sheet == "curtailment" else "大风场"
        sheet_label = "限功率（curtailment）" if sheet == "curtailment" \
            else "大风场（large-park）"
        if skip_kind == SKIP_KIND_EMPTY_PAGE:
            return (
                "本工作簿的{sheet}页只有表头、没有数据行。当前阶段{what}需在 MUP GUI 或"
                "数据层单独录入，全链构建不自动生成；不影响本次建站的其他环节。"
                .format(what=what, sheet=sheet_label))
        return (
            "本工作簿未生成{what}配置行（未声明该页）：工作簿生成器按设计不产出"
            "{sheet}页（DROPPED_SHEETS）。当前阶段{what}需在 MUP GUI 或数据层单独录入，"
            "全链构建不自动生成；不影响本次建站的其他环节。".format(
                what=what, sheet=sheet_label))
    if sheet == "config":
        return (
            "本工作簿未声明自定义元素配置（{state}）：默认配置 "
            "CaseElementConfiguration 由 site 步创建，元素→配置挂载由 element 步完成，"
            "本步无需执行——不是预检失败。若需要 Nomapping/Mapping 这类自定义配置："
            "按「标准：3×Nomapping + 1×Mapping」版式重新生成工作簿（会产出 config 两行；"
            "工作簿生成器在「单张首种子」版式或旧版生成器/旧工作簿里不产这一页），"
            "或手工补 config 页（列：site/case/name/elements/replace）。"
            .format(state=page_state))
    if sheet == "export-result":
        # 0 行的正式文案由 _export_step_precheck 给（带预检明细）；这里只是兜底。
        return (
            "本工作簿未声明导出结果行（{state}）：本次不导出。需要导出请在 Simple 模式"
            "的「导出计算结果」里执行，或补 export-result 行后重跑。".format(
                state=page_state))
    return ("本工作簿未声明该页数据行（{state}）：本步无需执行，不是预检失败。"
            .format(state=page_state))


def _run_compute_send_step(step, *, kind, db, case, subjects, login, mode,
                           timeout_min, poll_seconds, priority=None,
                           send_runner=None,
                           on_progress=None, cancel_check=None,
                           retry_mode=False):
    """链内「发送计算」步：一个宿主进程批量发送并守到终态（CFD / 综合）。

    复用内网已验收的 MupSendHost.exe 通路（``mup_send_host.run_send_batch``）：
    每个对象恰好一次 ``Add``，同一高程父对象统一提交，客户端进程一直存活到
    全部对象终态——这是 ``ExecutionStatus=2`` 能写回库的前提。

    返回 ``(ok, entry)``：``entry`` 直接进 ``step["calls"]``（receipt 去掉逐条
    events，避免 manifest 被几十万字符的事件流撑爆；完整事件仍在宿主日志里）。
    progress 回调只作观测面，异常不影响判定。
    cancel_check（P0-3）：取消探针，仅在等待宿主轮询时生效；为保护既有测试替身，
    只有非 None 时才以关键字传给 ``runner``。取消时 receipt 带 ``cancelled=True``。
    retry_mode（2026-12-08 兜底重发）：只在链内重发循环的第 2+ 次尝试为 True；
    同样只在 True 时透传给 ``runner``（测试替身签名保持不变），
    最终进入 receipt 的 ``retryMode`` 供审计。
    """
    import mup_send_host as send_mod

    runner = send_runner or send_mod.run_send_batch
    states = {}
    job_ids = {}
    total = max(1, len(subjects))
    started = time.monotonic()
    last_publish = [0.0]
    # MTDComputationService.ComputationStatus -> DB 面状态词（format_gate_detail 认）
    word = {0: "pending", 1: "pending", 2: "running", 3: "running", 4: "running",
            5: "running", 6: "failed", 7: "cancelled", 8: "cancelled", 9: "done"}

    def _publish(force=False):
        if on_progress is None:
            return
        now = time.monotonic()
        if not force and now - last_publish[0] < 5.0:
            return
        last_publish[0] = now
        done = sum(1 for value in states.values() if value == "done")
        payload = {
            "states": dict(states),
            "percent": int(round(100.0 * done / total)),
            "jobs": dict(job_ids),
            "elapsedSeconds": round(now - started, 1),
        }
        try:
            on_progress(payload)
        except Exception:  # noqa: BLE001 —— 进度面故障不得打断发送
            pass

    def _on_event(event):
        if not isinstance(event, dict):
            return
        name = event.get("event")
        subject_id = str(event.get("subjectId") or "")
        if name == "subject" and subject_id:
            states.setdefault(subject_id, "pending")
            _publish()
        elif name == "start" and event.get("hpcJobId") not in (None, -1):
            key = subject_id or str(event.get("target") or "elevation")
            job_ids[key] = event.get("hpcJobId")
            _publish()
        elif name == "poll":
            if subject_id:
                status = event.get("status")
                final_status = event.get("finalStatus")
                if isinstance(final_status, int) and final_status in (6, 7, 8, 9):
                    states[subject_id] = word.get(final_status, "unknown")
                elif isinstance(status, int):
                    states[subject_id] = word.get(status, "pending")
                if event.get("hpcJobId") not in (None, -1):
                    job_ids[subject_id] = event.get("hpcJobId")
            _publish()
        elif name == "result":
            rows = event.get("subjects")
            if isinstance(rows, list):
                for row in rows:
                    if not isinstance(row, dict):
                        continue
                    sid = str(row.get("subjectId") or "")
                    if not sid:
                        continue
                    if bool(row.get("ok")):
                        states[sid] = "done"
                    else:
                        raw = row.get("finalStatus")
                        if not isinstance(raw, int) or raw in (0, 1, 2, 3, 4, 5):
                            raw = row.get("status")
                        states[sid] = word.get(raw, "failed") if isinstance(raw, int) else "failed"
                    if row.get("hpcJobId") not in (None, -1):
                        job_ids[sid] = row.get("hpcJobId")
            _publish(force=True)

    for sid in subjects:
        states[str(sid)] = "pending"

    receipt = None
    error = ""
    runner_kwargs = {}
    if cancel_check is not None:
        # 既有测试替身的签名没有 cancel_check：只有真实调用方给出探针时才附加。
        runner_kwargs["cancel_check"] = cancel_check
    if priority:
        # 计算作业优先级：只有显式选择时才透传，缺省沿用 send_mod 的默认级别。
        runner_kwargs["priority"] = priority
    if retry_mode:
        # 重发模式：只放宽预检（见 mup_send_host.run_send_batch 文档），不放宽红线。
        runner_kwargs["retry_mode"] = True
    try:
        receipt = runner(kind=kind, db=db, case=case, subjects=list(subjects),
                         login=login, mode=mode, timeout_min=timeout_min,
                         poll_seconds=poll_seconds, on_event=_on_event,
                         **runner_kwargs)
    except Exception as exc:  # noqa: BLE001 —— 发送通道自身异常也要落一条明确原因
        error = "{}: {}".format(type(exc).__name__, exc)
        for sid in states:
            if states[sid] in ("pending", "running"):
                states[sid] = "failed"
        _publish(force=True)

    ok = bool(receipt and receipt.get("ok"))
    slim = dict(receipt or {})
    slim.pop("events", None)
    entry = {
        "kind": kind,
        "subjects": list(subjects),
        "retryMode": bool(retry_mode),
        "ok": ok,
        "exit_code": slim.get("exitCode"),
        "code": slim.get("reason") or ("error" if error else None),
        "message": error or _send_step_message(kind, slim),
        "dispatched": bool(slim.get("dispatched")),
        "sent": list(slim.get("sent") or []),
        "skipped": list(slim.get("skipped") or []),
        "counts": {
            "requested": len(subjects),
            "sent": len(slim.get("sent") or []),
            "skipped": len(slim.get("skipped") or []),
            "done": sum(1 for value in states.values() if value == "done"),
            "failed": sum(1 for value in states.values() if value == "failed"),
        },
        "jobs": dict(job_ids),
        "receipt": slim,
    }
    return ok, entry


#: 失败重发只认这一种库面状态（见 _retry_plan）。
RETRYABLE_TARGET_STATES = ("failed",)


def _retry_plan(kind, frame, subjects, wra_meta=None):
    """DB 复核 frame → ``(可重发 subjects, 逐对象状态, 无法归属的失败对象)``。

    只认 ``failed``：MUP 的失败收尾会写 ErrorCode，并（CFD/WRA 都在终态错误分支）
    调用 ``TryCleanFiles`` 清掉结果文件，因此重发有明确依据、也过得了红线 10d。
    cancelled/running/pending/gaps/bad_outputs/unknown 一律不重发：可能是用户
    取消、还在跑，或状态形状不应由本工具猜。``frame`` 缺 targets（旧等待器/测试
    替身）⇒ 不做任何重发（保守）。

    WRA 的目标 id 是 ``WRAAnalysis.Id``，发送主体可能是 ``ComputationObject.Id``：
    用 ``wra_meta[sid]["analysis_id"]`` / 综合号反查；反查不到就记为 unresolved，
    不猜、不发。
    """
    targets = list((frame or {}).get("targets") or [])
    if not targets:
        return [], [], []
    requested = [str(item) for item in subjects or ()]
    by_key = {item.upper(): item for item in requested}
    analysis_to_subject: dict[str, str] = {}
    number_to_subject: dict[int, str] = {}
    ambiguous_numbers: set[int] = set()
    for sid, info in (wra_meta or {}).items():
        sid_text = str(sid)
        analysis = str((info or {}).get("analysis_id") or "").strip()
        if analysis:
            analysis_to_subject[analysis.upper()] = sid_text
        number = (info or {}).get("number")
        if isinstance(number, int):
            if number in number_to_subject and number_to_subject[number] != sid_text:
                ambiguous_numbers.add(number)
            number_to_subject[number] = sid_text
    matched: set[str] = set()
    statuses = []
    unresolved = []
    for target in targets:
        if not isinstance(target, dict):
            continue
        tid = str(target.get("id") or "").strip()
        state = str(target.get("state") or "")
        label = str(target.get("label") or tid)
        subject = by_key.get(tid.upper()) if tid else None
        if subject is None and kind != "cfd":
            subject = analysis_to_subject.get(tid.upper()) if tid else None
            if subject is None:
                number = target.get("synthesisNumber")
                if isinstance(number, int) and number not in ambiguous_numbers:
                    subject = number_to_subject.get(number)
        statuses.append({
            "id": tid or None, "label": label, "state": state,
            "errorCode": str(target.get("errorCode") or "")[:200],
            "subject": subject,
        })
        if state in RETRYABLE_TARGET_STATES:
            if subject:
                matched.add(subject)
            elif tid or label:
                unresolved.append({"id": tid or None, "label": label})
    retry = [item for item in requested if item in matched]
    return retry, statuses, unresolved


def _default_send_login():
    """发送步的 MUP 登录名：环境变量 MUP_SEND_LOGIN > 当前连接配置的登录名。"""
    env_login = str(os.environ.get("MUP_SEND_LOGIN") or "").strip()
    if env_login:
        return env_login
    try:
        import mup_send_console
        return str((mup_send_console.profile_defaults() or {}).get("login") or "").strip()
    except Exception:  # noqa: BLE001 —— 连接配置不可用时留给宿主报明确的配置错误
        return ""


def _send_step_message(kind, receipt):
    """发送步的一句话结论（报告/向导直接说人话）。"""
    label = "CFD" if kind == "cfd" else "综合"
    if not receipt:
        return "{}发送没有返回结果".format(label)
    reason = str(receipt.get("reason") or "")
    if reason == "nothing_to_send":
        return "{}对象全部已有结果，本次无需发送".format(label)
    if reason == "tls_untrusted":
        return "{}发送被拦下：HPC 集群 TLS 证书不被本机信任，本次没有提交任何作业。{}".format(
            label, _tls_hint(receipt))
    if receipt.get("ok"):
        counts = len(receipt.get("sent") or [])
        skipped = len(receipt.get("skipped") or [])
        text = "{}发送完成：{} 个对象已算完".format(label, counts)
        if skipped:
            text += "（{} 个已有结果，跳过）".format(skipped)
        return text
    return "{}发送失败：{}{}{}".format(
        label, reason or "未知原因", _first_failed_check(receipt), _host_error_tail(receipt))


def _tls_hint(receipt):
    """TLS 被拦时给出「具体证书问题 + 怎么改」两段话。"""
    tls = (receipt.get("host") or {}).get("tls") or {}
    detail = str(tls.get("detail") or "").strip()
    tip = ("内网自签证书请在「连接配置」勾选『跳过 TLS 校验（仅内网自签证书）』"
           "（等价 MUP_SEND_INSECURE_TLS=1）后重试")
    return "{}：{}".format(detail[:160], tip) if detail else tip


def _host_error_tail(receipt):
    """宿主日志里的错误行（如证书/异常原文），没有就留空。"""
    errors = (receipt.get("host") or {}).get("errors") or []
    if not errors:
        return ""
    return "（宿主日志：{}）".format(str(errors[-1])[:240])


def _first_failed_check(receipt):
    """从 receipt 里挑第一条未通过的对象预检，写成「对象 X 的检查项：说明」。

    发送失败时只给 `preflight_failed` 这样一个词，内网现场无法定位是哪个对象、
    哪一道检查；预检逐项都带 detail，原样转述（截断到 200 字）。
    """
    preflight = receipt.get("preflight") or {}
    for row in preflight.get("checks") or []:
        if not isinstance(row, dict) or row.get("ok"):
            continue
        subject = str(row.get("subject") or "").strip()
        for check in row.get("checks") or []:
            if not isinstance(check, dict) or check.get("ok"):
                continue
            name = str(check.get("name") or "").strip()
            detail = str(check.get("detail") or check.get("message") or "").strip()
            text = "（{} 的 {}：{}）".format(subject[:36] or "对象", name or "预检",
                                           (detail or "未通过")[:200])
            return text
        return "（{} 的预检未通过）".format(subject[:36] or "对象")
    return ""


def _resolve_mapping_targets(all_ids: list[str], meta: dict) -> tuple[list[str], list[str], dict[str, str]]:
    """按综合名后缀 ``-Mapping`` 识别 Mapping 综合（返回 unnamed, mapping_ids, {sid: name}）。"""
    def _name_of(sid: str) -> str:
        return str((meta.get(sid) or {}).get("name") or "").strip()

    unnamed = [sid for sid in all_ids if not _name_of(sid)]
    mapping_ids = [
        sid for sid in all_ids if _name_of(sid).lower().endswith("-mapping")
    ]
    mapping_meta = {sid: _name_of(sid) for sid in mapping_ids}
    return unnamed, mapping_ids, mapping_meta


def run_chain(excel_path: Path, db: str, apply: bool, out_dir: Path,
              vault_root: Optional[str] = None, mup_dir: Optional[str] = None,
              query_rows: Optional[Callable] = None,
              runner: Optional[Callable] = None,
              export_runner: Optional[Callable] = None,
              case_resolver: Optional[Callable] = None,
              allow_production_vault_readonly: bool = False,
              mup_vault_root: Optional[str] = None,
              assume_curtailment_enabled: bool = False,
              sql_runner: Optional[Callable] = None,
              wait_runner: Optional[Callable] = None,
              fetch_runner: Optional[Callable] = None,
              recover_stale: bool = False,
              allow_prod: bool = False,
              vault_preflight: bool = False,
              vault_on_existing: str = "fail",
              turbine_on_existing: str = "fail",
              send_cfd: bool = False,
              send_synthesis: bool = False,
              skip_mapping_wait: bool = False,
              send_runner: Optional[Callable] = None,
              send_login: Optional[str] = None,
              owner_login: Optional[str] = None,
              send_timeout_min: float = 240.0,
              send_poll_seconds: float = 20.0,
              send_priority: Optional[str] = None,
              send_retry_max: int = 1,
              send_retry_backoff_seconds: float = 300.0,
              on_step_start: Optional[Callable] = None,
              on_step: Optional[Callable] = None,
              on_compute: Optional[Callable] = None,
              cancel_check: Optional[Callable[[], bool]] = None,
              s4_surfer: bool = False,
              s4_output_dir: Optional[str] = None,
              s4_project_dir: Optional[str] = None,
              s4_cloudmap_field: str = "Vmoy") -> dict:
    """主编排：校验 → 全链预检 → 按序调接口 → 探针闸 → manifest。

    allow_prod（`--danger-write-prod`）：显式允许目标库是生产库 MUPLocalDb。缺省
    连 dry-run 都拒；显式给出后同一授权会透传给每一步写者（--danger-write-prod）、
    允许链失败时自动回滚，并自动允许 export 步读取生产 vault（主库场景下它就是源）。
    对非生产库仍要求 _verify/_test/_sandbox 白名单（--apply 时）。
    `--vault-root` 在主库场景必须指向 MUP 实际使用的生产 vault：落在本次产物目录里
    的副本 vault 会被应用前拒（`_prod_vault_guard`）。
    链失败（任一步失败/写后探针 missing/中断）时，按本次 rollback_plan 逆序自动执行
    既有回滚机制（P0-2：先 DB rollback.sql，再文件 journal），结果写入
    `rollback_summary`；未撤销项在 `file_journals` 里 ok=false。
    sql_runner：回滚 SQL 执行通道（测试注入；缺省 default_sql_runner）。
    export_runner / case_resolver（2026-11-08）：export_result 步的执行与解析通道，
    生产实现见 _default_export_runner / _target_db_case_resolver（身份解析走本链
    `--db` 同一个只读通道），测试可注入替身。
    wait_runner（2026-11-19）：计算完成等待通道（只读 SELECT，DB 状态面）。synthesis 行
    设了 wait-cfd-timeout-min 时在本步前等 CFD 全部算完；export-result 行设了
    wait-synthesis-timeout-min 时在导出前等综合算完。生产实现 =
    mup_compute_wait.run_wait；测试注入替身。dry-run 一律不空等（只记 skipped）。
    fetch_runner（2026-11-23）：export-result 的 server-result 行下载通道。生产实现 =
    _default_fetch_runner（dry-run 只查 WRAnalysisResultFiles 元数据；apply 拉起
    MupSendHost.exe fetch 模式把 vault 字节拉到 <output-dir>/_server_fetch 并复核
    大小/MD5）；测试注入替身，签名 (job, fetch_dir) -> receipt。
    allow_production_vault_readonly（P3-9）：显式允许 export 步的 --vault-root 指向
    生产 vault（只读导出；缺省拒，fail-closed）。
    vault_preflight（运行前预检，缺省关；总控台缺省勾选）：在任何写库/写文件之前，
    用写者 owner 的 probe_copy_target 检查本次 terrain/roughness 要复制进 vault 的
    文件是否已存在、库内 Files.Path/GeoData.Title 是否同名；weather 的 .tim 落点名
    由 GUID 生成，只作说明项。命中的处置由 vault_on_existing 决定：
    fail（缺省）= 提前停链并返回 vault_collisions，不写任何东西；
    skip = 不上传、沿用既有文件（大小须一致，本地/深校验含 MD5）；
    replace = journaled 覆盖（journal 备份旧字节）。库内同名冲突不受 skip/replace
    影响，一律提前停链（写者本来也会 fail-closed）。
    turbine_on_existing（`--turbine-on-existing`）：同一运行前预检闸检查 turbine sheet
    的机型名是否已在目标库；fail 停链；skip 跳过导入、沿用库内既有 WTType（要求认证/
    设计/功率/推力曲线齐全）；replace 把旧行改名归档（~old-<8hex>，保留旧 Id 与既有
    引用）后用本次 .wtg 重建同名机型。
    mup_vault_root（`--mup-vault-root`）：MUP 用户工作区，只转发给 large-park 步的
    `--vault-root`；None = 不转发（写者自行推断）。与副本 `vault_root` 是两件事。
    assume_curtailment_enabled（`--assume-curtailment-enabled`）：curtailment 指向
    库内既有综合、工作簿不给 synthesis 行时，由调用方显式声明该综合已启用
    Global_ComputeCurtailment；写后探针仍复核。
    tile_plan（2026-11-16）：返回值恒带 `tile_plan`（{"roughness": [...], "terrain": [...]}），
    逐行记录 tiles / tile-deg / area-latlon 的解析与覆盖三态（covered / not_covered /
    unknown），用户靠它确认「我填的分幅被读到了」。本轮**只解析+校验**：粗糙度写者没有
    文件型通路（File_Id=NULL）、地形写者要真实文件路径（--tif + --vault-root），分幅名
    此刻还没有路径 ⇒ 不挂载、不按计算区域自动挑选。workbook 解析前就停链的路径
    （旧 manifest 残留等）给空清单——空 ≠ 用户没填，是本轮没读到（见 stopped）。
    `missing` 只留前 TILE_MISSING_LIMIT 个格坐标，`missing_count` 是总数（覆盖结论
    在截断前已定）。
    send_cfd / send_synthesis（用户选项「链内全自动」）：apply 模式下在
    synthesis 步之前批量发送本链建出的全部 CFD、在 export-result 步之前批量发送
    全部综合对象，并守到宿主报告终态。发送复用内网已验收的 MupSendHost.exe
    （mup_send_host.run_send_batch；send_runner 是测试注入缝）：一个进程、每个对象
    一次 Add、同一高程父对象统一提交。已有结果的对象按红线 10d 跳过。**只要向集群
    派发过任何作业（含上一轮 manifest 记录的续跑），链失败时不再自动回滚**——
    撤掉库对象会让已提交的作业失去归属；
    manifest 的 rollback_summary 会显式写明这一点，撤销留给人工或
    --rollback-manifest。send_login 缺省取连接配置的 MUP 登录名。
    skip_mapping_wait（2026-12-01「跳过等待综合4 Mapping」）：与 send_synthesis
    同用。综合 1–3（名称不以 ``-Mapping`` 结尾）仍在前台批量发送并等到落库；
    Mapping 改由独立后台宿主进程发送/等待，本链不阻塞，导出只处理综合 1–3。
    后台进程的 pid/日志/receipt 记入 manifest.compute.mappingSend。无法按名称
    区分 Mapping 时给出告警并退回整批等待（不猜综合号）。
    send_retry_max / send_retry_backoff_seconds（2026-12-08 失败重发兜底）：
    send-cfd / send-synthesis 每轮尝试后都用 DB 面复核一次，只把复核为 ``failed``
    的对象重发（MUP 失败收尾会写 ErrorCode 并清结果文件；见 mup_send_host 的
    ``retry_mode``）；最多重发 send_retry_max 次（缺省 1），每次前退避
    send_retry_backoff_seconds 秒（缺省 300；可被「停止」打断）。cancelled/
    running/pending/gaps/unknown 一律不重发；红线 10d（有结果文件）不放宽。
    `send_retry_max=0` 关闭兜底，行为与旧版「一次发送失败即停链」一致。
    on_compute（2026-11-27）：发送步的进度回调 ``(stage, payload)``；payload 与写入
    ``logs/gate_state.json`` 的 progress 同源（states/percent/jobs/elapsedSeconds），
    总控台据此打 ``[COMPUTE]`` 日志行；回调异常不影响发送与判定。
    cancel_check（P0-3 协作式取消，缺省 None）：只在**步边界**与**发送等待轮询**生效
    ——正在执行的接口调用（inprocess dispatch）不可抢占，会在该调用返回后才停。
    取消时 ``cancelled=True``、``ok=False``、``status="cancelled"``：这是用户主动
    停止而非业务失败，UI 走「已停止」warning 语义。回滚仍沿用既有红线：未派发作业
    才自动回滚，已派发（receipt.dispatched=True）绝不自动回滚。
    recover_stale（P1-12 方案 C，`--recover-stale`，只在 apply 模式动手）：同一
    --out-dir 重跑时，若上次 running 残留被旧 manifest 证明是本链自己没跑完的半成品
    （likely_completed=false、无 in_flight、每段写库调用都有 rollback 条目、目标库
    一致），先按同一份 rollback_plan 执行既有回滚、置 rolled_back 并归档旧 manifest，
    再开始本次运行。四个条件任一不满足即拒绝恢复，照旧 fail-closed 由人处理；
    dry-run 只预告将撤销什么，不执行回滚。

    观测耗时（2026-11-28 观测波）：
    主返回值带 duration_ms（墙钟毫秒数）；steps 中每步带 duration_ms；
    steps[].calls 中每次由 _run_interface 产生的调用条目带 duration_ms。
    写前配置失败/静态校验失败的早退路径不带 duration_ms。
    """
    mode = "apply" if apply else "dry-run"
    chain_started = time.monotonic()

    def _step_duration(started: float) -> int:
        return max(0, int((time.monotonic() - started) * 1000))

    # P0-1：一次性 run id。export-result 的 journal 路径必须按运行隔离——同一个
    # --out-dir 会被多次运行复用，固定路径会把上一轮的记录带进本轮的回滚面。
    run_id = uuid.uuid4().hex[:8]
    started_at = _now_iso()
    out_dir_path = Path(out_dir)
    manifest_path = out_dir_path / "excel_build_manifest.json"

    # Owner 归属（2026-11-27 内网实测）：所有写者的 OwnerId/CreatorId 按**操作员登录名**
    # 解析，不再取库内第一个账号——多账号库里会写成别人，操作员登录 MUP 后看不到
    # 自己产出的工程。--owner-login > 发送登录名 > 环境变量 MUP_OWNER_LOGIN > 连接配置的
    # MUP 登录名；环境变量也算进来，报告/清单里的 ownerLogin 才与写者实际用的值一致。
    owner_login_value = str(owner_login or send_login
                            or os.environ.get(mw.OWNER_LOGIN_ENV)
                            or _default_send_login()).strip()
    interface_extra_env = ({"MUP_OWNER_LOGIN": owner_login_value}
                           if owner_login_value else None)

    # 接口调度方式（W1-3）：进程内为缺省；非法值按输入错误提前停链，不静默回退。
    # 该判定先于一切读/写，与目标库守卫同一层级。
    dispatch_mode = CHAIN_DISPATCH_SUBPROCESS
    try:
        dispatch_mode = _chain_dispatch_mode()
    except ValueError as exc:
        guard_error = str(exc)
    else:
        # 目标库守卫先于一切读/写：CLI（main）与 Launcher 都走 run_chain，守卫必须在
        # owner 这一层，不能只靠某个调用方先跑一遍。
        guard_error = _db_guard_error(db, apply, allow_prod)
    if guard_error:
        return {"ok": False, "mode": mode, "db": db, "excel": str(excel_path),
                "out_dir": str(out_dir_path), "run_id": run_id,
                "status": "failed", "started_at": started_at,
                "finished_at": _now_iso(), "in_flight": None,
                "errors": [guard_error], "warnings": [], "steps": [],
                "stopped": guard_error, "failure_stage": "input",
                "rollback_plan": [], "rollback_gaps": [], "file_journals": [],
                "tile_plan": _empty_tile_plan()}

    # P1-9：残留检测——在任何接口调用与任何 DB 写之前
    stale_data = _detect_stale_manifest(manifest_path, run_id)
    # P2-5：不可解析的旧 manifest 不静默 fail-open：加 warning（归档前请人工确认），
    # 仍按归档流程处理——apply 模式在初始写入前先改名归档（见下方 apply 分支），
    # 不会写 running 覆盖之前的证据。
    early_warnings: list[str] = []
    # 主库写入的 vault 配对（副本 vault 配生产库 = 文件写进 MUP 读不到的地方）。
    # dry-run 只告警不拦：试运行不写文件，用户可能只是还没改 vault 字段。
    vault_problem = _prod_vault_guard(db, vault_root, out_dir_path) if allow_prod else None
    if vault_problem:
        if apply:
            return {"ok": False, "mode": mode, "db": db, "excel": str(excel_path),
                    "out_dir": str(out_dir_path), "run_id": run_id,
                    "status": "failed", "started_at": started_at,
                    "finished_at": _now_iso(), "in_flight": None,
                    "errors": [vault_problem], "warnings": [], "steps": [],
                    "stopped": vault_problem, "failure_stage": "input",
                    "rollback_plan": [], "rollback_gaps": [], "file_journals": [],
                    "tile_plan": _empty_tile_plan()}
        early_warnings.append(
            "[WARN] " + vault_problem + "（dry-run 不写文件；--apply 会被拒绝）")
    if isinstance(stale_data, dict) and stale_data.get("unparseable"):
        early_warnings.append(
            "[WARN] 旧 manifest 不可解析，归档前请人工确认：{}（{}）；"
            "本次按归档流程处理：apply 模式会先把旧文件改名归档再写新 running manifest，"
            "不覆盖之前的证据".format(manifest_path, stale_data.get("parse_error")))
        stale_data = None
    stale_recovery_report: Optional[dict] = None
    if stale_data is not None:
        old_run_id = stale_data.get("run_id")
        old_started_at = stale_data.get("started_at")
        old_in_flight = stale_data.get("in_flight")
        manifest_str = str(manifest_path)
        # P1-1：先判别「可能已成功、仅终态未落盘」与「硬杀残留」——对前者引导回滚
        # 会把已成功交付的链整链 DELETE（codex 实测）。
        likely_completed, likely_reason = _judge_likely_completed(stale_data)
        # P1-12 方案 C：--recover-stale 的自动恢复前置判定。所有权只认旧 manifest 的
        # rollback_plan / file_journals / in_flight（它们只记本链创建的 ID 与文件），
        # 不按名字猜：rollback_sequence 给出「有撤销面的段」与「写了库却无撤销面的段」。
        # 四道前置门（任一不满足即拒绝恢复、照旧 fail-closed）：
        #   ① likely_completed=false；② 无残留 in_flight；③ 目标库与本次 --db 一致；
        #   ④ rollback_sequence 无 gaps（每个写库调用都有回滚条目）。
        stale_recovery_segments: list[dict] = []
        stale_recovery_gaps: list[str] = []
        stale_recovery_decline: Optional[str] = None
        if recover_stale and not likely_completed:
            if old_in_flight:
                stale_recovery_decline = (
                    "--recover-stale 拒绝自动恢复：残留 in_flight 非空，该次调用不在自动回滚范围"
                    "（rollback_plan 里没有它），文件面需人工处理")
            elif str(stale_data.get("db") or "") != str(db):
                stale_recovery_decline = (
                    "--recover-stale 拒绝自动恢复：旧 manifest 的目标库 {!r} 与本次 --db {!r} "
                    "不一致，不是同一条链的重跑，不在自动回滚范围".format(
                        stale_data.get("db"), db))
            else:
                stale_recovery_segments, stale_recovery_gaps = rollback_sequence(stale_data)
                if stale_recovery_gaps:
                    stale_recovery_decline = (
                        "--recover-stale 拒绝自动恢复：旧 run 有 {} 段写了库但在 rollback_plan/"
                        "file_journals 里没有撤销条目（下列 gap 逐条列出），自动恢复只覆盖有"
                        "回滚条目的步骤，本次不自动恢复".format(len(stale_recovery_gaps)))
        dry_run_hint_suffix = "（不要加 --apply）" if likely_completed else "，确认后加 `--apply`，再重跑。"
        msg_parts = [
            f"检测到同目录下存在未收口的运行中旧 manifest (run_id={old_run_id!r}, started_at={old_started_at!r})",
            f"manifest 路径: {manifest_str}",
        ]
        if old_in_flight:
            msg_parts.append(
                f"残留 in_flight: order={old_in_flight.get('order')} sheet={old_in_flight.get('sheet')} "
                f"work_dir={old_in_flight.get('work_dir')} journal={old_in_flight.get('file_journal')} "
                f"argv={old_in_flight.get('argv')}"
            )
        else:
            msg_parts.append("残留 in_flight: None")
        if likely_completed:
            msg_parts.append(
                f"判定：可能已成功、仅终态未落盘（{likely_reason}）；likely_completed=true"
            )
            hint = (
                f"恢复步骤：先核对该 manifest 里的 steps 与 out_dir 下的交付产物；"
                f"确认成功则**不要回滚**（`--rollback-manifest {manifest_str} --apply` 会把已交付的链整链 DELETE），"
                f"手工把该 manifest 改名归档（例如改名为 {manifest_str}.likely-completed.json）后重跑。"
                f"如需查看回滚序列可先跑 dry-run：`python mup_excel_build.py --rollback-manifest {manifest_str}`"
                f"（不要加 --apply）。"
            )
        else:
            hint = (
                f"恢复步骤：先执行 `python mup_excel_build.py --rollback-manifest {manifest_str}`"
                f"（dry-run 查看逆序序列），确认后加 `--apply`，再重跑。"
            )
            if old_in_flight:
                # P1-2：in_flight 的调用不在 rollback_plan 里、run_rollback 不消费它——
                # hint 不得暗示自动回滚已覆盖该次调用。
                hint += _in_flight_gap_hint(old_in_flight)
        if recover_stale:
            # P1-12 方案 C：拒绝原因写进 hint → stopped/errors/报告，日志与报告同源。
            if likely_completed:
                hint += ("--recover-stale 对 likely_completed=true 一律拒绝自动恢复："
                         "先人工核对，再决定归档或回滚。")
            elif stale_recovery_decline:
                hint += stale_recovery_decline
                if stale_recovery_gaps:
                    hint += "；" + "；".join(stale_recovery_gaps)
        msg_parts.append(hint)
        stopped_msg = "；".join(msg_parts)

        if apply and recover_stale and stale_recovery_decline is None and not likely_completed:
            # P1-12 方案 C：四道前置门全过 → 按旧 manifest 的同一份 rollback_plan 执行
            # 既有回滚（复用 _auto_rollback_chain：与链失败自动回滚、--rollback-manifest
            # 同一条实现），成功后置 rolled_back、归档旧 manifest，再开始本次运行。
            stale_recovery = _auto_rollback_chain(
                stale_data, db, sql_runner=sql_runner, allow_prod=allow_prod)
            if not stale_recovery.get("ok"):
                # 回滚失败 → fail-closed：manifest 保持 running，本次一个接口都不调。
                stopped_msg = (
                    "--recover-stale 自动回滚未完全成功，fail-closed：{}；"
                    "旧 manifest 保持 running（路径: {}），未撤销项见 stale_manifest_recovery；"
                    "人工处理：核对后执行 `python mup_excel_build.py --rollback-manifest {} --apply`"
                    .format(stale_recovery.get("stopped") or "存在失败/缺口",
                            manifest_str, manifest_str))
                return {
                    "ok": False, "mode": mode, "db": db, "excel": str(excel_path),
                    "out_dir": str(out_dir_path), "run_id": run_id,
                    "status": "failed", "started_at": started_at,
                    "finished_at": _now_iso(),
                    "in_flight": None,
                    "errors": [stopped_msg]
                        + ["[{}段] {}".format(s.get("order"), s.get("message") or s.get("status"))
                           for s in stale_recovery.get("segments", [])
                           if s.get("status") in ("missing", "failed", "not-run")],
                    "warnings": [], "steps": [], "stopped": stopped_msg,
                    "rollback_plan": [], "rollback_gaps": [], "file_journals": [],
                    # workbook 还没解析（停在旧 manifest 残留）：空清单=没读到，不是没填。
                    "tile_plan": _empty_tile_plan(),
                    "stale_manifest": {
                        "path": manifest_str, "run_id": old_run_id,
                        "started_at": old_started_at, "in_flight": old_in_flight,
                        "likely_completed": likely_completed,
                        "likely_completed_reason": likely_reason,
                        "recovery_hint": hint,
                    },
                    "stale_manifest_recovery": dict(stale_recovery, requested=True, executed=True),
                }
            if not _mark_manifest_rolled_back(manifest_path):
                # 置终态失败（读/写报错）→ fail-closed：旧 manifest 保持 running，
                # 不允许在收口状态不明时继续本次运行。
                stopped_msg = (
                    "--recover-stale 回滚已执行，但旧 manifest 置 rolled_back 失败（读写报错），"
                    "fail-closed：{}；旧 manifest 保持 running。人工处理：核对回滚结果后"
                    "手工改名归档该 manifest 再重跑".format(manifest_str))
                return {
                    "ok": False, "mode": mode, "db": db, "excel": str(excel_path),
                    "out_dir": str(out_dir_path), "run_id": run_id,
                    "status": "failed", "started_at": started_at,
                    "finished_at": _now_iso(),
                    "in_flight": None, "errors": [stopped_msg], "warnings": [],
                    "steps": [], "stopped": stopped_msg,
                    "rollback_plan": [], "rollback_gaps": [], "file_journals": [],
                    "tile_plan": _empty_tile_plan(),
                    "stale_manifest": {
                        "path": manifest_str, "run_id": old_run_id,
                        "started_at": old_started_at, "in_flight": old_in_flight,
                        "likely_completed": likely_completed,
                        "likely_completed_reason": likely_reason,
                        "recovery_hint": hint,
                    },
                    "stale_manifest_recovery": {
                        "requested": True, "executed": True, "ok": True,
                        "manifest_status_updated": False,
                        "path": manifest_str, "run_id": old_run_id,
                        "segments": stale_recovery.get("segments", []),
                        "gaps": [], "archive_path": None,
                    },
                }
            archive_path = _archive_previous_manifest(manifest_path)
            if archive_path is None:
                # 归档失败不在这里 fail-closed：旧 manifest 已是终态 rolled_back，
                # 下方 apply 归档闸会再试一次，仍失败才挡住新 running manifest 的写入。
                early_warnings.append(
                    "[WARN] 旧 manifest 归档失败（改名失败）：{}；已置 rolled_back，"
                    "写新 running manifest 前的归档闸会再次尝试".format(manifest_str))
            stale_recovery_report = {
                "requested": True, "executed": True,
                "ok": True, "manifest_status_updated": True,
                "path": manifest_str, "run_id": old_run_id,
                "started_at": old_started_at,
                "db": db,
                "segments": stale_recovery.get("segments", []),
                "gaps": [],
                "archive_path": str(archive_path) if archive_path else None,
            }
            early_warnings.append(
                "[recover-stale] 已按旧 manifest (run_id={}) 的 rollback_plan 逆序回滚 {} 段，"
                "旧 manifest 置 rolled_back 并归档至 {}，本次运行继续".format(
                    old_run_id, len(stale_recovery_report["segments"]),
                    stale_recovery_report["archive_path"] or "（归档失败，见 WARN）"))
        elif apply:
            # fail-closed: 不写任何东西（带不带 --recover-stale 同形；拒绝原因见 recover_stale 字段）
            stale_report: dict = {
                "path": manifest_str,
                "run_id": old_run_id,
                "started_at": old_started_at,
                "in_flight": old_in_flight,
                "likely_completed": likely_completed,
                "likely_completed_reason": likely_reason,
                "recovery_hint": hint,
            }
            if recover_stale:
                stale_report["recover_stale"] = {
                    "requested": True,
                    "executed": False,
                    "declined_reason": (
                        "likely_completed=true：疑似已成功交付，--recover-stale 也不自动回滚（先人工核对）"
                        if likely_completed else stale_recovery_decline),
                    "declined_gaps": list(stale_recovery_gaps),
                }
            if old_in_flight:
                # P1-2：给人工核查的可执行入口（不自动执行 journal 撤销，保持人工确认）。
                stale_report["in_flight_recovery"] = {
                    "work_dir": str(old_in_flight.get("work_dir") or ""),
                    "journal": old_in_flight.get("file_journal"),
                    "covered": False,  # 自动回滚（run_rollback）只消费 rollback_plan，不消费 in_flight
                }
            return {
                "ok": False, "mode": mode, "db": db, "excel": str(excel_path),
                "out_dir": str(out_dir_path), "run_id": run_id,
                "status": "failed", "started_at": started_at,
                "finished_at": _now_iso(),
                "in_flight": None, "errors": [stopped_msg], "warnings": [],
                "steps": [], "stopped": stopped_msg,
                "rollback_plan": [], "rollback_gaps": [], "file_journals": [],
                "tile_plan": _empty_tile_plan(),
                "stale_manifest": stale_report,
            }

    tables, parse_warnings, base_dirs = parse_workbook(excel_path)
    parse_warnings = early_warnings + parse_warnings
    if not apply and stale_data is not None:
        if likely_completed:
            parse_warnings.append(
                f"[WARN] 检测到同目录下存在未收口的运行中旧 manifest (run_id={old_run_id!r}, started_at={old_started_at!r})："
                f"疑似已成功、仅终态未落盘（likely_completed=true，{likely_reason}）。"
                f"先核对 steps 与交付产物；确认成功则不要回滚，手工改名归档后重跑。"
                f"dry-run 不拦截，但 --apply 将被拒绝直至清理。"
                f"查看回滚序列可先执行 `python mup_excel_build.py --rollback-manifest {manifest_str}`（不要加 --apply）。"
                + ("--recover-stale 对 likely_completed=true 一律拒绝自动恢复（先人工核对）。"
                   if recover_stale else "")
            )
        else:
            parse_warnings.append(
                f"[WARN] 检测到同目录下存在未收口的运行中旧 manifest (run_id={old_run_id!r}, started_at={old_started_at!r})："
                f"残留 in_flight={old_in_flight}；dry-run 不拦截，但 --apply 将被拒绝直至清理。"
                f"恢复步骤：先执行 `python mup_excel_build.py --rollback-manifest {manifest_str}`（dry-run 查看逆序序列），确认后加 `--apply`，再重跑。"
                # P2-3：dry-run 与 apply 同口径提示 in_flight 不在自动回滚范围；
                # P2-4：null journal 不给 rollback_journal(...) 外形（复用同一文案）。
                + (_in_flight_gap_hint(old_in_flight) if old_in_flight else "")
            )
        if recover_stale and not likely_completed:
            if stale_recovery_decline:
                # 有步没回滚条目 / in_flight / 库不一致：本次（apply 时）不自动恢复。
                parse_warnings.append(
                    "[WARN] " + stale_recovery_decline
                    + ("；" + "；".join(stale_recovery_gaps) if stale_recovery_gaps else ""))
            elif stale_recovery_segments:
                # P1-12 方案 C ④：dry-run 只预告将撤销什么，不执行任何回滚。
                parse_warnings.append(
                    "[WARN] --recover-stale（dry-run 预告）：加 --apply 将先自动按逆序回滚以下 {} 段再重跑"
                    "（本次 dry-run 不执行任何回滚）：{}".format(
                        len(stale_recovery_segments),
                        "；".join("第 {} 段 sheet={} <- {}".format(
                            s.get("order"), s.get("sheet"),
                            s.get("sql_path") or "（仅文件面撤销）")
                            for s in reversed(stale_recovery_segments))))

    base_reader = query_rows or sr.default_query_rows

    def reader(db: str, sql: str) -> list:
        """只读读通道：探针 owner 通道 + 非 ASCII 字面量 N 前缀通道修复。"""
        return base_reader(db, _n_prefix_literals(sql))

    errors, warnings = validate_tables(
        tables, base_dirs, query_rows=reader, db=db,
        assume_curtailment_enabled=assume_curtailment_enabled)
    # 分幅清单（2026-11-16）：纯静态解析结果，进报告供用户确认「我填的分幅被读到了」。
    # 它不依赖库探针，所以校验 fail-closed / 预检 blocking 的早退也要带上（见下面的
    # returns）；tile_plan 里 coverage=unknown 就是 unknown，不退化成 covered。
    plan_site_names = [row.get("name") for row in tables.get("site") or [] if row.get("name")]
    tile_plan = build_tile_plan(
        tables, plan_site_names[0] if len(plan_site_names) == 1 else None)
    if errors:
        return {"ok": False, "mode": mode, "db": db, "excel": str(excel_path),
                "out_dir": str(out_dir_path), "run_id": run_id,
                "status": "failed", "started_at": started_at,
                "finished_at": _now_iso(),
                "in_flight": None,
                "errors": errors, "warnings": parse_warnings + warnings,
                "steps": [], "stopped": "校验失败（fail-closed，未调任何接口）",
                "rollback_plan": [], "rollback_gaps": [], "file_journals": [],
                "tile_plan": tile_plan}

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
    preflight_batch = ({"query_many": sr.default_query_many}
                       if query_rows is None else {})
    blocking, advisories = sr.preflight_sections(
        manifest, chain_keys, db, default_site, reader, titles=titles,
        **preflight_batch)
    # 链级预检只按 default_site 问了一次。当同一个工作簿既建「本队列要造的站点」、
    # 又引用「库里已经存在的站点」（样例工作簿：新建站 + 综合行克隆 DEMO 的综合5）时，
    # 后者的判据会被问错对象——按新站查既有综合，必然 missing，于是整条链被拦在起跑线。
    # 修法（G5）：把 blocking 项按「该板块的行真正引用的库内站点」重问一遍（keys 仍是
    # 全链，dependsOn 的「更早生产者」降级语义一字不改），重问到 ready 就撤销该项、
    # 留下如实提示；重问仍 missing 就照拦。库内站点是否存在由 site_case_rows 自己判，
    # 不在这件事上加新抽象。
    blocking, advisories = _reask_blocking_at_real_sites(
        manifest, chain_keys, db, tables, blocking, advisories, reader, titles,
        default_site, **preflight_batch)
    blocking, advisories = _downgrade_seed_pcm_blocking(
        tables, blocking, advisories, default_site=default_site, probe_site=default_site)

    # 2026-11-26：元素配置（config）与 mapping 的 config-name 交叉一致性预检。
    # 为什么在写任何东西之前跑：config 行的元素解析/同名冲突是写者 owner 的判据，
    # 但旧链把它留到 config 步（apply 时 element/config 已写过库）才报；mapping 的
    # 悬空 config-name 更晚，到 mapping 步才以 PRECONDITION 失败。这里一次问清：
    #   · config 有行 → 逐行只读预检（元素/同名/重复），blocking 即停链；
    #   · config 无行 → 不 blocker（本步无需执行），但报告要给出「为什么没有行」；
    #   · mapping 引用 config-name → 本工作簿会建的 / 库内已有的都放行，悬空的阻塞。
    config_precheck = _config_step_precheck(
        tables, db, default_site, reader, on_existing=vault_on_existing)
    mapping_blocking, mapping_warnings, mapping_items = _mapping_config_ref_prechecks(
        tables, db, default_site, config_precheck.get("created_configs") or [], reader)
    # 2026-12-02：站内重叠网格（同图不同 Label）。写者按 ``--on-existing skip``
    # （= vault_on_existing skip/replace）会沿用同一行（label 留空保留原名），否则会
    # CONFLICT；这里提前到写库之前把两件事分开报（见函数 docstring）。
    same_blocking, same_warnings, same_items = _mapping_same_location_prechecks(
        tables, db, default_site, reader,
        on_existing=("skip" if vault_on_existing in ("skip", "replace") else "fail"))
    mapping_blocking = mapping_blocking + same_blocking
    mapping_warnings = mapping_warnings + same_warnings
    mapping_items = mapping_items + same_items
    mapping_precheck = {"step": "mapping", "rows": len(tables.get("mapping") or []),
                         "ok": not mapping_blocking, "blocking": mapping_blocking,
                         "warnings": mapping_warnings, "items": mapping_items,
                         "status": "blocked" if mapping_blocking else "ready"}
    for message in config_precheck.get("blocking") or []:
        blocking.append({"section": "config", "kind": "precheck",
                         "probe": None, "message": message})
    for message in mapping_blocking:
        blocking.append({"section": "mapping", "kind": "precheck",
                         "probe": None, "message": message})
    for message in (config_precheck.get("warnings") or []) + mapping_warnings:
        warnings.append("[预检-提示] " + message)
    if config_precheck.get("blocking"):
        config_precheck["status"] = "blocked"
        config_precheck["ok"] = False
    if mapping_blocking:
        mapping_precheck["status"] = "blocked"
    # blocking 是**失败原因**，必须同时进 errors：只看 errors 的调用方（Excel 驱动脚本、
    # 监控、人工排障）此前拿到的是 {ok:false, steps:[], errors:[]} —— 报了失败却没说为什么。
    # warnings 保留同样的逐条文本（既有报告/测试按 warnings 读，不能删）。
    blocking_errors = [item["message"] for item in blocking]
    for item in blocking:
        warnings.append("[预检-blocking] " + item["message"])
    for item in advisories:
        warnings.append("[预检-提示] " + item["message"])
    # 同名配置冲突属于「选跳过/覆盖就能继续」的预检决断：把它标成 preflight 并
    # 带一张 collisions 表，总控台才能像 vault/机型冲突那样先问处置再重跑。
    # 其余阻断（缺元素、mapping 悬空 config-name、板块前置缺失）换策略也解决不了，
    # 仍按 chain 失败直报。
    config_targets = list(config_precheck.get("collisions") or [])
    non_config_blocking = [item for item in blocking
                           if item.get("section") != "config"]
    config_items_blocked = [item for item in config_precheck.get("items") or []
                            if item.get("blocking")]
    config_choosable = bool(config_targets) and not non_config_blocking \
        and all(item.get("existing_config_ids") for item in config_items_blocked) \
        and all(item.get("skip_ok") or item.get("replace_ok")
                for item in config_items_blocked)
    if blocking and not config_choosable:
        return {"ok": False, "mode": mode, "db": db, "excel": str(excel_path),
                "out_dir": str(out_dir_path), "run_id": run_id,
                "status": "failed", "started_at": started_at,
                "finished_at": _now_iso(),
                "in_flight": None,
                "errors": blocking_errors, "warnings": warnings, "steps": [],
                "stopped": "全链预检 blocking（{} 项）——见 errors/warnings 逐条边界".format(len(blocking)),
                # errors 非空不再等于「Excel 输入有问题」：预检拦的是库内前置缺失，
                # 退出码仍按 EXIT_CHAIN（常量注释：预检或某一步失败）。failure_stage 只
                # 供 main() 区分这两种失败，不是新的错误载体。
                "failure_stage": "chain",
                "config_collisions": {"targets": config_targets},
                "prechecks": {"config": config_precheck, "mapping": mapping_precheck},
                "rollback_plan": [], "rollback_gaps": [], "file_journals": [],
                "tile_plan": tile_plan}
    # 配置冲突若只差「沿用还是覆盖」的决断，不能在这里早退：下面的 vault/对象/机型/
    # 计算现状预检必须照跑，处置对话框才能一次列全站点、地形、粗糙度、CFD 等检查项
    # （2026-12-02 内网：只看到「同名配置 2 个」，其余检查项全缺）。

    # 运行前预检（用户第 2 条）：在写任何库行/文件之前，把「vault 已存在同名文件」
    # 与「库内同名」一次报清。处置策略由调用方（总控台对话框）决定后带 policy 重跑。
    #
    # 2026-11-26：export-result 步的只读前置预检（0 行也跑）先行算出。
    # 旧链对「0 行」只有 skipped：vault 能不能接通、输出目录是否可用、Case 是否可解析
    # 一概不查，用户到真导出时才撞墙。结论进 steps[].precheck 与报告 prechecks；
    # 0 行时不改链语义（本次不导出 ⇒ 不停链），但 reason 必须写明「预检通过/未通过」。
    try:
        export_precheck = _export_step_precheck(
            tables.get("export-result") or [], db=db, vault_root=vault_root,
            out_dir=out_dir_path, apply=apply, default_site=default_site,
            base_dirs=base_dirs,
            allow_production_vault_readonly=(
                allow_production_vault_readonly
                or (allow_prod and is_prod_db(db))),
            page_empty="export-result" in set(tables.empty_sheets or ()))
    except Exception as exc:  # noqa: BLE001 — 预检自身异常不得打断链（步执行通道会再判）
        export_precheck = {
            "step": "export-result", "rows": len(tables.get("export-result") or []),
            "ok": True, "status": "unknown", "checks": [], "blocking": [],
            "notes": ["导出前置预检未完成：{}".format(exc)], "vault": {},
            "output_dirs": [], "cases": [], "server_result_rows": 0,
            "reason": "导出前置预检未完成：{}（本次结论不可用；真导出时执行通道会再判）"
                      .format(exc),
        }
    prechecks = {"config": config_precheck, "mapping": mapping_precheck,
                 "export-result": export_precheck}
    if export_precheck.get("status") == "precheck_blocked":
        for message in export_precheck.get("blocking") or []:
            warnings.append("[预检-提示] export-result（0 行前置预检）：" + message)
    vault_preflight_report = None
    turbine_preflight_report = None
    object_preflight_report = None
    compute_preflight_report = None
    reuse_steps: dict = {}
    reuse_owner_id = ""
    if vault_preflight:
        if vault_on_existing not in VAULT_ON_EXISTING_CHOICES:
            msg = ("--vault-on-existing 只能是 {}（收到 {!r}）".format(
                "/".join(VAULT_ON_EXISTING_CHOICES), vault_on_existing))
            return {"ok": False, "mode": mode, "db": db, "excel": str(excel_path),
                    "out_dir": str(out_dir_path), "run_id": run_id,
                    "status": "failed", "started_at": started_at,
                    "finished_at": _now_iso(), "in_flight": None,
                    "errors": [msg], "warnings": warnings, "steps": [],
                    "stopped": msg, "failure_stage": "input",
                    "rollback_plan": [], "rollback_gaps": [], "file_journals": [],
                    "tile_plan": tile_plan}
        if turbine_on_existing not in turbine_io.TURBINE_ON_EXISTING_CHOICES:
            msg = ("--turbine-on-existing 只能是 {}（收到 {!r}）".format(
                "/".join(turbine_io.TURBINE_ON_EXISTING_CHOICES),
                turbine_on_existing))
            return {"ok": False, "mode": mode, "db": db, "excel": str(excel_path),
                    "out_dir": str(out_dir_path), "run_id": run_id,
                    "status": "failed", "started_at": started_at,
                    "finished_at": _now_iso(), "in_flight": None,
                    "errors": [msg], "warnings": warnings, "steps": [],
                    "stopped": msg, "failure_stage": "input",
                    "rollback_plan": [], "rollback_gaps": [], "file_journals": [],
                    "tile_plan": tile_plan}
        vault_preflight_report = _preflight_vault_targets(
            tables, db, vault_root, base_dirs)
        vault_blocking, vault_warnings = _evaluate_vault_preflight(
            vault_preflight_report, vault_on_existing)
        warnings.extend(vault_warnings)
        # 容器对象（project/site/weather）同名：与 vault/机型同一道预检闸。
        object_preflight_report = _preflight_object_targets(tables, db)
        object_blocking, object_warnings = _evaluate_object_preflight(
            object_preflight_report, vault_on_existing, owner_login_value)
        warnings.extend(object_warnings)
        if vault_on_existing == "replace":
            # 只有预检确认「无下游从属、可安全重建」的既有行才允许写者 --replace；
            # 其余既有行显式标注 False，避免写者按全局策略误删有从属数据的站点/工程。
            for target in object_preflight_report.get("targets") or []:
                kind = str(target.get("kind") or "")
                if kind not in ("project", "site") or not target.get("exists"):
                    continue
                for row in tables.get(kind) or []:
                    if str(row.get("name") or "") == str(target.get("name") or ""):
                        row["replace"] = bool(target.get("replace_ok"))
        # 机型同名与 vault 同名在同一预检闸里：先停链、由人一次性决定跳过/覆盖，
        # 不等到 turbine 步才在链中段失败（前面步骤已经写了库）。
        turbine_preflight_report = _preflight_turbine_targets(tables, db)
        turbine_blocking, turbine_warnings = _evaluate_turbine_preflight(
            turbine_preflight_report, turbine_on_existing, owner_login_value)
        warnings.extend(turbine_warnings)
        # 计算现状（CFD/综合对象建没建、算没算完）：只读提示面，不参与
        # skip/replace 决策。内网 2026-11-30 案例：CFD 已全部算完，预检却只报
        # 「同名/同名机型」，操作员无从判断续跑时该不该再发计算。
        compute_preflight_report = _preflight_compute_targets(
            tables, db, default_site)
        for line in format_compute_status_lines(compute_preflight_report):
            warnings.append("[预检] 计算现状：" + line)
        preflight_blocking = (list(vault_blocking) + list(object_blocking)
                              + list(turbine_blocking))
        reuse_owner_id = ""
        if not blocking and not preflight_blocking and vault_on_existing != "fail":
            # 只有「沿用对象需要接管归属」时才解析当前账号 Id：既有对象本来就归当前登录
            # 所有时无需 UPDATE，也不该因为账号解析失败把一条本来可跑的重跑停掉。
            needs_owner = any(
                str(t.get("owner_login") or "").strip() != owner_login_value
                and not (vault_on_existing == "replace" and t.get("replace_ok"))
                for t in (object_preflight_report.get("targets") or [])
                if t.get("checked") and t.get("exists")
                and not t.get("duplicate") and t.get("skip_ok"))
            # 机型 skip 也在链级补归属（写者 skip 在建 plan 前就返回，自己不写行）。
            if turbine_on_existing == "skip":
                needs_owner = needs_owner or any(
                    str(t.get("owner_login") or "").strip() != owner_login_value
                    for t in (turbine_preflight_report.get("targets") or [])
                    if t.get("checked") and t.get("exists")
                    and not t.get("duplicate") and t.get("skip_ok"))
            if needs_owner:
                reuse_owner_id, owner_err = mw._pick_owner(
                    db, None, owner_login_value)
                if not reuse_owner_id:
                    preflight_blocking.append(
                        "无法确定沿用对象的 OwnerId：{}（可用 --owner-login 指定当前操作员"
                        "登录名后重跑）".format(owner_err or "unknown"))
        if not blocking and not preflight_blocking:
            reuse_blockers: list[str] = []
            reuse_steps = _build_reuse_steps(
                tables, db, vault_on_existing, reuse_owner_id, owner_login_value,
                object_preflight_report, vault_preflight_report, default_site,
                blockers=reuse_blockers)
            preflight_blocking.extend(reuse_blockers)
            preflight_blocking.extend(_object_reuse_gaps(
                tables, object_preflight_report, vault_on_existing, reuse_steps))
        if blocking or preflight_blocking:
            # 全面预检的结论里也带同一份 config/mapping/export 预检（同源对象）。
            vault_preflight_report["prechecks"] = prechecks
            combined_blocking = list(blocking_errors) + list(preflight_blocking)
            stopped_msg = ("运行前预检发现 {} 个需要先决断的问题（未写任何库行/文件）"
                           "——见 vault_collisions / turbine_collisions / "
                           "object_collisions / config_collisions 与 errors".format(
                               len(combined_blocking)))
            return {"ok": False, "mode": mode, "db": db, "excel": str(excel_path),
                    "out_dir": str(out_dir_path), "run_id": run_id,
                    "status": "failed", "started_at": started_at,
                    "finished_at": _now_iso(), "in_flight": None,
                    "errors": combined_blocking, "warnings": warnings, "steps": [],
                    "stopped": stopped_msg, "failure_stage": "preflight",
                    "config_collisions": {"targets": config_targets},
                    "prechecks": prechecks,
                    "rollback_plan": [], "rollback_gaps": [], "file_journals": [],
                    "tile_plan": tile_plan,
                    "vault_collisions": vault_preflight_report,
                    "turbine_collisions": turbine_preflight_report,
                    "object_collisions": object_preflight_report,
                    "compute_status": compute_preflight_report}

    if blocking:
        # vault_preflight 关闭（CLI 缺省）时，同名配置仍要走处置对话框：没有
        # vault/对象/计算现状可列，但配置冲突本身已经足够让总控台问跳过/覆盖。
        return {"ok": False, "mode": mode, "db": db, "excel": str(excel_path),
                "out_dir": str(out_dir_path), "run_id": run_id,
                "status": "failed", "started_at": started_at,
                "finished_at": _now_iso(), "in_flight": None,
                "errors": blocking_errors, "warnings": warnings, "steps": [],
                "stopped": ("运行前预检发现 {} 个需要先决断的问题（未写任何库行/文件）"
                            "——见 config_collisions 与 errors".format(len(blocking))),
                "failure_stage": "preflight",
                "config_collisions": {"targets": config_targets},
                "prechecks": {"config": config_precheck, "mapping": mapping_precheck},
                "rollback_plan": [], "rollback_gaps": [], "file_journals": [],
                "tile_plan": tile_plan}

    if vault_preflight_report is not None:
        # 「运行前全面预检」与 dry-run 报告必须同源：把同一份预检结论挂进 vault 预检
        # 报告，Launcher 不需要第二套判断。
        vault_preflight_report["prechecks"] = prechecks

    steps: list[dict] = []
    stopped: Optional[str] = None
    # P1 #5：队列级失败原因。此前 steps 为空时报告是 {ok:false, steps:[], errors:[]}
    # ——报了失败却没有任何诊断（_skel_apply2.json 就是这样一次无诊断中止）。
    # 步级失败的原因在 steps[].reason；队列级（循环本身抛异常）没有步可挂，只能进这里。
    queue_errors: list[str] = []
    call_index = 0
    # G3：按执行顺序记录每一次调用留下的 rollback.sql（级联回滚吃这个序列，逆序跑）。
    rollback_plan: list[dict] = []
    rollback_gaps: list[str] = []
    # P0-3：本次运行派生过的写盘 journal（执行序）。成功统一 mark_completed；
    # 失败只报路径，撤销由 run_rollback / main 的中断自动回滚按逆序做。
    file_journals: list[Path] = []
    # dry-run 专用：依赖「本 workbook 更早 sheet 将创建的对象」的步骤在 dry-run 里
    # 必然解析失败（库态不变），这不是编排错误——单列 expected-dry-run，不告失败。
    produced_earlier: set[str] = set()
    # P2 收口（2026-11-11）：中断恢复。in_flight 记录「已经发起、尚未拿到结果」的调用：
    # Ctrl-C 落在这里时，接口可能已经写库/写盘，但结果 JSON 永远不会回来。没有这条
    # 记录，rollback_plan 里就没有这一段，清理方也就不知道要撤什么。
    interrupted = False
    # P0-3：用户「停止全链构建」的协作式取消。与 interrupted（Ctrl-C）分开记账：
    # 取消不是失败，final_status 用 "cancelled" 表达。
    cancelled = False
    in_flight: Optional[dict] = None
    # P0-2：export-result 不走 _run_interface 的 in_flight 赋值路径，用同一个盒子
    # 把「已发起、未拿到结果」的导出调用交给下面的 KeyboardInterrupt 分支。
    in_flight_box: dict[str, Optional[dict]] = {"current": None}
    # 已回调过的 step（按对象身份）：保证每一步只发一次终态事件。
    emitted_steps: set[int] = set()

    # 进度回调（2026-11-25）：调用方（Launcher 向导）要在链执行过程中逐事件拿到
    # 「某步开始」「某步进入终态」，而不是等 run_chain 返回后一次性读 steps——后者
    # 在长链里等于整段无进度。回调只作观测面：异常一律吞掉（进度显示失败绝不允许
    # 影响业务链），且传给回调的必须是深拷贝（回调拿到引用后改字段会污染真实 step）。
    def _emit_step_start(sheet_val: str, order_val: int, total_val: int) -> None:
        if on_step_start is None:
            return
        try:
            on_step_start(sheet_val, order_val, total_val)
        except Exception:  # noqa: BLE001 — 观测面异常不得打断业务链
            pass

    def _emit_step(step_val: dict) -> None:
        if on_step is None:
            return
        # 同一步只回调一次：正常路径与中断/异常收口路径可能都走到同一条 step
        # （异常落在「已 append 但未回调」窗口之外时），重复回调会让向导多计一步。
        marker = id(step_val)
        if marker in emitted_steps:
            return
        emitted_steps.add(marker)
        try:
            payload = json.loads(json.dumps(step_val, default=str))
        except Exception:  # noqa: BLE001 — 无法序列化时退回浅层摘要，仍不打断链
            payload = {key: step_val.get(key) for key in
                       ("sheet", "section", "rows", "status", "reason")}
        try:
            on_step(payload)
        except Exception:  # noqa: BLE001 — 同上
            pass

    def _save_manifest(status_val: str, *, in_flight_val: Optional[dict] = None,
                       finished: bool = False, rollback_summary_val: Optional[dict] = None,
                       current_step: Optional[dict] = None,
                       override_file_journals: Optional[list] = None,
                       fail_closed: bool = False) -> None:
        if not apply:
            return
        now_iso = _now_iso()
        fj_list = override_file_journals if override_file_journals is not None else [str(p) for p in file_journals]
        manifest_payload = {
            "status": status_val,
            # P0-3：用户停止与业务失败在 manifest 里可区分（UI/续跑判定用）。
            "cancelled": bool(cancelled),
            "run_id": run_id,
            "started_at": started_at,
            "mode": mode,
            "db": db,
            "dispatch": dispatch_mode,
            "excel": str(excel_path),
            "out_dir": str(out_dir_path),
            "steps": _serialize_steps_for_manifest(steps, current_step, warnings=warnings),
            "rollback_plan": list(rollback_plan),
            "rollback_gaps": list(rollback_gaps),
            "file_journals": fj_list,
            "in_flight": in_flight_val,
            "owner_login": owner_login_value,
            "compute": {
                "dispatched": bool(compute_state["dispatched"]),
                "priorDispatched": dict(compute_state.get("prior_dispatch") or {}),
                "cfdIds": list(compute_state["cfd_ids"]),
                "atlasIds": list(compute_state.get("atlas_ids") or []),
                "synthesisIds": list(compute_state["wra_ids"]),
                "synthesisNumbers": list(compute_state["wra_numbers"]),
                "synthesisByName": dict(compute_state.get("synth_numbers") or {}),
                "synthesisAnalysisIds": list(compute_state.get("wra_analysis") or []),
                "jobs": dict(compute_state.get("jobs") or {}),
                "mappingSend": dict(compute_state.get("mapping_send") or {}),
                "s4Surfer": dict(compute_state.get("s4_surfer") or {}),
                "enabled": dict(compute_state.get("features") or {}),
                # 失败重发策略（2026-12-08）：审计要能看出本轮兜底开没开、等多久。
                "retry": {"max": int(send_retry_max or 0),
                          "backoffSeconds": max(0.0, float(
                              send_retry_backoff_seconds or 0.0))},
            },
        }
        if finished:
            manifest_payload["finished_at"] = now_iso
            manifest_payload["duration_ms"] = _step_duration(chain_started)
        if rollback_summary_val is not None:
            manifest_payload["rollback_summary"] = rollback_summary_val
        try:
            mup_file_journal.atomic_write_json(manifest_path, manifest_payload)
        except Exception as exc:
            if fail_closed:
                # P2-1：初始 running manifest 写失败时异常上抛，由调用方立即 fail-closed。
                raise
            # 中期/终态写失败仍保持 warning 降级：warning 进报告，stderr 即时输出
            # （JSON 模式的 stdout 是单一负载，stderr 不污染）。
            warnings.append(f"[WARN] manifest 落盘失败: {exc}")
            print(f"[WARN] manifest 落盘失败: {exc}", file=sys.stderr)

    # ---- 链内计算发送（用户选项「链内全自动」）--------------------------------
    # 已派发过集群作业这一事实要贯穿到链尾：一旦派发，失败时不得自动回滚。
    compute_state: dict[str, Any] = {
        "dispatched": False,
        "cfd_done": False,
        "cancelled": False,
        "cfd_ids": [],
        "cfd_case": "",
        "atlas_ids": [],
        "wra_done": False,
        "wra_ids": [],
        "wra_meta": {},
        "mapping_send": {},
        "mapping_ids": [],
        "mapping_meta": {},
        "mapping_resolved": False,
        "s4_surfer": {},
        # 综合名称 → 本链实际综合号（写者新建=plan.synthesis_number，skip=回执
        # synthesis_number）。导出步据此把导出行从工作簿里的 1/2/3 绑到真实号：
        # Case 已有综合时，写者从 max+1 起编号，写死 1–3 会导出旧综合的 .wrp。
        "synth_numbers": {},
        "wra_analysis": [],
        "wra_numbers": [],
        "wra_case": "",
        "jobs": {},
        # 本次工作簿显式开启的功能（证据面）：只记「工作簿里填了什么」，不替
        # 库内既有对象猜是否需要重发；发送 receipt 再按库面开关复核。
        "features": {
            "curtailment": sorted({str(row.get("analysis") or "").strip()
                                   for row in (tables.get("curtailment") or [])
                                   if str(row.get("analysis") or "").strip()}),
            "largePark": sorted({str(row.get("analysis") or "").strip()
                                 for row in (tables.get("large-park") or [])
                                 if str(row.get("analysis") or "").strip()}),
        },
        # 上一轮 manifest 已派发过作业（同库）：续跑本轮不重发时，回滚红线仍要生效。
        "prior_dispatch": (
            _prior_dispatch_from_manifest(manifest_path, db) if apply else {}),
        "last_payload": {},
    }
    # 续跑不重发时，红线仍要提前讲清：本轮的失败不会自动撤销上一轮派发的作业对象。
    _prior_fact = compute_state.get("prior_dispatch") or {}
    if apply and (_prior_fact.get("cfd") or _prior_fact.get("wra")):
        warnings.append(
            "[回滚] 上一轮 manifest（{}）记录已派发过集群作业：本轮即使失败也不会"
            "自动回滚；撤销请先确认作业终态后人工处理".format(
                _prior_fact.get("manifest") or "未记路径"))

    def _publish_compute(stage_val: str, payload: dict) -> None:
        """把发送/计算进度投影到 logs/gate_state.json（只读控制面，异常吞掉）。"""
        try:
            import wt_gate_state
            compute_state["last_payload"] = dict(payload or {})
            wt_gate_state.publish(
                state="waiting", stage=stage_val,
                progress={
                    "states": dict(payload.get("states") or {}),
                    "percent": payload.get("percent"),
                },
                elapsed_seconds=payload.get("elapsedSeconds"))
        except Exception:  # noqa: BLE001 —— 观测面故障不得打断链
            pass
        # 报告面回调（总控台用它写 [COMPUTE] 日志行）：与门状态同一份 payload，
        # 消费方自己决定降频/裁剪；异常同样吞掉。
        if on_compute is not None:
            try:
                on_compute(stage_val, dict(payload or {}))
            except Exception:  # noqa: BLE001
                pass

    def _publish_compute_final(stage_val: str, ok_val: bool, reason: str = "") -> None:
        try:
            import wt_gate_state
            payload = compute_state.get("last_payload") or {}
            wt_gate_state.publish(
                state=("passed" if ok_val else "failed"), stage=stage_val,
                reason=(None if ok_val else (reason or None)),
                progress={
                    "states": dict(payload.get("states") or {}),
                    "percent": (100 if ok_val else payload.get("percent")),
                },
                elapsed_seconds=payload.get("elapsedSeconds"))
        except Exception:  # noqa: BLE001
            pass

    def _send_backoff_wait(seconds: float) -> bool:
        """重发前的退避等待（可被用户停止打断）；返回 False=被取消。"""
        deadline = time.monotonic() + max(0.0, float(seconds))
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return True
            if cancel_check is not None and cancel_check():
                return False
            time.sleep(min(1.0, remaining))

    def _send_step(kind_val: str, sheet_val: str, subjects_val, case_val,
                   order_val: int, numbers_val=None) -> bool:
        """跑发送步（含失败重发兜底）并把终态挂进 steps；返回 True=继续链。

        兜底策略（2026-12-08 用户口径）：
          1. 每次尝试后都用 DB 面（wait_runner once=True）独立复核；
          2. 只把复核为 ``failed`` 的对象重发（MUP 失败收尾已写 ErrorCode 并清结果
             文件；``DASController.PrepareCFD`` / ``WRAAnalysisController.PrepareWRA``
             的 IL 也表明重发走正常准备流程），其余状态一律不猜；
          3. 次数由 ``send_retry_max`` 限死，第 2+ 次尝试带 ``retry_mode``（放宽
             CFDInputFiles 残留 / 综合 status=2+ErrorCode 且无结果文件的预检），
             红线 10d（有结果文件）不放宽；
          4. 退避期间响应「停止」；用户停止不重发；
          5. 每次尝试各留一条 call 证据（attempt/retryMode/subjectsStatus），
             最终仍失败时文案列出剩余未完成对象。
        """
        send_step_started = time.monotonic()
        stage_val = "cfd" if kind_val == "cfd" else "comprehensive"
        step_val: dict[str, Any] = {
            "sheet": sheet_val, "section": None, "rows": len(subjects_val),
            "status": "pending", "calls": [], "probes": {}, "synthetic": True,
        }
        _emit_step_start(sheet_val, order_val, len(CHAIN))
        # 前台批量里的绘图综合同样先做只读数据面预检：这里只把「派发后引擎必崩」的
        # 具体理由写进报告（不改派发名单——前台批量的语义是操作员一次发完）。
        if kind_val != "cfd" and subjects_val:
            try:
                import mup_mapping_readiness as mapping_ready
                ready = mapping_ready.mapping_preflight(reader, db, list(subjects_val))
                if ready.get("checked"):
                    step_val.setdefault("probes", {})["mapping_readiness"] = ready
                for problem in ready.get("problems") or []:
                    text_val = str(problem.get("message") or "").strip()
                    if not text_val:
                        continue
                    # 前台批量语义是操作员一次发完：这里只告警，不撤名单，文案要说明后果。
                    warn_val = "[发送] {}；前台批量仍按名单发送，该综合可能计算失败。".format(
                        text_val.rstrip("。").rstrip())
                    if warn_val not in warnings:
                        warnings.append(warn_val)
                # 几何余量 / Surf 元数据 / PostCFD 终态：只读证据面，只进 warning，
                # 不改变 blocking 与派发名单。
                for warning in ready.get("warnings") or []:
                    text_val = str(warning.get("message") or "").strip()
                    if not text_val:
                        continue
                    step_val.setdefault("warnings", []).append(text_val)
                    warn_val = "[发送] {}".format(text_val)
                    if warn_val not in warnings:
                        warnings.append(warn_val)
            except Exception:  # noqa: BLE001 —— 预检只是证据面，不拦前台批量
                pass
        ok_val = False
        max_attempts = 1 + max(0, int(send_retry_max or 0))
        attempt = 0
        retry_subjects = list(subjects_val)
        entry: dict = {}
        last_statuses: list = []
        last_unresolved: list = []
        while True:
            attempt += 1
            entry = {}
            try:
                ok_val, entry = _run_compute_send_step(
                    step_val, kind=kind_val, db=db, case=case_val,
                    subjects=retry_subjects, login=(_send_login_value()),
                    mode=mode, timeout_min=send_timeout_min,
                    poll_seconds=send_poll_seconds, priority=send_priority,
                    send_runner=send_runner,
                    retry_mode=(attempt > 1),
                    on_progress=lambda payload: _publish_compute(stage_val, payload),
                    cancel_check=cancel_check)
            except Exception as exc:  # noqa: BLE001 —— 失败也要留下明确的步终态
                ok_val = False
                entry = {"kind": kind_val, "subjects": list(retry_subjects),
                         "ok": False, "exit_code": None, "code": "error",
                         "message": "{}发送异常：{}: {}".format(
                             sheet_val, type(exc).__name__, exc),
                         "counts": {}, "jobs": {}}
            entry["attempt"] = attempt
            if attempt > 1:
                entry["retry"] = True
            receipt_val = entry.get("receipt") or {}
            # 发送 receipt 里的告警（跳过 TLS 校验、生产库提醒、连接配置告警等）进报告：
            # 这些是操作员在向导/日志里唯一能看到的环境事实。
            for warn_val in receipt_val.get("warnings") or []:
                text_val = str(warn_val or "").strip()
                if text_val and text_val not in warnings:
                    warnings.append(text_val)
            # P0-3：宿主报告「被用户取消」——记进 compute_state，主循环据此把本步的
            # 失败文案换成「用户停止」，并保留已派发事实（红线：不回滚）。
            if bool(receipt_val.get("cancelled")):
                compute_state["cancelled"] = True
            # 「已派发」只认宿主进程真的被拉起（receipt.dispatched）：全部对象都已有
            # 结果（nothing_to_send）或被 TLS 闸门拦下时宿主根本没起，链失败照旧
            # 可以自动回滚。旧 receipt 没有 dispatched 字段时退回 sent 判定。
            legacy_sent = "dispatched" not in receipt_val and bool(entry.get("sent"))
            if bool(entry.get("dispatched")) or legacy_sent:
                compute_state["dispatched"] = True
                # 作业号进报告/清单：内网排障要拿它去 HPC 侧核对（CFD 与综合各一组）。
                # 重发会换新作业号：合并而不是覆盖，历次尝试的作业号都要留证据。
                jobs_for_kind = compute_state.setdefault("jobs", {}).setdefault(
                    kind_val, {})
                jobs_for_kind.update(dict(entry.get("jobs") or {}))
            # 宿主报告终态后，再用 DB 面独立复核（客户端写回 ExecutionStatus 的
            # 事实来源）；失败尝试也要复核——重发名单只从库面事实里取。
            # 发送侧的作业类型是 cfd/wra（mup_send_host 的词汇），等待侧只认
            # cfd/synthesis（mup_compute_wait 的词汇）——在跨域调用这一层映射一次。
            frame = None
            if ok_val or bool(entry.get("dispatched")) or legacy_sent:
                wait_kind = "cfd" if kind_val == "cfd" else "synthesis"
                try:
                    frame = (wait_runner or _default_wait_runner)(
                        db=db, kind=wait_kind, case_token=case_val,
                        cfd_ids=(list(subjects_val) if kind_val == "cfd" else None),
                        synthesis_numbers=(
                            list(numbers_val if numbers_val is not None
                                 else compute_state["wra_numbers"])
                            if kind_val != "cfd" else None),
                        once=True, allow_gaps=True)
                    entry["verify"] = {
                        "ok": bool(frame.get("ok")),
                        "status": frame.get("status"),
                        "reason": frame.get("reason"),
                        "counts": frame.get("counts"),
                    }
                    if not frame.get("ok"):
                        ok_val = False
                        entry["message"] = (
                            (entry.get("message") or "") +
                            "；DB 复核未通过：{}".format(
                                frame.get("reason") or frame.get("status")))
                except Exception as exc:  # noqa: BLE001 —— 复核失败按未通过处理
                    ok_val = False
                    frame = None
                    entry["verify"] = {"ok": False,
                                       "reason": "{}: {}".format(type(exc).__name__, exc)}
                    entry["message"] = ((entry.get("message") or "") +
                                        "；DB 复核异常：{}".format(exc))
            # 重发候选只来自本次 DB 复核的 targets（旧等待器/替身没有 targets ⇒ 不重发）。
            retry_next, statuses, unresolved = _retry_plan(
                kind_val, frame, list(subjects_val),
                compute_state.get("wra_meta") or {})
            if statuses:
                entry["subjectsStatus"] = statuses
            if unresolved:
                entry["subjectsUnresolved"] = unresolved
                warn_val = ("[发送] 库面状态为 failed 但无法归属到发送名单的对象：{}；"
                            "不重发，请人工确认").format(
                                "、".join(str(row.get("label") or row.get("id"))
                                         for row in unresolved))
                if warn_val not in warnings:
                    warnings.append(warn_val)
            last_statuses = statuses
            last_unresolved = unresolved
            step_val["calls"].append(entry)
            if ok_val:
                break
            if compute_state.get("cancelled"):
                break
            remaining = max_attempts - attempt
            if not retry_next or remaining <= 0:
                break
            if not _send_backoff_wait(send_retry_backoff_seconds):
                compute_state["cancelled"] = True
                entry["retryBackoffCancelled"] = True
                break
            entry["retryNext"] = list(retry_next)
            retry_subjects = retry_next
        step_val["attempts"] = attempt
        if ok_val and attempt > 1:
            entry["message"] = "{}（第 {} 次尝试成功，前 {} 次失败对象已重发）".format(
                entry.get("message") or "", attempt, attempt - 1)
        step_val["status"] = "ok" if ok_val else "failed"
        if not ok_val:
            reason = str(entry.get("message") or "{} 发送未通过".format(sheet_val))
            if attempt > 1:
                reason = "{}；累计尝试 {} 次（重发 {} 次）".format(
                    reason.rstrip("。"), attempt, attempt - 1)
            leftover = [row for row in last_statuses if row.get("state") != "done"]
            if leftover:
                reason += "；仍未完成的对象：" + "、".join(
                    "{}（{}）".format(row.get("label") or row.get("id"),
                                      row.get("state")) for row in leftover)
            if last_unresolved:
                reason += "；另有 {} 个失败对象无法归属到发送名单（不重发）".format(
                    len(last_unresolved))
            step_val["reason"] = reason
        step_val["duration_ms"] = _step_duration(send_step_started)
        steps.append(step_val)
        _emit_step(step_val)
        _save_manifest("running", in_flight_val=None)
        _publish_compute_final(stage_val, ok_val, step_val.get("reason") or "")
        return ok_val

    def _send_login_value() -> str:
        if send_login and str(send_login).strip():
            return str(send_login).strip()
        return _default_send_login()

    def _spawn_mapping_background(mapping_ids, case_val, order_val) -> None:
        """把「综合4 Mapping」交给独立后台宿主发送/等待，本链不阻塞。

        派发前先跑一次**只读数据面预检**（mup_mapping_readiness，2026-12-02 内网
        「值不能为 null，参数名: source」）：含绘图元素的综合，首 CFD 的 Surf 结果
        文件名里必须带当前绘图元素 Id，否则引擎退回 dirmap；库里没有 Dirmap 结果件
        时对 null 做 Enumerable.Count 直接崩。预检不通过 → 不派发，理由写进报告。

        再只读 WROutputs.ExecutionStatus/ErrorCode：已有结果（2 且 ErrorCode 空）/
        已在计算（1）/上次已终止（2 且 ErrorCode 非空）都不重发；只有明确为空
        （NO_ROW / NULL / 0）才派发。读失败或状态不明 → 不猜、不派发，记 warning
        留人工处理。拉起失败同样只记 skipped 终态 + warning：Mapping 不影响综合
        1–3 的导出，链继续。
        """
        import mup_send_host as send_mod
        import mup_compute_wait as cw

        started = time.monotonic()
        step_val: dict[str, Any] = {
            "sheet": "send-mapping", "section": None, "rows": len(mapping_ids),
            "status": "skipped", "calls": [], "probes": {},
            "synthetic": True, "background": True,
        }
        _emit_step_start("send-mapping", order_val, len(CHAIN))
        meta = compute_state.get("wra_meta") or {}
        to_send: list[tuple[str, dict]] = []
        reasons: list[str] = []
        # 派发前只读数据面预检（引擎 IL 取证见 mup_mapping_readiness 模块 docstring）：
        # 含绘图元素的综合若「首 CFD 的 Surf 里没有当前绘图元素 Id」且「没有 Dirmap
        # 结果件」，派发后引擎必抛「值不能为 null，参数名: source」，并把 WROutputs
        # 写成 2+ErrorCode（之后状态闸门不会再发）。宁可在这里不派发。
        import mup_mapping_readiness as mapping_ready
        names_for_preflight = {
            sid: str((meta.get(sid) or {}).get("name") or sid)
            for sid in mapping_ids}
        try:
            readiness = mapping_ready.mapping_preflight(
                reader, db, mapping_ids, names=names_for_preflight)
        except Exception as exc:  # noqa: BLE001 —— 读失败按 fail-closed（不猜）
            readiness = {"ok": False, "checked": 0, "not_mapping": 0,
                         "problems": [], "syntheses": {},
                         "error": "{}: {}".format(type(exc).__name__, exc)}
        blocked: dict[str, list[str]] = {}
        if readiness.get("error"):
            reasons.append(
                "Mapping 派发前预检读库失败（{}）；为防引擎侧崩溃，本次全部不派发"
                .format(readiness["error"]))
            blocked = {sid: [] for sid in mapping_ids}
        else:
            for problem in readiness.get("problems") or []:
                sid = str(problem.get("synthesis") or "")
                message = str(problem.get("message") or "").strip()
                if message:
                    # 模块只陈述事实；这里才是「后台通道不派发」的策略与兜底文案。
                    text_val = "{}；本次不派发。".format(message.rstrip("。").rstrip())
                    if text_val not in reasons:
                        reasons.append(text_val)
                    blocked.setdefault(sid, []).append(text_val)
        if readiness.get("syntheses"):
            # 报告面证据：绘图元素、首 CFD、Surf 元素 Id、Dirmap 件数、notes。
            step_val.setdefault("probes", {})["mapping_readiness"] = readiness
        # 几何余量 / Surf 元数据 / PostCFD 终态：只进 warning，不改变 blocked/skipped/ok。
        for warning in readiness.get("warnings") or []:
            text_val = str(warning.get("message") or "").strip()
            if not text_val:
                continue
            step_val.setdefault("warnings", []).append(text_val)
            warn_val = "[发送] {}".format(text_val)
            if warn_val not in warnings:
                warnings.append(warn_val)
        for sid in mapping_ids:
            info = meta.get(sid) or {}
            label = str(info.get("name") or sid)
            analysis_id = str(info.get("analysis_id") or "").strip()
            status = None
            error_flag = False
            if analysis_id:
                try:
                    rows = reader(db, (
                        "SELECT ISNULL((SELECT CASE WHEN o.ExecutionStatus IS NULL "
                        "THEN 'NULL' ELSE CONVERT(nvarchar(4), o.ExecutionStatus) END "
                        "FROM dbo.WROutputs o WHERE o.WRAnalysis_Id={a}), 'NO_ROW'), "
                        "ISNULL((SELECT CASE WHEN NULLIF(LTRIM(RTRIM(o.ErrorCode)), '') "
                        "IS NULL THEN '0' ELSE '1' END "
                        "FROM dbo.WROutputs o WHERE o.WRAnalysis_Id={a}), '0');"
                    ).format(a=cw._lit(analysis_id)))
                    if rows:
                        status = str(rows[0][0]).strip()
                        error_flag = len(rows[0]) > 1 and str(rows[0][1]).strip() == "1"
                except Exception as exc:  # noqa: BLE001 —— 读不到状态不猜
                    reasons.append(
                        "Mapping「{}」的 WROutputs 状态读取失败（{}: {}）；为防重复"
                        "派发未发送".format(label, type(exc).__name__, exc))
                    continue
            if status == "2":
                if error_flag:
                    reasons.append(
                        "Mapping「{}」上次计算已终止（ExecutionStatus=2 且 ErrorCode "
                        "非空），本次不重发；需要重算请先到计算状态确认原因".format(label))
                else:
                    reasons.append("Mapping「{}」已有计算结果（ExecutionStatus=2），不重发"
                                   .format(label))
                continue
            if status == "1":
                reasons.append("Mapping「{}」已在计算中（ExecutionStatus=1），不重复发送"
                               .format(label))
                continue
            if status not in ("NO_ROW", "NULL", "0"):
                reasons.append(
                    "Mapping「{}」无法确认可安全派发（WROutputs 状态={!r}）；"
                    "为防重复未发送".format(label, status))
                continue
            if sid in blocked:
                # 预检已给出「派发后引擎必崩」的具体理由（含 Surf/Dirmap 证据），不派发。
                continue
            to_send.append((sid, info))

        spawned: list[dict] = []
        for sid, info in to_send:
            label = str(info.get("name") or sid)
            safe_name = re.sub(r"[^0-9A-Za-z_.-]+", "_", label)[:40] or "mapping"
            # 回执/日志按「综合 + run」落独立目录：同名综合重跑会覆盖上一轮
            # receipt.json，旧 manifest 里的路径就会指向新进程的证据；不同综合
            # 清洗后同骨架也会互相竞争同一批文件。
            sid_token = re.sub(r"[^0-9A-Za-z]+", "", sid)[:8] or "x"
            run_token = re.sub(r"[^0-9A-Za-z]+", "", run_id or "")[:8] \
                or uuid.uuid4().hex[:8]
            dest = out_dir_path / mode / (
                "send-mapping-{}-{}-{}".format(safe_name, sid_token, run_token))
            try:
                record = send_mod.spawn_detached(
                    "wra", db=db,
                    case=compute_state["wra_case"] or case_val,
                    subject=sid, login=_send_login_value(),
                    log_path=str(dest / "host.log"),
                    receipt_path=str(dest / "receipt.json"),
                    timeout_min=send_timeout_min,
                    poll_seconds=send_poll_seconds)
            except Exception as exc:  # noqa: BLE001 —— 后台派发失败不阻塞导出
                reasons.append(
                    "Mapping「{}」后台发送未拉起（{}: {}）；未派发"
                    .format(label, type(exc).__name__, exc))
                continue
            # Popen 成功只说明进程起来了：秒退（口令/连接/宿主配置错误）必须在
            # 这里识别为非派发，不能记 dispatched（它会抑制链级回滚、让续跑误判）。
            exit_code = record.get("exit_code")
            if record.get("status") == "exited" and exit_code not in (0, None):
                reasons.append(
                    "Mapping「{}」后台进程启动后立即退出（exit {}），未确认派发；"
                    "日志 {}，回执 {}".format(
                        label, exit_code, record.get("stdout") or record.get("log"),
                        record.get("receipt")))
                continue
            record.update({"subject": sid, "name": label, "background": True,
                           "status": ("finished_quick"
                                      if record.get("status") == "exited"
                                      else "dispatched")})
            compute_state["mapping_send"][sid] = record
            compute_state["dispatched"] = True
            # jobs 各组的 value 一律是「作业号字符串」（失败说明会直接列出来）；
            # pid/日志/receipt 的完整记录另存 mappingSend，不改变既有消费形状。
            compute_state.setdefault("jobs", {}).setdefault("mapping", {})[sid] = \
                str(record["pid"])
            spawned.append(record)
            # spawn_detached 的回执是「进程已拉起」记录（pid/log/receipt），不是
            # 发送调用回执；它没有 ok/message，直接进 calls 会被报告按调用渲染成
            # 「[FAIL] None」。在生成边界补齐调用形状，完整派发事实仍保留。
            step_val["calls"].append(dict(
                record,
                ok=True,
                message="Mapping「{}」已交后台宿主发送（pid {}），本链不等待其结果"
                        .format(label, record.get("pid"))))

        if spawned:
            step_val["status"] = "ok"
            step_val["reason"] = (
                "Mapping 已交后台宿主发送（pid {}）：本链不等待其结果，继续导出综合 1–3；"
                "后台进度/结果见 manifest.compute.mappingSend 里的 receipt 与日志".format(
                    "、".join(str(record["pid"]) for record in spawned)))
        elif reasons:
            step_val["reason"] = "；".join(reasons)
        else:
            step_val["reason"] = "没有需要发送的 Mapping 综合"
        warnings.extend("[发送] " + reason for reason in reasons)
        step_val["duration_ms"] = _step_duration(started)
        steps.append(step_val)
        _emit_step(step_val)
        _save_manifest("running", in_flight_val=None)

    # P1-9：预检通过后：若存在旧终态 manifest 先改名归档，再写入初始 running manifest。
    # 归档失败（os.replace 报错 / 备份名冲突重试后仍失败）必须 fail-closed：
    # 旧 manifest 里是上一轮的 rollback_plan/file_journals 回滚面，被新 running
    # manifest 覆盖即永久丢失。旧文件不动、一个字节都不写。
    if apply:
        if manifest_path.is_file() and _archive_previous_manifest(manifest_path) is None:
            manifest_str = str(manifest_path)
            stopped_msg = (
                f"旧 manifest 无法归档（改名失败）：{manifest_str}；"
                f"为保护上一轮回滚面（rollback_plan/file_journals）本次不写入任何 manifest。"
                f"手工处理：确认该文件已不再需要后，自行移走或备份（例如改名为 "
                f"{manifest_str}.bak），再重跑。"
            )
            return {
                "ok": False, "mode": mode, "db": db, "excel": str(excel_path),
                "out_dir": str(out_dir_path), "run_id": run_id,
                "status": "failed", "started_at": started_at,
                "finished_at": _now_iso(),
                "in_flight": None, "errors": [stopped_msg], "warnings": [],
                "steps": [], "stopped": stopped_msg,
                "rollback_plan": [], "rollback_gaps": [], "file_journals": [],
                "tile_plan": tile_plan,
                "manifest_archive_failure": {
                    "path": manifest_str,
                    "recovery_hint": "自行移走/备份该 manifest 后重跑；上一轮残留可用 "
                                     f"--rollback-manifest {manifest_str} 检查",
                },
            }
        try:
            # P2-1：初始 running manifest 是崩溃恢复承诺的根基——建不起来就立即
            # fail-closed（不调任何接口、不写库），中期/终态写失败才降级 warning。
            _save_manifest("running", in_flight_val=None, fail_closed=True)
        except Exception as exc:  # noqa: BLE001 — 任何写失败都必须拦住整条链
            manifest_str = str(manifest_path)
            stopped_msg = (
                f"无法建立运行 manifest，崩溃恢复不可用：{exc}；"
                f"manifest 路径: {manifest_str}。本次 fail-closed：不调用任何接口、不写库；"
                f"请检查 out_dir 可写性与磁盘空间后重跑。"
            )
            return {
                "ok": False, "mode": mode, "db": db, "excel": str(excel_path),
                "out_dir": str(out_dir_path), "run_id": run_id,
                "status": "failed", "started_at": started_at,
                "finished_at": _now_iso(),
                "in_flight": None, "errors": [stopped_msg], "warnings": [],
                "steps": [], "stopped": stopped_msg,
                "rollback_plan": [], "rollback_gaps": [], "file_journals": [],
                "tile_plan": tile_plan,
                "manifest_write_failure": {
                    "path": manifest_str,
                    "reason": str(exc),
                    "recovery_hint": "确认 out_dir 可写/磁盘有空间后重跑",
                },
            }

    def _absorb_aborted_call(*, step_message: str, call_code: str,
                             label: str, state: str) -> None:
        """把「已发起、未拿到结果」的那次调用补进撤销面（中断与队列级异常共用）。

        导出通道用 in_flight_box 登记（返回后才清空）；接口通道两者同值。兜底读局部
        in_flight：万一异常落在 _run_interface 返回后的结果加工窗口，这次调用的
        journal 也还在撤销面里。

        label/state 只是文案：中断说「被中断」，队列级异常说「异常中止」，撤销面的
        记账口径（rollback_plan / rollback_gaps / file_journals / steps）完全一致。
        """
        nonlocal in_flight
        in_flight = in_flight_box["current"] or in_flight
        if not (apply and in_flight is not None):
            return
        # 打断可能落在「撤销面已登记、in_flight 尚未清空」的窗口：同一次调用
        # 已在 rollback_plan 里就不再重复登记。
        already_registered = any(
            item.get("order") == in_flight["order"]
            and item.get("sheet") == in_flight["sheet"]
            for item in rollback_plan)
        # P0-2：export-result 走专用分支，没有 rollback.sql（零库写），撤销面只有
        # 本次派生的文件 journal；接口调用则从写者日志/已落盘 rollback.sql 恢复。
        export_only = bool(in_flight.get("export_journal_only"))
        if export_only:
            sql_path, file_path, file_created = None, None, None
        else:
            # 被打断的这次调用没有结果 JSON：从写者日志/已落盘 rollback.sql 恢复撤销面。
            sql_path, file_path, file_created = _recover_interrupted_artifact(in_flight)
        rollback_item = {"order": in_flight["order"], "sheet": in_flight["sheet"],
                         "section": in_flight["section"], "mode": mode, "db": db,
                         "sql_path": sql_path, "exists": bool(sql_path),
                         "interface_ok": False, "auto_rollback": None,
                         "interrupted": True}
        if export_only:
            rollback_item["no_db_writes"] = True
        if file_path:
            rollback_item["file_path"] = file_path
            if file_created is not None:
                rollback_item["file_created"] = file_created
        # P0-2：本次调用派生的 journal 必须同时进 rollback_item / rollback_plan
        # 与 file_journals——否则中断后自动回滚只知道库面，文件面会成孤儿，
        # 而报告仍会写「无遗留」。
        journal_path = in_flight.get("file_journal")
        journal_exists = False
        if journal_path:
            journal_exists = Path(journal_path).is_file()
            rollback_item["file_journal"] = str(journal_path)
            rollback_item["file_journal_exists"] = journal_exists
            if journal_exists and Path(journal_path) not in file_journals:
                file_journals.append(Path(journal_path))
        if not already_registered:
            rollback_plan.append(rollback_item)
        if sql_path is None:
            if export_only:
                if journal_path and journal_exists:
                    warnings.append(
                        "[{}] 第 {} 次调用（sheet={}）的导出 journal 已记录，"
                        "按它撤销本次已写文件: {}"
                        .format(label, in_flight["order"], in_flight["sheet"], journal_path))
                else:
                    warnings.append(
                        "[{}] 第 {} 次调用（sheet={}）未生成导出 journal："
                        "该次调用没有已记录的文件写盘（导出零库写）"
                        .format(label, in_flight["order"], in_flight["sheet"]))
            else:
                gap = ("[{}] 第 {} 次调用（sheet={}）{}且没有可恢复的 rollback.sql："
                       "若接口已写库，本工具无法自动清理，请人工核对"
                       .format(label, in_flight["order"], in_flight["sheet"], state))
                if journal_path and journal_exists:
                    gap += "；文件面按 journal 撤销（{}）".format(journal_path)
                warnings.append(gap)
                # 必须进 gap：否则 rollback_sequence 跳过该段、run_rollback 仍报 ok，
                # 中断后 main 会误打「无遗留文件」。
                rollback_gaps.append(gap)
        else:
            warnings.append(
                "[{}] 已从第 {} 次调用（sheet={}）恢复撤销面: {}"
                .format(label, in_flight["order"], in_flight["sheet"], sql_path))
        step_ref = in_flight.get("step")
        if isinstance(step_ref, dict):
            existing_calls = step_ref.get("calls") or []
            duplicate_call = any(
                call.get("interrupted")
                or (journal_path
                    and call.get("file_journal") == str(journal_path))
                for call in existing_calls)
            if not duplicate_call:
                call_entry = {
                    "argv": in_flight["argv"], "exit_code": None, "ok": False,
                    "message": step_message,
                    "code": call_code, "rollback": sql_path,
                    "interrupted": True,
                    "duration_ms": 0}  # aborted call 无可靠起点
                if journal_path:
                    call_entry["file_journal"] = str(journal_path)
                step_ref["calls"].append(call_entry)
            step_ref["status"] = "failed"
            step_ref["reason"] = step_message
            if "duration_ms" not in step_ref:
                step_ref["duration_ms"] = 0  # aborted call 无可靠起点
            if step_ref not in steps:
                steps.append(step_ref)
            # 中断/队列级异常也要让进度面看到这一步的终态（否则向导停在「第 N 步执行中」）。
            _emit_step(step_ref)

    try:
        for order, (sheet, section, output_probe) in enumerate(CHAIN, 1):
            # P0-3 协作式取消：只在步边界生效。正在跑的那次接口调用（inprocess
            # dispatch）不可抢占，会先跑完；这里保证后续步骤一个都不再开始。
            if cancel_check is not None and cancel_check():
                cancelled = True
                stopped = "用户停止：在第 {} 步（{}）开始前停止；后续步骤未执行".format(
                    order, sheet)
                break
            # 「链内全自动」：CFD 对象建完、进入综合分析之前，先把本链建出的 CFD
            # 全部发到集群并守到落库；综合对象建完（含限功率/大风场配置）、进入
            # 导出之前，再把综合对象发出去。发送失败即停链，后续步骤不执行。
            if apply and send_cfd and not compute_state["cfd_done"] and sheet == "synthesis":
                compute_state["cfd_done"] = True
                if compute_state["cfd_ids"]:
                    if not _send_step("cfd", "send-cfd", compute_state["cfd_ids"],
                                      compute_state["cfd_case"] or default_site, order):
                        if compute_state.get("cancelled"):
                            cancelled = True
                            stopped = (
                                "用户停止：发送/等待计算阶段被终止；已派发作业可能仍在集群"
                                "运行，链级自动回滚不执行（红线）")
                        else:
                            stopped = ("步骤 send-cfd 发送/计算未通过——停链（CFD 作业可能已派发；"
                                       "链级自动回滚已停用，撤销请先确认作业状态）")
                        break
                else:
                    warnings.append(
                        "[发送] 本链没有新建 CFD 对象（cfd 步为空或未执行），跳过发送 CFD 计算")
            if apply and send_synthesis and not compute_state["wra_done"] and sheet == "export-result":
                compute_state["wra_done"] = True
                all_ids = list(compute_state["wra_ids"])
                if all_ids:
                    # 跳过等待 Mapping：按综合名分流（生成器命名口径
                    # <synthesis_name>-Mapping）。分不清就退回整批等待——不拿
                    # 综合号猜，也不把 1–3 误当 Mapping。
                    meta = compute_state.get("wra_meta") or {}
                    unnamed, detected_mapping_ids, detected_meta = _resolve_mapping_targets(
                        all_ids, meta)
                    mapping_ids: list[str] = []
                    wait_ids = all_ids
                    if skip_mapping_wait:
                        if unnamed or not detected_mapping_ids:
                            warnings.append(
                                "[发送] 已勾选「跳过等待综合4 Mapping」，但无法按名称"
                                "区分 Mapping（未命名 {} 个、Mapping 命中 {} 个）：本次"
                                "退回原有的整批发送/等待；如需分段，请让工作簿的综合名"
                                "以 -Mapping 结尾".format(
                                    len(unnamed), len(detected_mapping_ids)))
                            mapping_ids = []
                            wait_ids = all_ids
                        else:
                            mapping_ids = detected_mapping_ids
                            wait_ids = [sid for sid in all_ids
                                        if sid not in mapping_ids]
                        compute_state["mapping_ids"] = list(mapping_ids)
                    else:
                        compute_state["mapping_ids"] = (
                            list(detected_mapping_ids)
                            if (not unnamed and detected_mapping_ids) else []
                        )
                    compute_state["mapping_meta"] = {
                        sid: detected_meta.get(sid, "")
                        for sid in compute_state["mapping_ids"]
                    }
                    compute_state["mapping_resolved"] = True
                    if wait_ids:
                        wait_numbers = [
                            meta[sid]["number"] for sid in wait_ids
                            if isinstance((meta.get(sid) or {}).get("number"), int)]
                        if not _send_step("wra", "send-synthesis", wait_ids,
                                          compute_state["wra_case"] or default_site,
                                          order, numbers_val=wait_numbers):
                            if compute_state.get("cancelled"):
                                cancelled = True
                                stopped = (
                                    "用户停止：发送/等待计算阶段被终止；已派发作业可能仍在集群"
                                    "运行，链级自动回滚不执行（红线）")
                            else:
                                stopped = ("步骤 send-synthesis 发送/计算未通过——停链（综合作业可能已派发；"
                                           "链级自动回滚已停用，撤销请先确认作业状态）")
                            break
                    if mapping_ids:
                        _spawn_mapping_background(
                            mapping_ids,
                            compute_state["wra_case"] or default_site, order)
                else:
                    warnings.append(
                        "[发送] 本链没有新建综合对象（synthesis 步为空或未执行），跳过发送综合计算")
            step_started = time.monotonic()
            rows = tables.get(sheet) or []
            if not rows:
                # 零行步骤的终态（2026-11-26）：不再是「一句 skipped」，必须同时给
                #   · skip_kind：本阶段不做 / 没声明 / 页空着 / 前置预检未过（唯一枚举）；
                #   · reason：业务语言说明「为什么跳过、下一步该做什么」；
                #   · precheck：config/export-result 的只读预检明细（含 0 行结论）。
                # 旧报告只写 {status:"skipped", rows:0}，UI 只能统一说「没有该页或页为空」。
                skip_kind = _skip_kind_for(sheet, tables.empty_sheets)
                step_precheck = None
                if sheet == "config":
                    step_precheck = config_precheck
                    skip_reason = _skip_reason(sheet, skip_kind, tables, default_site)
                elif sheet == "export-result":
                    step_precheck = export_precheck
                    skip_reason = str(export_precheck.get("reason") or "").strip() \
                        or _skip_reason(sheet, skip_kind, tables, default_site)
                    if export_precheck.get("status") == "precheck_blocked":
                        skip_kind = SKIP_KIND_PRECHECK_BLOCKED
                else:
                    skip_reason = _skip_reason(sheet, skip_kind, tables, default_site)
                skipped_step = {"sheet": sheet, "section": section, "rows": 0,
                                "status": "skipped", "skip_kind": skip_kind,
                                "reason": skip_reason,
                                "duration_ms": _step_duration(step_started)}
                if step_precheck is not None:
                    skipped_step["precheck"] = step_precheck
                steps.append(skipped_step)
                # skipped 也是终态：进度面同样要收到一次回调，否则向导会在
                # 「本步无行」的位置停住不动。
                _emit_step(skipped_step)
                # P1-9：skipped 也是终态——立即落盘，磁盘最后一步不再是 pending。
                _save_manifest("running", in_flight_val=None)
                continue
            step: dict[str, Any] = {"sheet": sheet, "section": section, "rows": len(rows),
                                    "status": "pending", "calls": [], "probes": {}}
            # 有行时把运行前预检的同一份结论挂到步上（单一来源：Launcher 摘要/报告/
            # 全面预检读的是同一个 prechecks 对象，不各算一套）。
            if sheet == "config":
                step["precheck"] = config_precheck
            elif sheet == "export-result":
                step["precheck"] = export_precheck
            # 本步真正开始执行（ready 预检/等待/argv 之前）：order 是它在 CHAIN 里的
            # 1-based 序号，total 是链长——向导据此把「第 N/M 步」显示出来。
            _emit_step_start(sheet, order, len(CHAIN))
            reuse = reuse_steps.get(sheet)
            if reuse is not None:
                # 库内已有同名对象、策略为 skip（或覆盖降级为沿用）：不调用写者，
                # 只把「归属/投影」修正写回既有行（journaled，旧值进 rollback.sql）。
                if apply and reuse.get("stmts"):
                    reuse_dir = out_dir / mode / ("reuse-" + sheet)
                    rb_text = ("SET NOCOUNT ON; SET XACT_ABORT ON; BEGIN TRANSACTION;\n"
                               + "\n".join(reuse["rollback"]) + "\nCOMMIT;\n")
                    try:
                        reuse_dir.mkdir(parents=True, exist_ok=True)
                        rb_path = reuse_dir / "rollback.sql"
                        _write_text_atomic(rb_path, rb_text)
                    except OSError as exc:
                        step["status"] = "failed"
                        step["reason"] = "沿用对象时无法落盘回滚脚本：{}".format(exc)
                        step["duration_ms"] = _step_duration(step_started)
                        steps.append(step)
                        _emit_step(step)
                        _save_manifest("running", in_flight_val=None)
                        stopped = "步骤 {} 沿用对象的回滚面不可写".format(sheet)
                        break
                    ok, out, err = mw._run_sql(
                        db, "SET NOCOUNT ON; SET XACT_ABORT ON; BEGIN TRANSACTION;\n"
                        + "\n".join(reuse["stmts"]) + "\nCOMMIT;\n")
                    if not ok:
                        step["status"] = "failed"
                        step["reason"] = "沿用对象的归属/投影修正写库失败：{}".format(
                            err or out)
                        step["duration_ms"] = _step_duration(step_started)
                        steps.append(step)
                        _emit_step(step)
                        _save_manifest("running", in_flight_val=None)
                        stopped = "步骤 {} 沿用对象的修正 SQL 失败".format(sheet)
                        break
                    rollback_plan.append({
                        "order": order, "sheet": sheet, "section": section,
                        "mode": mode, "db": db, "sql_path": str(rb_path),
                        "exists": True, "interface_ok": True,
                        "auto_rollback": None, "reused_existing": True,
                    })
                step["status"] = "ok"
                step["reused"] = True
                step["reason"] = reuse["reason"] + (
                    "" if apply else "（dry-run：未执行归属/投影修正 SQL）")
                for message in reuse.get("warnings") or []:
                    warnings.append("[沿用] " + message)
                step["duration_ms"] = _step_duration(step_started)
                steps.append(step)
                produced_earlier.add(sheet)
                _emit_step(step)
                _save_manifest("running", in_flight_val=None)
                continue
            if apply and section:
                # 步前实时预检（apply 才有意义：dry-run 库态不变，全链预检已报过）。
                # 站点作用域探针一问一名（P2-1）：多站点交叉引用时不再把站点坍缩成 None——
                # 那会让全 site 探针 unknown→advisory→cfd 被真放行；改为逐站点各预检一遍，
                # 每条 argv 自己的 site 必须各自过闸，任一站点 blocking 即拦。
                # 软判据（spec.soft）只落 advisory、永不改变 blocking：链级全链预检已报过
                # 一次，步前只跑硬闸门，避免慢库上每次重跑 20s+ 的纯提示 SQL（2026-12-01）。
                row_sites = sorted({(row.get("site") or default_site) for row in rows} - {None})
                ready_blocking, ready_advisories = [], []
                for probe_site in (row_sites or [default_site]):
                    blocking_i, advisories_i = sr.preflight_sections(
                        manifest, [section], db, probe_site, reader, titles=titles,
                        skip_soft=True, **preflight_batch)
                    blocking_i, advisories_i = _downgrade_seed_pcm_blocking(
                        tables, blocking_i, advisories_i, default_site=default_site, probe_site=probe_site)
                    ready_blocking.extend(blocking_i)
                    ready_advisories.extend(advisories_i)
                step["probes"]["ready"] = [item["message"] for item in
                                           (ready_blocking + ready_advisories)]
                if ready_blocking:
                    step["status"] = "failed"
                    step["reason"] = "readyProbe blocking：" + ready_blocking[0]["message"]
                    step["duration_ms"] = _step_duration(step_started)
                    steps.append(step)
                    _emit_step(step)
                    # P1-9：步终态已定（failed）——落盘后再停链。
                    _save_manifest("running", in_flight_val=None)
                    stopped = "步骤 {} 就绪预检未过".format(sheet)
                    break

            # 2026-11-19（计算完成等待，DB 状态面）：synthesis 行可声明
            # wait-cfd-timeout-min，先等该 Case 的 CFD 全部算完再跑写者。等待失败/
            # 超时/取消 → 停链，并把逐对象状态留在 step.waits（内网排障不靠猜）。
            # dry-run 只记 skipped（保持「快速判可执行性」语义）。
            if sheet == "synthesis":
                wait_specs = _synthesis_wait_specs(rows, default_site)
                if wait_specs:
                    step["waits"] = []
                    wait_failed = False
                    runner_wait = wait_runner or _default_wait_runner
                    for spec in wait_specs:
                        record = {"kind": "cfd", **spec}
                        if not apply:
                            record["skipped"] = "dry-run（等待只在 apply 生效）"
                            step["waits"].append(record)
                            continue
                        try:
                            frame = runner_wait(
                                db=db, kind="cfd", case_token=spec["case_token"],
                                stability=spec["stability"],
                                timeout_seconds=spec["timeout_seconds"],
                                poll_seconds=spec["poll_seconds"])
                        except Exception as exc:  # noqa: BLE001
                            step["status"] = "failed"
                            step["reason"] = "等待 CFD 计算完成失败：{}".format(exc)
                            step["duration_ms"] = _step_duration(step_started)
                            steps.append(step)
                            _emit_step(step)
                            _save_manifest("running", in_flight_val=None)
                            stopped = "步骤 {} 等待 CFD 计算完成失败".format(sheet)
                            wait_failed = True
                            break
                        record.update(_wait_summary(frame))
                        step["waits"].append(record)
                        if not frame.get("ok"):
                            step["status"] = "failed"
                            step["reason"] = "等待 CFD 计算完成未通过：{}".format(
                                frame.get("reason") or frame.get("status"))
                            step["duration_ms"] = _step_duration(step_started)
                            steps.append(step)
                            _emit_step(step)
                            _save_manifest("running", in_flight_val=None)
                            stopped = "步骤 {} 等待 CFD 计算完成未通过".format(sheet)
                            wait_failed = True
                            break
                    if wait_failed:
                        break

            if sheet == "export-result":
                # 专用分支（不走 build_argv/_run_interface，理由见 CHAIN 注释与本文件头）。
                # 终末步：call_index 推进只为 rollback_plan 的 order 可读，不再有后续调用。
                # site 页声明的站点名给 dry-run 判「新建站 Case 尚不存在」用：只有
                # 命中声明站点才降级为 expected-dry-run，拼错的名字仍 fail-closed。
                declared_sites = {
                    str(row.get("name") or "").strip()
                    for row in (tables.get("site") or [])
                    if str(row.get("name") or "").strip()
                }
                _run_export_result_step(
                    step, rows, db=db, apply=apply, default_site=default_site,
                    base_dirs=base_dirs, vault_root=vault_root, reader=reader,
                    output_probe=output_probe, call_index=call_index,
                    export_runner=export_runner, case_resolver=case_resolver,
                    # 主库场景：生产 vault 就是导出源，与 allow_prod 同一授权。
                    allow_production_vault_readonly=(
                        allow_production_vault_readonly
                        or (allow_prod and is_prod_db(db))),
                    out_dir=out_dir_path, run_id=run_id, file_journals=file_journals,
                    rollback_plan_sink=rollback_plan, in_flight_box=in_flight_box,
                    wait_runner=wait_runner, fetch_runner=fetch_runner,
                    synth_numbers=compute_state.get("synth_numbers"),
                    declared_sites=declared_sites,
                    warnings_sink=warnings,
                    manifest_callback=lambda inf: _save_manifest("running", in_flight_val=inf, current_step=step))
                call_index += len(rows)
                step["duration_ms"] = _step_duration(step_started)
                steps.append(step)
                _emit_step(step)
                # P1-9：导出步终态已定（ok/failed）——补一次 running 落盘，磁盘
                # 最后一步不再是 pending（此前的最后一次落盘在置 ok 之前）。
                _save_manifest("running", in_flight_val=None)
                if step["status"] == "ok":
                    continue  # 导出不产库对象，不进 produced_earlier（它不是任何下游的生产者）
                if apply:
                    stopped = ("步骤 {} 失败——停链（后续步骤未执行；导出无库写、无 rollback.sql，"
                               "undo=删除输出目录下的导出文件，见 steps[].calls[].job）".format(sheet))
                    break
                continue

            # 吃文件的接口（curtailment 的 --curtailment-json、turbine 同名多行的
            # --curves-json）：临时 JSON 落在这一 step 私有的临时目录里，build_argv
            # 负责写、这里负责删。用 finally 而不是「循环后删」：循环体内有 break
            # （首个失败即停链），异常退出也必须清掉临时文件，否则失败一次就在
            # %TEMP% 里留一份规则集。
            step_ok = True
            payload_dir = Path(tempfile.mkdtemp(prefix="mup_step_payload_")) \
                if sheet in ("curtailment", "turbine") else None
            try:
                argv_sets = build_argv(sheet, rows, db, apply, default_site, base_dirs,
                                       vault_root, mup_dir, payload_dir,
                                       mup_vault_root=mup_vault_root,
                                       vault_on_existing=vault_on_existing,
                                       turbine_on_existing=turbine_on_existing)
                for argv in argv_sets:
                    call_index += 1
                    work_dir = out_dir / mode / "{}-{}".format(sheet, call_index)
                    # --out-dir 只给 argparse 面真有的接口（NO_OUT_DIR_SHEETS 见上方说明）。
                    argv_full = [*argv, "--db", db]
                    if allow_prod and is_prod_db(db):
                        # 主库显式授权：把同一开关透传给写者。副本库 argv 逐字不变。
                        argv_full.append("--danger-write-prod")
                    if sheet not in NO_OUT_DIR_SHEETS:
                        argv_full += ["--out-dir", str(work_dir)]
                    if sheet == "large-park" and apply:
                        # 写者无 --out-dir；用 journal 在写库/写盘前留下撤销面，
                        # 供本编排器在 Ctrl-C 后恢复（见 run_chain 的 KeyboardInterrupt 分支）。
                        argv_full += ["--journal-path", str(work_dir / "largepark_plan.json")]
                    call_journal: Optional[Path] = None
                    if apply and sheet in FILE_JOURNAL_SHEETS:
                        # P0-3：写盘 journal 由编排器派生（写者不再自行收口），链尾按
                        # 整条链的成败统一 mark_completed / rollback。
                        # run 隔离：同一 --out-dir 复跑不得复用上一轮 journal
                        # （completed 记录会拒绝追加，或把旧撤销面带进本轮回滚）。
                        call_journal = work_dir / "files_journal-{}.json".format(
                            run_id or uuid.uuid4().hex[:8])
                        argv_full += ["--file-journal", str(call_journal)]
                    argv_full.append("--json")
                    if apply:
                        argv_full.append("--apply")
                    # 调用前先记下 work_dir/rollback.sql 的文件戳：out_dir 会在同 stem
                    # 的两次运行间复用，调用后戳没变就说明它是上一次运行留下的，
                    # 不能记进本次 manifest（见 _rollback_artifact 的 previous_rollback）。
                    prior_rollback = _file_stamp(work_dir / "rollback.sql")
                    in_flight = {"order": call_index, "sheet": sheet, "section": section,
                                 "work_dir": work_dir, "prior_rollback": prior_rollback,
                                 "prior_journal": _file_stamp(work_dir / "largepark_plan.json"),
                                 "file_journal": str(call_journal) if call_journal else None,
                                 "argv": argv_full, "step": step}
                    in_flight_box["current"] = in_flight
                    in_flight_manifest = {
                        "order": call_index, "sheet": sheet, "section": section,
                        "argv": argv_full, "work_dir": str(work_dir),
                        "file_journal": str(call_journal) if call_journal else None,
                    }
                    _save_manifest("running", in_flight_val=in_flight_manifest, current_step=step)
                    call_started = time.monotonic()
                    result = _run_interface(INTERFACE_SCRIPTS[sheet], argv_full, work_dir,
                                            runner=runner,
extra_env=interface_extra_env,
                                            dispatch=dispatch_mode)
                    call_duration = max(0, int((time.monotonic() - call_started) * 1000))
                    in_flight_box["current"] = None
                    result_data = result.get("data") or {}
                    entry = {"argv": argv_full, "exit_code": result["exit_code"],
                             "ok": result["ok"], "message": result["message"],
                             "code": result["code"],
                             "duration_ms": call_duration}
                    if result_data.get("mup_dir"):
                        # 气象步的 C# 宿主目录是换机排障的关键事实（内网 C:/生产 H:），
                        # 写者回执里带了就原样留进 manifest，不依赖控制台回忆。
                        entry["mup_dir"] = result_data["mup_dir"]
                        entry["mup_dir_source"] = result_data.get("mup_dir_source")
                    if result.get("issues"):
                        entry["issues"] = result["issues"]
                    if not result["ok"] and str(result.get("stderr") or "").strip():
                        # 接口裸崩（无 JSON 出口）时 message 只有 stderr 末行；
                        # 完整尾部留进 manifest，排障不靠回忆控制台。
                        entry["stderr_tail"] = str(result["stderr"])[-800:]
                    # 写后校验是“写成功但落库形状不对”的唯一证据：成功的 verify 明细
                    # 与失败的 checks 都进 manifest，避免只剩一句“校验未通过”。
                    entry.update(_verify_entry_payload(result))
                    # 「链内全自动」需要本链真正建出的对象 id：CFD 取 cfd 写者计划里的
                    # computation_ids，综合取 synthesis 计划里的 computation_object_id。
                    # 只收成功调用——失败调用已回滚，发出去就是发给不存在的对象。
                    if result["ok"]:
                        plan_ids = result_data.get("plan") or {}
                        if sheet == "synthesis" and not plan_ids and result_data.get(
                                "skipped"):
                            # on-existing skip 回执没有 plan：沿用对象的 id 直接放在
                            # data 顶层。不补进发送名单，续跑/重跑时勾选「发送综合
                            # 计算」会静默漏发已有综合，导出随后找不到 .wrp。
                            plan_ids = result_data
                        if sheet == "cfd":
                            # 只收 DASCFDObject 的计算 id：发送宿主的预检按
                            # Discriminator=DASCFDObject 解析对象，Atlas 行是
                            # DASAtlasObject（mup_cfd_import.DISC_ATLAS_OBJECT），
                            # 混进批量清单会让整批 fail-closed。Atlas id 单独记下
                            # 并明确告警（发送通路尚未在 Atlas 模式上验收）。
                            for cid in plan_ids.get("computation_ids") or []:
                                cid = str(cid or "").strip()
                                if cid and cid not in compute_state["cfd_ids"]:
                                    compute_state["cfd_ids"].append(cid)
                            for cid in plan_ids.get("atlas_computation_ids") or []:
                                cid = str(cid or "").strip()
                                if cid and cid not in compute_state["atlas_ids"]:
                                    compute_state["atlas_ids"].append(cid)
                            if compute_state["atlas_ids"] and not compute_state.get(
                                    "atlas_warned"):
                                compute_state["atlas_warned"] = True
                                warnings.append(
                                    "[发送] 本链建了 {} 个 Atlas 计算对象（DASAtlasObject）："
                                    "发送步只发普通 CFD（DASCFDObject），Atlas 计算本次"
                                    "没有发送——Atlas 模式的发送通路尚未验收；它们的 id "
                                    "已记进 manifest.compute.atlasIds".format(
                                        len(compute_state["atlas_ids"])))
                            if not compute_state["cfd_case"]:
                                compute_state["cfd_case"] = str(
                                    plan_ids.get("case_id") or "")
                        elif sheet == "synthesis":
                            # 一个综合只有一个发送主体：优先 ComputationObject_Id，
                            # 缺了才用 WRAnalysis.Id。两个 id 指向同一个综合，同时进
                            # 批量清单会让宿主对同一对象 Add 两次（重复提交）。
                            primary = str(plan_ids.get("computation_object_id")
                                          or "").strip() \
                                or str(plan_ids.get("analysis_id") or "").strip()
                            if primary and primary not in compute_state["wra_ids"]:
                                compute_state["wra_ids"].append(primary)
                            analysis = str(plan_ids.get("analysis_id") or "").strip()
                            if analysis and analysis not in compute_state["wra_analysis"]:
                                compute_state["wra_analysis"].append(analysis)
                            number = plan_ids.get("synthesis_number")
                            if isinstance(number, int) and number not in compute_state["wra_numbers"]:
                                compute_state["wra_numbers"].append(number)
                            # 发送分段需要「这个 id 是哪条综合」：优先用计划里的名称；
                            # 旧版 skip 回执可能没有 name（2026-12-02 起带 name），
                            # 留空时在发送步按名称分流失败会退回整批等待
                            # （不拿综合号猜 Mapping）。
                            if primary:
                                compute_state["wra_meta"][primary] = {
                                    "name": str(plan_ids.get("name") or "").strip(),
                                    "number": number if isinstance(number, int) else None,
                                    "analysis_id": analysis,
                                }
                            if not compute_state["wra_case"]:
                                compute_state["wra_case"] = str(
                                    plan_ids.get("case_id") or "")
                            # 名称→实际综合号：正常回执的中文名在 plan 里；skip 回执
                            # 现在也带 name，但旧版回执可能没有——argv 的 --name 是
                            # 本链自己写下的同一事实，作为兜底来源（不是猜测）。
                            synth_name = str(plan_ids.get("name") or "").strip()
                            if not synth_name:
                                try:
                                    synth_name = str(
                                        argv_full[argv_full.index("--name") + 1]).strip()
                                except (ValueError, IndexError):
                                    synth_name = ""
                            synth_number = plan_ids.get("synthesis_number")
                            if not isinstance(synth_number, int):
                                synth_number = result_data.get("synthesis_number")
                            if synth_name and isinstance(synth_number, int):
                                compute_state["synth_numbers"][synth_name] = synth_number
                    call_warnings = _writer_call_warnings(result_data)
                    if call_warnings:
                        entry["warnings"] = call_warnings
                        warnings.extend(
                            "第 {} 次调用（{}）：{}".format(call_index, sheet, w)
                            for w in call_warnings)
                    # P1-1/P2-1：写者 verify 失败会自己执行 DB 回滚，结果在
                    # data.db_rollback（兼容字段 auto_rollback）。这里原样保留——
                    # 既让链级回滚知道「SQL 已经跑过、别再来一次」，也不再把它丢成
                    # 一句 message。executed=true ⇒ rollback_item 记 sql_already_rolled_back。
                    db_rollback = result_data.get("db_rollback")
                    if not isinstance(db_rollback, dict):
                        db_rollback = result_data.get("auto_rollback")
                    if isinstance(db_rollback, dict):
                        entry["db_rollback"] = db_rollback
                    sql_path, auto_rollback = _rollback_artifact(
                        result, work_dir, previous_rollback=prior_rollback)
                    entry["rollback"] = sql_path  # None 也照样写出来：缺了要看得见，不静默
                    if call_journal is not None:
                        entry["file_journal"] = str(call_journal)
                        if call_journal not in file_journals:
                            file_journals.append(call_journal)
                    if auto_rollback is not None:
                        entry["auto_rollback"] = auto_rollback
                    rollback_item = {"order": call_index, "sheet": sheet,
                                     "section": section, "mode": mode, "db": db,
                                     "sql_path": sql_path,
                                     "exists": bool(sql_path),
                                     "interface_ok": bool(result["ok"]),
                                     "auto_rollback": auto_rollback}
                    if isinstance(db_rollback, dict) and db_rollback.get("executed"):
                        # P1-1：写者失败时已经跑过 rollback.sql（weather/terrain 的
                        # 还原 INSERT、large-park 的撤销 SQL）。链级自动回滚再跑一次
                        # 会主键冲突 / XACT_ABORT 中断后续段——只撤文件，SQL 跳过。
                        rollback_item["sql_already_rolled_back"] = True
                        rollback_item["db_rollback_ok"] = bool(db_rollback.get("ok"))
                    if call_journal is not None and call_journal.is_file():
                        # 只在 journal 真落了盘时才记路径：没写盘就没有撤销面，
                        # 记一个不存在的路径会让 run_rollback 凭空多一段。
                        rollback_item["file_journal"] = str(call_journal)
                    if sheet == "large-park" and result.get("ok"):
                        result_data = result.get("data") or {}
                        plan_data = result_data.get("plan") or {}
                        file_plan = plan_data.get("file_plan") or {}
                        if file_plan.get("target_path"):
                            rollback_item["file_path"] = str(file_plan["target_path"])
                            rollback_item["file_id"] = file_plan.get("file_id")
                            # 只有「本次新建」才允许清理方删除；UPDATE 覆盖的旧文件在
                            # 库回滚后仍被引用（见 mup_largepark_import.apply_plan）。
                            rollback_item["file_created"] = bool(result_data.get("file_created"))
                    rollback_plan.append(rollback_item)
                    step["calls"].append(entry)
                    # 缺口只记「这次调用真写了库、却找不到撤销面」。失败的调用没提交（或接口
                    # 已经自己按 rollback.sql 撤过），把它算成缺口会在回滚时把整条序列卡死。
                    if sql_path is None and apply and result["ok"]:
                        rollback_gaps.append(
                            "第 {} 次调用（sheet={}）没有可定位的 rollback.sql：接口负载没报路径，"
                            "编排器给的 --out-dir 与接口自报 out_dir 里也没有该文件；"
                            "本步已写库的产物不能经 --rollback-manifest 自动清理，请手工处理"
                            .format(call_index, sheet))
                    # P1-9：撤销面登记后，重写当前 steps / rollback_plan / rollback_gaps / file_journals，并清空 in_flight
                    _save_manifest("running", in_flight_val=None, current_step=step)
                    in_flight = None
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
            finally:
                if payload_dir is not None:
                    shutil.rmtree(payload_dir, ignore_errors=True)

            if step_ok and apply:
                # G1 写后探针逐站点（2026-11-06 批次A）：site 作用域探针按本 sheet 各行站点
                # 各跑一遍 output_probe——多站点工作簿曾把站点坍缩成 None（default_site=None），
                # scope=site 探针全 unknown，再被 elif any(unknown) 当 ok 放行，写后核验形同
                # 虚设；单站点保持 default_site 单一（行为不回归）。任一站点 missing 且非 soft
                # → failed；unknown 仍不硬拦（接口自身 verify 已过），但必须如实记入 reason，
                # 不再静默 ok。
                # 2026-11-10：作用域不再只有「站点」这一种——curtailment/large-park 的探针按
                # 行上的综合名问（探针自己声明 params_required，见 _probe_targets）。
                # 2026-11-17 P1 #3：terrain 的目标还带**探针名**——`--mount-stream` 与 `--tif`
                # 在库里留下的对象不同（挂载三行 vs GeoData+Files），探针名随行上的来源走，
                # 不再由板块声明的单一 outputProbe 决定。
                probe_targets = _probe_targets(
                    output_probe, sheet, rows, default_site)
                probe_hits: list[tuple[Optional[str], Optional[dict], dict]] = []
                # 多目标（多站点 / 多综合 / terrain 分模式）的写后探针合并成一次
                # sqlcmd（2026-11-27）：只在默认读通道时合批——注入的测试/自定义
                # 读通道保持逐条，批量通道不会绕过它们（见
                # mup_section_readiness.run_probes_batched 的两次遍历实现）。
                if query_rows is None and len(probe_targets) > 1:
                    probe_groups = sr.run_probes_batched(
                        reader, sr.default_query_many, db, probe_targets)
                else:
                    probe_groups = [
                        sr.run_probe(reader, db, name, site, params=params)
                        for name, site, params in probe_targets]
                for (_probe_name, probe_site, probe_params), group in zip(
                        probe_targets, probe_groups):
                    for result_row in group:
                        probe_hits.append((probe_site, probe_params, result_row))
                step["probes"]["output"] = []
                for site, params, hit in probe_hits:
                    item = {"site": site, "probe": hit["probe"], "status": hit["status"],
                            "count": hit["count"]}
                    if hit.get("boundary") and hit["status"] == "missing":
                        item["reason"] = hit["boundary"]
                    if params:
                        item["analysis"] = params["analysis"]
                    step["probes"]["output"].append(item)
                hard_missing = [(site, params, r) for site, params, r in probe_hits
                                if r["status"] == "missing" and not r["soft"]]
                if hard_missing:
                    step["status"] = "failed"
                    step["reason"] = "写后探针 missing：{}".format("; ".join(
                        "[{}] {}{}".format(
                            _probe_label(site, params), r["label"],
                            "（{}）".format(r["boundary"])
                            if r.get("boundary") and
                            "规则已写但未启用计算" in r["boundary"] else "")
                        for site, params, r in hard_missing))
                    step_ok = False
                else:
                    unknowns = [(site, params, r) for site, params, r in probe_hits
                                if r["status"] == "unknown"]
                    step["status"] = "ok"
                    if unknowns:
                        step["reason"] = "写后探针 unknown（接口自身 verify 已过；不拦，见 probes）：{}".format(
                            "; ".join("[{}] {}".format(_probe_label(site, params), r["probe"])
                                      for site, params, r in unknowns))
            elif step_ok:
                step["status"] = "ok"
            if step_ok and sheet == "turbine" and apply and reuse_owner_id:
                # 机型 skip：写者不写任何行，归属接管由链级补（见 _turbine_takeover）。
                takeover = _turbine_takeover(
                    turbine_preflight_report or {}, reuse_owner_id, owner_login_value)
                if takeover:
                    tk_dir = out_dir / mode / "reuse-turbine"
                    rb_path = tk_dir / "rollback.sql"
                    try:
                        tk_dir.mkdir(parents=True, exist_ok=True)
                        _write_text_atomic(
                            rb_path,
                            "SET NOCOUNT ON; SET XACT_ABORT ON; BEGIN TRANSACTION;\n"
                            + "\n".join(takeover["rollback"]) + "\nCOMMIT;\n")
                    except OSError as exc:
                        step["status"] = "failed"
                        step["reason"] = "沿用机型时无法落盘回滚脚本：{}".format(exc)
                        step_ok = False
                    else:
                        ok, out, err = mw._run_sql(
                            db, "SET NOCOUNT ON; SET XACT_ABORT ON; BEGIN TRANSACTION;\n"
                            + "\n".join(takeover["stmts"]) + "\nCOMMIT;\n")
                        if not ok:
                            step["status"] = "failed"
                            step["reason"] = "沿用机型的归属接管写库失败：{}".format(
                                err or out)
                            step_ok = False
                        else:
                            rollback_plan.append({
                                "order": order, "sheet": sheet, "section": section,
                                "mode": mode, "db": db, "sql_path": str(rb_path),
                                "exists": True, "interface_ok": True,
                                "auto_rollback": None, "reused_existing": True,
                            })
                            for message in takeover["warnings"]:
                                warnings.append("[沿用] " + message)
            if sheet == "terrain" and not step["calls"]:
                tile_rows = [row["_row"] for row in rows if row.get("tiles")]
                if tile_rows:
                    # 显式延期，不静默：本步一行都没调用 ⇒ 只在声明分幅。别让报告
                    # 只显示「rows=1 ok」而不说这一步什么也没挂。
                    step["deferred"] = (
                        "只声明了分幅（第 {} 行），本轮不挂载：分幅名还没有文件路径，"
                        "待内网读库按名解析；清单见报告 tile_plan".format(
                            "、".join(str(item) for item in tile_rows)))
            step["duration_ms"] = _step_duration(step_started)
            steps.append(step)
            _emit_step(step)
            # P1-9：本步终态已定（ok/failed/expected-dry-run）——进入下一步前补一次
            # running 落盘，磁盘 manifest 的最后一步不再是 pending。链成功、仅终态
            # manifest 写失败时，judge 才能凭「最后一步 ok」判 likely_completed。
            # 多调用步骤的两次调用之间不受影响：那里步状态仍是 pending，judge 仍判 false。
            _save_manifest("running", in_flight_val=None)
            if step_ok:
                produced_earlier.add(sheet)
                continue
            if apply:
                stopped = ("步骤 {} 失败——停链（后续步骤未执行；每一步的 rollback.sql 见 "
                           "steps[].calls 与 rollback_plan，清理半途中断的副本库用 "
                           "`--rollback-manifest <manifest> --apply`）".format(sheet))
                break
            # dry-run：继续把后续步骤的静态图景跑完（各自独立 dry-run，互不写库）
    except KeyboardInterrupt:
        interrupted = True
        stopped = "全链 Apply 被用户中断 (KeyboardInterrupt)"
        warnings.append("[中断] 用户触发 KeyboardInterrupt，已中断后续步骤执行；已执行步骤记入 rollback_plan")
        _absorb_aborted_call(step_message="用户中断：接口未返回结果",
                             call_code="interrupted", label="中断", state="被中断")
    except Exception as exc:  # noqa: BLE001 — 队列级异常同样要留下撤销面与失败原因
        # P1 #5：队列级异常（build_argv/预检/写盘/接口通道自身抛错）此前会直接冒到
        # main()，落盘的 manifest 停在 running、报告里没有任何原因（_skel_apply2.json
        # 的 ok=false/steps=[]/errors=[] 就是这样一次无诊断中止）。这里把异常收敛成
        # 一次「失败的运行」：原因进 errors，已发起未返回的那次调用按中断同口径补进
        # 撤销面，随后照常走自动回滚与终态 manifest 落盘。
        # 注意 BaseException（SystemExit / 模拟 SIGKILL 的测试异常）不在此列，仍会穿透。
        detail = str(exc).strip().splitlines()
        reason = "{}: {}".format(type(exc).__name__, detail[0] if detail else "")
        queue_errors.append(reason)
        stopped = "队列级异常中止——见 errors：{}".format(reason)
        warnings.append("[异常] 全链执行中止：{}".format(reason))
        _absorb_aborted_call(step_message="队列级异常：接口未返回结果（{}）".format(type(exc).__name__),
                             call_code="exception", label="异常", state="异常中止")
    if not apply:
        genuine = [s for s in steps if s.get("status") == "failed"]
        if genuine:
            stopped = "dry-run 有 {} 个真实失败步骤（与前置缺对象无关），见 steps".format(len(genuine))
    else:
        genuine = []

    ok = stopped is None
    # P0-2：链失败（含中断）时自动按逆序撤销本次已 apply 的段——先 DB rollback.sql，
    # 再按文件 journal 删本次新建/还原被覆盖。不这么做的话「跑一半失败」会把库行与
    # 文件都留给人工；反过来「只撤文件不撤库」又会让 Files.Path 指向不存在的文件。
    # 回滚结果结构化写入 rollback_summary；失败时 _finalize_file_journals 对未撤销的
    # journal 一律 ok=false（不再用 ok=True+skipped 粉饰）。
    rollback_summary: Optional[dict] = None
    journal_finalize_failed = False
    if apply and not ok:
        prior_dispatch = compute_state.get("prior_dispatch") or {}
        prior_hit = bool(prior_dispatch.get("cfd") or prior_dispatch.get("wra"))
        if compute_state["dispatched"] or prior_hit:
            # 已经向集群派发过作业（本轮或上一轮 manifest 证明的续跑）：撤掉库对象会让
            # 运行中的作业失去归属对象，结果无处写回、状态无法对账。此时**不做**链级
            # 自动回滚，把撤销面（rollback_plan / file_journals）留给人工按作业终态处理。
            when = ("本次运行" if compute_state["dispatched"]
                    else "上一轮 manifest：{}".format(
                        prior_dispatch.get("manifest") or "未记路径"))
            warnings.append(
                "[回滚] 已向集群派发计算任务（{}）：本次不做链级自动回滚（撤销库对象会让"
                "已提交/运行中的作业失去归属）。请先确认作业终态，需要时用 "
                "--rollback-manifest 或人工清理；rollback_plan / file_journals 均保留"
                .format(when))
        else:
            rollback_summary = _auto_rollback_chain(
                {"mode": mode, "db": db, "rollback_plan": rollback_plan,
                 "rollback_gaps": rollback_gaps},
                db=db, sql_runner=sql_runner, allow_prod=allow_prod)
            if not rollback_summary.get("ok"):
                warnings.append(
                    "[自动回滚] 未完全成功：{}；未撤销项见 rollback_summary / file_journals".format(
                        rollback_summary.get("stopped") or "存在失败/缺口"))
    journal_report = _finalize_file_journals(file_journals, ok, rollback_summary)
    if ok and any(not item.get("ok", True) for item in journal_report):
        # 成功链但 journal 收口失败：产物已写对，不做破坏性回滚；但顶层必须报
        # ok=false，否则后续误回滚会把本次成功交付当失败产物删掉。
        ok = False
        journal_finalize_failed = True
        stopped = stopped or "成功链的文件 journal 收口失败（见 file_journals）"
        warnings.append(
            "[journal] 收口失败：成功产物未封存。不要对本次 manifest 直接执行 "
            "--rollback-manifest（会删除已交付产物）；先人工核对 file_journals")
    # 综合4（Mapping）后台产物流水线（.dat + 云图 PNG）：只在链成功后拉起独立后台
    # 进程，不阻塞、不改写链的 ok/退出码/回滚；启动失败只追加 warning。
    if apply and ok and s4_surfer:
        if not compute_state.get("mapping_resolved") and compute_state.get("wra_ids"):
            unnamed_wra, detected_wra, detected_wra_meta = _resolve_mapping_targets(
                list(compute_state["wra_ids"]), compute_state.get("wra_meta") or {})
            resolved_map_ids = (
                list(detected_wra) if (not unnamed_wra and detected_wra) else [])
            compute_state["mapping_ids"] = resolved_map_ids
            compute_state["mapping_meta"] = {
                sid: detected_wra_meta.get(sid, "") for sid in resolved_map_ids}
            compute_state["mapping_resolved"] = True

        s4_mapping_ids = list(compute_state.get("mapping_ids") or [])
        prior_wra_dispatched = bool((compute_state.get("prior_dispatch") or {}).get("wra"))
        if s4_mapping_ids and (send_synthesis or prior_wra_dispatched):
            s4_out = str(s4_output_dir or "").strip()
            if not s4_out:
                warnings.append(
                    "[综合4 云图] 后台导出未能启动：未指定输出目录 s4_output_dir（不影响本链结果）")
            else:
                target_sid = s4_mapping_ids[0]
                target_info = (compute_state.get("wra_meta") or {}).get(target_sid) or {}
                syn_num = target_info.get("number")
                syn_num_int = int(syn_num) if isinstance(syn_num, int) else 4
                syn_id_val = str(target_info.get("analysis_id") or target_sid or "").strip()
                proj_dir_val = str(s4_project_dir or "").strip()
                site_or_name = (
                    str(default_site or "").strip()
                    or (Path(proj_dir_val).name if proj_dir_val else "")
                    or str(target_info.get("name") or "").strip()
                    or str(compute_state.get("wra_case") or "").strip()
                )
                field_val = str(s4_cloudmap_field or "Vmoy").strip() or "Vmoy"
                server_res = (
                    any(bool(r.get("server-result"))
                        for r in (tables.get("export-result") or []))
                    or str(vault_root or "").strip().lower().startswith("ftp://")
                )
                sid_tok = re.sub(r"[^0-9A-Za-z]+", "", target_sid)[:8] or "s4"
                run_tok = re.sub(r"[^0-9A-Za-z]+", "", run_id or "")[:8] or uuid.uuid4().hex[:8]
                s4_dir = out_dir_path / mode / "s4-surfer-{}-{}".format(sid_tok, run_tok)
                s4_log = str(s4_dir / "s4_surfer.log")
                s4_receipt = str(s4_dir / "receipt.json")
                try:
                    import mup_s4_surfer_pipeline
                    s4_record = mup_s4_surfer_pipeline.spawn(
                        db=db,
                        case=compute_state.get("wra_case") or default_site or "",
                        synthesis=syn_num_int,
                        synthesis_id=syn_id_val,
                        name=site_or_name,
                        output_dir=s4_out,
                        project_dir=proj_dir_val or None,
                        vault=vault_root or None,
                        server_result=server_res,
                        wait_timeout_min=send_timeout_min,
                        poll_seconds=send_poll_seconds,
                        cloudmap_field=field_val,
                        receipt=s4_receipt,
                        log=s4_log,
                    )
                    # 实际文件名带高度令牌（H<高度>），高度只有读到 .wrm 才知道，
                    # 这里不猜；完成后的 receipt 会给出真实 dat/png 名。
                    s4_record["waitTimeoutMin"] = float(send_timeout_min)
                    compute_state["s4_surfer"] = s4_record
                except Exception as exc:  # noqa: BLE001 —— 后台失败绝不影响链 ok
                    warnings.append(
                        "[综合4 云图] 后台导出未能启动：{}（不影响本链结果）".format(exc))
    final_status = "cancelled" if cancelled else (
        "interrupted" if interrupted else ("completed" if ok else "failed"))
    finished_at = _now_iso()
    chain_duration_ms = _step_duration(chain_started)
    result = {"ok": ok, "mode": mode, "db": db, "excel": str(excel_path),
              "out_dir": str(out_dir_path),
              # W1-3：本链接口调度方式（inprocess/subprocess）进报告，实测对比可追溯。
              "dispatch": dispatch_mode,
              # P0-1：本次运行的一次性 id（export-result journal 的文件名后缀）。
              "run_id": run_id,
              "status": final_status,
              "started_at": started_at,
              "finished_at": finished_at,
              "duration_ms": chain_duration_ms,
              # P1 #5：errors 是**失败原因**清单。此前这里恒为 []，队列级异常时报告是
              # {ok:false, steps:[], errors:[]}——调用方无从知道为什么失败。预检 blocking
              # 的原因在下方早退分支进 errors；步级失败的原因在 steps[].reason；只有
              # 「队列本身抛异常」没有步可挂，落到 queue_errors。
              "errors": queue_errors, "warnings": warnings, "steps": steps,
              # 2026-11-26：运行前只读预检的同一份结论（config/mapping/export-result）。
              # 与 vault_preflight["prechecks"] 是同一个对象：dry-run 报告、全面预检、
              # Launcher 摘要都读它，不各算一套。
              "prechecks": prechecks,
              # 失败阶段（不是新的错误载体，只给退出码用）：队列级异常属运行期失败，
              # 按 EXIT_CHAIN；None=沿用「errors 非空 ⇒ 输入/校验失败」的既有判据。
              "failure_stage": "chain" if queue_errors else None,
              # 分幅解析结果（2026-11-16）：只解析+校验+报告，不挂载（见 build_tile_plan）。
              "tile_plan": tile_plan,
              "stopped": stopped, "interrupted": interrupted,
              # P0-3：用户主动停止（与 interrupted/Ctrl-C、业务失败区分）。
              "cancelled": bool(cancelled),
              "journal_finalize_failed": journal_finalize_failed,
              # G3：级联回滚的输入。顺序=执行顺序（回滚时逆序跑），只含真跑过的调用。
              "rollback_plan": rollback_plan, "rollback_gaps": rollback_gaps,
              "file_journals": journal_report,
              # 写库归属账号（OwnerId/CreatorId 的来源）：私有工程只有该账号登录 MUP
              # 才看得到，排障/交接都要这个事实。
              "ownerLogin": owner_login_value,
              # 链内计算发送事实（对象 id / 是否已派发）：失败时「为什么没自动回滚」
              # 与「哪些作业已经发出去了」都从这里读，不靠回忆。
              "compute": {
                  "dispatched": bool(compute_state["dispatched"]),
                  "priorDispatched": dict(compute_state.get("prior_dispatch") or {}),
                  "cfdIds": list(compute_state["cfd_ids"]),
                  "atlasIds": list(compute_state.get("atlas_ids") or []),
                  "synthesisIds": list(compute_state["wra_ids"]),
                  "synthesisNumbers": list(compute_state["wra_numbers"]),
                  "synthesisByName": dict(compute_state.get("synth_numbers") or {}),
                  "synthesisAnalysisIds": list(compute_state.get("wra_analysis") or []),
                  "jobs": dict(compute_state.get("jobs") or {}),
                  "mappingSend": dict(compute_state.get("mapping_send") or {}),
                  "s4Surfer": dict(compute_state.get("s4_surfer") or {}),
                  "enabled": dict(compute_state.get("features") or {}),
                  # 失败重发策略（2026-12-08）：报告要能看出本轮兜底开没开、等多久。
                  "retry": {"max": int(send_retry_max or 0),
                            "backoffSeconds": max(0.0, float(
                                send_retry_backoff_seconds or 0.0))},
              },
              "in_flight": None}
    if rollback_summary is not None:
        result["rollback_summary"] = rollback_summary
    if stale_recovery_report is not None:
        # P1-12 方案 C：本次运行开头对旧 running 残留做过的自动恢复（回滚+归档）。
        result["stale_manifest_recovery"] = stale_recovery_report
    if vault_preflight_report is not None:
        # 运行前预检事实原样回给调用方（含每个目标 exists/size/db_conflicts）。
        result["vault_preflight"] = vault_preflight_report
    if turbine_preflight_report is not None:
        result["turbine_preflight"] = turbine_preflight_report
    if object_preflight_report is not None:
        result["object_preflight"] = object_preflight_report
    if reuse_steps:
        result["reused_steps"] = sorted(reuse_steps)

    if apply:
        _save_manifest(final_status, in_flight_val=None, finished=True,
                       rollback_summary_val=rollback_summary,
                       override_file_journals=journal_report)
    return result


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
              path: Any, wrote: bool, file_path: Optional[str] = None,
              file_created: Any = None, file_journal: Any = None,
              sql_already_rolled_back: Any = None,
              db_rollback_ok: Any = None) -> None:
        if str(mode or "apply") != "apply":
            return
        # P0-4/P1-6：有 file_journal 的段即使没有 rollback.sql（export-result 纯文件段、
        # 或该步 rollback.sql 为空）也要进序列——只跑文件回滚，不跑 sql_runner。
        if path or file_journal:
            seg = {"order": order, "sheet": sheet, "section": section,
                   "mode": mode, "db": db, "sql_path": str(path) if path else None}
            if not path:
                seg["file_only"] = True
            if file_path:
                seg["file_path"] = str(file_path)
            if isinstance(file_created, bool):
                seg["file_created"] = file_created
            if file_journal:
                seg["file_journal"] = str(file_journal)
            if sql_already_rolled_back:
                # P1-1：写者 verify 失败时已自行执行过 rollback.sql；本段只撤文件。
                seg["sql_already_rolled_back"] = True
                if isinstance(db_rollback_ok, bool):
                    seg["db_rollback_ok"] = db_rollback_ok
            segments.append(seg)
        elif wrote:
            gaps.append("第 {} 段（sheet={}）写了库却没有 rollback.sql 路径："
                        "这一段本工具撤不掉，请手工核对".format(order, sheet))

    plan = manifest_report.get("rollback_plan")
    if isinstance(plan, list) and plan:
        for item in plan:
            file_journal = item.get("file_journal")
            if item.get("file_journal_exists") is False:
                # 中断调用派生过 journal 但没落盘 = 该次调用没有任何已记录写盘。
                # 不能把它当成「声明过但缺失」的撤销面：expect_existing 会把
                # 后续段落一起卡死，而实际没有东西可撤。
                file_journal = None
            if item.get("no_db_writes") and not file_journal:
                # export_result 等文件面调用：零库写、无 rollback.sql、也没有 journal
                # （旧 manifest / runner 未落 journal）⇒ 本工具没有撤销面，跳过。
                continue
            _take(item.get("order"), item.get("sheet"), item.get("section"),
                  item.get("mode", "apply"), item.get("db"), item.get("sql_path"),
                  # 零库写段不能因为「没有 rollback.sql + interface_ok」被误记成 gap。
                  bool(item.get("interface_ok", True)) and not item.get("no_db_writes"),
                  file_path=item.get("file_path"),
                  file_created=item.get("file_created"),
                  file_journal=file_journal,
                  sql_already_rolled_back=item.get("sql_already_rolled_back"),
                  db_rollback_ok=item.get("db_rollback_ok"))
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
                 db: Optional[str] = None, allow_prod: bool = False) -> dict:
    """按 excel_build_manifest.json **逆序**执行各步 rollback.sql（G3 一键清理）。

    语义与红线：
      · 目标库取 manifest 里的 `db`（可 --db 覆盖），必须过生产库默认拒绝 + 白名单
        两道守卫——回滚是写操作，不因「只是清理」放宽；主库回滚同样要求显式
        allow_prod（--danger-write-prod）与本次待清理的运行是同一授权；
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
    if is_prod_db(target_db) and not allow_prod:
        return {"ok": False, "mode": "rollback", "db": target_db,
                "manifest": str(manifest_path), "segments": [],
                "errors": ["生产库 {} 默认拒绝回滚；如这是本次显式主库执行的清理，"
                           "请带 --danger-write-prod".format(target_db)],
                "stopped": "生产库拒绝"}
    if not is_prod_db(target_db) and not apply_ok(target_db):
        return {"ok": False, "mode": "rollback", "db": target_db,
                "manifest": str(manifest_path), "segments": [],
                "errors": ["目标库 {} 不在白名单（须以 _verify/_test/_sandbox 结尾）".format(target_db)],
                "stopped": "白名单拒绝"}

    return _run_rollback_report(report, target_db, sql_runner=sql_runner,
                                manifest_path=manifest_path)


def _run_rollback_report(report: dict, target_db: str,
                         sql_runner: Optional[Callable] = None,
                         manifest_path: Optional[Path] = None) -> dict:
    """逆序回滚的共用实现：CLI（run_rollback）与链失败自动回滚（P0-2）同一条路径。"""
    segments, gaps = rollback_sequence(report)
    runner = sql_runner or default_sql_runner
    executed: list[dict] = []
    stopped: Optional[str] = None
    for segment in reversed(segments):
        item = {"order": segment.get("order"), "sheet": segment.get("sheet"),
                "section": segment.get("section"), "db": target_db,
                "sql_path": segment.get("sql_path"), "status": "pending"}
        if segment.get("file_only"):
            item["file_only"] = True
        if segment.get("sql_already_rolled_back"):
            # P1-1：写者（weather/terrain/largepark）verify 失败时已自行跑过
            # rollback.sql。这里绝不能再执行一次——terrain mount-stream/replace 的
            # 还原 INSERT 二次执行会主键冲突，SET XACT_ABORT 会让整轮清理中断。
            item["sql_already_rolled_back"] = True
        executed.append(item)
        path = segment.get("sql_path")
        if segment.get("sql_already_rolled_back"):
            item["sql_skipped"] = ("写者已自行执行 DB 回滚（db_rollback.executed=true），"
                                   "跳过本段 rollback.sql 防二次执行；继续文件面撤销")
            if isinstance(segment.get("db_rollback_ok"), bool):
                item["db_rollback_ok"] = segment["db_rollback_ok"]
            if segment.get("db_rollback_ok") is False:
                # 写者的回滚执行了但失败了：不能再跑一次 SQL（可能正是它失败的那条），
                # 也不能假装干净——如实标失败，但**不**停后续段落的清理。
                item["status"] = "writer-rollback-failed"
                item["message"] = ("写者自行执行的 DB 回滚失败（db_rollback.ok=false）："
                                   "本段库面可能有残留，需人工核对；后续段仍继续")
        elif path:
            try:
                sql = Path(path).read_text(encoding="utf-8")
            except (OSError, ValueError) as exc:
                item["status"] = "missing"
                item["message"] = "rollback.sql 读不到: {}（{}）".format(path, exc)
                stopped = "第 {} 段 rollback.sql 不可读——停在这里".format(item["order"])
                break
            if sql.strip():
                result = runner(target_db, sql) or {}
                item["exit_code"] = result.get("exit_code")
                item["message"] = str(result.get("message") or "")[-500:]
                # 先判 SQL 成败，再碰文件：回滚 SQL 失败时把文件原地保留，人工还能对得上库。
                if not result.get("ok"):
                    item["status"] = "failed"
                    stopped = "第 {} 段（sheet={}）rollback.sql 执行失败——停在这里，后续未跑".format(
                        item["order"], item["sheet"])
                    break
            else:
                # P1-6：空文件 = 该步没有库可撤，但**不是**没有文件可撤。如实记 empty，
                # 继续走下面的 journal 回滚（此前 continue 会把文件撤销一并跳过）。
                item["status"] = "empty"
                item["message"] = "rollback.sql 是空文件，无需执行；继续文件面撤销"
        elif not segment.get("file_journal"):
            item["status"] = "missing"
            item["message"] = "该步没有 rollback.sql 记录（见 manifest gaps），无法自动回滚"
            stopped = "第 {} 段（sheet={}）缺 rollback.sql 记录——停在这里".format(
                item["order"], item["sheet"])
            break

        file_err: Optional[str] = None
        # P0-3：先 DB 后文件。rollback.sql 已经成功（或本来就没有库写），库行不再引用
        # 本次写入的产物，这时才轮到文件 journal 撤文件/还原被覆盖的原字节。顺序不能反：
        # 先删文件再回滚库，中途失败就是「库指向不存在的文件」。
        if segment.get("file_journal"):
            item["file_journal"] = segment["file_journal"]
            try:
                # P2-14：manifest 声明过的 journal 现在缺失 = 撤销面被破坏，fail-closed。
                journal_report = mup_file_journal.rollback_journal(
                    segment["file_journal"], expect_existing=True)
            except Exception as exc:                      # 兜底：journal 层不该抛，但别让它带崩整轮
                journal_report = {"ok": False, "journal": segment["file_journal"],
                                  "error": "文件 journal 撤销异常: {}".format(exc)}
            item["file_journal_rollback"] = journal_report
            if not journal_report.get("ok"):
                conflict_n = len(journal_report.get("conflicts") or [])
                failed_n = len(journal_report.get("failed") or [])
                file_err = "文件 journal 撤销未完成（冲突 {} 条、失败 {} 条）{}".format(
                    conflict_n, failed_n,
                    ("：" + str(journal_report.get("error"))) if journal_report.get("error") else "")
        elif segment.get("sheet") == "large-park" and segment.get("file_path"):
            # 旧 manifest（没有 file_journal 字段）的兼容分支：按 file_created 判断能否删。
            fp = Path(segment["file_path"])
            created = segment.get("file_created")
            if created is False:
                # UPDATE/覆盖分支：文件本来就在，库回滚后仍指向它，绝不能删。
                item["file_cleanup"] = "kept_referenced"
                item["file_message"] = "本次未新建该文件（UPDATE/覆盖），保留以维持库内引用"
            elif created is None:
                # 旧 manifest 没记 file_created：宁可留着让人看，也不能误删被引用的文件。
                item["file_cleanup"] = "kept_unknown"
                item["file_message"] = ("manifest 未记录 file_created，无法判断是否本次新建；"
                                        "保留文件待人工确认")
            elif not fp.exists():
                item["file_cleanup"] = "already_absent"
                item["file_message"] = f"文件回滚前已不存在: {fp}"
            else:
                try:
                    fp.unlink()
                    if fp.exists():
                        raise OSError(f"文件删除后依然存在: {fp}")
                    item["file_cleanup"] = "removed"
                    item["file_deleted"] = str(fp)
                except OSError as exc:
                    item["file_cleanup"] = "failed"
                    item["file_error"] = str(exc)
                    file_err = f"大风场文件删除失败: {exc}"

        if file_err:
            item["status"] = "failed"
            item["message"] = (item.get("message") + "; " if item.get("message") else "") + file_err
            stopped = "第 {} 段（sheet={}）{}——停在这里，后续未跑".format(
                item["order"], item["sheet"], file_err)
            break

        if item.get("status") not in ("empty", "writer-rollback-failed"):
            item["status"] = "ok"
    if stopped:
        done = {e["order"] for e in executed}
        # 剩下的段落按同一逆序口径列出来（越靠后建的越该先撤），状态如实记 not-run。
        for segment in [s for s in reversed(segments) if s.get("order") not in done]:
            executed.append({"order": segment.get("order"), "sheet": segment.get("sheet"),
                             "section": segment.get("section"), "db": target_db,
                             "sql_path": segment.get("sql_path"), "status": "not-run",
                             "message": "前一段失败/缺文件，本段未执行（人工决定）"})
    errors = ["[{}] {}".format(e["order"], e.get("message") or e["status"])
              for e in executed
              if e["status"] in ("missing", "failed", "not-run", "writer-rollback-failed")]
    errors.extend("[gap] " + text for text in gaps)
    clean = (stopped is None and not gaps
             and not any(e["status"] == "writer-rollback-failed" for e in executed))
    return {"ok": clean, "mode": "rollback", "db": target_db,
            "manifest": str(manifest_path) if manifest_path else "", "segments": executed,
            "errors": errors, "gaps": gaps, "stopped": stopped}


def default_sql_runner(db: str, sql: str) -> dict:
    """生产回滚执行通道：接口自己用的那条 sqlcmd 通道（mw._run_sql），原样转发。"""
    ok, out, err = mw._run_sql(db, sql, timeout=600)
    return {"ok": bool(ok), "exit_code": 0 if ok else 1,
            "message": (out or err or ("ok" if ok else "sqlcmd 失败"))[-500:]}


# --- CLI ---------------------------------------------------------------------

# --- 回滚 CLI（G3）：从 main() 分出去，主链入口的面不变 --------------------

def _rollback_entry(manifest_path: Path, apply: bool, db: Optional[str],
                    as_json: bool = False,
                    sql_runner: Optional[Callable] = None,
                    allow_prod: bool = False) -> int:
    """`--rollback-manifest`：默认只列逆序序列（不写库），加 --apply 才真执行。

    与主链同口径：默认干跑、--apply 才动库。这里「动库」= 按逆序执行接口自产的
    rollback.sql（DELETE 段），所以同样吃生产库默认拒绝 + 白名单两道守卫；对主库
    回滚必须显式 `--danger-write-prod`（与产生该 manifest 的那次运行同一授权）。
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
    if is_prod_db(target_db) and not allow_prod:
        print("[FAIL] 生产库 {} 默认拒绝回滚；如这是本次显式主库执行的清理，"
              "请带 --danger-write-prod".format(target_db))
        return EXIT_INPUT
    if not is_prod_db(target_db) and not apply_ok(target_db):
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

    result = run_rollback(manifest_path, db=target_db, sql_runner=sql_runner,
                          allow_prod=allow_prod)
    out_file = manifest_path.parent / "rollback_report.json"
    result["report_path"] = str(out_file)  # 落盘负载与 stdout JSON 同形状

    # P1 修复：回滚成功时原地原子更新 manifest 为 rolled_back，防重跑时再次触发 fail-closed 死锁。
    # 更新失败不再静默吞掉：文本模式打 [WARN] 提示手工处理，JSON 负载带 manifest_status_updated
    # 字段（成功 true / 失败 false / 无 manifest 或回滚失败为 null）。退出码不变——回滚本身成功；
    # 但 manifest 仍为 running，下次重跑会被 fail-closed，所以必须让用户看见并手工收口。
    manifest_status_updated: Optional[bool] = None
    if result["ok"] and manifest_path.is_file():
        manifest_status_updated = False
        try:
            manifest_data = json.loads(manifest_path.read_text(encoding="utf-8"))
            if not isinstance(manifest_data, dict):
                raise ValueError("manifest 根节点必须是对象")
            manifest_data["status"] = "rolled_back"
            manifest_data["rolled_back_at"] = _now_iso()
            manifest_data["rollback_report"] = str(out_file)
            mup_file_journal.atomic_write_json(manifest_path, manifest_data)
            manifest_status_updated = True
        except Exception as exc:  # noqa: BLE001 — 读/写任何失败都必须可见，吞掉就是无提示的死锁
            manifest_status_updated = False
            if not as_json:
                print("[WARN] manifest 状态更新失败（仍为 running）：{}；重跑前请手工处理".format(exc))
    result["manifest_status_updated"] = manifest_status_updated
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


def _collect_leftover_files(report: dict,
                            rollback_summary: Optional[dict] = None) -> list[str]:
    """汇总回滚后仍在场的文件：large-park 旧字段 + journal 回滚冲突/失败项。"""
    summary = rollback_summary
    if summary is None and isinstance(report.get("rollback_summary"), dict):
        summary = report["rollback_summary"]
    leftovers: list[str] = []
    seen: set[str] = set()

    def _add(path: Any) -> None:
        if not path:
            return
        text = str(path)
        key = os.path.normcase(os.path.abspath(text))
        if key in seen:
            return
        try:
            exists = Path(text).exists()
        except OSError:  # pragma: no cover - 路径非法/盘不可达：如实当遗留
            exists = True
        if exists:
            seen.add(key)
            leftovers.append(text)

    for item in report.get("rollback_plan") or []:
        _add(item.get("file_path"))
    for segment in (summary or {}).get("segments") or []:
        journal_report = segment.get("file_journal_rollback") or {}
        for entry in (list(journal_report.get("conflicts") or [])
                      + list(journal_report.get("failed") or [])):
            _add(entry.get("path") if isinstance(entry, dict) else entry)
    return leftovers


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Excel 驱动建站薄编排层：解析多 sheet Excel → 按序调既有 9 接口 CLI "
                    "+ export_result 离线导出。默认 dry-run；--apply 才落库且只接受 "
                    "*_verify/_test/_sandbox 副本库。主库 MUPLocalDb 默认硬拒（含 dry-run），"
                    "确需对主库执行时显式加 --danger-write-prod。")
    parser.add_argument("--excel", help="多 sheet 工作簿路径（跑链时必填）")
    parser.add_argument("--db", help="目标库（默认只接受 *_verify/_test/_sandbox；"
                                     "生产库 MUPLocalDb 须配合 --danger-write-prod；跑链时必填）")
    parser.add_argument("--danger-write-prod", action="store_true",
                        help="显式允许对生产库 MUPLocalDb 执行全链（含 dry-run）：同一授权"
                             "透传给每一步写者，并允许链失败时自动回滚。缺省硬拒。"
                             "对主库回滚（--rollback-manifest --apply）也必须带本开关")
    parser.add_argument("--apply", action="store_true",
                        help="真正按序写库（默认 dry-run：各接口只产 plan/rollback）。"
                             "被 Ctrl-C 中断时自动按已落盘 manifest 级联回滚；再按一次 Ctrl-C 中止回滚并列出遗留")
    parser.add_argument("--rollback-manifest", metavar="MANIFEST.json",
                        help="G3 级联回滚：按 excel_build_manifest.json 的 rollback_plan "
                             "逆序执行各步 rollback.sql（默认只列序列，加 --apply 才执行）。"
                             "同样吃生产库默认拒绝 + 白名单守卫；对主库回滚须加 --danger-write-prod")
    parser.add_argument("--vault-root", help="vault 根（weather/terrain-tif 的文件落点与 "
                                             "export_result 的 .wrp 发现同源）。本地/共享目录或 "
                                             "ftp://user@host:21（在线路 C 下直接上传并做 SIZE 校核）；"
                                             "副本库用本地目录时不得指向生产 vault；--danger-write-prod "
                                             "的主库场景必须填 MUP 实际使用的生产 vault/FTP（填本次产物"
                                             "目录下的副本 vault 会被拒绝）。这不是 MUP 用户工作区，"
                                             "后者见 --mup-vault-root")
    parser.add_argument("--mup-vault-root", metavar="LOCAL_DIR",
                        help="MUP 用户工作区 local_<用户>_<GUID>（MUP 运行日志里 "
                             "FileNotFoundException 指向的那个目录）：只作为 large-park 步的 "
                             "--vault-root 转发给它，其它 sheet 一律不吃。与副本 --vault-root "
                             "无关；不给则由写者自行推断（多工作区时会 fail-closed）")
    parser.add_argument("--allow-production-vault-readonly", action="store_true",
                        help="export_result 专用：显式允许 --vault-root 指向生产 vault"
                             "（导出只读；缺省 fail-closed 拒跑本步，防副本场景读错源）")
    parser.add_argument("--mup-dir",
                        help="MUP 安装目录（weather 的 C# 宿主定位）；缺省由总控台"
                             "自动探测并转发，单独跑 CLI 时写者按 mup_assets 探测"
                             "（MUP_INSTALL_DIR → 项目设置 GM_EXE → 注册表 → 盘符候选）")
    parser.add_argument("--assume-curtailment-enabled", action="store_true",
                        help="显式声明 curtailment 指向的综合已在库内且 GUI 已勾选"
                             "「计算限功率」（Global_ComputeCurtailment=1）：允许工作簿"
                             "不给 synthesis 行；apply 模式的写后探针仍会复核开关。"
                             "工作簿如果带了该综合的 synthesis 行，仍要求 "
                             "compute-curtailment=true")
    parser.add_argument("--out-dir", help="manifest 与各步 plan/rollback 产物目录")
    parser.add_argument("--send-cfd", action="store_true",
                        help="链内全自动（仅 --apply）：在 synthesis 步之前把本链建出的"
                             "全部 CFD 批量发送到集群并守到终态（MupSendHost.exe）。"
                             "已有结果的对象跳过（红线 10d）；派发过作业后链失败不再自动回滚")
    parser.add_argument("--send-synthesis", action="store_true",
                        help="链内全自动（仅 --apply）：在 export-result 步之前把本链建出的"
                             "全部综合对象批量发送到集群并守到终态。须排在 large-park 之后")
    parser.add_argument("--skip-mapping-wait", action="store_true",
                        help="与 --send-synthesis 同用：综合 1–3 在前台发送并等到落库后"
                             "直接导出；名称以 -Mapping 结尾的综合改由独立后台宿主"
                             "发送/等待，不阻塞本次链（pid/日志/receipt 记入 manifest）")
    parser.add_argument("--owner-login", metavar="USER",
                        help="写库时 OwnerId/CreatorId 用的 MUP 登录名（缺省取发送登录名/"
                             "连接配置登录名；多账号库不给会 fail-closed）")
    parser.add_argument("--send-login", metavar="USER",
                        help="发送宿主登录 MUP 的账号（缺省取连接配置的 MUP 登录名）")
    parser.add_argument("--send-timeout-min", type=float, default=240.0,
                        help="发送步等待集群作业终态的上限分钟数（缺省 240）")
    parser.add_argument("--send-poll-seconds", type=float, default=20.0,
                        help="发送宿主轮询作业状态的间隔秒数（缺省 20）")
    parser.add_argument("--send-priority", default=None,
                        help="计算作业优先级 VERYLOW/LOW/MEDIUM/HIGH/CRITICAL"
                             "（缺省 MEDIUM；决定 MUP 把作业排进哪个队列档）")
    parser.add_argument("--send-retry-max", type=int, default=1,
                        help="发送步失败兜底：只把 DB 复核为 failed 的 CFD/综合对象"
                             "重发的次数上限（缺省 1；0=关闭。共 1+N 次尝试；"
                             "cancelled/running/有结果文件的对象不重发）")
    parser.add_argument("--send-retry-backoff-seconds", type=float, default=300.0,
                        help="每次重发前的退避秒数（缺省 300；等集群腾出资源；"
                             "可被「停止」打断）")
    parser.add_argument("--recover-stale", action="store_true",
                        help="P1-12 方案 C：--apply 重跑同一 --out-dir 时，若上次 running 残留"
                             "被旧 manifest 证明是本链自己没跑完的半成品（likely_completed=false、"
                             "无 in_flight、目标库一致、每段写库调用都有 rollback 条目），先按既有"
                             "回滚机制清掉再重跑；其余同名残留一律照旧 fail-closed 由人处理。"
                             "dry-run 只预告将撤销什么，不执行回滚")
    parser.add_argument("--vault-preflight", action="store_true",
                        help="运行前预检：写任何库行/文件之前，检查本次要复制进 vault 的"
                             "terrain/roughness 文件是否已存在、库内 Files.Path/GeoData.Title "
                             "是否同名，以及 turbine sheet 的机型名是否已在库内；命中时提前"
                             "停链并返回 vault_collisions/turbine_collisions（总控台缺省勾选）")
    parser.add_argument("--vault-on-existing", dest="vault_on_existing", default="fail",
                        choices=VAULT_ON_EXISTING_CHOICES,
                        help="预检命中 vault 同名文件后的处置：fail=停链报告（缺省）；"
                             "skip=不上传、沿用既有文件（大小/内容须一致）；"
                             "replace=journaled 覆盖（journal 备份旧字节）")
    parser.add_argument("--turbine-on-existing", dest="turbine_on_existing", default="fail",
                        choices=turbine_io.TURBINE_ON_EXISTING_CHOICES,
                        help="预检命中库内同名机型后的处置：fail=停链报告（缺省）；"
                             "skip=跳过导入、沿用库内既有 WTType；"
                             "replace=旧行改名归档后用本次 .wtg 重建同名机型")
    parser.add_argument("--json", action="store_true",
                        help="stdout 只输出完整 JSON 负载（跑链=excel_build_manifest；"
                             "--rollback-manifest=回滚序列/回滚报告）")
    args = parser.parse_args(argv)

    if args.rollback_manifest:
        return _rollback_entry(Path(args.rollback_manifest), apply=args.apply,
                               db=str(args.db).strip() if args.db else None,
                               as_json=args.json,
                               allow_prod=args.danger_write_prod)

    if not args.excel or not args.db:
        parser.error("跑全链必须给 --excel 与 --db；只想清理半途中断的副本库请用 "
                     "--rollback-manifest <excel_build_manifest.json>")
    db = str(args.db).strip()
    guard_error = _db_guard_error(db, args.apply, args.danger_write_prod)
    if guard_error:
        print("[FAIL] {}".format(guard_error))
        return EXIT_INPUT

    excel_path = Path(args.excel)
    if not excel_path.is_file():
        print("[FAIL] Excel 不存在: {}".format(excel_path))
        return EXIT_INPUT
    # --mup-vault-root 的判据 owner 是写者（mup_largepark_import.looks_like_workspace）：
    # 编排器只复用，不另写一份 startswith("local_")。给了就必须是已存在的 local_* 目录；
    # 不给就一个字都不猜（写者自己推断，多工作区时它 fail-closed）。
    mup_vault_root: Optional[str] = None
    if args.mup_vault_root:
        candidate = Path(args.mup_vault_root).resolve()
        if not lp.looks_like_workspace(candidate):
            print("[FAIL] --mup-vault-root={!r} 不是 MUP 用户工作区：需已存在、目录名为 "
                  "local_<用户>_<GUID>".format(args.mup_vault_root))
            print("[HINT] 路径取 MUP 运行日志里 FileNotFoundException 指向的那个 "
                  "'...\\local_<用户>_<GUID>\\DATAFILES\\LARGEPARK\\...'；base 根"
                  "（如 H:\\ProgramData\\Meteodyn\\MUP）即使含 DATAFILES 也不接受")
            return EXIT_INPUT
        # 转发 resolve() 后的绝对路径：子进程 cwd 是脚本目录，原样转发相对路径会解析错。
        mup_vault_root = str(candidate)

    out_dir = Path(args.out_dir) if args.out_dir else \
        Path(tempfile.gettempdir()) / "mup_excel_build" / excel_path.stem

    try:
        report = run_chain(excel_path, db, apply=args.apply, out_dir=out_dir,
                           vault_root=args.vault_root, mup_dir=args.mup_dir,
                           allow_production_vault_readonly=args.allow_production_vault_readonly,
                           mup_vault_root=mup_vault_root,
                           assume_curtailment_enabled=args.assume_curtailment_enabled,
                           recover_stale=args.recover_stale,
                           allow_prod=args.danger_write_prod,
                           vault_preflight=args.vault_preflight,
                           vault_on_existing=args.vault_on_existing,
                           turbine_on_existing=args.turbine_on_existing,
                           send_cfd=args.send_cfd,
                           send_synthesis=args.send_synthesis,
                           skip_mapping_wait=bool(args.skip_mapping_wait),
                           send_login=args.send_login,
                           owner_login=args.owner_login,
                           send_timeout_min=args.send_timeout_min,
                           send_poll_seconds=args.send_poll_seconds,
                           send_priority=args.send_priority,
                           send_retry_max=args.send_retry_max,
                           send_retry_backoff_seconds=args.send_retry_backoff_seconds)
    except KeyboardInterrupt:
        print("[WARN] 全链执行被用户中断 (KeyboardInterrupt)")
        return EXIT_CHAIN
    except BuildError as exc:
        print("[FAIL] {}".format(exc))
        return EXIT_INPUT

    # stale 与归档失败两种 fail-closed 同形处理：JSON 原样输出，文本打印 [FAIL] stopped，退出码非 0
    if report.get("stale_manifest") or report.get("manifest_archive_failure"):
        if args.json:
            print(json.dumps(report, ensure_ascii=False, indent=2))
        else:
            print("[FAIL] " + (report.get("stopped") or "检测到运行中旧 manifest，fail-closed"))
            stale_info = report.get("stale_manifest") or {}
            in_flight_recovery = stale_info.get("in_flight_recovery")
            if in_flight_recovery:
                # P1-2：文本模式补一行 [ALERT]，把「自动回滚不覆盖 in_flight」单独顶出来。
                print("[ALERT] in_flight 的那次调用不在自动回滚范围：请检查 {} 下的 rollback.sql；"
                      "文件面可用 mup_file_journal.rollback_journal({}) 手工撤销".format(
                          in_flight_recovery.get("work_dir") or "(manifest 未记 work_dir)",
                          in_flight_recovery.get("journal") or "(manifest 未记 journal 路径)"))
            if stale_info.get("likely_completed"):
                print("[HINT] 该 manifest 疑似已成功交付（likely_completed=true）：先核对 steps 与产物，"
                      "确认成功则不要回滚，手工改名归档后重跑")
        return EXIT_CHAIN

    report["out_dir"] = str(out_dir)
    manifest_file = out_dir / "excel_build_manifest.json"

    # P1-9：只对 apply 模式落盘与更新 manifest；dry-run 不写 manifest
    if args.apply:
        out_dir.mkdir(parents=True, exist_ok=True)
        # P0-2：链失败（含中断）的回滚结果。run_chain 已在返回前按逆序执行过
        # （rollback_summary）；这里只负责转写/落盘/回报，不再跑第二遍 SQL。
        # 兼容旧调用路径：若拿到的 report 没有 rollback_summary（例如测试替身），
        # 中断场景仍按已落盘 manifest 执行一次级联回滚。
        if not report.get("ok"):
            report["leftover_files"] = _collect_leftover_files(report)
        if report.get("interrupted"):
            if isinstance(report.get("rollback_summary"), dict):
                interrupt_rollback = report["rollback_summary"]
                if not args.json:
                    print("[WARN] 检测到中断：链内自动回滚已按逆序执行（结果见 rollback_summary）")
            else:
                print("[WARN] 检测到中断：按已落盘 manifest 自动执行级联回滚...")
                try:
                    interrupt_rollback = run_rollback(
                        manifest_file, db=db, allow_prod=args.danger_write_prod)
                except KeyboardInterrupt:
                    interrupt_rollback = {
                        "ok": False, "mode": "rollback", "db": db,
                        "manifest": str(manifest_file), "segments": [],
                        "errors": ["中断回滚再次被用户中断"], "gaps": [],
                        "stopped": "中断回滚再次被用户中断——可能仍有残留"}
                except Exception as exc:  # noqa: BLE001 - 回滚失败必须变成可读报告
                    interrupt_rollback = {
                        "ok": False, "mode": "rollback", "db": db,
                        "manifest": str(manifest_file), "segments": [],
                        "errors": ["中断回滚异常: {}".format(exc)], "gaps": [],
                        "stopped": "中断回滚异常——可能仍有残留"}
            report["interrupt_rollback"] = interrupt_rollback
            report["leftover_files"] = _collect_leftover_files(report, interrupt_rollback)
            mup_file_journal.atomic_write_json(manifest_file, report)
            if interrupt_rollback.get("ok") and not report["leftover_files"]:
                print("[OK] 中断后级联回滚完成，无遗留文件；报告已更新: {}".format(manifest_file))
            else:
                print("[FAIL] 中断后回滚未完全成功：{}".format(
                    interrupt_rollback.get("stopped") or "存在遗留"))
                for leftover in report["leftover_files"]:
                    print("[ALERT] 遗留文件: " + leftover)
        elif not report.get("ok"):
            mup_file_journal.atomic_write_json(manifest_file, report)
            if not args.json:
                summary = report.get("rollback_summary")
                if isinstance(summary, dict) and summary.get("ok"):
                    print("[OK] 链失败后自动回滚完成（{} 段）".format(
                        len(summary.get("segments") or [])))
                elif isinstance(summary, dict):
                    print("[FAIL] 链失败后自动回滚未完全成功：{}".format(
                        summary.get("stopped") or "见 rollback_summary"))
                    for leftover in report.get("leftover_files") or []:
                        print("[ALERT] 遗留文件: " + leftover)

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
            if step.get("deferred"):
                print("         deferred: " + step["deferred"])
        # 分幅：本轮只解析+校验（不挂载）。逐行打出来，用户才看得到「填的分幅被读到了」。
        for sheet, entries in (report.get("tile_plan") or {}).items():
            for entry in entries:
                note = ""
                if entry.get("unparsed"):
                    note += " unparsed=" + ",".join(entry["unparsed"])
                if entry.get("missing_count"):
                    shown = entry.get("missing") or []
                    note += " missing={}{}".format(
                        ",".join("({},{})".format(cell[0], cell[1]) for cell in shown[:8]),
                        "" if entry["missing_count"] <= len(shown[:8])
                        else "…共 {} 个".format(entry["missing_count"]))
                print("[TILE] {:<9} row={:<3} site={} deg={} coverage={} tiles={}{}".format(
                    sheet, entry.get("row"), entry.get("site") or "-",
                    entry.get("tile_deg"), entry.get("coverage"),
                    ",".join(entry.get("tiles") or []), note))
        for error in report["errors"]:
            print("[ERR] " + error)
        if report["stopped"]:
            print("[FAIL] " + report["stopped"])
        elif report["ok"]:
            print("[OK] 全链{}完成；manifest: {}".format(
                "写库" if args.apply else "dry-run", manifest_file))
    if report["ok"]:
        return EXIT_OK
    # P1 #5：errors 非空不再单义地表示「Excel 输入/校验失败」。预检 blocking 与队列级
    # 异常同样是「报了失败」，但它们属于运行期停链（EXIT_CHAIN=3），不是输入错误（2）。
    # 由报告里的 failure_stage 显式区分，不再靠「errors 空不空」猜。
    if report.get("failure_stage") in ("chain", "preflight"):
        return EXIT_CHAIN
    return EXIT_INPUT if report["errors"] else EXIT_CHAIN


if __name__ == "__main__":
    raise SystemExit(main())
