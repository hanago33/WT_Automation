# encoding: utf-8
"""队列「输入就绪」预检：解析 chain_manifest 的 dependsOn / readyProbe，跑只读探针。

为什么存在（链审计 codebuddy §7.3 扩展点 1/2、§8 D1-D7）
------------------------------------------------------
`_simple_wait_for_next` 只认「子进程退出码 0 + 报告无 failed 步」，不校验 DB 前置（D6）：
前一个板块「流程跑绿但库没写对」时，要跑到 cfd 才由接口闸门抛 exit 7，报错语义混杂。
本模块把「谁缺谁的哪个 DB 对象」提前一次报清，**不改变任何既有闸门**。

红线
----
  · 只读：DB 探针一律 `SELECT COUNT(*)`，绝不 INSERT/UPDATE/DELETE，绝不 apply；
    文件探针（2026-11-08 起，`_atomic(kind="files")`，当前唯一一条 export_result_outputs）
    只读输出目录与 manifest、重算 sha256，不写任何文件；
  · 读的就是既有只读上下文库（mup_context_db.DEFAULT_DB_NAME），与
    `WT_Launcher._simple_query_synthesis_numbers` 同一口径；写库白名单仍归各接口与 GUI 守卫；
  · 不放宽：预检只能「提前报」，判 ready 也不放行任何后续闸门；
  · fail-closed：探针明确查到「对象为 0」→ blocking；DB 不可达 / 站点未解析 → unknown
    （只告警）。unknown 不拦是因为真执行时接口自己的 db_guard/precondition 闸门仍会硬断，
    预检没有权限替它放行，也没有权限替它把「连不上」断成「没有」。

chain_manifest 新增字段（都是可选，缺省行为与改动前一致）
------------------------------------------------------
  · `dependsOn`   本板块消费哪些板块的产物；前置不在本队列更早位置且其 DB 对象不在 → blocking。
                  链根（project 建站的 Sites/Cases/Configurations）声明为空：域参数来自工程目录
                  里的地形文件（文件面），不是 `dbo.GeoData` 行，预检不许凭空新造一道门。
  · `readyProbe`  本板块自己的 DB 前置（可以是复合探针名，复合项逐条报，不是首个即停）。
  · `outputProbe` 本板块应当在库里留下的对象；供「后续板块依赖我」时反查。
  之所以需要第三个字段：依赖检查问的是「他产的东西在不在」，readyProbe 问的是「我要的东西
  在不在」，对 cfd 这类板块两者不同（它依赖 project 的 Sites/Cases，但它自己的门是地形挂载）。
"""
from __future__ import annotations

import json
from pathlib import Path

import mup_environment_library as mel
import mup_vault_names

__all__ = [
    "STATUS_READY", "STATUS_MISSING", "STATUS_UNKNOWN",
    "PROBES", "COMPOSITE_PROBES", "probe_spec", "resolve_site_id", "run_probe",
    "preflight_sections", "default_query_rows", "default_query_many",
    "run_probes_batched", "run_preflight",
]

STATUS_READY = "ready"
STATUS_MISSING = "missing"
STATUS_UNKNOWN = "unknown"

# 站点作用域探针统一内联这个名字子查询：不传 Sites.Id 是为了让「同名多站」退化成
# 「计数>0 但归属不确定」，比拿第一个 Id 当权威更诚实（上层仍报 ready，边界见报告）。
_SITE_ID_SUBQUERY = "SELECT Id FROM dbo.Sites WHERE Name={site}"

# 综合选择器 → WRAAnalysis.Id 的子查询（2026-11-10）。两个写者的分析器都接受**三形选择器**
# （综合名 / 综合序号 / GUID：mup_turbine_import._resolve_analysis 走 mw._sql_name_or_id，
# mup_largepark_import.resolve_analysis 三者都认）。写后探针必须按同一套选择器定位，否则
# Excel 里填序号/GUID 时，接口写成功了探针却按 Name 查 0 行 → 假 missing 停链。
# 三形是 OR 的并集（任何一形命中都算这张综合），不会把写成功的步判成缺块；代价是
# 「某综合名恰好等于另一张综合的序号」这种极端重名会多算，边界记在这里不装作没有。
_ANALYSIS_ID_SUBQUERY = ("SELECT Id FROM dbo.WRAAnalysis WHERE Name={analysis} "
                         "OR CONVERT(nvarchar(36), Id)={analysis} "
                         "OR CONVERT(nvarchar(36), SynthesisNumber)={analysis}")

# 判别值与既有接口常量同口径（唯一 owner 是各 mup_*_import；这里只读比对，不改写它们）。
_DISC_MAST = "MTDElementMast"
_DISC_TURBINE = "MTDElementWindTurbine"
_DISC_MAPPING = "MTDElementMapping"
_DISC_OROGRAPHY = "MTDSiteOrographyData"
_DISC_GEODATA_FILE = "MTDGeoDataFile"
_DISC_CLIMATOLOGY = "MTDClimatologyMast"
_DISC_CFD_OBJECT = "DASCFDObject"
_DISC_WRA_OBJECT = "MTDWRAAnalysisObject"

# 粗糙度挂载行族（判别值唯一口径 = mup_environment_library.ROUGHNESS_ENV_DISCRIMINATORS）：
# 基类 MTDSiteRoughnessData（文件型源、无对照表）+ 带对照表子类
# MTDSiteRoughnessDataWithDatabase（OGC/Index 口径）。
# 只认子类时，文件型基类行会被判成「站点没挂粗糙度」⇒ 探针假 missing、链步骤假失败
# （2026-11-23 codebuddy P1-1）。探针与 mup_terrain_import 的 --require-peer 并列检查
# 共用这一份族表，不各抄一份。
_ROUGHNESS_ENV_DISCRIMINATOR_LIST = mel.ROUGHNESS_ENV_DISCRIMINATOR_LIST

# CFD 结果族的判别值：**唯一口径是 mup_vault_names.CFD_RESULT_DISCRIMINATORS**
# （9 族 = CFDResultFiles×Files.Discriminator 的具名族；金样实测每 CFD 恰 9 行）。
# 这里只引用、不手抄第二套表——判据表与写者 mup_cfd_import 共用同一份常量，
# 两处漂移时不会出现「探针说齐套、写者说不齐套」的第二套真相。
_CFD_RESULT_DISCRIMINATORS = tuple(mup_vault_names.CFD_RESULT_DISCRIMINATORS)
_CFD_RESULT_FAMILY_COUNT = int(mup_vault_names.CFD_RESULT_FAMILY_COUNT)
_CFD_RESULT_DISCRIMINATOR_LIST = ",".join(
    "'" + str(item).replace("'", "''") + "'" for item in _CFD_RESULT_DISCRIMINATORS)


def _atomic(label, owner, sql, scope="global", boundary="", gui_only=False, soft=False,
            kind="db", check=None, params_required=(), check_counter=None,
            count_is_bad=False):
    """探针定义。`soft=True`：查到 0 只告警不拦（判据本身不是接口自己的硬闸门）。

    `gui_only=True` 只有一条判据：**数据层到底有没有写者**。写了它 = 缺块永不按「更早板块会产它」
    降级，所以写者落地后必须同时撤标记 + 改 boundary 文案，否则探针会拦着已经能自动化的板块
    （2026-11-06 三件套落地清的就是这笔账：D2/D1 三条探针的台账当时已全部过期）。

    `kind`（2026-11-08 export_result 接入新增，缺省 "db" 保持既有形状）：
      · "db"    —— 探针走 `sql` 的 SELECT COUNT(*)（本模块历史唯一形状）；
      · "files" —— 探针走 `check(params)` 的**文件面**判据（产物在输出目录，不在库里，
                    DB 计数探不到）。check 返回 (status, count, boundary)；params 由调用方
                    在 run_probe 的 `params` 形参给（缺参一律 unknown，预检绝不因它 blocking）。

    `params_required`（2026-11-10 限功率/大风场接入新增）：DB 探针可以声明自己吃哪些行级
    params（如综合名 `analysis`），SQL 里用 `{analysis}` 占位。声明了却缺参 → unknown
    （不猜、不报成「缺对象」）；未声明时行为与改动前完全一致（零参数占位）。`scope="params"`
    表示「作用域由 params 决定，不需要站点名」，与 scope="site" 的「缺站点=unknown」区分开。

    `check_counter`（P0-1）：单条 DB 探针需要在通用 count→status 映射之外解释特殊计数；
    仅做只读结果的语义分类，不追加查询、不写库。

    `count_is_bad`（2026-11-19 顺序依赖波新增）：标记「这条 SQL 数的是**坏行**」
    （不合判据的对象），不是好行。这类探针的语义必须反转（bad==0 才算通过），
    所以它们一律配 `check_counter`；这个标记只影响**报文措辞**（缺块时说「存在 N 个
    不合判据的对象」而不是「在库中查不到」），不改闸门语义。
    """
    return {"label": label, "owner": owner, "sql": sql, "scope": scope,
            "boundary": boundary, "gui_only": gui_only, "soft": soft,
            "kind": kind, "check": check,
            "params_required": tuple(params_required or ()),
            "check_counter": check_counter,
            "count_is_bad": bool(count_is_bad)}


def _check_export_result_outputs(params):
    """export_result_outputs 文件探针的实现（唯一 owner 收口在本模块）。

    params（调用方给的行级事实）：``{"output_dir": 路径, "name": 输出名前缀,
    "synthesis": 综合号, "products": 行内产物选择}``。判据（所选产物 + manifest
    存在且 sha256 自洽）：
      ① 按 products 选出的产物 + manifest 按
        `mup_offline_export.build_output_names(name, synthesis)` 的名字存在
        （命名不新造第二套——与导出步、GUI 离线导出同一口径）；
      ② manifest JSON 可解析，且其 name/synthesis（以及 params 带 case 时的 case）与
        params 一致（防张冠李戴；case 为可选加固，旧调用不带它不改变语义）；
      ③ manifest.outputs 里所选产物条目逐个重算 sha256，与记录值逐字节相等（自洽）。
    返回 (status, count, boundary)：count=存在的文件数；缺 params/manifest 坏/摘要对不上
    的细分原因都写进 boundary。status 只取 ready/missing/unknown，与 DB 探针同三值。
    """
    import mup_offline_export

    if not isinstance(params, dict):
        return (STATUS_UNKNOWN, None,
                "文件探针缺 params（output_dir/name/synthesis），无法判定")
    output_dir = str(params.get("output_dir") or "").strip()
    name = str(params.get("name") or "").strip()
    synthesis = params.get("synthesis")
    case = str(params.get("case") or "").strip()
    if not output_dir or not name or synthesis in (None, ""):
        return (STATUS_UNKNOWN, None,
                "文件探针 params 不完整（需要 output_dir/name/synthesis）："
                "output_dir={!r} name={!r} synthesis={!r}".format(
                    output_dir, name, synthesis))
    try:
        synthesis = int(synthesis)
    except (TypeError, ValueError):
        return (STATUS_UNKNOWN, None, "synthesis={!r} 不是整数".format(synthesis))
    try:
        names = mup_offline_export.build_output_names(name, synthesis)
        raw_products = params.get("products")
        if raw_products:
            if isinstance(raw_products, str):
                raw_products = [part.strip() for part in raw_products.split(",")
                                if part.strip()]
            product_roles = mup_offline_export.output_roles_for_products(
                raw_products, synthesis)
        else:
            # 旧调用（不带 products）保持五件套+manifest 契约；manifest 里记过
            # products 的新产物也可由调用方显式传入。
            product_roles = ["frequency", "turbulence", "production",
                             "synthesis", "iec"]
    except Exception as exc:  # noqa: BLE001 — 命名/产物规则异常按 unknown，不伪装成缺文件
        return (STATUS_UNKNOWN, None, "命名/产物规则失败：{}".format(exc))

    roles = tuple(product_roles) + ("manifest",)
    base = Path(output_dir)
    missing_files: list[str] = []
    present = 0
    paths: dict[str, Path] = {}
    for role in roles:
        filename = names.get(role)
        if not filename:
            # P3-4（2026-11-08 复审）：build_output_names 的角色集合与探针契约漂移时，
            # 此前 names[role] 的 KeyError 会被 run_probe 统一兜成 unknown（不误报但
            # 会放行）。显式判 missing：交付件契约缺一个角色是可断言的缺陷，fail-closed
            # 不按 ready 放行，boundary 写明漂移本身（修探针/导出两侧任一即可消除）。
            return (STATUS_MISSING, present,
                    "命名规则漂移：build_output_names({!r}, {}) 缺 role={}，"
                    "所选交付物契约不完整（fail-closed，不按 ready 放行）".format(
                        name, synthesis, role))
        path = base / filename
        paths[role] = path
        try:
            if path.is_file():
                present += 1
                continue
        except OSError:
            pass
        missing_files.append(filename)
    if missing_files:
        return (STATUS_MISSING, present,
                "输出目录 {} 缺导出产物：{}".format(output_dir, "、".join(missing_files)))

    # 全部在场 → manifest 自洽性核对（sha256 逐字节对账）。manifest 是六个交付件之一，
    # 读不了/形状坏是**可断言的缺陷**（不是「判不了」），按 missing 走硬拦。
    try:
        manifest = json.loads(paths["manifest"].read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return (STATUS_MISSING, present, "manifest 不可读/非 JSON：{}".format(exc))
    if not isinstance(manifest, dict):
        return (STATUS_MISSING, present, "manifest 根节点不是对象")
    drift: list[str] = []
    if str(manifest.get("name") or "") != name:
        drift.append("manifest.name={!r} ≠ {!r}".format(manifest.get("name"), name))
    if manifest.get("synthesis") != synthesis:
        drift.append("manifest.synthesis={!r} ≠ {!r}".format(
            manifest.get("synthesis"), synthesis))
    if case and str(manifest.get("case") or "") != case:
        drift.append("manifest.case={!r} ≠ {!r}".format(manifest.get("case"), case))
    recorded = {entry.get("role"): entry for entry in manifest.get("outputs") or []
                if isinstance(entry, dict)}
    for role in roles[:-1]:  # manifest 自身不在 outputs 里（它最后写）
        entry = recorded.get(role)
        if entry is None:
            drift.append("manifest 缺 role={} 条目".format(role))
            continue
        path = paths[role]
        try:
            digest = mup_offline_export.sha256_file(path)  # P3-4：公开面，不依赖私有 _sha256
        except OSError as exc:
            drift.append("{} 摘要重算失败：{}".format(names[role], exc))
            continue
        if str(entry.get("sha256") or "").lower() != digest:
            drift.append("{} sha256 不自洽（manifest={} 文件={}）".format(
                names[role], str(entry.get("sha256"))[:12], digest[:12]))
    if drift:
        return (STATUS_MISSING, present,
                "导出产物与 manifest 承诺不一致：{}".format("; ".join(drift[:6])))
    return (STATUS_READY, present, "")


def _curtailment_enabled_status(count, spec, sql):
    """限功率写后探针：0 规则保持 missing；规则已写但计算开关未启用另行点名。"""
    # SQL 返回 MAX(指示位)：0=无规则、1=规则+开关、2=规则但开关未启用。
    # 不能用 COUNT(*) 包住 UNION——那会把开启/未开启两种状态都压成 1。
    boundary = spec.get("boundary") or ""
    if count == 0:
        return _result("curtailment_constraint_rows", spec,
                       STATUS_MISSING, count=0, boundary=boundary, sql=sql)
    if count > 2:
        return _result("curtailment_constraint_rows", spec, STATUS_UNKNOWN,
                       count=count,
                       boundary="指示位计数 {} 不是 0/1/2（SQL 形状或读通道异常）"
                                .format(count),
                       sql=sql)
    if count == 1:
        return _result("curtailment_constraint_rows", spec, STATUS_READY, count=count,
                       boundary=boundary, sql=sql)
    return _result("curtailment_constraint_rows", spec, STATUS_MISSING, count=count,
                   boundary="规则已写但未启用计算："
                            "WRAAnalysisParameters.Global_ComputeCurtailment=0；"
                            "synthesis sheet 必须显式填 compute-curtailment=true。"
                            + boundary, sql=sql)


def _largepark_inputs_status(count, spec, sql):
    """大风场激活后的输入硬判：0=未激活、1=激活且输入齐、2=激活但输入不齐。"""
    boundary = spec.get("boundary") or ""
    if count == 0:
        return _result("largepark_inputs_rows", spec, STATUS_READY, count=0,
                       boundary="大风场未激活（Wake_LargeParkComputation≠1）：无输入要求。"
                                + boundary, sql=sql)
    if count == 1:
        return _result("largepark_inputs_rows", spec, STATUS_READY, count=1,
                       boundary=boundary, sql=sql)
    if count == 2:
        return _result("largepark_inputs_rows", spec, STATUS_MISSING, count=2,
                       boundary="大风场已激活但输入不齐：需要 "
                                "WRAAnalysisLargeParkConfiguration 行 + "
                                "LargeParkThrustCurve_Id + 至少 1 个 "
                                "MTDWRAAnalysisLargeParkFile Files 行；缺推力曲线时 MUP "
                                "激活会异常（IL GetCurveValues 无 null 检查）。" + boundary,
                       sql=sql)
    return _result("largepark_inputs_rows", spec, STATUS_UNKNOWN, count=count,
                   boundary="指示位计数 {} 不是 0/1/2（SQL 形状或读通道异常）".format(count),
                   sql=sql)


def _always_ready_counter(probe_name):
    """恒 ready 的**信息性**探针（cfd_computed_objects）。

    这类探针的计数不是闸门判据，而是「把运行期形态显式暴露出来」的读数：
    无论查到 0 还是 16，链的行为都不变（soft=True 且恒 ready），所以不能让它
    参与任何 fail/missing 判定——否则「库里还没有已算 CFD」这种正常形态会被
    当成缺块拦下。
    """
    def _check(count, spec, sql):
        return _result(probe_name, spec, STATUS_READY, count=count,
                       boundary=spec.get("boundary") or "", sql=sql)
    return _check


def _bad_count_inverted(probe_name):
    """「坏计数」探针：SQL 数的是**不合判据的对象**，所以语义要反转。

    bad==0 → ready（没有坏对象）；bad>0 → missing（可断言的缺块）。
    没有这层反转，通用映射会把「查出 3 张坏卡」当成 ready——那正好把探针要
    抓的形态放过去。
    """
    def _check(count, spec, sql):
        boundary = spec.get("boundary") or ""
        if count == 0:
            return _result(probe_name, spec, STATUS_READY, count=count,
                           boundary=boundary, sql=sql)
        return _result(probe_name, spec, STATUS_MISSING, count=count,
                       boundary="探针数的是不合判据的对象：{} 个。".format(count)
                                + boundary, sql=sql)
    return _check


# scope："global" 不依赖站点；"site" 需要 {site} 字面量；"none" 恒 ready。
PROBES = {
    "none": _atomic("无需 DB 前置", None, None, scope="none"),

    "project_rows": _atomic(
        "工程容器（dbo.Projects 行，全局容器）", "project",
        "SELECT COUNT(*) FROM dbo.Projects;",
        scope="global", soft=True,
        # P3-3 板块归属裁定（2026-11-06）：GUI「创建一个新建模」会话里的两件独立库事
        # 拆开——Projects 行归 mup_project_import，Sites/Cases 归 mup_site_import。
        # soft 判据：两表无外键关联（sys.foreign_keys 全扫取证，见 mup_project_import
        # 文档），生产金样 2 Sites + 2 Cases + 0 Projects 全链可跑——缺行不阻断链上
        # 任何后续板块，只提示工程容器缺位。
        boundary="写者= mup_project_import（2026-11-06 落地）数据层单行写者"
                 "（--name/--access-level/--latitude/--longitude）。"),

    "site_case_rows": _atomic(
        "站点与工况（Sites+Cases）", "project",
        "SELECT COUNT(*) FROM dbo.Cases WHERE Parent_Id=({site_sub});",
        scope="site"),

    "configuration_rows": _atomic(
        "默认配置（Configurations，CaseElementConfiguration）", "project",
        "SELECT COUNT(*) FROM dbo.Configurations cf JOIN dbo.Cases c ON c.Id=cf.Case_Id "
        "WHERE c.Parent_Id=({site_sub});",
        scope="site"),

    "terrain_geodata_rows": _atomic(
        "地形库（用户 tif 的 dbo.GeoData 行）", "terrain",
        # 只数用户 tif 行（MTDGeoDataFile），不数随软件发行的 OGC 地形目录行
        # （MTDGeoDataOGC，本机 11 行，与 OgcStream 一一对应）。全库计数会把发行种子行
        # 当成写者的产物：骨架库里 GeoData 永远有 11 行，tif 写失败也判 ready。
        # 本探针只服务 `--tif` 通路（`_terrain_row_probe`）；`--mount-stream` 的写后
        # 断言是站点作用域的 `terrain_mounted`，也是 CHAIN 的缺省探针。
        "SELECT COUNT(*) FROM dbo.GeoData WHERE Discriminator='"
        + _DISC_GEODATA_FILE + "';",
        boundary="写者= mup_terrain_import --tif（同时写 dbo.Files + 本行）。"),

    "weather_climatology_rows": _atomic(
        "气象对象（dbo.Climatologies 行，全局表）", "weather",
        # Climatologies 没有站点/工况外键（链审计 §3），所以「weather 产了对象」只能按全局行判；
        # 「与本塔名对得上」是另一问，交给 weather_sector_linkage_rows。
        "SELECT COUNT(*) FROM dbo.Climatologies cl WHERE cl.Discriminator='"
        + _DISC_CLIMATOLOGY + "';"),

    "weather_sector_linkage_rows": _atomic(
        "气象↔测风塔同名纽带（Climatologies.Name = Elements.Label）", "weather",
        "SELECT COUNT(*) FROM dbo.Climatologies cl WHERE cl.Discriminator='"
        + _DISC_CLIMATOLOGY + "' AND cl.Name IN (SELECT Label FROM dbo.Elements WHERE "
        "Parent_Id=({site_sub}) AND Discriminator='" + _DISC_MAST + "');",
        scope="site", soft=True,
        boundary="链审计断点 D4：CFD 的自动风向靠 mast Label == Climatologies.Name 关联"
                 "（mup_cfd_import:649-661），对不上时自动扇区为空。本机实扫：DEMO 站 "
                 "mast=Mast1/M1，库内 Climatologies=C1831/testMESO，两集合不相交 ⇒ 本项为 0 "
                 "不代表「没有气象」，只代表自动取扇区这条路要走手动风向或改名。故只告警不拦。"),

    "turbine_type_rows": _atomic(
        "风机类型（dbo.WTType 行，全局库）", "turbine",
        "SELECT COUNT(*) FROM dbo.WTType;"),

    "element_point_rows": _atomic(
        "测风点/风机元素（Elements mast/turbine）", "element",
        "SELECT COUNT(*) FROM dbo.Elements WHERE Parent_Id=({site_sub}) AND "
        "Discriminator IN ('" + _DISC_MAST + "','" + _DISC_TURBINE + "');",
        scope="site"),

    "mapping_element_rows": _atomic(
        "绘图元素（Elements MTDElementMapping）", "element",
        "SELECT COUNT(*) FROM dbo.Elements WHERE Parent_Id=({site_sub}) AND "
        "Discriminator='" + _DISC_MAPPING + "';",
        scope="site"),

    "configuration_elements_rows": _atomic(
        "配置挂元素（Configuration_Element>0）", "element",
        "SELECT COUNT(*) FROM dbo.Configuration_Element ce WHERE ce.ConfigurationId IN "
        "(SELECT Id FROM dbo.Configurations WHERE Case_Id IN (SELECT Id FROM dbo.Cases "
        "WHERE Parent_Id=({site_sub})));",
        scope="site"),

    "terrain_mounted": _atomic(
        "站点地形挂载（Case_EnvironmentDatas→MTDSiteOrographyData）", "project",
        "SELECT COUNT(*) FROM dbo.Case_EnvironmentDatas ce "
        "JOIN dbo.EnvironmentData e ON e.Id=ce.EnvironmentDataId "
        "JOIN dbo.Cases c ON c.Id=ce.CaseId WHERE c.Parent_Id=({site_sub}) AND "
        "e.Discriminator='" + _DISC_OROGRAPHY + "';",
        scope="site",
        # 断点 D2 已解：三行形（EnvironmentData + DataSource + Case_EnvironmentDatas）可由
        # 数据层复刻，不再假装「只有 GUI 会产」。owner 仍归 project——队列里那个板块跑的
        # GUI「创建一个新建模」11-14 步确实是产出者，地形队列步（导入地形图）只产 GeoData 行。
        boundary="3 行形可数据层复刻（2026-11-05 formfill 报告 §1.3）；写者= "
                 "mup_terrain_import --mount-stream/--mount-site，队列里更早的板块"
                 "「新建工程项目」（GUI 创建一个新建模 11-14 步）也会产它。"),

    "roughness_mounted": _atomic(
        "站点粗糙度挂载（EnvironmentData→MTDSiteRoughnessData/MTDSiteRoughnessDataWithDatabase）",
        "project",
        # EnvironmentData.Parent_Id 直接指向 Sites.Id（mup_terrain_import:741 同口径），
        # 不是 Cases.Id：站点级对象，Case_EnvironmentDatas 才做 Case 侧关联。
        # 判别值两族一起认：文件型基类行 MTDSiteRoughnessData（无对照表）也是挂载行，
        # 只认 WithDatabase 会把它判成 missing（2026-11-23 codebuddy P1-1）。
        "SELECT COUNT(*) FROM dbo.EnvironmentData e WHERE e.Parent_Id=({site_sub}) AND "
        "e.Discriminator IN (" + _ROUGHNESS_ENV_DISCRIMINATOR_LIST + ");",
        scope="site",
        # 链上真空白已填：mup_roughness_import（2026-11-05 落地）按表单直复刻粗糙度挂载行。
        boundary="已有写者 mup_roughness_import（2026-11-05 落地，站点粗糙度挂载 EnvironmentData"
                 "+DataSource 行按表单直复刻；判别值含基类 MTDSiteRoughnessData 与带对照表"
                 "子类 MTDSiteRoughnessDataWithDatabase 两族）；队列里更早的板块「新建工程项目」"
                 "（GUI 创建一个新建模 15-20 步）是既有产出者。"),

    "cfd_object_rows": _atomic(
        "CFD 计算对象（ComputationObject DASCFDObject）", "cfd",
        "SELECT COUNT(*) FROM dbo.ComputationObject co JOIN dbo.Cases c ON c.Id=co.Parent_Id "
        "WHERE c.Parent_Id=({site_sub}) AND co.Discriminator='"
        + _DISC_CFD_OBJECT + "';",
        scope="site"),

    # Outputs 行覆盖不变量探针（2026-11-08 CFD UI 复盘 §4.2）：MUP 实体构造函数创建任一
    # CFD 容器时硬编码带 CFDOutputs/PostCFDOutputs 行，GUI 的 CFD 页面加载对
    # Outputs.ExecutionStatus 无 null 防护，缺行 = NRE = 列表全空（弹窗归因 UNKNOWN，
    # 见 2026-11-08 复审 §1.4）。写者= mup_cfd_import（同事务占位行，2026-11-08 起
    # 每个对象四行组）。
    # 计数语义（与既有「count>0=ready」映射相容的全有全无指示位）：
    #   count=1 → 站点有 CFD 对象，且每一个都满足不变量（恰 1 行 CFDOutputs + 1 行
    #              PostCFDOutputs）；
    #   count=0 → 站点无 CFD 对象，或有任一对象缺行/多行 → fail-closed。
    # 2026-11-19（顺序依赖波 T2）**删掉 ExecutionStatus=0 条件**：旧判据把
    # 「已真实算过的对象（=2 Executed）」当成违规，但已算站点是合法形态（DEMO 实测
    # 16 个 CFD 的 ExecutionStatus=2），接进链级写后探针会把「跑到已有产物的站」判失败。
    # 状态分布另由 `cfd_computed_objects` 单独报（信息性），两件事不混在一条判据里。
    "cfd_outputs_rows": _atomic(
        "CFD Outputs 行覆盖不变量（每对象恰 1 行 CFDOutputs + 1 行 PostCFDOutputs；全有全无）",
        "cfd",
        "SELECT COUNT(*) FROM (SELECT 1 AS invariant_ok WHERE EXISTS ("
        "SELECT 1 FROM dbo.ComputationObject co JOIN dbo.Cases c ON c.Id=co.Parent_Id "
        "WHERE c.Parent_Id=({site_sub}) AND co.Discriminator='" + _DISC_CFD_OBJECT + "') "
        "AND NOT EXISTS (SELECT 1 FROM dbo.ComputationObject co "
        "JOIN dbo.Cases c ON c.Id=co.Parent_Id JOIN dbo.CFD cf ON cf.Id=co.CFD_Id "
        "WHERE c.Parent_Id=({site_sub}) AND co.Discriminator='" + _DISC_CFD_OBJECT + "' "
        "AND ((SELECT COUNT(*) FROM dbo.CFDOutputs o WHERE o.CFD_Id=cf.Id)<>1 "
        "OR (SELECT COUNT(*) FROM dbo.PostCFDOutputs p WHERE p.CFD_Id=cf.Id)<>1))) t;",
        scope="site",
        boundary="写者= mup_cfd_import（创建期占位行与 CFD/ComputationObject 同事务；"
                 "创建期只写占位行，绝不写 Mesh/Duration 等计算结果）。count=1 表示"
                 "该站点全部 CFD 对象满足 Outputs 行覆盖不变量；count=0 = 无 CFD 对象"
                 "或存在缺行/多行的对象（fail-closed）。本判据**不含 ExecutionStatus**："
                 "状态分布另见 cfd_computed_objects（已算对象计数）。逐对象的精确写后"
                 "校验在 mup_cfd_import._verify（缺行/多行都会自动回滚）。"),

    # --- 2026-11-19 顺序依赖波：cfd 侧三条新只读探针 -----------------------------
    # cfd_computed_objects：**信息性**读数（恒 ready），把「本 Case 已算 CFD」这个形态
    # 显式暴露出来。它对应 MUP 侧 PrepareCFDBase 的条件 A 短路：已算过的站点再次发送
    # 会跳过高程作业（父作业号=-1），首次发送才会现场触发高程作业——而高程状态在库面
    # 没有可落库的列，所以只把「已算/未算」这一半做成读数，另一半进 boundary 说明。
    "cfd_computed_objects": _atomic(
        "本 Case 已算 CFD 对象数（CFDOutputs.ExecutionStatus=2）", "cfd",
        "SELECT COUNT(*) FROM dbo.ComputationObject co "
        "JOIN dbo.Cases c ON c.Id=co.Parent_Id JOIN dbo.CFD cf ON cf.Id=co.CFD_Id "
        "WHERE c.Parent_Id=({site_sub}) AND co.Discriminator='" + _DISC_CFD_OBJECT + "' "
        "AND EXISTS (SELECT 1 FROM dbo.CFDOutputs o WHERE o.CFD_Id=cf.Id "
        "AND o.ExecutionStatus=2);",
        scope="site", soft=True,
        check_counter=_always_ready_counter("cfd_computed_objects"),
        boundary="本 Case 已算 CFD 计数：>0 ⇒ 运行期发送将跳过高程（PrepareCFDBase 条件 A "
                 "短路，父作业号=-1，见 docs/04-调研与对标/业务流顺序依赖审计_20261119.md）；"
                 "0 ⇒ 首次发送会现场触发高程作业（高程状态库面不可观测）。"),

    # cfd_results_ready：综合写者门禁（9 族齐套）的**库面代理**。判据族取
    # mup_vault_names.CFD_RESULT_DISCRIMINATORS（唯一口径，不手抄第二套表）。
    # soft=True：它不是链级硬闸门（链只到数据层），但必须把「本步依赖链外运行期动作」
    # 这件事显式写出来（见 DECISIONS §二·1）。
    "cfd_results_ready": _atomic(
        "齐套 CFD 结果（9 族齐备的 CFD 对象数）", "cfd",
        "SELECT COUNT(*) FROM dbo.ComputationObject co "
        "JOIN dbo.Cases c ON c.Id=co.Parent_Id JOIN dbo.CFD cf ON cf.Id=co.CFD_Id "
        "WHERE c.Parent_Id=({site_sub}) AND co.Discriminator='" + _DISC_CFD_OBJECT + "' "
        "AND (SELECT COUNT(DISTINCT f.Discriminator) FROM dbo.CFDResultFiles crf "
        "JOIN dbo.Files f ON f.Id=crf.FileId WHERE crf.CFDId=cf.Id "
        "AND f.Discriminator IN (" + _CFD_RESULT_DISCRIMINATOR_LIST + "))="
        + str(_CFD_RESULT_FAMILY_COUNT) + ";",
        scope="site", soft=True,
        boundary="0 = 无齐套 CFD 结果；综合写者门禁据此 fail-closed（可 --allow-no-cfd-result "
                 "豁免，仅占位）。写者口径只看库行，与运行期 ExecutionStatus==2 / 磁盘文件"
                 "非等价（三口径，见台账 §3.2）。"),

    "synthesis_seed_rows": _atomic(
        "同 Case 既有综合卡（WRAAnalysis≥1，克隆源/编号基线）", "comprehensive",
        "SELECT COUNT(*) FROM dbo.WRAAnalysis w "
        "JOIN dbo.ComputationObject co ON co.Id=w.ComputationObject_Id "
        "JOIN dbo.Cases c ON c.Id=co.Parent_Id WHERE c.Parent_Id=({site_sub}) AND "
        "co.Discriminator='" + _DISC_WRA_OBJECT + "';",
        scope="site",
        # 断点 D1 半解：写者存在（--seed 表单直建），但它自己同样要吃本 case 既有综合的
        # ComputationId 键映射 ⇒ 零综合 case 依旧起不来，本项继续 fail-closed 的理由变了，
        # 不再是「数据层没有写者」而是「首张卡没有键源」。
        boundary="断点 D1 半解：写者= mup_synthesis_import --seed（表单直建首张综合卡，"
                 "2026-11-05 seed 报告），但 --seed 自身也要本 case 既有 ≥1 张综合供 "
                 "ComputationId 键映射（零综合 → PRECONDITION），故全新 case 的首张卡仍是"
                 "硬前置；克隆路径同理要吃 --clone-from 源。"),

    # --- 2026-11-19 顺序依赖波：综合侧两条「坏计数」探针 ----------------------------
    # 这两条的 SQL 数的是**不合判据的卡**（不是好卡），所以语义必须反转
    # （bad==0 → ready；bad>0 → missing），否则通用映射会把「查出 3 张坏卡」当 ready。
    # 两条都 soft=True：链级只到数据层，它们是「把运行期崩溃形态提前暴露」的读数，
    # 不拦链（真正的硬闸门仍在写者自己的 PRECONDITION 里）。

    # synthesis_cfd_links_rows：WRAAnalysis_CFDs 0 链接的综合卡数。运行期 Add 在
    # getMemoryEstimation 对空 AllCfds 求 Max() 会抛 InvalidOperationException ⇒ 发送必失败。
    "synthesis_cfd_links_rows": _atomic(
        "综合卡 CFD 链接（0 条 WRAAnalysis_CFDs 链接的卡数）", "comprehensive",
        "SELECT COUNT(*) FROM dbo.WRAAnalysis w "
        "JOIN dbo.ComputationObject co ON co.Id=w.ComputationObject_Id "
        "JOIN dbo.Cases c ON c.Id=co.Parent_Id WHERE c.Parent_Id=({site_sub}) "
        "AND NOT EXISTS (SELECT 1 FROM dbo.WRAAnalysis_CFDs l "
        "WHERE l.WRAAnalysis_Id=w.Id);",
        scope="site", soft=True, count_is_bad=True,
        check_counter=_bad_count_inverted("synthesis_cfd_links_rows"),
        boundary="N 张综合卡 0 条 CFD 链接 ⇒ 运行期 Add 在 getMemoryEstimation 对空 "
                 "AllCfds 求 Max() 抛 InvalidOperationException（发送必失败）。"),

    # synthesis_mapping_input_rows：要算绘图尾流（Wake_MappingComputation=1）但该卡的
    # 元素快照里没有绘图元素（Elements.Discriminator=MTDElementMapping）的卡数。
    # 这是**跨配置断点**：配置选择在 synthesis 行的 configuration 列，链不校验它。
    "synthesis_mapping_input_rows": _atomic(
        "要绘图尾流但元素集无绘图的综合卡（Wake_MappingComputation=1）", "comprehensive",
        "SELECT COUNT(*) FROM dbo.WRAAnalysis w "
        "JOIN dbo.ComputationObject co ON co.Id=w.ComputationObject_Id "
        "JOIN dbo.Cases c ON c.Id=co.Parent_Id WHERE c.Parent_Id=({site_sub}) "
        "AND EXISTS (SELECT 1 FROM dbo.WRAAnalysisParameters p "
        "WHERE p.WRAAnalysis_Id=w.Id AND p.Wake_MappingComputation=1) "
        "AND NOT EXISTS (SELECT 1 FROM dbo.WRAAnalysisElements e "
        "JOIN dbo.Elements el ON el.Id=e.Element_Id WHERE e.WRAAnalysis_Id=w.Id "
        "AND el.Discriminator='" + _DISC_MAPPING + "');",
        scope="site", soft=True, count_is_bad=True,
        check_counter=_bad_count_inverted("synthesis_mapping_input_rows"),
        boundary="要绘图尾流但综合元素集无绘图 ⇒ 绘图计算无输入（跨配置断点；配置选择在 "
                 "synthesis 行 configuration 列，链不校验）。"),

    # synthesis_mapping_type_rows（2026-11-24 W12）：有绘图元素、但该绘图元素行的
    # WindTurbineType_Id 为 NULL 的综合卡数——即「绘图默认机型缺失」。
    # 这也是**坏计数**探针（数的是不合判据的卡）：bad==0 → ready。
    # 软判据边界（写清，免得被当成更强的结论）：它**不回答**「绘图是否被综合使用」
    # 「是否多机型未匹配」「绘图元素是否重复」，只回答 NULL 机型这一件事。生产金样
    # 综合1/3 的 2/2 绘图元素均非空；seed 已改为自动/显式写独立快照（W11），克隆会
    # 原样复制源的 NULL。
    "synthesis_mapping_type_rows": _atomic(
        "有绘图元素但绘图默认机型为空的综合卡", "comprehensive",
        # 站内、按综合卡计数；Discriminator 用 _DISC_MAPPING 常量
        "SELECT COUNT(*) FROM dbo.WRAAnalysis w "
        "JOIN dbo.ComputationObject co ON co.Id=w.ComputationObject_Id "
        "JOIN dbo.Cases c ON c.Id=co.Parent_Id WHERE c.Parent_Id=({site_sub}) "
        "AND EXISTS (SELECT 1 FROM dbo.WRAAnalysisElements e "
        "JOIN dbo.Elements el ON el.Id=e.Element_Id "
        "WHERE e.WRAAnalysis_Id=w.Id AND el.Discriminator='" + _DISC_MAPPING + "' "
        "AND e.WindTurbineType_Id IS NULL);",
        scope="site", soft=True, count_is_bad=True,
        check_counter=_bad_count_inverted("synthesis_mapping_type_rows"),
        boundary="有绘图元素但 WindTurbineType_Id 为空：绘图默认机型缺失。生产金样 "
                 "综合1/3 的 2/2 个绘图元素均非空；seed 已改为自动/显式写独立快照，"
                 "克隆会原样复制源的 NULL。"),

    # element_pcm_rows：站点元素里 PCM（PersistentComputationModel）非空的 mast/turbine
    # 计数。它回答的是「PCM 写进去了没有」，**不回答**「键可读且唯一」——后者要
    # mup_pcm.read_key_map（依赖 MUP 程序集 + PowerShell），库面做不到。
    "element_pcm_rows": _atomic(
        "站点 PCM 键源（Elements.PersistentComputationModel 非空的 mast/turbine 数）",
        "element",
        "SELECT COUNT(*) FROM dbo.Elements e WHERE e.Parent_Id=({site_sub}) AND "
        "e.Discriminator IN ('" + _DISC_MAST + "','" + _DISC_TURBINE + "') AND "
        "e.PersistentComputationModel IS NOT NULL;",
        scope="site", soft=True,
        boundary="0 = 本站无 PCM；仅“零综合卡 case 的首张 seed 卡”需要 PCM 键源"
                 "（写者届时 PRECONDITION）。blob 非空只是代理，不回答键可读/唯一。"),

    # --- 综合作用域的两条写后探针（2026-11-10 限功率 / 大风场并进 Excel 编排器） -------
    # 这两个板块按**综合名**写库（CurtailmentConstraints / WRAAnalysisParameters 都挂在
    # WRAAnalysis 上，不挂站点），所以它们的判据不能用 scope="site"（多站点工作簿里
    # default_site=None 会把 site 作用域探针全打成 unknown，写后核验形同虚设），也不该
    # 用 scope="global"（那会把「任何综合有规则」当成「这一张综合有规则」）。改为
    # scope="params" + params_required=("analysis",)：由调用方给行上的综合名，SQL 用
    # {analysis} 占位（_literal 收口，非 ASCII 走 UTF-16LE hex，CP936 通道不可改写）。
    # 判别值取自写者自己的常量（mup_turbine_import.DISC_CURTAILMENT_CONSTRAINT /
    # mup_largepark_import.DISC_LARGEPARK_FILE）：本模块只读比对，不改写它们。
    "curtailment_constraint_rows": _atomic(
        "综合限功率规则且计算开关已启用", "turbine",
        # 0/1/2 指示位：同综合有规则且 Global_ComputeCurtailment=1 才为 1；
        # 规则>0 但开关=0 返回 2，由 _curtailment_enabled_status 报成明确的
        # missing（不静默按 ready 放行）；无规则仍返回 0，保持既有写入前语义。
        "SELECT ISNULL(MAX(state), 0) FROM (SELECT 1 AS state WHERE EXISTS ("
        "SELECT 1 FROM dbo.CurtailmentConstraints cc WHERE cc.Discriminator="
        "'MTDCurtailmentConstraint' AND cc.WRAAnalysis_Id IN ({analysis_sub})) "
        "AND EXISTS (SELECT 1 FROM dbo.WRAAnalysisParameters p WHERE "
        "p.Global_ComputeCurtailment=1 AND p.WRAAnalysis_Id IN ({analysis_sub})) "
        "UNION ALL SELECT 2 AS state WHERE EXISTS ("
        "SELECT 1 FROM dbo.CurtailmentConstraints cc WHERE cc.Discriminator="
        "'MTDCurtailmentConstraint' AND cc.WRAAnalysis_Id IN ({analysis_sub})) "
        "AND NOT EXISTS (SELECT 1 FROM dbo.WRAAnalysisParameters p WHERE "
        "p.Global_ComputeCurtailment=1 AND p.WRAAnalysis_Id IN ({analysis_sub}))) t;",
        scope="params", params_required=("analysis",),
        check_counter=_curtailment_enabled_status,
        boundary="写者= mup_turbine_import --curtailment-json（2026-11-10 由 excel 编排器"
                 "curtailment sheet 调用）：综合作用域三件事——CurtailmentConstraints"
                 "（含 Conditions 树）+ CurtailmentOperationModes + "
                 "WRAAnalysisElementsWT_CurtailmentConstraints 规则×风机元素关联；"
                 "综合参数 Global_ComputeCurtailment=1 才会在 GUI 显示规则。"),

    "largepark_parameters_rows": _atomic(
        "综合大风场开关（WRAAnalysisParameters.Wake_LargeParkComputation=1）", "comprehensive",
        "SELECT COUNT(*) FROM dbo.WRAAnalysisParameters p "
        "WHERE p.Wake_LargeParkComputation=1 AND p.WRAAnalysis_Id IN ({analysis_sub});",
        scope="params", params_required=("analysis",),
        boundary="写者= mup_largepark_import（2026-11-10 由 excel 编排器 large-park sheet "
                 "调用）：激活综合的 Wake_LargeParkComputation 并 upsert "
                 "WRAAnalysisLargeParkConfiguration 场区参数行。"),

    # 开关项硬判 + 激活后输入硬判（0=未激活、1=激活且输入齐、2=激活但输入不齐）：
    "largepark_inputs_rows": _atomic(
        "综合大风场激活输入（场区推力曲线 + 多边形文件）", "comprehensive",
        "SELECT CASE "
        " WHEN NOT EXISTS (SELECT 1 FROM dbo.WRAAnalysisParameters p "
        "   WHERE p.Wake_LargeParkComputation=1 "
        "   AND p.WRAAnalysis_Id IN ({analysis_sub})) THEN 0 "
        " WHEN EXISTS (SELECT 1 FROM dbo.WRAAnalysisLargeParkConfiguration lp "
        "   WHERE lp.WRAAnalysis_Id IN ({analysis_sub}) "
        "   AND lp.LargeParkThrustCurve_Id IS NOT NULL) "
        "  AND EXISTS (SELECT 1 FROM dbo.Files f "
        "   JOIN dbo.WRAAnalysisLargeParkConfiguration lp "
        "   ON lp.Id=f.LargeParkFile_Id "
        "   WHERE f.Discriminator='MTDWRAAnalysisLargeParkFile' "
        "   AND lp.WRAAnalysis_Id IN ({analysis_sub})) THEN 1 "
        " ELSE 2 END;",
        scope="params", params_required=("analysis",),
        check_counter=_largepark_inputs_status,
        boundary="写者= mup_largepark_import：激活综合的 Wake_LargeParkComputation "
                 "并 upsert WRAAnalysisLargeParkConfiguration（含 LargeParkThrustCurve_Id）"
                 "与多边形 Files 行（激活后必需：MUP 的 ReadLargeParkFile 对 null 会抛异常）。"),

    # 文件面探针（2026-11-08 export_result 接入）：离线导出产物落在输出目录、不落库，
    # DB 计数探不到，所以这是注册表里第一条 kind="files" 的探针。命名与解析唯一口径是
    # mup_offline_export.build_output_names（不新造第二套）；sha256 自洽 = manifest 里
    # 每个产物条目重算摘要后逐字节比对。params 由调用方给（excel 编排层在导出步的
    # 写后核验处有行级 output_dir/name/synthesis；预检等无参场景一律 unknown 不拦）。
    "export_result_outputs": _atomic(
        "离线导出所选产物+manifest（文件面存在且 sha256 自洽）", "export_result",
        None, scope="global", kind="files", check=_check_export_result_outputs,
        boundary="写者= mup_offline_export.export_case（经 mup_excel_build export_result 步"
                 "调用，2026-11-08 接入）：按 export-result 的 products 选出的产物"
                 "（综合总表/IEC/风频/湍流/发电量矩阵）+ _offline_manifest.json，"
                 "命名取 build_output_names 单一口径；"
                 "只读 Vault 与 LocalDB，不写库，故无 rollback.sql、回滚=删输出文件。"),
}

# 复合探针：每一项都跑并逐条上报（一次报清「缺哪个板块的哪个 DB 对象」，不是首个即停）。
COMPOSITE_PROBES = {
    # project 板块的 outputProbe（P3-3 裁定）：工程容器行 + 站点/工况行同属「创建一个
    # 新建模」板块留在库里的对象；二者分别由 mup_project_import / mup_site_import 产出。
    "project_output_rows": ["project_rows", "site_case_rows"],
    "cfd_preconditions": ["terrain_mounted", "mapping_element_rows",
                          "element_point_rows", "weather_sector_linkage_rows"],
    "synthesis_preconditions": ["configuration_elements_rows",
                                "synthesis_seed_rows", "cfd_object_rows",
                                # 2026-11-19（顺序依赖波 T3）：综合步的链外前置两项，
                                # 两者都是 soft（不阻断）：「库内 CFD 结果是否 9 族齐套」
                                # 与「本站有没有 PCM 键源」。它们的作用是把「本步依赖链外
                                # 运行期动作 / 零综合 seed 的键源」写清楚，不是链级闸门。
                                "cfd_results_ready", "element_pcm_rows"],
    # cfd 步的写后复合探针（2026-11-19 T2）：对象行 + Outputs 行覆盖不变量 +
    # 已算对象读数。cfd_outputs_rows 此前是「已注册但未接线」的死探针。
    "cfd_outputs": ["cfd_object_rows", "cfd_outputs_rows", "cfd_computed_objects"],
    # 综合步的写后复合探针（2026-11-19 T3）：既有综合卡 + CFD 链接行 + 绘图输入齐备性；
    # 2026-11-24（W12）追加 synthesis_mapping_type_rows：绘图有元素但默认机型 NULL 的卡数。
    "synthesis_outputs": ["synthesis_seed_rows", "synthesis_cfd_links_rows",
                          "synthesis_mapping_input_rows",
                          "synthesis_mapping_type_rows"],
    # 大风场的开关项硬判 + 激活后输入硬判（用复合探针逐项报，不是首个即停）：
    "largepark_wake_rows": ["largepark_parameters_rows", "largepark_inputs_rows"],
}


def probe_spec(name):
    """探针名 → 定义 dict；未知名字返回 None（调用方按 unknown 处理，不猜）。"""
    return PROBES.get(str(name or "none"))


def _literal(value):
    """SQL 字符串字面量收口：纯 ASCII 产出 `N'…'`（NVARCHAR 字面量）；**非 ASCII 走
    `CONVERT(nvarchar(max), 0x<UTF-16LE hex>)`**（mup_site_import._sql_text 同款收口）。

    ASCII 为什么带 N 前缀（2026-11-06 复核 P3-1 的上游修法）：读通道是 sqlcmd，批处理到
    服务端已是 UTF-16，**无 N 前缀的字面量在编译期就被定成 varchar**、按数据库排序规则的
    代码页（本机 MUPLocalDb = SQL_Latin1_General_CP1_CI_AS ⇒ 1252）转码，非 ASCII 字符
    直接塌成 `?`。带 N 前缀后字面量是 nvarchar，与 dbo.Sites.Name（nvarchar）同型比较，
    转码这一步不再存在。纯 ASCII 名（DEMO/test）加 N 前后命中同一行，行为不变——形状
    零变化，既有探针测试不回归。

    非 ASCII 为什么还得绕开 N'…' 直写（2026-11-06 批次A R1）：N 前缀只保住「服务端编译期
    不转码」，保不住「sqlcmd 进程侧的批次解码」——脚本按 UTF-8 字节喂 sqlcmd stdin，sqlcmd
    在这个通道上按**控制台代码页**（中文 Windows = CP936/GBK）解释批次文本（`-f 65001`
    只保住输出侧，见 mup_site_import._sql_text 的实测记录）。于是 `N'中文站'` 还没到服务端
    就被按 GBK 重解码成别的字（某些字甚至把收尾 `'` 吞成双字节尾字节，直接 Unclosed
    quotation mark），中文名探针计数恒 0，预检把「对象在」报成「缺对象」。hex 形式是
    纯 ASCII，与代码页无关；服务端把二进制按字节拷进 nvarchar，不经过任何转码。
    `_literal` 是所有探针 SQL（含 _SITE_ID_SUBQUERY 内联的 {site}）的收口，改这里即
    全局覆盖。excel 编排层的 `mup_excel_build._n_prefix_literals()` 通道级正则兜底对本
    函数输出从此是纯 no-op（探针 SQL 不再含非 ASCII 引号文本），退役与否归口仍不在本模块。
    """
    text = str(value if value is not None else "")
    if all(ord(ch) < 128 for ch in text):
        return "N'" + text.replace("'", "''") + "'"
    return "CONVERT(nvarchar(max), 0x%s)" % text.encode("utf-16-le").hex().upper()


def resolve_site_id(query_rows, db, site_name):
    """站点名 → Sites.Id；查不到返回 None（调用方给 unknown，不当成「对象不存在」）。"""
    if not str(site_name or "").strip():
        return None
    sql = "SELECT TOP 1 Id FROM dbo.Sites WHERE Name={site};".format(
        site=_literal(site_name))
    rows = query_rows(db, sql)
    if rows and rows[0] and str(rows[0][0] or "").strip():
        return str(rows[0][0]).strip()
    return None


def _render_sql(spec, site_name, params=None):
    """把探针 SQL 的占位符展开成只读 SQL。

    `{site_sub}` → 站点 Id 子查询，`{site}` → 转义后的站点名字面量，`{<param>}` →
    调用方 params 里同名值的字面量（**只展开探针自己声明的 params_required**，不拿
    params 里的任意键去猜 SQL 形状）。占位符在这里统一展开，
    不在表定义里展开：`"a" + X + "b".format(...)` 的 `.format` 只绑到最后一段字面量，
    表定义里写 `.format` 会静默漏掉前半段的占位符（本机实扫踩到，SQL 原样带着 `{site_sub}`
    发给 sqlcmd）。表定义保持纯字符串拼接 + 本函数展开，才不会再被优先级咬到。
    """
    sql = spec.get("sql")
    if sql is None:
        return None
    sql = sql.replace("{site_sub}", _SITE_ID_SUBQUERY)
    # 必须在 params 循环**之前**展开：{analysis_sub} 里本身就带 {analysis}（三处），
    # 先填 params 会把子查询里的占位符留在原地。
    sql = sql.replace("{analysis_sub}", _ANALYSIS_ID_SUBQUERY)
    for key in spec.get("params_required") or ():
        placeholder = "{" + key + "}"
        if placeholder in sql:
            sql = sql.replace(placeholder, _literal((params or {}).get(key)))
    return sql.replace("{site}", _literal(site_name))


def _result(probe, spec, status, count=None, boundary="", sql=None):
    return {"probe": probe, "label": (spec or {}).get("label", probe),
            "owner": (spec or {}).get("owner"), "gui_only": bool((spec or {}).get("gui_only")),
            "soft": bool((spec or {}).get("soft")),
            # 「坏计数」标记：SQL 数的是不合判据的对象，报文措辞要跟着换
            # （见 _message）。
            "count_is_bad": bool((spec or {}).get("count_is_bad")),
            "status": status, "count": count, "boundary": boundary, "sql": sql}


def run_probe(query_rows, db, name, site_name=None, params=None,
              skip_soft=False):
    """跑一条探针（复合探针则逐项全跑）→ [result dict, ...]。

    status 语义：ready=对象在；missing=查到了且计数为 0（可断言的缺块）；
    unknown=判不了（DB 不可达、站点未解析、探针名不认识、返回值不是计数）。

    `params`（2026-11-08）：文件面探针（kind="files"）的行级判据输入（如导出步的
    output_dir/name/synthesis）；2026-11-10 起 DB 探针也能声明 params_required
    （如综合作用域探针的 analysis）。不给或缺参时一律 unknown——预检在无行级上下文的
    场景调它，绝不能因缺参把「判不了」升级成「缺对象」。

    `skip_soft`（2026-12-01）：只跑硬判据成员。软判据（spec.soft）在任何情况下
    只会落 advisory、从不改变 blocking；链内每次步前预检重跑它们，慢库上纯增延迟
    （内网实测 element_pcm_rows >20s）。链级全链预检仍会跑并报一次。
    """
    wanted = str(name or "none")
    members = COMPOSITE_PROBES.get(wanted) or [wanted]
    out = []
    for member in members:
        spec = probe_spec(member)
        if spec is None:
            out.append(_result(member, None, STATUS_UNKNOWN,
                               boundary="manifest 声明了未知探针名 {}".format(member)))
            continue
        if skip_soft and spec.get("soft"):
            continue
        if spec.get("kind") == "files":
            check = spec.get("check")
            if not callable(check):
                out.append(_result(member, spec, STATUS_UNKNOWN,
                                   boundary="文件探针 {} 没有可调用的 check".format(member)))
                continue
            try:
                status, count, boundary = check(params)
            except Exception as exc:  # noqa: BLE001 — 文件探针异常按 unknown，不伪装成缺块
                out.append(_result(member, spec, STATUS_UNKNOWN,
                                   boundary="文件探针失败：{}".format(exc)))
                continue
            if status not in (STATUS_READY, STATUS_MISSING, STATUS_UNKNOWN):
                out.append(_result(member, spec, STATUS_UNKNOWN,
                                   boundary="文件探针返回了未知状态 {!r}".format(status)))
                continue
            out.append(_result(member, spec, status, count=count, boundary=boundary or ""))
            continue
        if spec["scope"] == "none":
            out.append(_result(member, spec, STATUS_READY))
            continue
        required = spec.get("params_required") or ()
        if required:
            given = params if isinstance(params, dict) else {}
            missing = [key for key in required
                       if not str(given.get(key) or "").strip()]
            if missing:
                out.append(_result(member, spec, STATUS_UNKNOWN,
                                   boundary="探针 {} 缺行级 params（{}）：无法定位作用域"
                                            .format(member, "/".join(missing))))
                continue
        if spec["scope"] == "site" and not str(site_name or "").strip():
            out.append(_result(member, spec, STATUS_UNKNOWN,
                               boundary="未解析站点名，预检无法判定"))
            continue
        sql = _render_sql(spec, site_name, params)
        try:
            rows = query_rows(db, sql)
        except Exception as exc:  # noqa: BLE001 - 只读探针失败不得伪装成「缺对象」
            out.append(_result(member, spec, STATUS_UNKNOWN,
                               boundary="只读探针失败：{}".format(exc), sql=sql))
            continue
        count = None
        if rows and rows[0]:
            try:
                count = int(str(rows[0][0]).strip())
            except (TypeError, ValueError):
                count = None
        if count is None:
            out.append(_result(member, spec, STATUS_UNKNOWN,
                               boundary="探针返回值不是计数（SQL 形状或读通道异常）", sql=sql))
            continue
        check_counter = spec.get("check_counter")
        if callable(check_counter):
            out.append(check_counter(count, spec, sql))
            continue
        status = STATUS_READY if count > 0 else STATUS_MISSING
        out.append(_result(member, spec, status, count=count,
                           boundary=spec.get("boundary") or "", sql=sql))
    return out


def _section_spec(manifest, key):
    spec = ((manifest or {}).get("sections") or {}).get(str(key or ""))
    return spec if isinstance(spec, dict) else {}


def _title(titles, key):
    return (titles or {}).get(key) or key


def _message(res, prefix):
    text = "{}：{}（探针 {}）".format(prefix, res["label"], res["probe"])
    if res["status"] == STATUS_MISSING:
        if res.get("count_is_bad"):
            # 坏计数探针：缺的不是「对象」，是「对象不合判据」——写成「查不到」会
            # 把方向说反（现场会照着去找一个其实在库里的对象）。
            text += " 存在 {} 个不合判据的对象".format(res.get("count"))
        else:
            text += " 在库中查不到"
    elif res["status"] == STATUS_UNKNOWN:
        return text + " 无法判定（{}）".format(res["boundary"] or "只读探针返回 unknown")
    if res.get("boundary"):
        text += "。已知边界：{}".format(res["boundary"])
    return text


def _iter_preflight_checks(manifest, keys, site_name, titles, order):
    """按既有预检顺序产出「契约错误」或「需要跑探针」的检查项。

    这里只描述要问什么，不执行探针。顺序路径与批量路径共用同一份计划，避免
    dependsOn / readyProbe 的先后、未知前置板块的短路规则出现两套。
    """
    sections = (manifest or {}).get("sections") or {}
    outside_queue = len(keys) + 1
    order_of = dict(order)
    for index, key in enumerate(keys):
        spec = _section_spec(manifest, key)
        title = _title(titles, key)

        for dep in [str(item) for item in (spec.get("dependsOn") or [])]:
            if dep not in sections:
                yield {"section": key, "kind": "dependsOn", "probe": None,
                       "message": "板块「{}」声明未知前置板块「{}」："
                                  "chain_manifest 需修正".format(title, dep)}
                continue
            if order_of.get(dep, outside_queue) < index:
                continue  # 本队列会更早跑它：既有退出码/报告闸门负责，预检不重复拦
            dep_output = str(_section_spec(manifest, dep).get("outputProbe") or "none")
            yield {"section": key, "index": index, "order": order_of,
                   "outside_queue": outside_queue, "kind": "dependsOn",
                   "probe_name": dep_output, "site_name": site_name, "params": None,
                   "prefix": "板块「{}」依赖板块「{}」的库对象".format(
                       title, _title(titles, dep))}

        yield {"section": key, "index": index, "order": order_of,
               "outside_queue": outside_queue, "kind": "readyProbe",
               "probe_name": str(spec.get("readyProbe") or "none"),
               "site_name": site_name, "params": None,
               "prefix": "板块「{}」的输入前置".format(title)}


def _consume_preflight_result(check, res, titles, blocking, advisories):
    """把一条探针结果按既有 blocking/advisory/降级规则归桶。"""
    if res["status"] == STATUS_READY:
        return
    if check["kind"] == "dependsOn":
        hard = res["status"] == STATUS_MISSING and not res["soft"]
        bucket = blocking if hard else advisories
        bucket.append({"section": check["section"], "kind": check["kind"],
                       "probe": res["probe"],
                       "message": _message(res, check["prefix"])})
        return

    prefix = check["prefix"]
    if res["status"] != STATUS_MISSING:
        advisories.append({"section": check["section"], "kind": check["kind"],
                           "probe": res["probe"], "message": _message(res, prefix)})
        return
    message = _message(res, prefix)
    if res["soft"]:
        advisories.append({"section": check["section"], "kind": check["kind"],
                           "probe": res["probe"],
                           "message": message + "（软判据：不拦，仅提示）"})
        return
    owner = res.get("owner")
    if owner is not None and not res["gui_only"] \
            and check["order"].get(owner, check["outside_queue"]) < check["index"]:
        advisories.append({"section": check["section"], "kind": check["kind"],
                           "probe": res["probe"],
                           "message": message
                           + "（本队列更早的板块「{}」应当产它）".format(_title(titles, owner))})
        return
    if res["gui_only"]:
        message = message + (
            "" if res.get("boundary") else "。已知边界：该项数据层无写者，只有 GUI 流程会产")
    blocking.append({"section": check["section"], "kind": check["kind"],
                     "probe": res["probe"],
                     "message": message + "（fail-closed：拒绝起跑，不假装可自动化）"})


def preflight_sections(manifest, keys, db, site_name, query_rows, titles=None,
                       query_many=None, skip_soft=False):
    """按 manifest 逐板块预检，一次性汇总所有缺块（不是首个即停）。

    返回 (blocking, advisories)，两项都是 `[{section, kind, probe, message}]`：
      · blocking  → 调用方必须拒绝起跑（fail-closed）；
      · advisories→ 只提示：unknown（判不了）、soft 判据、或生产者会在本队列更早跑。

    同一个 `(板块, 探针)` 只报一条：`dependsOn` 与 `readyProbe` 会问到同一个对象
    （`cfd.dependsOn` 含 terrain，`cfd.readyProbe=cfd_preconditions` 也含 terrain_mounted；
    element_point_rows 同理），两条路径各报一条等于把同一缺块数两遍——「共 N 项阻断」
    翻倍，用户清单也要读两遍。去重规则：blocking 压过 advisory；同为 blocking 时保留
    后一条（readyProbe 是本板块自己的输入前置，报文带 fail-closed 补救指引，比
    「依赖某板块的产物」更可执行），位置不动。

    `db` 可为 None：交由 query_rows 自己决定（生产通道 = mup_context_db.DEFAULT_DB_NAME）。
    `query_many` 是可选批量读通道：给出时先把本次全部探针目标交给
    `run_probes_batched` 一次执行，再走同一套分类/去重；缺省时逐条调用
    `run_probe`，行为与加入批量通道前完全一致。
    降级规则有边界，不能被「更早跑」一条通吃：
      · `soft`（断点 D4 那类同名纽带）缺了不拦——它不是接口自己的硬闸门；
      · `gui_only`（数据层真没有写者的缺口）**永不**按「本队列更早的板块应当产它」降级：
        那是假承诺，只能报清边界后 fail-closed。断点 D1/D2 的三个探针（terrain_mounted、
        roughness_mounted、synthesis_seed_rows）曾挂这个标记，三写者落地后已撤
        （mup_terrain_import --mount-stream/--mount-site、mup_roughness_import、
        mup_synthesis_import --seed）：写者存在，缺块就按正常的「更早生产者」信任降级。
        synthesis_seed_rows 撤标记后仍落 blocking，但理由换成「首张综合卡没有键源」，
        不再是「数据层没有写者」（owner=comprehensive 不可能排在自身更早，见 boundary）。
      · 其余缺块若生产者在队列更早位置 → 只提示（既有退出码/报告闸门还会再兜一次）。
    """
    keys = [str(key) for key in (keys or [])]
    order = {}
    for index, key in enumerate(keys):
        order.setdefault(key, index)
    blocking, advisories = [], []

    checks = _iter_preflight_checks(manifest, keys, site_name, titles, order)
    if query_many is None:
        for check in checks:
            if "probe_name" not in check:
                blocking.append(check)
                continue
            for res in run_probe(query_rows, db, check["probe_name"],
                                 check["site_name"], check["params"],
                                 skip_soft=skip_soft):
                _consume_preflight_result(
                    check, res, titles, blocking, advisories)
    else:
        planned = list(checks)
        targets = [(check["probe_name"], check["site_name"], check["params"])
                   for check in planned if "probe_name" in check]
        groups = iter(run_probes_batched(query_rows, query_many, db, targets,
                                         skip_soft=skip_soft))
        for check in planned:
            if "probe_name" not in check:
                blocking.append(check)
                continue
            for res in next(groups):
                _consume_preflight_result(
                    check, res, titles, blocking, advisories)
    return _dedupe_gaps(blocking), _drop_shadowed(_dedupe_gaps(advisories), blocking)


def _dedupe_gaps(items):
    """同一个 `(板块, 探针)` 只留一条：后到者覆盖先到者，位置取首次出现。

    `probe is None` 的项（「声明了未知前置板块」这类契约错误）不参与去重——同一板块
    可能一次报出多个坏前置名，压成一条会把清单读短。
    """
    positions: dict[tuple, int] = {}
    out = []
    for item in items:
        probe = item.get("probe")
        if probe is None:
            out.append(item)
            continue
        key = (item.get("section"), probe)
        if key in positions:
            out[positions[key]] = item
            continue
        positions[key] = len(out)
        out.append(item)
    return out


def _drop_shadowed(advisories, blocking):
    """已经进了 blocking 的 `(板块, 探针)` 不再重复出现在提示里（同一缺块两种口气）。"""
    blocked = {(item.get("section"), item.get("probe"))
               for item in blocking if item.get("probe") is not None}
    return [item for item in advisories
            if (item.get("section"), item.get("probe")) not in blocked]


def default_query_rows(db, sql):
    """生产读通道：mup_context_db 的只读 sqlcmd 封装（与离线导出同一口径）。

    失败一律抛出，不返回空表 —— 空表在预检里是「查到了，但没有」，语义完全不同。
    """
    import mup_context_db

    return mup_context_db._query(sql, database=db or mup_context_db.DEFAULT_DB_NAME)


def default_query_many(db, statements):
    """生产批量读通道：mup_context_db 的 `_query_many`（与 default_query_rows 同 owner）。

    一次 sqlcmd 执行多条只读语句；任一条失败整批抛出，由调用方回退逐条。
    """
    import mup_context_db

    return mup_context_db._query_many(
        statements, database=db or mup_context_db.DEFAULT_DB_NAME)


def run_probes_batched(query_rows, query_many, db, targets, skip_soft=False):
    """批量跑多条写后探针，返回与 targets 一一对应的结果列表。

    `targets` 是 `[(探针名, 站点, params), ...]`（调用方已按站点/综合展开）。

    实现是**两次遍历**：

    1. 第一遍用一个只登记 SQL、不连库的读通道跑同样的 `run_probe`——成员展开、
       缺参/缺站点、文件探针、check_counter 全部走原逻辑，得到本次需要执行的
       SQL 清单（同时自然去重）；
    2. 用 `query_many` 一次执行全部 SQL，再用「SQL → 行表」的读通道第二次跑同样
       的 `run_probe`，状态判定与逐条路径逐字相同（不存在第二套探针语义）。

    批量执行失败（`query_many` 抛异常）或某条 SQL 没被登记时，回退到逐条
    `query_rows`——行为与未加批量前完全一致，只是慢。失败绝不伪装成空结果：
    探针里空结果等于「对象不存在」。
    """
    targets = [(str(name or "none"), site, params) for name, site, params in targets]
    recorded: list[str] = []

    def record(_db, sql):
        recorded.append(sql)
        return [["0"]]

    for name, site, params in targets:
        run_probe(record, db, name, site, params, skip_soft=skip_soft)
    if not recorded:
        return [run_probe(query_rows, db, name, site, params, skip_soft=skip_soft)
                for name, site, params in targets]
    unique = list(dict.fromkeys(recorded))
    try:
        rows_by_sql = dict(zip(unique, query_many(db, unique)))
    except Exception:  # noqa: BLE001 — 批量通道失败回退逐条，不改变探针语义
        return [run_probe(query_rows, db, name, site, params, skip_soft=skip_soft)
                for name, site, params in targets]

    def lookup(_db, sql):
        if sql in rows_by_sql:
            return rows_by_sql[sql]
        return query_rows(_db, sql)

    return [run_probe(lookup, db, name, site, params, skip_soft=skip_soft)
            for name, site, params in targets]


def run_preflight(manifest, keys, db=None, site_name=None, query_rows=None, titles=None,
                  query_many=None):
    """WT_Launcher 用的薄封装：逐板块预检（站点解析失败自然落到 unknown 分支）。"""
    rows = query_rows or default_query_rows
    return preflight_sections(manifest, keys, db, site_name, rows, titles=titles,
                              query_many=query_many)
