# encoding: utf-8
"""「综合」(WRA Analysis / Synthesis) 对象数据层落库（模式 B，对标 mup_terrain_import）：
在既有 CFD 结果之上，于副本库按金样同构写一个"综合"对象（只建对象/引用，不触发计算）。

职责
----
  站点/工况选择 + 参考综合（克隆源） + 表单参数（综合6 字段）
      -> 校验既有链路（Case → DASCFDObject×N → dbo.CFD 方向/稳定度）
      -> 按金样同构事务落库（ComputationObject → WRAAnalysis 家族）：共 19 张表
         = 必写 10 张 + 机型快照子树 5 张（源/配置有机型才写）+ 条件写 4 张
         （表清单见下方「落库表清单」，2026-11-18 用 AST 枚举复核）
      -> 写后校验（行数 + 键等值 + 参数逐列）+ rollback.sql

落库表清单（2026-11-18 按 `_insert()` / `_copy_wt_row()` / `_copy_curves()` /
`_weighting_zone_statements()` / `_ignore_dir_statements()` 实际调用点枚举；
clone 路径与 seed 路径**同构**，19 张一致）：
  必写 10 张（计划恒发 INSERT）
    · ComputationObject（容器）
    · WRAAnalysis（主行）
    · WRAAnalysisClimatologyConfiguration（气象配置行）
    · WRAAnalysis_ClimatologyConfiguration（气象链接行）
    · WRAAnalysisParameters（参数行，69 列）
    · WROutputs（状态输出行）
    · WRAAnalysisElements（元素快照行）
    · WRAAnalysisComputationPointConfidenceMethod（计算点/信任系数行）
    · WRAAnalysis_CFDs（CFD 链接行）
    · WRAAnalysisLargeParkConfiguration（大型风电场配置行）
  机型快照子树 5 张（源综合/配置里有机型才写；--seed 按机型各一套）
    · WRAWTType
    · WTTypeCertification
    · WTTypeDesign
    · WTTypeCurveCollection
    · WTTypeCurve
  条件写 4 张
    · WRAAnalysis_TemporalClimatology（时序开关=1 且指定了时序塔才写）
    · WRAAnalysis_ExtremeWindIgnoredDirections（有忽略方向行才写；0 行合法）
    · WRAAnalysisWeightingZone（--weighting-zone-* 才写）
    · WRAAnalysisWeightingZoneClimatologyWeight（--weighting-zone-* 才写）
  口径说明：旧文案「9~10 张」是「WRAAnalysis 家族核心表」口径，不是实际
  INSERT 目标表口径；交接/审查请以上面这份枚举为准（F1 声明面，2026-11-18）。

金样与证据锚点（H:\\Rea\\rea-main\\99_synthesis\\2026-11-04-synthesis-datalayer-zcode.md，
全部为观测；P3-J：本仓 E:\\My_RF_Project\\MUP_recon\\99_synthesis\\ 下没有这份，引用改绑实存位置）
----
  · 金样：副本库 MUPLocalDb_site_verify DEMO 站 Case 'WT' (ea368c7f-9810-487d-be4c-
    bbcc9339c83e) 的综合1~5（综合5 为 2026-11-02 真实 GUI 新建/保存产物，S6 报告）。
  · 表单字段 → 落表（综合6 表单，用户 2026-11-04 提供口径）：
      描述                -> WRAAnalysis.Description（金样全 NULL，可空）
      名称                -> WRAAnalysis.Name（GUI 自增 = 综合{max(SynthesisNumber)+1}）
      风机配置选取         -> 元素快照 WRAAnalysisElements（"默认配置" = dbo.Configurations
                             的 CaseElementConfiguration 行；已实证其元素集 ≡ 综合1 快照）
      对所有风机点计算风廓线 -> WRAAnalysisParameters.Global_ComputeWindSpeedProfiles
                             （VertProfiles 是工况级定义表、无分析外键，不随勾选写行）
      计算限功率          -> WRAAnalysisParameters.Global_ComputeCurtailment
                             （本接口只写该标志位；WRAAnalysisElementsWT_CurtailmentConstraints
                             约束行是 GUI 勾选路径的产物，本接口从不写——副本库实测该表 0 行，
                             侧审 S-P3-2 修正此处文档漂移。克隆路径同样只继承开关、不克隆
                             源规则行（规则行 = dbo.CurtailmentConstraints +
                             dbo.WRAAnalysisElementsWT_CurtailmentConstraints，唯一写者是
                             mup_turbine_import --curtailment-json）；开关=1 时 build_plan
                             会追加一条前置提示 warning，见 `_curtailment_precondition_note`）
      参考点/气象参考      -> WRAAnalysisClimatologyConfiguration(Element_Id, Climatology_Id,
                             SelectedHeight, UseTurbulence) + WRAAnalysis.ReferenceClimatology_Id
                             指向该行；多塔从属行同表追加（金样单塔）
  · 多测风塔克隆（P1-3 克隆侧，2026-11-12）：克隆源有 N 行
    WRAAnalysis_ClimatologyConfiguration 时逐行克隆（各新 Id、各写一行链接），
    WRAAnalysis.ReferenceClimatology_Id 映射到**源实际引用的那一行**的新 Id；
    源引用不在链接行集合内（0 行或多行命中）、链接行重复、源行 Climatology_Id 为 NULL
    即 fail-closed。`--use-turbulence` / `--height` 属于「参考点/气象参考」表单区，
    只作用于参考行；从属塔行原样继承各自源值。写后校验按「新 Id ↔ 源 Id」成对比五列。
  · temporal 链接行（P2-1 收口，2026-11-12）：参与时序合成的塔由**源对象的显式选择**
    决定（用户口径：计算时序时人为指定参考塔），克隆路径逐行克隆源的
    WRAAnalysis_TemporalClimatology，条数与源一致（1 塔 1 条、多塔按源实际选择），
    不从塔数推断；源 flag=1 却 0 条、引用越界、重复行都 fail-closed。
    显式 --no-compute-temporal 仍是最强覆盖（不读不写链接行）。
    取证边界（36 库只读）：开关=1 的 70/70 个综合恰 1 条链接且指向参考配置，
    开关=0 的 123/123 个 0 条；**没有**多链接/非参考塔/「=1 却 0 条」样本，
    所以「temporal ≠ 参考塔」的多塔语义仍未验证（§2.2.1）。
  · 多塔 seed（P1-3 seed 侧，2026-11-12）：`--element-climatology` 指定每塔气象
    （参考塔可省略、沿用 --reference-climatology）、`--element-height` 指定高度
    （气象恰 1 个高度才可省）、`--element-use-turbulence` 按塔显式覆盖（对参考塔
    同样生效，优先于只作参考行兜底的 --use-turbulence；未给时按该气象
    该高度是否导入 TI/TISD 判定 —— 这是**启发式默认**，真库有 16/193 条
    「=0 且有 TI/TISD」的反例，不复刻 GUI 语义）、`--temporal-element` 指定参与
    时序合成的塔（单塔缺省=参考塔，多塔必填）。配置多塔却没有
    --element-climatology 即 fail-closed，不回落单塔。每塔 1 行配置 + 1 行链接，
    回滚按 Id 列表全删。
      空气密度/海拔       -> WRAAnalysisParameters.Climatology_ReferenceAirDensity /
                             Climatology_ReferenceAirDensityAltitude
      分离区输出          -> WRAAnalysisParameters.Global_SectorStep（22.5）
      时间序列综合        -> WRAAnalysisParameters.Global_ComputeTemporalSynthesis
                             （勾选才加 WRAAnalysis_TemporalClimatology 链接行）
  · 表单字段三态（P0-2，2026-11-12）：`use_turbulence` / `compute_profiles` /
    `compute_wake` / `compute_curtailment` / `compute_temporal` / `density` /
    `altitude` / `sector_step` 八个字段在 `SynthesisSpec` 上保留 `Optional[...]`，
    不再被 `bool()` / `float()` 折叠成常量：
        None        = 未指定 -> 克隆路径继承克隆源行原值；seed 路径用表单默认
                      （0 / DEFAULT_DENSITY / DEFAULT_ALTITUDE / DEFAULT_SECTOR_STEP）。
        显式值       = 覆盖，写进 `params_overrides` / `cc_overrides`。
    历史缺陷：过去未传也会写成常量 0 / 1.225 / 0 / 22.5，把克隆源本来开着的开关关掉。
    `compute_temporal` 未指定时按**克隆源的有效值**决定是否写 TemporalClimatology 链接行，
    不能只看 `spec.compute_temporal`（None 不是 False）。`plan.spec` 与写后校验一律用
    **有效值**（克隆后从实际 params 行回读），不把 None 当 False。
    三态接线（2026-11-28 复核）：`mup_excel_build` 的 `TRISTATE_BOOL_COLUMNS` +
    `_flag_tristate` 已把 True/False/None 分别落成 `--x` / `--no-x` / 不传，
    Excel 工作簿与 CLI/数据层三态一致；此前「只在 true 时传」的描述已过时。
      CFD结果选取         -> WRAAnalysis_CFDs（WRAAnalysis ↔ ComputationObject.DASCFDObject；
                             dbo.CFD.Direction=扇区度数/Stability=热稳定度）
      计算尾流效应        -> WRAAnalysisParameters.Global_ComputeWake（Wake_* 参数行随行保留）
  · 高级参数白名单覆盖通道（--param COL=VALUE）：
      支持显式白名单数值/bit参数覆盖（例如 Wake_AlphaMax、Wake_PointsComputation、ExtremeWind_Reference 等 25 项）。
      高级参数由用户负责语义，写者只做类型/白名单/重复校验，不宣传为已验证的 GUI 等价能力。
      禁止覆盖已有专用 flag 的列、PARAM_PINS 列或非白名单列；格式与类型错误 fail-closed (ImportCode.INPUT)。
  · ComputationId 语义：MTDElementComputationPoint 计算点 int 键（MTDWRAAnalysisModel
    SetElement(element, computationId)/GetElementComputationPoint CIL）；风机 11 点
    （轮毂+VertProfiles 20..200@20 十档）、塔 1 点；同一物理元素跨综合复用同一 ComputationId
    （综合1/3 逐点相等已实证）。克隆源快照原样携带，故无需重算。
  · WRAWTType 是分析侧机型快照。快照行 WRAAnalysis_Id 绑定拥有者综合；生产金样
    综合1/3 各有 **2 行**：1 行被 144 个风机元素引用、1 行只被绘图元素引用（两行可指向
    同一库机型，但 WRAWTType.Id 不同；程序集工厂 CreateFromSelectedWttParameters 每次
    从库机型深拷贝）。综合2/4 没有绘图元素。跨综合引用是克隆路径的产物；表单直建
    （--seed）按综合5 的真实 GUI 形状每机型自建 1 行 + 每个绘图元素各 1 行独立快照，
    并同事务深拷贝机型的 Certification/Design/PowerCurves/ThrustCurves 子树。
  · 绘图默认机型（2026-11-24）：`--mapping-type <绘图元素 label|Id>=<机型 名|Id>`
    （仅 seed，可重复）为每个绘图元素（MTDElementMapping）建独立 WRAWTType 快照并挂到
    WRAAnalysisElements.WindTurbineType_Id（此列过去被写成 NULL，与 GUI 金样不符）。
    单机型配置（风机元素机型 ∪ 显式绘图机型恰 1 个）自动挂唯一机型；多机型配置必须
    给全，否则 fail-closed 并列出未指定的绘图元素。`Wake_MappingComputation=1` 而配置
    没有绘图元素 = 绘图计算无输入，seed 报 PRECONDITION；克隆源同形状报 INPUT。
  · Wohler 指数（2026-11-24）：`--wohler-exponent <正数>`（seed/clone 都有效）只改
    **风机元素**挂的机型快照认证行 `WTTypeCertification.WohlerExponent`；绘图元素
    快照保持机型库原值（生产 综合4 形状）。seed 按快照槽位角色区分，clone 按克隆源
    `WRAAnalysisElements.Discriminator=MTDWRAAnalysisWTConfiguration` 区分；没有可改
    的认证行即 INPUT（fail-closed，未写库）。写后回读计划冻结的认证行逐行判等
    （`checks.wohler_exponent`）。生产口径：综合1 自建 m=1，综合2/3 克隆后改成 4/10。
  · 多机型 seed（P1-2，2026-11-12）：`--element-type <风机元素 label|Id>=<机型 名|Id>`
    可重复，按元素指定机型；每个不同 WTG 各建一套 WRAWTType 子树，风机元素按映射挂
    WindTurbineType_Id。未映射的风机元素即 fail-closed 并列出元素名；与
    `--wind-turbine-type` 同时出现也 fail-closed（两套语义会打架）。
    未提供 `--element-type` 时单机型行为完全不变。
    接线位置：元素级机型属于综合语义，`mup_excel_build` 在 synthesis sheet 用
    `element-types` → `--element-type`（可重复）转发；element sheet 只建 Elements、
    不承载机型列，因此这里不再有「等 Excel owner 接入」的待办。
  · 多塔 seed（P1-3 seed 侧）见上；单塔配置且不带任何按塔参数时完全走旧路径
    （只建 1 行气象配置、UseTurbulence 未勾即 0，行为逐字不变）。
  · --seed（综合首种子，2026-11-05 formfill D1 方案）：不克隆任何源综合的参数行/元素
    快照内容，参数取 dbo.Parameters 的 WRAAnalysis* 全局默认键（56 列映射 + 15 列 pin），
    元素快照由 Configuration_Element ⋈ Elements 现场生成，气象参考行自建。
    有既有综合时只读借用本 case 既有综合的 (Element_Id → ComputationId) 键映射（DEMO
    综合1 覆盖全部 147 元素），新综合写自己的 CPM 行、引用同一批键；这不是克隆，不读源
    参数行或元素快照内容。零综合 case 改从 Elements.PersistentComputationModel（PCM 母体）
    读取每个元素的 idPoint；缺 PCM 或读取失败即 PRECONDITION fail-closed（不分配新键、
    不写库），报文指向 mup_element_import --pcm 补写或 GUI 观测。
  · 消费链：dbo.CFD(16 扇区, Stability) ← ComputationObject(DASCFDObject, Parent_Id=Case)
    ← WRAAnalysis_CFDs ← WRAAnalysis →(计算后) WRAnalysisResultFiles/Files(vault .wri+.wrp)、
    WindResourceMaps(SynthesisId/MappingId)；"设置中"态 = 无结果文件（S1 完成判定同口径）。
  · 大型风电场配置：每个综合恒有 1 行 WRAAnalysisLargeParkConfiguration（金样默认
    HMean=100/DMean=100/Z0=0.05/HStart=0/Ibl1=0.05/Ibl2=0.3/名称=场区 1）→ 一并克隆。
  · 极风参考（侧审 S-P1-1 + P3-F）：克隆默认原样保留源行 ExtremeWindReference_Id 与
    ExtremeWindReferencePointId（生产 5 行：2 行 (_Id=NULL, PointId=0)、3 行 (_Id 非空,
    PointId=1157)）。--clear-extreme-wind-reference 成对置 (_Id=NULL, PointId=0)：
    「_Id=NULL 但 PointId 仍指向点位」是生产从未观测的半清空形状，GUI 是否会忽略 _Id 仍属
    unknown（侧审 §9.6），所以不造这个形状；写后校验按开关分支同时断言两列。
  · 极风忽略方向（P1-5，2026-11-13）：`WRAAnalysis_ExtremeWindIgnoredDirections`
    的 CFD_Id 是 ComputationObject.Id，方向经 WRAAnalysis_CFDs → ComputationObject →
    CFD.Direction 两跳解析（全库 0 行真实样本，GUI 回读仍待人工验收）。0 行合法，
    非空只在有效 Global_ComputeExtremeWind=1 时写；方向映射不唯一/未关联/开关关闭
    全部 fail-closed。写后按 (WRAAnalysis_Id, CFD_Id) 集合比对，失败自动回滚。
  · 信任系数/权重区（P1-4，2026-11-13）：一期只支持**单组**，落点仅
    WRAAnalysisWeightingZone（1 行）+ WRAAnalysisWeightingZoneClimatologyWeight
    （N 行，Weight 是 real）+ WRAAnalysisComputationPointConfidenceMethod.Zone_Id
    （把元素划入组）；WRAAnalysisBatch* 与权重无关，禁止触碰，也不写
    WRAAnalysisParameters 的距离权重列。显式 --weighting-zone-* 三参数必须同时给；
    权重键/元素名按元素 label 或 Element_Id 唯一解析（0/多候选 -> INPUT 带候选）；
    clone 源 0 组不建、1 组原样复制并重写配置/元素映射、>1 组或显式参数与源组并存
    一律 fail-closed。全库 0 行真实样本：归一化语义、多组组合、ComputationId 语义与
    「缺权重是否等价 0」全部未验证，GUI 回读与计算验证均未做。
  · 变长列读取（P1-A）：克隆源的 t 列（WRAAnalysis.Description/Name、
    LargeParkParameters_Name）走 hex 通道，先探 MAX(DATALENGTH) 换算 sqlcmd -y 宽度、
    读回时逐列带回 DATALENGTH 并在解码前断言 len(hex)==2×DATALENGTH。过去默认 -W 通道
    把变长列按 256 个显示字符裁掉（-W 与 -y 互斥），实测 145 字符的 Description 只回读
    64 字符照样落库并报 [OK]；现在不符即 fail-closed（db_guard，明确「未写库」）。
   · 文本落库与代码页（2026-11-06 minor-fixes ③，两条路径统一）：所有写库文本列与按名
     查重的读侧比对都走 `_sql_text()`（非 ASCII ⇒ `CONVERT(nvarchar(max), 0x<UTF-16LE hex>)`），
     克隆源读回来的 t/s 列走 `_sql_text_or_null()`。原因是 mw._run_sql 按 UTF-8 字节喂 stdin，
     而 sqlcmd 按**控制台代码页**解释：GBK(936) 下 `N'综合6'` 落库成 `缁煎悎6`，
     而旧的克隆路径写值与写后校验用同一种乱码 ⇒ 两头一致、校验照样 [OK]（静默错）。
     不变式：plan.sql / rollback.sql 必须纯 ASCII（tests/test_synthesis_import.py 钉住）。

红线
----
  · 默认 dry-run；写库必须 --apply 且 --db 显式；生产库 MUPLocalDb 默认拒绝，只有显式
    --danger-write-prod 才放行（同一开关贯穿 run/apply_plan；主库发送综合计算是业务
    必需，2026-11-24 起支持）；副本库白名单 *_verify / *_test / *_sandbox（复用气象
    接口口径）。
  · 单事务 + rollback.sql（FK 逆序删除）+ 写后校验 fail-closed；校验失败自动执行
    rollback.sql 并把回滚结果写进返回负载（侧审 S-P2-5：回滚成功=失败态可解释，
    回滚失败=升级为需人工介入）。
  · 只建对象/引用，绝不提交 HPC 计算、不产生/删除 vault 产物文件、不启动 MUP、
    不触 HASP/GUI、不改 user.config。
  · 同名/同 SynthesisNumber 拒绝；克隆源缺元素/缺 CFD 结果 fail-closed。
"""
from __future__ import annotations

import argparse
import json
import math
import re
import tempfile
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

import mup_cfd_import  # 只读复用结果登记探针（mup_cfd_import 不 import 本模块，反向导入不成环）
import mup_direction_grid  # 方向步长的唯一判定 owner（引擎只对 1° 自洽）
import mup_weather_import as mw  # 错误代数 / SQL 工具 / 白名单（与站点/地形接口同款复用）
import mup_pcm
import mup_turbine_import as turbine_io  # 机型版本事实的 owner（曲线 Version→行数只有一份口径）

ImportCode = mw.ImportCode
ImportIssue = mw.ImportIssue
ImportResult = mw.ImportResult


class PreconditionError(LookupError):
    """前置依赖缺失（exit 7，对齐 P4 口径）：引导上游补数据，非用户输入错误。"""
    pass


__all__ = [
    "ImportIssue",
    "ImportResult",
    "ImportCode",
    "PreconditionError",
    "SynthesisSpec",
    "WritePlan",
    "build_plan",
    "apply_plan",
    "apply_ok",
    "run",
    "main",
]

DEFAULT_CONFIGURATION = "CaseElementConfiguration"  # GUI「默认配置」
# dbo.Parameters 口径（WRAAnalysisClimatologyParameters_ReferenceAirDensity=1.225）+ 综合1/5
# 金样；旧值 1.255 来自综合6 表单截图，与本库默认键不符（2026-11-05 formfill D1 §2.3 修正）。
DEFAULT_DENSITY = 1.225
DEFAULT_ALTITUDE = 0.0
DEFAULT_SECTOR_STEP = 22.5
# 大型风电场 Z0：双金样观测 5.0000001E-2；dbo.Parameters 默认键是 0.1（差异来源 Unknown，
# 表单参数化，缺省按金样）。名称恒为「场区 1」（双金样）。
DEFAULT_LARGE_PARK_Z0 = 0.05
DEFAULT_LARGE_PARK_NAME = "场区 1"
IGNORED_DIRECTIONS_TABLE = "WRAAnalysis_ExtremeWindIgnoredDirections"
# GUI 的 22.5 度扇区标签 -> CFD.Direction 的整数度值。只接受这八个半度
# 标签；任意其他非整数都不是库内方向，不能靠 floor 猜。
# P1-4：信任系数/权重区（一期单组）。真正落点只有这两张表 + CPM.Zone_Id；
# WRAAnalysisBatch* 三表属于批量计算域，与权重无关，禁止触碰。
WEIGHTING_ZONE_TABLE = "WRAAnalysisWeightingZone"
WEIGHTING_WEIGHT_TABLE = "WRAAnalysisWeightingZoneClimatologyWeight"
EXTREME_WIND_HALF_STEP_DIRECTIONS = {
    22.5: 22.0,
    67.5: 67.0,
    112.5: 112.0,
    157.5: 157.0,
    202.5: 202.0,
    247.5: 247.0,
    292.5: 292.0,
    337.5: 337.0,
}
# 机型版本名缺失时的兜底（综合1~4 观测值）；有 WTTypeVersion 行时取其 Name（综合5=Cp0.429）。
WRA_WT_VERSION_FALLBACK = "版本 (1)"

DISC_WRA_OBJECT = "MTDWRAAnalysisObject"
DISC_CFD_OBJECT = "DASCFDObject"

# 目标表期望列（名称+类型类）。写前与 sys.columns 严格全等比较：MUP 版本升级加列/改列
# 一律 fail-closed（新增 NOT NULL 列本就需要新值语义，不能静默猜）。
# 类型类：s=字符串/GUID(N'..')，n=数值（SQL Server 渲染文本原样回写），
#         t=自由文本（克隆读取走 hex 通道，见 _clone_literals——侧审 S-P2-3）。
T_COMPUTATION_OBJECT = {
    "Id": "s", "Discriminator": "s", "Micro_AtlasId": "s", "CFD_Id": "s", "Parent_Id": "s",
}
T_WRA_ANALYSIS = {
    "Id": "s", "Description": "t", "Name": "t", "SynthesisNumber": "n",
    "ExtremeWindReferencePointId": "n", "ExtremeWindReference_Id": "s",
    "ReferenceClimatology_Id": "s", "ComputationObject_Id": "s",
}
T_CLIMATO_CONFIG = {
    "Id": "s", "ComputationId": "n", "UseTurbulence": "n", "SelectedHeight": "n",
    "AlphaSigmaCoefficient": "n", "Climatology_Id": "s", "Element_Id": "s",
}
T_LINK_CLIMATO = {
    "WRAAnalysis_Id": "s", "WRAAnalysisClimatologyConfiguration_Id": "s",
}
T_LINK_TEMPORAL = {
    "WRAAnalysis_Id": "s", "WRAAnalysisClimatologyConfiguration_Id": "s",
}
T_LINK_CFD = {
    "WRAAnalysis_Id": "s", "CFD_Id": "s",
}
T_LINK_IGNORED_DIRECTIONS = {
    "WRAAnalysis_Id": "s", "CFD_Id": "s",
}
# P1-4：信任系数/权重区。Name 可空但本期显式参数要求非空；克隆源可空则原样克隆。
T_WEIGHTING_ZONE = {
    "Id": "s", "Name": "t", "WRAAnalysis_Id": "s",
}
T_WEIGHTING_WEIGHT = {
    "Id": "s", "Weight": "n", "ClimatologyConfiguration_Id": "s", "Zone_Id": "s",
}
T_ELEMENTS = {
    "Id": "s", "Discriminator": "s", "Element_Id": "s", "WindTurbineType_Id": "s",
    "WRAAnalysis_Id": "s", "SurfaceZone_Id": "s",
}
T_CPM = {
    "Id": "s", "ComputationId": "n", "IsNearest": "n", "Zone_Id": "s",
    "WRAAnalysisElement_Id": "s", "IsRadius": "n",
}
T_LARGE_PARK = {
    "Id": "s", "LargeParkParameters_HMean": "n", "LargeParkParameters_DMean": "n",
    "LargeParkParameters_Z0": "n", "LargeParkParameters_HStart": "n",
    "LargeParkParameters_Ibl1": "n", "LargeParkParameters_Ibl2": "n",
    "LargeParkThrustCurve_Id": "s", "WRAAnalysis_Id": "s",
    "LargeParkParameters_Name": "t",
}
T_PARAMETERS = {
    "Id": "s", "Climatology_ReferenceAirDensity": "n",
    "Climatology_ReferenceAirDensityAltitude": "n", "ExtremeWind_Reference": "n",
    "ExtremeWind_ReferenceSpeed": "n", "ExtremeWind_Type": "n",
    "IEC_DefaultAlphaSigma": "n", "Global_SectorStep": "n",
    "Global_StrongWindThreshold": "n", "Global_ComputeWindSpeedProfiles": "n",
    "Global_ComputeWake": "n", "Global_ComputeIec": "n",
    "Global_ComputeTemporalSynthesis": "n", "Global_ComputeExtremeWind": "n",
    "Turbulence_MaxTurbulenceThresholdCoefficient": "n",
    "Turbulence_MinTurbulenceThresholdCoefficient": "n",
    "Turbulence_TurbulenceThresholdForPowerDensity": "n",
    "MatrixDimensions_DirectionMaxValue": "n", "MatrixDimensions_DirectionStep": "n",
    "MatrixDimensions_SpeedMaxValue": "n", "MatrixDimensions_SpeedMinValue": "n",
    "MatrixDimensions_SpeedStep": "n", "Weibull_MethodMapping": "n",
    "Weibull_MethodPoints": "n", "Wake_AlphaMax": "n", "Wake_DiameterDistanceMax": "n",
    "Wake_DirectionalResolution": "n", "Wake_MappingComputation": "n",
    "Wake_MappingFollowNorm": "n", "Wake_PointsComputation": "n",
    "Wake_SpeedResolution": "n", "SpeedReductionModel": "n",
    "SpeedReductionModelEvm_Resolution": "n",
    "SpeedReductionModelPark_DecayConstants": "n", "SpeedReductionModelPark_Kmax": "n",
    "SpeedReductionModelPark_Kmin": "n", "TurbulenceModel": "n",
    "TurbulenceModelQuarton_Alpha1": "n", "TurbulenceModelQuarton_Alpha2": "n",
    "TurbulenceModelQuarton_Alpha3": "n", "TurbulenceModelQuarton_BladesNumber": "n",
    "TurbulenceModelQuarton_K1": "n", "TurbulenceModelQuarton_Reference": "n",
    "TurbulenceModelQuarton_SpeedRatio": "n", "WRAAnalysis_Id": "s",
    "Global_ParallelCore": "n", "Global_RewsRotorSegments": "n",
    "Wake_LargeParkComputation": "n", "Wake_SdMax": "n", "Wake_ScMax": "n",
    "Wake_PAlignement": "n", "Wake_SweepDirection": "n",
    "ExtremeWind_ReferenceSpeed100Years": "n", "Global_ComputeCurtailment": "n",
    "Climatology_WeightingDistanceExponent": "n",
    "Climatology_ElementWeightingNbNearestPoint": "n",
    "Climatology_ElementWeightingRadiusSize": "n",
    "Climatology_ElementWeightingRadiusNbNearestPoint": "n",
    "Climatology_SurfaceWeightingNbNearestPoint": "n",
    "Climatology_SurfaceWeightingRadiusSize": "n",
    "Climatology_SurfaceWeightingRadiusNbNearestPoint": "n", "CoverageModel": "n",
    "IEC_IECTurbulenceMethod": "n", "IEC_TurbulenceCoefficientUnderCurtailment": "n",
    "Wake_SpeedReductionSuperpositionType": "n",
    "Wake_AddedTurbulenceSuperpositionType": "n", "Wake_UseWakePropagation": "n",
    "Wake_IsSiteOffShore": "n", "SpeedReductionModelPark_KForced": "n",
}

# 输出状态行（WROutputs）：MUP WRA 列表载入时执行 LEFT OUTER JOIN 并将
# Outputs.ExecutionStatus 强转为非空枚举 ProcessStatusEnum；缺少该行导致 SQL NULL
# 注入非空值类型从而抛 System.InvalidOperationException 并使 UI 永久停留在"载入"状态。
# 新建/克隆综合初始写入 ExecutionStatus=0 (Ready / 未运行)，其余字段为 NULL。
T_OUTPUTS = {
    "Id": "s", "ExecutionStatus": "n", "Date": "s", "Hour_Start": "s",
    "Global_Duration": "s", "Computation_Duration": "s", "ErrorCode": "s",
    "WRAnalysis_Id": "s",
}

# 机型快照（WRAWTType）及其自有的认证/设计/功率/推力子树。
# 库内每综合均拥有独立的 WRAWTType 记录与完整的子树深拷贝，跨综合共享快照行会导致
# 界面属性面板无法按所属综合载入机型对象。
# 列名取自副本库 sys.columns 实测；列集合不等即 fail-closed（MUP 版本变化不静默猜）。
T_WRAWTYPE = {
    "Id": "s", "IsRews": "n", "Version": "s", "Name": "s", "WindTurbineTypeId": "s",
    "Certification_Id": "s", "Design_Id": "s", "PowerCurves_Id": "s", "ThrustCurves_Id": "s",
    "WRAAnalysis_Id": "s", "TurbulenceIntensity": "n",
}
T_WTTYPE_CERT = {
    "Id": "s", "CertificationNorm": "n", "WohlerExponent": "n", "SpeedClass": "n",
    "TurbulenceClass": "n", "Vref": "n", "Iref": "n", "MaximumInflowAngle": "n",
    "MinimumWindShearExponent": "n", "MaximumWindShearExponent": "n",
    "MaximumAirDensity": "n", "Vaverage": "n", "IsTropical": "n",
}
T_WTTYPE_DESIGN = {
    "Id": "s", "RotorDiameter": "n", "NumberOfBlades": "n", "PowerControl": "n",
    "MinRotationalSpeed": "n", "MaxRotationalSpeed": "n", "CutInSpeed": "n",
    "CutOutSpeed": "n", "RatedPower": "n", "RatedWindSpeed": "n",
    "TheoreticalRatedPower": "n", "ApplicableEnvironment": "s",
    "TransmissionStructure": "s", "MotorType": "s",
}
T_WTTYPE_CURVECOLL = {"Id": "s", "Discriminator": "s"}
T_WTTYPE_CURVE = {
    "Id": "s", "PersistedValues": "t", "AirDensity": "n", "WTTypeCurveCollection_Id": "s",
    "IsRews": "n", "Version": "s", "Discriminator": "s", "TurbulenceIntensity": "n",
    "CurtailmentMode": "s",
}
SEED_WT_COPY_TABLES = (("WTTypeCertification", T_WTTYPE_CERT),
                       ("WTTypeDesign", T_WTTYPE_DESIGN),
                       ("WTTypeCurveCollection", T_WTTYPE_CURVECOLL),
                       ("WTTypeCurve", T_WTTYPE_CURVE))
# 深拷贝时逐列写出的列序（表 → 列名元组），与上面的契约同源
T_WT_COPY_COLS = {table: tuple(schema) for table, schema in SEED_WT_COPY_TABLES}

# 写前 sys.columns fail-closed 的表集合。逐表查在真机上是每次一个 sqlcmd 子进程
# 冷启动（实测 ~150ms/次），克隆路径 15+ 张表就把综合步的 3.7s 里塞进了大半；
# 合并成一条 `WHERE t.name IN (...)` 只启动一次。
CLONE_SCHEMA_TABLES = (
    ("ComputationObject", T_COMPUTATION_OBJECT),
    ("WRAAnalysis", T_WRA_ANALYSIS),
    ("WRAAnalysisClimatologyConfiguration", T_CLIMATO_CONFIG),
    ("WRAAnalysis_ClimatologyConfiguration", T_LINK_CLIMATO),
    ("WRAAnalysis_TemporalClimatology", T_LINK_TEMPORAL),
    ("WRAAnalysis_CFDs", T_LINK_CFD),
    (IGNORED_DIRECTIONS_TABLE, T_LINK_IGNORED_DIRECTIONS),
    (WEIGHTING_ZONE_TABLE, T_WEIGHTING_ZONE),
    (WEIGHTING_WEIGHT_TABLE, T_WEIGHTING_WEIGHT),
    ("WRAAnalysisElements", T_ELEMENTS),
    ("WRAAnalysisComputationPointConfidenceMethod", T_CPM),
    ("WRAAnalysisLargeParkConfiguration", T_LARGE_PARK),
    ("WRAAnalysisParameters", T_PARAMETERS),
    ("WROutputs", T_OUTPUTS),
    ("WRAWTType", T_WRAWTYPE),
) + SEED_WT_COPY_TABLES
SEED_SCHEMA_TABLES = (("WRAWTType", T_WRAWTYPE),) + SEED_WT_COPY_TABLES

# 元素判别 → 综合快照判别（实测：MTDElementWindTurbine/Mast/Mapping 三种）。
ELEMENT_SNAPSHOT_DISCRIMINATORS = {
    "MTDElementWindTurbine": "MTDWRAAnalysisWTConfiguration",
    "MTDElementMast": "MTDWRAAnalysisElementConfiguration",
    "MTDElementMapping": "MTDWRAAnalysisMappingConfiguration",
}

# --seed 参数默认源：WRAAnalysisParameters 列 → dbo.Parameters 键（Discriminator=
# 'MTDDefaultParameter' AND MTDUserObject_Id IS NULL）。56 列，全部为
# 「WRAAnalysis + 组 + 'Parameters' + '_' + 名」与「列名去组下划线」的一对一实测映射
# （SpeedReductionModelEVM→Evm 的大小写差异是键名与列名唯一的非机械差别）。
PARAM_DEFAULTS_KEY = {
    "Climatology_ElementWeightingNbNearestPoint": "WRAAnalysisClimatologyParameters_ElementWeightingNbNearestPoint",
    "Climatology_ElementWeightingRadiusNbNearestPoint": "WRAAnalysisClimatologyParameters_ElementWeightingRadiusNbNearestPoint",
    "Climatology_ElementWeightingRadiusSize": "WRAAnalysisClimatologyParameters_ElementWeightingRadiusSize",
    "Climatology_ReferenceAirDensity": "WRAAnalysisClimatologyParameters_ReferenceAirDensity",
    "Climatology_ReferenceAirDensityAltitude": "WRAAnalysisClimatologyParameters_ReferenceAirDensityAltitude",
    "Climatology_SurfaceWeightingNbNearestPoint": "WRAAnalysisClimatologyParameters_SurfaceWeightingNbNearestPoint",
    "Climatology_SurfaceWeightingRadiusNbNearestPoint": "WRAAnalysisClimatologyParameters_SurfaceWeightingRadiusNbNearestPoint",
    "Climatology_SurfaceWeightingRadiusSize": "WRAAnalysisClimatologyParameters_SurfaceWeightingRadiusSize",
    "Climatology_WeightingDistanceExponent": "WRAAnalysisClimatologyParameters_WeightingDistanceExponent",
    "ExtremeWind_Reference": "WRAAnalysisExtremeWind_Reference",
    "ExtremeWind_ReferenceSpeed": "WRAAnalysisExtremeWind_ReferenceSpeed",
    "ExtremeWind_Type": "WRAAnalysisExtremeWind_Type",
    "Global_ComputeExtremeWind": "WRAAnalysisGlobalParameters_ComputeExtremeWind",
    "Global_ComputeIec": "WRAAnalysisGlobalParameters_ComputeIec",
    "Global_ComputeTemporalSynthesis": "WRAAnalysisGlobalParameters_ComputeTemporalSynthesis",
    "Global_ComputeWake": "WRAAnalysisGlobalParameters_ComputeWake",
    "Global_ComputeWindSpeedProfiles": "WRAAnalysisGlobalParameters_ComputeWindSpeedProfiles",
    "Global_ParallelCore": "WRAAnalysisGlobalParameters_ParallelCore",
    "Global_RewsRotorSegments": "WRAAnalysisGlobalParameters_RewsRotorSegments",
    "Global_SectorStep": "WRAAnalysisGlobalParameters_SectorStep",
    "Global_StrongWindThreshold": "WRAAnalysisGlobalParameters_StrongWindThreshold",
    "IEC_DefaultAlphaSigma": "WRAAnalysisIECParameters_DefaultAlphaSigma",
    "IEC_TurbulenceCoefficientUnderCurtailment": "WRAAnalysisIECParameters_TurbulenceCoefficientUnderCurtailment",
    "MatrixDimensions_DirectionMaxValue": "WRAAnalysisMatrixDimensionsParameters_DirectionMaxValue",
    "MatrixDimensions_DirectionStep": "WRAAnalysisMatrixDimensionsParameters_DirectionStep",
    "MatrixDimensions_SpeedMaxValue": "WRAAnalysisMatrixDimensionsParameters_SpeedMaxValue",
    "MatrixDimensions_SpeedMinValue": "WRAAnalysisMatrixDimensionsParameters_SpeedMinValue",
    "MatrixDimensions_SpeedStep": "WRAAnalysisMatrixDimensionsParameters_SpeedStep",
    "SpeedReductionModelEvm_Resolution": "WRAAnalysisSpeedReductionModelEVM_Resolution",
    "SpeedReductionModelPark_DecayConstants": "WRAAnalysisSpeedReductionModelPark_DecayConstants",
    "SpeedReductionModelPark_Kmax": "WRAAnalysisSpeedReductionModelPark_Kmax",
    "SpeedReductionModelPark_Kmin": "WRAAnalysisSpeedReductionModelPark_Kmin",
    "TurbulenceModelQuarton_BladesNumber": "WRAAnalysisTurbulenceModelQuarton_BladesNumber",
    "TurbulenceModelQuarton_Reference": "WRAAnalysisTurbulenceModelQuarton_Reference",
    "TurbulenceModelQuarton_SpeedRatio": "WRAAnalysisTurbulenceModelQuarton_SpeedRatio",
    "Turbulence_MaxTurbulenceThresholdCoefficient": "WRAAnalysisTurbulenceParameters_MaxTurbulenceThresholdCoefficient",
    "Turbulence_MinTurbulenceThresholdCoefficient": "WRAAnalysisTurbulenceParameters_MinTurbulenceThresholdCoefficient",
    "Turbulence_TurbulenceThresholdForPowerDensity": "WRAAnalysisTurbulenceParameters_TurbulenceThresholdForPowerDensity",
    "Wake_AddedTurbulenceSuperpositionType": "WRAAnalysisWakeParameters_AddedTurbulenceSuperpositionType",
    "Wake_AlphaMax": "WRAAnalysisWakeParameters_AlphaMax",
    "Wake_DiameterDistanceMax": "WRAAnalysisWakeParameters_DiameterDistanceMax",
    "Wake_DirectionalResolution": "WRAAnalysisWakeParameters_DirectionalResolution",
    "Wake_IsSiteOffShore": "WRAAnalysisWakeParameters_IsSiteOffShore",
    "Wake_LargeParkComputation": "WRAAnalysisWakeParameters_LargeParkComputation",
    "Wake_MappingComputation": "WRAAnalysisWakeParameters_MappingComputation",
    "Wake_MappingFollowNorm": "WRAAnalysisWakeParameters_MappingFollowNorm",
    "Wake_PAlignement": "WRAAnalysisWakeParameters_PAlignement",
    "Wake_PointsComputation": "WRAAnalysisWakeParameters_PointsComputation",
    "Wake_ScMax": "WRAAnalysisWakeParameters_ScMax",
    "Wake_SdMax": "WRAAnalysisWakeParameters_SdMax",
    "Wake_SpeedReductionSuperpositionType": "WRAAnalysisWakeParameters_SpeedReductionSuperpositionType",
    "Wake_SpeedResolution": "WRAAnalysisWakeParameters_SpeedResolution",
    "Wake_SweepDirection": "WRAAnalysisWakeParameters_SweepDirection",
    "Wake_UseWakePropagation": "WRAAnalysisWakeParameters_UseWakePropagation",
    "Weibull_MethodMapping": "WRAAnalysisWeibullParameters_MethodMapping",
    "Weibull_MethodPoints": "WRAAnalysisWeibullParameters_MethodPoints",
}

# --seed 参数 pin（无默认键 / 默认键不可直用 / 双金样联动值）。字面量即 SQL 文本。
#   · 11 列无默认键：双金样（综合1、综合5）取值一致，按观测常量 pin [2金样]；
#   · 两个 SuperpositionType：默认键存枚举名 'Maximum'，列存 int 0，int↔名映射 Unknown
#     ⇒ 按观测常量 0 pin；
#   · 两个 NbNearestPoint：默认键 5/3，但双金样（含真实 GUI 新建的综合5）都是 1 ——
#     ConfidenceMethod=0（最近点法）时表单联动写入 1，故按表单联动值 pin。
PARAM_PINS = {
    "SpeedReductionModel": "1",
    "TurbulenceModel": "1",
    "TurbulenceModelQuarton_Alpha1": "0",
    "TurbulenceModelQuarton_Alpha2": "0",
    "TurbulenceModelQuarton_Alpha3": "0",
    "TurbulenceModelQuarton_K1": "0",
    "ExtremeWind_ReferenceSpeed100Years": "NULL",
    "Global_ComputeCurtailment": "0",
    "CoverageModel": "0",
    "IEC_IECTurbulenceMethod": "0",
    "SpeedReductionModelPark_KForced": "NULL",
    "Wake_SpeedReductionSuperpositionType": "0",
    "Wake_AddedTurbulenceSuperpositionType": "0",
    "Climatology_ElementWeightingNbNearestPoint": "1",
    "Climatology_SurfaceWeightingNbNearestPoint": "1",
}

# 大型风电场配置的默认键（Z0 参数化，不取默认键 0.1）
LARGE_PARK_DEFAULT_KEYS = {
    "LargeParkParameters_HMean": "WRAAnalysisLargeParkParameters_HMean",
    "LargeParkParameters_DMean": "WRAAnalysisLargeParkParameters_DMean",
    "LargeParkParameters_HStart": "WRAAnalysisLargeParkParameters_HStart",
    "LargeParkParameters_Ibl1": "WRAAnalysisLargeParkParameters_Ibl1",
    "LargeParkParameters_Ibl2": "WRAAnalysisLargeParkParameters_Ibl2",
}

# -----------------------------------------------------------------------------
# 高级参数白名单覆盖通道（--param COL=VALUE）
# 高级参数由用户负责语义，写者只做类型/白名单/重复校验，不宣传为已验证的 GUI 等价能力。
#
# 纳入标准：
#   1. dbo.WRAAnalysisParameters 上的列；
#   2. 数值或 bit 类型（int, real, bit）；
#   3. dbo.Parameters (PARAM_DEFAULTS_KEY) 中存在默认键；
#   4. 未被专用 CLI flag 覆盖（排除 30 项已有专用 flag 的列）；
#   5. 未被写者刻意 pin 固化（排除 PARAM_PINS 中的列）；
#   6. 排除 Id, WRAAnalysis_Id 等标识列；
#   7. 排除字符串/枚举名列（v1 不做，防引号与语义漂移）。
#
# DDL 证据来源：生产库 (localdb)\Meteodyn -> MUPLocalDb.dbo.WRAAnalysisParameters 之 sys.columns 实测。
# -----------------------------------------------------------------------------
PARAM_WHITELIST: dict[str, str] = {
    # bit 类型 (4 列)
    "Wake_MappingFollowNorm": "bit",
    "Wake_PointsComputation": "bit",
    "Wake_UseWakePropagation": "bit",
    "Wake_IsSiteOffShore": "bit",
    # int 类型 (7 列)
    "ExtremeWind_Reference": "int",
    "Wake_DirectionalResolution": "int",
    "TurbulenceModelQuarton_BladesNumber": "int",
    "TurbulenceModelQuarton_Reference": "int",
    "Wake_SweepDirection": "int",
    "Climatology_ElementWeightingRadiusNbNearestPoint": "int",
    "Climatology_SurfaceWeightingRadiusNbNearestPoint": "int",
    # real 类型 (14 列)
    "Wake_AlphaMax": "real",
    "Wake_DiameterDistanceMax": "real",
    "Wake_SpeedResolution": "real",
    "SpeedReductionModelEvm_Resolution": "real",
    "SpeedReductionModelPark_DecayConstants": "real",
    "SpeedReductionModelPark_Kmax": "real",
    "SpeedReductionModelPark_Kmin": "real",
    "TurbulenceModelQuarton_SpeedRatio": "real",
    "Wake_SdMax": "real",
    "Wake_ScMax": "real",
    "Wake_PAlignement": "real",
    "Climatology_WeightingDistanceExponent": "real",
    "Climatology_ElementWeightingRadiusSize": "real",
    "Climatology_SurfaceWeightingRadiusSize": "real",
}

# 已有专用 flag 管辖的列名 -> flag 名称映射（用于重复覆盖冲突检测）
DEDICATED_PARAM_FLAGS: dict[str, str] = {
    "Climatology_ReferenceAirDensity": "--density",
    "Climatology_ReferenceAirDensityAltitude": "--altitude",
    "Global_SectorStep": "--sector-step",
    "Global_ComputeWindSpeedProfiles": "--compute-profiles",
    "Global_ComputeWake": "--compute-wake",
    "Global_ComputeCurtailment": "--compute-curtailment",
    "Global_ComputeTemporalSynthesis": "--compute-temporal",
    "Global_ComputeIec": "--compute-iec",
    "Global_ComputeExtremeWind": "--compute-extreme-wind",
    "Global_ParallelCore": "--parallel-core",
    "Wake_MappingComputation": "--wake-mapping-computation",
    "Wake_LargeParkComputation": "--wake-large-park-computation",
    "Global_StrongWindThreshold": "--strong-wind-threshold",
    "Global_RewsRotorSegments": "--rews-rotor-segments",
    "ExtremeWind_Type": "--extreme-wind-type",
    "ExtremeWind_ReferenceSpeed": "--extreme-wind-speed",
    "ExtremeWind_ReferenceSpeed100Years": "--extreme-wind-speed-100-years",
    "IEC_IECTurbulenceMethod": "--iec-turbulence-method",
    "IEC_DefaultAlphaSigma": "--iec-alpha-sigma",
    "IEC_TurbulenceCoefficientUnderCurtailment": "--iec-turbulence-curtailment-coeff",
    "Turbulence_MaxTurbulenceThresholdCoefficient": "--turbulence-max-coeff",
    "Turbulence_MinTurbulenceThresholdCoefficient": "--turbulence-min-coeff",
    "Turbulence_TurbulenceThresholdForPowerDensity": "--turbulence-power-density-threshold",
    "MatrixDimensions_DirectionMaxValue": "--matrix-dir-max",
    "MatrixDimensions_DirectionStep": "--matrix-dir-step",
    "MatrixDimensions_SpeedMaxValue": "--matrix-speed-max",
    "MatrixDimensions_SpeedMinValue": "--matrix-speed-min",
    "MatrixDimensions_SpeedStep": "--matrix-speed-step",
    "Weibull_MethodMapping": "--weibull-method-mapping",
    "Weibull_MethodPoints": "--weibull-method-points",
}


def _is_dedicated_passed(spec: SynthesisSpec, col: str) -> bool:
    """判断专用 flag 是否在 spec 中被显式指定。"""
    if col == "Global_ParallelCore":
        return spec.parallel_core is not None
    if col == "Wake_MappingComputation":
        return spec.wake_mapping_computation is not None
    if col == "Wake_LargeParkComputation":
        return spec.wake_large_park_computation is not None
    if col == "Global_StrongWindThreshold":
        return spec.strong_wind_threshold is not None
    if col == "Global_RewsRotorSegments":
        return spec.rews_rotor_segments is not None
    if col == "ExtremeWind_Type":
        return spec.extreme_wind_type is not None
    if col == "ExtremeWind_ReferenceSpeed":
        return spec.extreme_wind_speed is not None
    if col == "ExtremeWind_ReferenceSpeed100Years":
        return spec.extreme_wind_speed_100_years is not None
    if col == "IEC_IECTurbulenceMethod":
        return spec.iec_turbulence_method is not None
    if col == "IEC_DefaultAlphaSigma":
        return spec.iec_alpha_sigma is not None
    if col == "IEC_TurbulenceCoefficientUnderCurtailment":
        return spec.iec_turbulence_curtailment_coeff is not None
    if col == "Turbulence_MaxTurbulenceThresholdCoefficient":
        return spec.turbulence_max_coeff is not None
    if col == "Turbulence_MinTurbulenceThresholdCoefficient":
        return spec.turbulence_min_coeff is not None
    if col == "Turbulence_TurbulenceThresholdForPowerDensity":
        return spec.turbulence_power_density_threshold is not None
    if col == "MatrixDimensions_DirectionMaxValue":
        return spec.matrix_dir_max is not None
    if col == "MatrixDimensions_DirectionStep":
        return spec.matrix_dir_step is not None
    if col == "MatrixDimensions_SpeedMaxValue":
        return spec.matrix_speed_max is not None
    if col == "MatrixDimensions_SpeedMinValue":
        return spec.matrix_speed_min is not None
    if col == "MatrixDimensions_SpeedStep":
        return spec.matrix_speed_step is not None
    if col == "Weibull_MethodMapping":
        return spec.weibull_method_mapping is not None
    if col == "Weibull_MethodPoints":
        return spec.weibull_method_points is not None
    if col == "Global_ComputeIec":
        return spec.compute_iec is not None
    if col == "Global_ComputeExtremeWind":
        return spec.compute_extreme_wind is not None
    if col == "Global_ComputeWindSpeedProfiles":
        return spec.compute_profiles is not None
    if col == "Global_ComputeWake":
        return spec.compute_wake is not None
    if col == "Global_ComputeCurtailment":
        return spec.compute_curtailment is not None
    if col == "Global_ComputeTemporalSynthesis":
        return spec.compute_temporal is not None
    if col == "Climatology_ReferenceAirDensity":
        return spec.density is not None
    if col == "Climatology_ReferenceAirDensityAltitude":
        return spec.altitude is not None
    if col == "Global_SectorStep":
        return spec.sector_step is not None
    return False


def apply_ok(db: str) -> bool:
    """写库白名单（复用气象接口口径）：*_verify / *_test / *_sandbox。"""
    return mw.apply_ok(db)


def _lit(value: Optional[str]) -> str:
    """纯字符串/GUID 字面量：None → NULL；文本 'NULL' 原样写成 N'NULL'。

    侧审 S-P2-2：旧实现把字面 'NULL' 折叠为 NULL 关键字（sqlcmd 渲染约定误用于
    调用方输入），名称/描述恰为 'NULL' 时会被静默置空。sqlcmd 文本协议的还原
    请用 _lit_or_null。
    """
    if value is None:
        return "NULL"
    return "N'" + str(value).replace("'", "''") + "'"


def _lit_or_null(value: Optional[str]) -> str:
    """sqlcmd 文本协议还原：None 或渲染文本 'NULL' → NULL 关键字（与
    mup_terrain_import._lit_or_null 同族约定）。仅用于读自 sqlcmd 输出的 token，
    不得用于调用方输入。"""
    if value is None or (isinstance(value, str) and value.strip().upper() == "NULL"):
        return "NULL"
    return _lit(value)


def _sql_text(value: Optional[str]) -> str:
    """文本字面量（ASCII 安全）——批次B（2026-11-06）已上收为 `mw._sql_text` 公共
    实现，本模块只留薄委托（CP=936 时 `N'综合6'` 落库成 `缁煎悎6` 的实测记录、
    克隆路径补齐的来龙去脉见 mw._sql_text）。两条路径（--seed/克隆）的所有文本
    落库与读侧比对都经它。
    """
    return mw._sql_text(value)


def _sql_text_or_null(value: Optional[str]) -> str:
    """sqlcmd 文本协议还原 + 代码页无关落库：None 或渲染文本 'NULL' → NULL，其余走 _sql_text。

    与 `_lit_or_null` 同一条判据（那个给 ASCII 场景用），差别只在非 ASCII 时改吐 hex CONVERT：
    `_clone_literals` 的 t/s 列就是从 sqlcmd 输出还原回来的文本，再写回去必须与代码页无关。
    """
    if value is None or (isinstance(value, str) and value.strip().upper() == "NULL"):
        return "NULL"
    return _sql_text(value)


def _num(value: Any) -> str:
    """数值字面量：int/float → SQL 可解析文本（SQL Server real/float 按列精度取整）。"""
    if value is None:
        return "NULL"
    if isinstance(value, bool):
        return "1" if value else "0"
    if isinstance(value, int):
        return str(value)
    return repr(float(value))


def _sql_float(value: float) -> str:
    return _num(value)


def _copy_wt_row(table: str, new_id: str, source_id: str) -> str:
    """服务端深拷贝一行机型子树行（同列名、新 Id）：blob 列不过客户端。"""
    cols = T_WT_COPY_COLS[table]
    return ("INSERT INTO dbo.%s (%s) SELECT %s FROM dbo.%s WHERE Id=%s;" % (
        table, ", ".join(cols),
        ", ".join([_lit(new_id)] + [c for c in cols if c != "Id"]),
        table, _lit(source_id)))


def _copy_curves(collection_id: str, source_collection: str,
                 version: Optional[str] = None) -> str:
    """服务端深拷贝曲线集下的曲线行（NEWID、绑新集合）。

    `version` 非空时只拷 `Version=<version>` 的行：MUP 的 WRAWTType 快照读取按
    `WRAWTType.Version` 过滤曲线（GetPowerCurves/GetThrustCurves 同款比较），
    把整个集合的所有版本都拷进快照会把别的版本混进本综合。None/空 = 维持旧行为
    （整集合拷贝，供没有版本标注的老数据使用）。
    """
    cols = T_WT_COPY_COLS["WTTypeCurve"]
    vals = [("NEWID()" if c == "Id" else
             (_lit(collection_id) if c == "WTTypeCurveCollection_Id" else c))
            for c in cols]
    where = _sql_text(version) if str(version or "").strip() else ""
    return ("INSERT INTO dbo.WTTypeCurve (%s) SELECT %s FROM dbo.WTTypeCurve "
            "WHERE WTTypeCurveCollection_Id=%s%s;" % (
                ", ".join(cols), ", ".join(vals), _lit(source_collection),
                " AND Version=" + where if where else ""))


def _is_zero_number(token: Any) -> bool:
    """回读文本是否就是 0（'0' / '0.0' / '0E+00' 都算）；空、NULL、不可解析一律 False。

    写后校验里「这一列必须是 0」的判定只有这一个解释者，读不懂就当不成立（fail-closed）。
    """
    raw = str(token if token is not None else "").strip()
    if not raw or raw.upper() == "NULL":
        return False
    try:
        return float(raw) == 0.0
    except ValueError:
        return False


def _bool_token(token: Any) -> bool:
    """把 SQL 文本或数值/布尔还原为 bool：'1'/'true' -> True, '0'/'false' -> False。"""
    raw = str(token if token is not None else "").strip().lower()
    if raw in ("1", "true"):
        return True
    if raw in ("0", "false"):
        return False
    try:
        return float(raw) != 0.0
    except ValueError:
        return False


def _int_token(token: Any) -> Optional[int]:
    """把 SQL 文本还原为 int（支持 '0.0'/'1' 等，NULL 返回 None）。"""
    raw = str(token if token is not None else "").strip()
    if not raw or raw.upper() == "NULL":
        return None
    try:
        return int(float(raw))
    except ValueError:
        return None


def _float_token(token: Any) -> Optional[float]:
    """把 SQL 文本还原为 float（NULL 返回 None）。"""
    raw = str(token if token is not None else "").strip()
    if not raw or raw.upper() == "NULL":
        return None
    try:
        return float(raw)
    except ValueError:
        return None


def _effective_number(literals: dict[str, str], col: str, default: float,
                      warnings: list[dict], label: str) -> float:
    """克隆路径的数值回退链：显式值 → 克隆源有效值 → 表单默认（P1-1）。

    `literals` 里已经是「源值 + 显式覆盖」的结果：显式值非 None 时覆盖过，不会是 NULL。
    剩下唯一可能为 NULL 的是**源行该列为 NULL 且用户没传**。旧实现直接
    `float("NULL")` 抛 ValueError 穿出 build_plan/main（进程 traceback），调用方拿不到
    「未写库」这个事实。现在把 NULL 当作「源无值」：写回表单默认并记一条 warning，
    新行不会带着 NULL 落库，写后校验也不会拿 NULL 去比。
    """
    value = _float_token(literals.get(col))
    if value is None:
        literals[col] = _num(default)
        warnings.append({"message": "%s 的克隆源值为 NULL，按表单默认 %s 写入（未静默克隆 NULL）"
                                    % (label, _num(default))})
        return default
    return value


def _guard_parameter_semantics(literals: dict[str, str],
                               source_label: str) -> Optional[mw.ImportResult]:
    """E1/E2：拒绝把语义未定性的参数值原样写进新综合（2026-11-18 发送前置核查）。

    两列的值都会被 MUP 原样消费，且写者在旧版本里可能从克隆源静默继承：
      · `Global_ParallelCore`（int NOT NULL）：`Add → RunPostCFD` 与
        `getWRAComputationBlock` 都直接写进 `TaskRessources.NumberOfCores`；
        MUP 不判空、不夹取、不回退，0 会按「0 核」登记（真实后果 = UNKNOWN）。
        ⇒ 最终写入值必须 ≥1。
      · `Global_ComputeIec`（bit NULL）：模型侧 `getMemoryEstimation` 以无判空链式
        读取 `Parameters.Global.ComputeIec`，NULL 的装载语义未定性。⇒ 必须为 0/1。
    显式 `--parallel-core`（validate 已拒绝 <1）与 `--compute-iec 0|1` 会先覆盖进
    `literals`，所以这里拦下的只能是「从源行/默认键继承的坏值」。
    """
    core_raw = str(literals.get("Global_ParallelCore") or "").strip()
    core = _int_token(core_raw)
    if core is None or core < 1:
        return mw.ImportResult(
            False, mw.ImportCode.PRECONDITION,
            "%s 的 Global_ParallelCore=%s：MUP 会把该值原样登记为综合计算资源"
            "（Add→RunPostCFD/getWRAComputationBlock→TaskRessources.NumberOfCores；"
            "0 不夹取、NULL 后果未定性）。拒绝写库；请显式 --parallel-core <正整数>"
            "（fail-closed，未写库）" % (source_label, core_raw or "NULL"))
    iec_raw = str(literals.get("Global_ComputeIec") or "").strip()
    iec = _int_token(iec_raw)
    if iec not in (0, 1):
        return mw.ImportResult(
            False, mw.ImportCode.PRECONDITION,
            "%s 的 Global_ComputeIec=%s：该列是可空 bit，模型侧按无判空链式读取"
            "（getMemoryEstimation→Parameters.Global.ComputeIec），NULL 的装载语义未定性。"
            "拒绝写库；请显式 --compute-iec 0 或 1（fail-closed，未写库）"
            % (source_label, iec_raw or "NULL"))
    # IEC 湍流方法（2026-12-04，内网第 14 步取证）：`IEC_IECTurbulenceMethod=1` 的
    # GUI 语义是「在每一台风机上计算湍流强度的标准偏差」（zh 资源
    # MUPMSCWRAAnalysisEditorView_Label_ComputeStandardDeviationOfTurbulenceIntensity），
    # GUI 对该开关自带两条提示：「必须计算时间序列综合」「IEC 参照将被忽略」。
    # 时序综合关闭时引擎拿不到每台风机的 σ——内网模板样例值 1 + 默认时序关正是该组合
    # （对齐 method=0 后 m1 一次算通）。method=0（IEC 参照）不需要时序综合，照常放行。
    # 只在 IEC 计算开启时约束：Global_ComputeIec=0 时方法不参与。
    iec_method = _int_token(literals.get("IEC_IECTurbulenceMethod"))
    if iec == 1 and iec_method == 1 and not _bool_token(
            literals.get("Global_ComputeTemporalSynthesis")):
        return mw.ImportResult(
            False, mw.ImportCode.PRECONDITION,
            "%s 的 IEC_IECTurbulenceMethod=1（在每一台风机上计算湍流强度的标准偏差），"
            "但 Global_ComputeTemporalSynthesis 未开启：MUP 客户端对该开关的提示是"
            "「必须计算时间序列综合」，否则引擎拿不到每台风机的 σ（内网模板样例值 1 "
            "与软件默认 0 的对照即此）。拒绝写库；请改回 0（IEC 参照），或同时打开时序"
            "综合（--compute-temporal；克隆路径要求源对象已带时序链接行，--seed 路径用 "
            "--temporal-element 指定参与时序的塔）（fail-closed，未写库）" % source_label)
    # Weibull 拟合点数（2026-12-04 内网观测）：模板/工作簿把该列写成 0 后重建 m1，
    # 综合计算失败；0 个拟合点没有可用样本，不是「关闭拟合」的合法表达（None 才是
    # 未指定）。克隆源/默认键继承来的 0 同样要拦，所以在有效值上判。
    points = _int_token(literals.get("Weibull_MethodPoints"))
    if points is not None and points < 1:
        return mw.ImportResult(
            False, mw.ImportCode.PRECONDITION,
            "%s 的 Weibull_MethodPoints=%s：Weibull 拟合点数为 0（或负），引擎在"
            "拟合阶段没有可用样本点（2026-12-04 内网观测：该值单独即可让综合失败）。"
            "拒绝写库；请留空继承软件默认 3，或显式 --weibull-method-points <正整数>"
            "（fail-closed，未写库）" % (source_label, points))
    # 方向网格（2026-12-03，内网第 14 步综合计算失败取证）：方向轴必须是完整
    # 360° 圆盘、步长 1°，详见 mup_direction_grid。显式值与继承值（克隆源/默认键）
    # 都在这里拦；max 与 step 缺一不可（内网 350°/360° 对照实验）。
    max_problem = mup_direction_grid.direction_max_problem(
        literals.get("MatrixDimensions_DirectionMaxValue"))
    if max_problem:
        return mw.ImportResult(
            False, mw.ImportCode.PRECONDITION,
            "%s 的 MatrixDimensions_DirectionMaxValue：%s（fail-closed，未写库）"
            % (source_label, max_problem))
    step_problem = mup_direction_grid.direction_step_problem(
        literals.get("MatrixDimensions_DirectionStep"))
    if step_problem:
        return mw.ImportResult(
            False, mw.ImportCode.PRECONDITION,
            "%s 的 MatrixDimensions_DirectionStep：%s（fail-closed，未写库）"
            % (source_label, step_problem))
    return None


def _curtailment_precondition_note(enabled: bool) -> Optional[dict]:
    """F1：限功率开关=1 时提示「规则行不归本接口写」（2026-11-18 发送前置核查）。

    本接口只写 WRAAnalysisParameters.Global_ComputeCurtailment；规则行
    （dbo.CurtailmentConstraints + dbo.WRAAnalysisElementsWT_CurtailmentConstraints）
    的唯一写者是 mup_turbine_import --curtailment-json。克隆路径也不克隆源规则行，
    因此开关=1 的目标对象在规则写入前，限功率输入是不完整的。
    """
    if not enabled:
        return None
    return {"message": (
        "限功率开关 Global_ComputeCurtailment=1：本接口只写开关，不写也不克隆约束行"
        "（dbo.CurtailmentConstraints / dbo.WRAAnalysisElementsWT_CurtailmentConstraints）。"
        "发送综合前必须另行运行 mup_turbine_import --curtailment-json 写入规则，"
        "否则综合的限功率输入不完整（2026-11-18 发送前置核查 F1）。")}


# --- P1-5: ExtremeWind ignored directions -----------------------------------

def _parse_ignore_dirs(values: Any, issues: list[mw.ImportIssue]) -> list[float]:
    """Comma/semicolon direction list -> finite [0, 360] floats, first occurrence kept.

    GUI sector labels are half-step degrees (22.5/45/...), while CFD.Direction stores
    rounded integer degrees. Resolution to those integers happens after reading the
    target's linked CFDs, never here: this parser only validates user input.
    """
    out: list[float] = []
    seen: set[float] = set()
    raw_items = values if isinstance(values, (list, tuple)) else [values]
    for item in raw_items:
        for token in re.split(r"[,;]", str(item)):
            raw = token.strip()
            if not raw:
                continue
            try:
                value = float(raw)
            except (TypeError, ValueError):
                issues.append(mw.ImportIssue(
                    mw.ImportCode.INPUT,
                    f"--extreme-wind-ignore-dirs 非法方向值 {raw!r}（必须是 0~360 的数值）"))
                continue
            if not math.isfinite(value) or not 0 <= value <= 360:
                issues.append(mw.ImportIssue(
                    mw.ImportCode.INPUT,
                    f"--extreme-wind-ignore-dirs 方向 {raw!r} 越界（必须是有限数且 0~360）"))
                continue
            if value not in seen:
                seen.add(value)
                out.append(value)
    return out


def _available_ignore_directions(cfd_rows: list[list[str]]) -> list[float]:
    """Integer CFD.Direction values from a (computation_object_id, direction, ...) read."""
    values: list[float] = []
    for row in cfd_rows:
        direction = _float_token(row[1])
        if direction is not None and direction not in values:
            values.append(direction)
    return sorted(values)


def _is_integral(value) -> bool:
    """整数值判定，兼容 int 与 float。

    不要用 `value.is_integer()`：那是 **Python 3.12+** 才给 int 补上的方法，
    3.11 下 `[90]` 这类整数入参会抛 AttributeError（启动器固定跑 py -3.11）。
    """
    if isinstance(value, bool):
        return False
    if isinstance(value, int):
        return True
    if isinstance(value, float):
        return value.is_integer()
    return False


def _format_direction(value) -> str:
    return str(int(value)) if _is_integral(value) else f"{value:g}"


def _resolve_ignore_dirs(values: list[float], cfd_rows: list[list[str]]) -> list[str]:
    """Match each user direction to exactly one linked ComputationObject.Id.

    CFD.Direction stores integer degrees while GUI labels use 22.5-degree steps.
    The only accepted non-integer inputs are the eight explicit GUI half-steps
    (22.5->22, 67.5->67, ...); every other non-integer is rejected. Integer
    inputs match their exact numeric direction. Duplicate candidates or a
    requested direction outside the linked set are rejected rather than
    silently skipped.
    """
    available = _available_ignore_directions(cfd_rows)
    out: list[str] = []
    for value in values:
        half_step = value in EXTREME_WIND_HALF_STEP_DIRECTIONS
        direction = (EXTREME_WIND_HALF_STEP_DIRECTIONS[value]
                     if half_step else value)
        if not half_step and not _is_integral(direction):
            raise LookupError(
                f"--extreme-wind-ignore-dirs 方向 {value:g} 不是库内整数方向或 "
                "八个 22.5 度扇区标签之一（无唯一候选；fail-closed，未写库）；"
                "该综合可用方向: "
                + ", ".join(_format_direction(d) for d in available))
        candidates = [r[0] for r in cfd_rows
                      if _float_token(r[1]) == direction]
        if len(candidates) != 1:
            raise LookupError(
                f"--extreme-wind-ignore-dirs 方向 {value:g}"
                f"{' (库内方向 ' + _format_direction(direction) + ')' if half_step else ''} "
                f"在本综合关联的 CFD 中命中 {len(candidates)} 个候选（必须唯一；"
                "fail-closed，未写库）；该综合可用方向: "
                + ", ".join(_format_direction(d) for d in available))
        if candidates[0] not in out:
            out.append(candidates[0])
    return out


def _read_source_ignore_cfd_ids(db: str, source_id: str) -> list[str]:
    """Source ignored rows are copied row by row, with source integrity guards."""
    rows = _rows(db, (
        "SELECT d.CFD_Id, CASE WHEN ac.CFD_Id IS NULL THEN 0 ELSE 1 END "
        "FROM dbo." + IGNORED_DIRECTIONS_TABLE + " d "
        "LEFT JOIN dbo.WRAAnalysis_CFDs ac ON ac.WRAAnalysis_Id=d.WRAAnalysis_Id "
        "AND ac.CFD_Id=d.CFD_Id WHERE d.WRAAnalysis_Id=" + _lit(source_id) +
        " ORDER BY d.CFD_Id;"))
    ids = [r[0] for r in rows]
    if not ids:
        return []
    if len(set(ids)) != len(ids):
        raise LookupError(
            f"克隆源的极风忽略方向有重复 CFD_Id（fail-closed，未写库）")
    outside = [r[0] for r in rows if not _bool_token(r[1])]
    if outside:
        raise LookupError(
            "克隆源的极风忽略方向引用了未关联 CFD: " + ", ".join(outside[:3]) +
            "（fail-closed，未写库）")
    return ids


def _extreme_wind_enabled(literal: Any) -> bool:
    """Effective Global_ComputeExtremeWind from a parameter literal (NULL -> off)."""
    value = _int_token(literal)
    return value == 1


def _guard_ignore_dirs_enabled(enabled: bool, ignored_ids: list[str]) -> Optional[mw.ImportResult]:
    if ignored_ids and not enabled:
        return mw.ImportResult(
            False, mw.ImportCode.INPUT,
            "Global_ComputeExtremeWind=0 时不能写极风忽略方向（数据层允许但业务无效果，"
            "fail-closed，未写库）；请先启用 --compute-extreme-wind 1 或清空忽略方向")
    return None


def _ignore_dir_statements(analysis_lit: str, cfd_ids: list[str]) -> tuple[list[str], str]:
    """INSERTs plus the FK-safe rollback DELETE (ASCII-only SQL)."""
    inserts = [f"INSERT INTO dbo.{IGNORED_DIRECTIONS_TABLE} "
               f"(WRAAnalysis_Id, CFD_Id) VALUES ({analysis_lit}, {_lit(cfd_id)});"
               for cfd_id in cfd_ids]
    delete = (f"DELETE FROM dbo.{IGNORED_DIRECTIONS_TABLE} "
              f"WHERE WRAAnalysis_Id={analysis_lit};")
    return inserts, delete


def _verify_ignore_dirs(db: str, analysis_lit: str,
                         expected_ids: list[str]) -> bool:
    """Exact (WRAAnalysis_Id, CFD_Id) count and set equality."""
    rows = _rows(db, (
        "SELECT CFD_Id FROM dbo." + IGNORED_DIRECTIONS_TABLE +
        " WHERE WRAAnalysis_Id=" + analysis_lit + ";"))
    got = [r[0] for r in rows]
    return (len(got) == len(expected_ids)
            and sorted(got) == sorted(expected_ids))


# --- P1-4: single weighting zone / trust coefficients -----------------------

def _split_zone_tokens(values: Any) -> list[str]:
    """逗号/分号分隔的用户文本 -> 非空 token 列表（权重键与元素名共用）。"""
    raw_items = values if isinstance(values, (list, tuple)) else [values]
    out: list[str] = []
    for item in raw_items:
        if item is None:
            continue
        for token in re.split(r"[,;]", str(item)):
            token = token.strip()
            if token:
                out.append(token)
    return out


def _parse_zone_weights(values: Any,
                        issues: list[mw.ImportIssue]) -> dict[str, float]:
    """`测风塔=权重` token -> {选择器: 权重}（有限且 >=0；重复键 fail-closed）。

    选择器要到 build 阶段读到本综合的测风塔气象配置才能解析；这里只做格式/数值校验。
    """
    out: dict[str, float] = {}
    for token in _split_zone_tokens(values):
        if "=" not in token:
            issues.append(mw.ImportIssue(
                mw.ImportCode.INPUT,
                f"--weighting-zone-weights 格式错误（必须为 测风塔=权重）: {token}"))
            continue
        selector, _, raw = token.partition("=")
        selector, raw = selector.strip(), raw.strip()
        if not selector or not raw:
            issues.append(mw.ImportIssue(
                mw.ImportCode.INPUT,
                f"--weighting-zone-weights 两侧都不能为空: {token}"))
            continue
        try:
            value = float(raw)
        except (TypeError, ValueError):
            issues.append(mw.ImportIssue(
                mw.ImportCode.INPUT,
                f"--weighting-zone-weights 权重必须是数值: {token}"))
            continue
        if not math.isfinite(value):
            issues.append(mw.ImportIssue(
                mw.ImportCode.INPUT,
                f"--weighting-zone-weights 权重必须是有限数: {token}"))
            continue
        if value < 0:
            issues.append(mw.ImportIssue(
                mw.ImportCode.INPUT,
                f"--weighting-zone-weights 权重必须为非负数: {token}"))
            continue
        if selector in out:
            issues.append(mw.ImportIssue(
                mw.ImportCode.INPUT,
                f"--weighting-zone-weights 重复指定同一测风塔 {selector}"
                "（不允许后写覆盖先写）"))
            continue
        out[selector] = value
    return out


def _parse_zone_elements(values: Any,
                         issues: list[mw.ImportIssue]) -> list[str]:
    """逗号/分号分隔的元素名 -> 去重列表（重复即 INPUT，不允许后写覆盖先写）。"""
    out: list[str] = []
    seen: set[str] = set()
    for token in _split_zone_tokens(values):
        if token in seen:
            issues.append(mw.ImportIssue(
                mw.ImportCode.INPUT,
                f"--weighting-zone-elements 重复指定同一元素 {token}"
                "（不允许后写覆盖先写）"))
            continue
        seen.add(token)
        out.append(token)
    return out


def _text_from_literal(literal: str) -> Optional[str]:
    """把 `_sql_text`/`_sql_text_or_null` 生成的字面量还原成文本（只用于 payload）。

    支持 hex CONVERT 与 N'...' 两种形状；NULL -> None。不参与库内比较，
    反向还原失败也不影响写入（只是 payload 里少一个可读值）。
    """
    raw = (literal or "").strip()
    if raw.upper() == "NULL":
        return None
    prefix = "CONVERT(nvarchar(max), 0x"
    if raw.upper().startswith(prefix.upper()):
        hex_part = raw[len(prefix):]
        if hex_part.endswith(")"):
            hex_part = hex_part[:-1]
        try:
            return bytes.fromhex(hex_part).decode("utf-16-le")
        except ValueError:
            return None
    if raw.startswith("N'") and raw.endswith("'") and len(raw) >= 3:
        return raw[2:-1].replace("''", "'")
    return raw


def _zone_candidates_text(candidates: list[dict]) -> str:
    return ", ".join("%s(%s)" % (c.get("label") or "?", c.get("element_id") or "?")
                     for c in candidates)


def _match_weight_selector(selector: str, candidates: list[dict],
                           what: str) -> dict:
    """权重键 -> 唯一测风塔气象配置；0/多候选都带候选列表 fail-closed。"""
    hits = [c for c in candidates
            if selector in (c.get("label"), c.get("element_id"))]
    available = _zone_candidates_text(candidates) or "（无）"
    if not hits:
        raise LookupError(
            f"{what} 键 {selector} 无法解析到本综合的测风塔气象配置（0 个候选；"
            f"fail-closed，未写库）；可用: {available}")
    if len(hits) > 1:
        raise LookupError(
            f"{what} 键 {selector} 命中 {len(hits)} 个测风塔气象配置候选（必须唯一；"
            f"fail-closed，未写库）: {_zone_candidates_text(hits)}")
    return hits[0]


def _match_zone_element(selector: str, candidates: list[dict],
                        what: str) -> dict:
    """元素名 -> 唯一元素快照；0/多候选都带候选列表 fail-closed。"""
    hits = [c for c in candidates
            if selector in (c.get("label"), c.get("element_id"))]
    available = _zone_candidates_text(candidates) or "（无）"
    if not hits:
        raise LookupError(
            f"{what} 元素 {selector} 无法解析到本综合的 WRAAnalysisElements"
            f"（0 个候选；fail-closed，未写库）；可用: {available}")
    if len(hits) > 1:
        raise LookupError(
            f"{what} 元素 {selector} 命中 {len(hits)} 个元素候选（必须唯一；"
            f"fail-closed，未写库）: {_zone_candidates_text(hits)}")
    return hits[0]


def _plan_explicit_weighting_zone(spec: "SynthesisSpec",
                                  config_candidates: list[dict],
                                  element_candidates: list[dict],
                                  cpm_counts: dict[str, int]) -> dict:
    """校验显式 --weighting-zone-* 的名称解析并冻结单组计划（不读写库）。

    权重键 = 测风塔配置显示名（元素 label 或 Element_Id）——仓库既有 seed/clone
    命名口径；元素名 = 元素快照的 label 或 Element_Id。
    """
    weights: list[dict] = []
    seen_cc: set[str] = set()
    for selector, value in spec.weighting_zone_weights.items():
        target = _match_weight_selector(selector, config_candidates,
                                        "--weighting-zone-weights")
        cc_id = target["cc_id"]
        if cc_id in seen_cc:
            raise LookupError(
                f"--weighting-zone-weights 的多个键解析到同一测风塔气象配置 {cc_id}"
                "（fail-closed，未写库）")
        seen_cc.add(cc_id)
        weights.append({"selector": selector,
                        "climatology_configuration_id": cc_id,
                        "weight": float(value)})
    element_ids: list[str] = []
    element_labels: list[str] = []
    seen_element: set[str] = set()
    for selector in spec.weighting_zone_elements:
        target = _match_zone_element(selector, element_candidates,
                                     "--weighting-zone-elements")
        new_id = target["new_element_id"]
        if new_id in seen_element:
            raise LookupError(
                f"--weighting-zone-elements 的多个名称解析到同一元素 {new_id}"
                "（fail-closed，未写库）")
        seen_element.add(new_id)
        if not cpm_counts.get(new_id):
            raise LookupError(
                f"--weighting-zone-elements 元素 {selector} 在本综合没有"
                " ComputationPointConfidenceMethod 计算点（无法划入组；"
                "fail-closed，未写库）")
        element_ids.append(new_id)
        element_labels.append(target.get("label") or selector)
    return {
        "zone_id": str(uuid.uuid4()),
        "name": spec.weighting_zone_name,
        "name_literal": _sql_text(spec.weighting_zone_name),
        "source": "explicit",
        "weights": weights,
        "element_ids": element_ids,
        "element_labels": element_labels,
        "cpm_rows": {e: int(cpm_counts[e]) for e in element_ids},
    }


def _guard_no_weighting_zones(db: str, analysis_lit: str) -> None:
    """一期单组：目标综合已有任何权重区行即 fail-closed（禁止叠加）。"""
    rows = _rows(db, "SELECT COUNT(*) FROM dbo." + WEIGHTING_ZONE_TABLE +
                 " WHERE WRAAnalysis_Id=" + analysis_lit + ";")
    if rows and int(rows[0][0]) != 0:
        raise LookupError(
            "目标综合已有 WRAAnalysisWeightingZone 行（一期只支持单组，禁止叠加；"
            "fail-closed，未写库）")


def _plan_source_weighting_zone(db: str, source_name: str, src_zone_id: str,
                                new_cc_ids: dict[str, str],
                                new_element_ids: dict[str, str],
                                cpm_rows: list[list[str]],
                                warnings: list[dict]) -> dict:
    """克隆源的 1 个权重区：Zone + 全部 Weight 行 + CPM 元素映射。

    任一权重行/CPM 元素映射缺失都 fail-closed，不写半套。
    """
    literal, err = _clone_literals_result(db, WEIGHTING_ZONE_TABLE,
                                          T_WEIGHTING_ZONE,
                                          "Id=" + _lit(src_zone_id), {})
    if err:
        raise LookupError(err.message)
    assert literal is not None
    weights: list[dict] = []
    seen_cc: set[str] = set()
    weight_rows = _rows(
        db, "SELECT Id, Weight, ClimatologyConfiguration_Id FROM dbo." +
        WEIGHTING_WEIGHT_TABLE + " WHERE Zone_Id=" + _lit(src_zone_id) +
        " ORDER BY ClimatologyConfiguration_Id, Id;")
    for row in weight_rows:
        src_cc = row[2]
        if src_cc in seen_cc:
            raise LookupError(
                f"克隆源 {source_name} 的权重行重复引用同一气象配置 {src_cc}"
                "（fail-closed，未写库）")
        seen_cc.add(src_cc)
        if src_cc not in new_cc_ids:
            raise LookupError(
                f"克隆源 {source_name} 的权重行引用了未克隆的气象配置 {src_cc}"
                "（映射缺失；fail-closed，未写库）")
        value = _float_token(row[1])
        if value is None or not math.isfinite(value):
            raise LookupError(
                f"克隆源 {source_name} 的权重行 {row[0]} 的 Weight 不是有限数"
                "（fail-closed，未写库）")
        weights.append({"selector": src_cc,
                        "climatology_configuration_id": new_cc_ids[src_cc],
                        "weight": value})
    if not weights:
        warnings.append({"message":
                         "克隆源的信任系数/权重区没有权重行，按源原样克隆空组"})
    assigned = _rows(
        db, "SELECT DISTINCT WRAAnalysisElement_Id FROM dbo."
            "WRAAnalysisComputationPointConfidenceMethod WHERE Zone_Id=" +
            _lit(src_zone_id) + ";")
    missing = [r[0] for r in assigned if r[0] not in new_element_ids]
    if missing:
        raise LookupError(
            "克隆源的权重区元素映射缺失: " + ", ".join(missing[:3]) +
            "（不在源元素快照内；fail-closed，未写库）")
    cpm_counts: dict[str, int] = {}
    for row in cpm_rows:
        token = row[3]
        if token is None or token.strip().upper() == "NULL":
            continue
        if token != src_zone_id:
            raise LookupError(
                "克隆源的计算点信任系数引用了未复制的权重区 " + token +
                "（fail-closed，未写库）")
        new_element = new_element_ids[row[4]]
        cpm_counts[new_element] = cpm_counts.get(new_element, 0) + 1
    assigned_new = [new_element_ids[r[0]] for r in assigned]
    if set(assigned_new) != set(cpm_counts):
        raise LookupError(
            "克隆源的权重区元素与计算点行列不一致（源数据自相矛盾；"
            "fail-closed，未写库）")
    if not assigned_new:
        warnings.append({"message":
                         "克隆源的信任系数/权重区没有元素，按源原样克隆空组"})
    return {
        "zone_id": str(uuid.uuid4()),
        "name": _text_from_literal(literal.get("Name", "NULL")) or "",
        "name_literal": literal.get("Name", "NULL"),
        "source": "source",
        "weights": weights,
        "element_ids": assigned_new,
        # 源克隆路径不额外查 Elements.Label；payload 用元素 Id 代替标签。
        "element_labels": list(assigned_new),
        "cpm_rows": cpm_counts,
    }


def _cpm_zone_literals(cpm_rows: list[list[str]], source_zone_id: str,
                       zone: Optional[dict],
                       new_element_ids: dict[str, str]) -> dict[str, str]:
    """克隆 CPM 行时的 Zone_Id 字面量：源组 -> 新组；显式新组按元素划入；其余 NULL。

    非 NULL 且无映射的 Zone_Id 会指向目标库不存在的行（FK 失败），必须提前 fail-closed。
    """
    new_zone_id = zone["zone_id"] if zone else ""
    explicit = (set(zone["element_ids"])
                if zone and zone["source"] == "explicit" else set())
    out: dict[str, str] = {}
    for row in cpm_rows:
        token = row[3]
        new_element = new_element_ids[row[4]]
        if token is None or token.strip().upper() == "NULL":
            out[row[0]] = (_lit(new_zone_id) if new_element in explicit else "NULL")
        elif source_zone_id and token == source_zone_id and new_zone_id:
            out[row[0]] = _lit(new_zone_id)
        else:
            raise LookupError(
                "克隆源的计算点信任系数引用了未复制的权重区 " + token +
                "（fail-closed，未写库）")
    return out


def _weighting_zone_statements(analysis_lit: str, zone: dict) -> list[str]:
    """1 行 Zone + N 行 Weight（ASCII-only SQL）。"""
    zone_lit = _lit(zone["zone_id"])
    stmts = [
        "INSERT INTO dbo.%s (Id, Name, WRAAnalysis_Id) VALUES (%s, %s, %s);"
        % (WEIGHTING_ZONE_TABLE, zone_lit, zone["name_literal"], analysis_lit),
    ]
    for weight in zone["weights"]:
        stmts.append(
            "INSERT INTO dbo.%s (Id, Weight, ClimatologyConfiguration_Id, Zone_Id) "
            "VALUES (%s, %s, %s, %s);"
            % (WEIGHTING_WEIGHT_TABLE, _lit(str(uuid.uuid4())),
               _num(weight["weight"]),
               _lit(weight["climatology_configuration_id"]), zone_lit))
    return stmts


def _weighting_zone_update_statements(zone: dict) -> list[str]:
    """把目标元素全部 CPM 计算点划入新组（每元素一条 UPDATE）。"""
    zone_lit = _lit(zone["zone_id"])
    return [
        "UPDATE dbo.WRAAnalysisComputationPointConfidenceMethod "
        "SET Zone_Id=%s WHERE WRAAnalysisElement_Id=%s;"
        % (zone_lit, _lit(element_id))
        for element_id in zone["element_ids"]]


def _weighting_zone_rollback_statements(zone: dict) -> list[str]:
    """FK 安全序：先删 Weight 行再删 Zone 行；调用点必须已删除 CPM 行。"""
    zone_lit = _lit(zone["zone_id"])
    return [
        "DELETE FROM dbo.%s WHERE Zone_Id=%s;" % (WEIGHTING_WEIGHT_TABLE, zone_lit),
        "DELETE FROM dbo.%s WHERE Id=%s;" % (WEIGHTING_ZONE_TABLE, zone_lit),
    ]


def _verify_weighting_zone(db: str, plan: "WritePlan",
                           analysis_lit: str) -> tuple[dict[str, bool], int]:
    """写后校验：Zone 行 + (Zone, Climatology) Weight 集合 + CPM 元素集合/行数。"""
    zone_id = getattr(plan, "weighting_zone_id", "") or ""
    if not zone_id:
        return {}, 0
    checks: dict[str, bool] = {}
    zone_lit = _lit(zone_id)
    name_literal = getattr(plan, "weighting_zone_name_literal", "") or "NULL"
    name_cond = ("Name IS NULL" if name_literal.strip().upper() == "NULL"
                 else "Name=" + name_literal)
    zone_count = _rows(db, (
        "SELECT COUNT(*) FROM dbo." + WEIGHTING_ZONE_TABLE + " WHERE Id=" +
        zone_lit + " AND WRAAnalysis_Id=" + analysis_lit + " AND " + name_cond + ";"))
    checks["weighting_zone_row"] = int(zone_count[0][0]) == 1

    weight_rows = _rows(db, (
        "SELECT ClimatologyConfiguration_Id, Weight FROM dbo." +
        WEIGHTING_WEIGHT_TABLE + " WHERE Zone_Id=" + zone_lit + ";"))
    got: dict[str, list[str]] = {}
    for row in weight_rows:
        got.setdefault(row[0], []).append(row[1])
    expected = list(getattr(plan, "weighting_zone_weights", []) or [])
    weight_ok = (len(weight_rows) == len(expected)
                 and all(len(values) == 1 for values in got.values()))
    if weight_ok:
        expected_map = {w["climatology_configuration_id"]: float(w["weight"])
                        for w in expected}
        weight_ok = set(got) == set(expected_map)
        if weight_ok:
            for cc_id, values in got.items():
                if not _token_matches(values[0], _num(expected_map[cc_id])):
                    weight_ok = False
                    break
    checks["weighting_zone_weights"] = weight_ok

    cpm = _rows(db, (
        "SELECT WRAAnalysisElement_Id, COUNT(*) FROM dbo."
        "WRAAnalysisComputationPointConfidenceMethod WHERE Zone_Id=" + zone_lit +
        " GROUP BY WRAAnalysisElement_Id;"))
    got_counts = {row[0]: int(row[1]) for row in cpm}
    expected_counts = {k: int(v) for k, v in
                       (getattr(plan, "weighting_zone_cpm_rows", {}) or {}).items()}
    checks["weighting_zone_elements"] = got_counts == expected_counts
    return checks, sum(got_counts.values())


def _verify_wohler_exponent(db: str, plan: "WritePlan") -> Optional[bool]:
    """--wohler-exponent 的写后回读：计划冻结的认证行必须逐行等于目标值。

    返回 None = 本次未指定（不产生检查项）；False = 有行缺失/不等于目标值。
    """
    ids = list(getattr(plan, "wohler_cert_ids", []) or [])
    if not ids:
        return None
    expected = getattr(plan.spec, "wohler_exponent", None)
    if expected is None:
        return False
    got = _rows(db, (
        "SELECT COUNT(*) FROM dbo.WTTypeCertification WHERE Id IN ("
        + ",".join(_lit(i) for i in ids) + ") AND WohlerExponent IS NOT NULL "
        "AND ABS(CONVERT(float, WohlerExponent) - " + _num(expected) + ") < 0.000001;"))
    return int(got[0][0]) == len(ids)


class SynthesisSpec:
    """综合对象输入参数（综合6 表单口径；未显式给定的表单字段用表单默认）。"""

    def __init__(self, site: str, case: Optional[str] = None, name: Optional[str] = None,
                 description: Optional[str] = None, clone_from: Optional[str] = None,
                 configuration: str = DEFAULT_CONFIGURATION,
                 stability: Optional[int] = None,
                 density: Optional[float] = None, altitude: Optional[float] = None,
                 sector_step: Optional[float] = None,
                 use_turbulence: Optional[bool] = None, compute_profiles: Optional[bool] = None,
                 compute_wake: Optional[bool] = None, compute_curtailment: Optional[bool] = None,
                 compute_temporal: Optional[bool] = None,
                 compute_iec: Optional[bool] = None,
                 compute_extreme_wind: Optional[bool] = None,
                 height: Optional[float] = None,
                 clear_extreme_wind_reference: bool = False,
                 seed: bool = False,
                 reference_climatology: Optional[str] = None,
                 reference_element: Optional[str] = None,
                 computation_id_from: Optional[str] = None,
                 large_park_z0: float = DEFAULT_LARGE_PARK_Z0,
                 extreme_wind_reference: Optional[str] = None,
                 wind_turbine_type: Optional[str] = None,
                 parallel_core: Optional[int] = None,
                 wake_mapping_computation: Optional[int] = None,
                 wake_large_park_computation: Optional[int] = None,
                 strong_wind_threshold: Optional[float] = None,
                 rews_rotor_segments: Optional[int] = None,
                 extreme_wind_type: Optional[int] = None,
                 extreme_wind_speed: Optional[float] = None,
                 extreme_wind_speed_100_years: Optional[float] = None,
                 iec_turbulence_method: Optional[int] = None,
                 iec_alpha_sigma: Optional[float] = None,
                 iec_turbulence_curtailment_coeff: Optional[float] = None,
                 turbulence_max_coeff: Optional[float] = None,
                 turbulence_min_coeff: Optional[float] = None,
                 turbulence_power_density_threshold: Optional[float] = None,
                 matrix_dir_max: Optional[float] = None,
                 matrix_dir_step: Optional[float] = None,
                 matrix_speed_max: Optional[float] = None,
                 matrix_speed_min: Optional[float] = None,
                 matrix_speed_step: Optional[float] = None,
                 weibull_method_mapping: Optional[int] = None,
                 weibull_method_points: Optional[int] = None,
                 param: Optional[list[str]] = None,
                 params: Optional[list[str] | dict[str, Any]] = None,
                 # P2-7：新增参数一律追加到签名末尾，仓外按位置传参的调用方不会错位
                 # （旧位置在 wind_turbine_type 与 parallel_core 之间，见 2026-11-12 审核）。
                 element_type: Optional[list[str]] = None,
                 element_climatology: Optional[list[str]] = None,
                 element_height: Optional[list[str]] = None,
                 element_use_turbulence: Optional[list[str]] = None,
                 temporal_element: Optional[list[str]] = None,
                 extreme_wind_ignore_dirs: Optional[list[float]] = None,
                 # P1-4：单组信任系数/权重区（三个参数必须同时给或同时不给）
                 weighting_zone_name: Optional[str] = None,
                 weighting_zone_weights: Optional[list[str] | dict[str, Any]] = None,
                 weighting_zone_elements: Optional[list[str]] = None,
                 # P2-7 继续有效：新参数仍追加在签名末尾（本次 --allow-no-cfd-result）。
                 allow_no_cfd_result: bool = False,
                 # P2-7（2026-11-24）：--mapping-type（仅 seed），<绘图元素>=<机型>。
                 mapping_type: Optional[list[str]] = None,
                 # 2026-11-24（综合细节波）：--wohler-exponent 只改「风机元素」快照的
                 # WTTypeCertification.WohlerExponent（绘图元素快照原样不动）。
                 wohler_exponent: Optional[float] = None,
                 # 2026-11-24（W14）：--wt-type-version 只对 --seed 的 WRAWTType 快照
                 # 生效；Name/Id 精确匹配 dbo.WTTypeVersion。未给时保持 Name TOP1。
                 wt_type_version: Optional[str] = None,
                 # 2026-11-29（W29-A4）：逐元素机型版本（仅 --seed，可重复）：
                 # --element-version <风机元素>=<WTTypeVersion Name|Id>；
                 # --mapping-version <绘图元素>=<WTTypeVersion Name|Id>。未给出的元素/
                 # 绘图沿用 --wt-type-version；快照槽位 = (机型库 Id, 版本行 Id)。
                 element_version: Optional[list[str]] = None,
                 mapping_version: Optional[list[str]] = None) -> None:
        self.site = (site or "").strip()
        self.case = (case or "").strip() or None
        self.name = (name or "").strip() or None
        self.description = description
        self.clone_from = (clone_from or "").strip() or None
        self.configuration = (configuration or "").strip() or DEFAULT_CONFIGURATION
        self.stability = stability
        self.density = None if density is None else float(density)
        self.altitude = None if altitude is None else float(altitude)
        self.sector_step = None if sector_step is None else float(sector_step)
        self.use_turbulence = None if use_turbulence is None else bool(use_turbulence)
        self.compute_profiles = None if compute_profiles is None else bool(compute_profiles)
        self.compute_wake = None if compute_wake is None else bool(compute_wake)
        self.compute_curtailment = None if compute_curtailment is None else bool(compute_curtailment)
        self.compute_temporal = None if compute_temporal is None else bool(compute_temporal)
        self.compute_iec = compute_iec
        self.compute_extreme_wind = compute_extreme_wind
        self.height = None if height is None else float(height)
        self.clear_extreme_wind_reference = bool(clear_extreme_wind_reference)
        # --seed（首种子直建）：不克隆，参数来自 dbo.Parameters 默认键 + 表单旗。
        self.seed = bool(seed)
        self.reference_climatology = (reference_climatology or "").strip() or None
        self.reference_element = (reference_element or "").strip() or None
        self.computation_id_from = (computation_id_from or "").strip() or None
        self.large_park_z0 = float(large_park_z0)
        self.extreme_wind_reference = (extreme_wind_reference or "").strip() or None
        self.wind_turbine_type = (wind_turbine_type or "").strip() or None
        # --element-type（P1-2，仅 seed）：可重复的 <风机元素 label|Id>=<机型 名|Id>。
        # 解析结果落在 element_type_map（validate 填充），未提供时保持单机型行为。
        self.element_type: list[str] = [str(x) for x in (element_type or [])]
        self.element_type_map: dict[str, str] = {}
        # --element-climatology / --element-height / --element-use-turbulence
        # （P1-3 seed 侧，仅 seed）：按测风塔元素指定气象、高度与湍流开关。
        # 原始串保留在 *_raw 上，validate() 解析成 element_id 无关的 selector 映射，
        # build 阶段再按 label/Id 解析到元素（未知/重复在那里 fail-closed）。
        self.element_climatology: list[str] = [str(x) for x in (element_climatology or [])]
        self.element_height: list[str] = [str(x) for x in (element_height or [])]
        self.element_use_turbulence: list[str] = [str(x) for x in (element_use_turbulence or [])]
        self.temporal_element: list[str] = [str(x) for x in (temporal_element or [])]
        self.climatology_map: dict[str, str] = {}
        self.height_map: dict[str, float] = {}
        self.use_turbulence_map: dict[str, bool] = {}
        self.temporal_elements: list[str] = []
        if extreme_wind_ignore_dirs is None:
            self.extreme_wind_ignore_dirs_raw: list[str] = []
        elif isinstance(extreme_wind_ignore_dirs, (list, tuple)):
            self.extreme_wind_ignore_dirs_raw = [str(x) for x in extreme_wind_ignore_dirs]
        else:
            self.extreme_wind_ignore_dirs_raw = [str(extreme_wind_ignore_dirs)]
        self.extreme_wind_ignore_dirs: list[float] = []
        # --weighting-zone-*（P1-4）：raw 保留用户输入形态，validate() 解析；
        # 解析结果落在 weighting_zone_weights / weighting_zone_elements。
        self.weighting_zone_name = (weighting_zone_name or "").strip() or None
        if weighting_zone_weights is None:
            self.weighting_zone_weights_raw: list[str] = []
        elif isinstance(weighting_zone_weights, dict):
            self.weighting_zone_weights_raw = [
                f"{k}={v}" for k, v in weighting_zone_weights.items()]
        elif isinstance(weighting_zone_weights, (list, tuple)):
            self.weighting_zone_weights_raw = [str(x) for x in weighting_zone_weights]
        else:
            self.weighting_zone_weights_raw = [str(weighting_zone_weights)]
        if weighting_zone_elements is None:
            self.weighting_zone_elements_raw: list[str] = []
        elif isinstance(weighting_zone_elements, (list, tuple)):
            self.weighting_zone_elements_raw = [str(x) for x in weighting_zone_elements]
        else:
            self.weighting_zone_elements_raw = [str(weighting_zone_elements)]
        self.weighting_zone_weights: dict[str, float] = {}
        self.weighting_zone_elements: list[str] = []
        self.parallel_core = None if parallel_core is None else int(parallel_core)
        self.wake_mapping_computation = None if wake_mapping_computation is None else int(wake_mapping_computation)
        self.wake_large_park_computation = None if wake_large_park_computation is None else int(wake_large_park_computation)
        self.strong_wind_threshold = None if strong_wind_threshold is None else float(strong_wind_threshold)
        self.rews_rotor_segments = None if rews_rotor_segments is None else int(rews_rotor_segments)
        self.extreme_wind_type = None if extreme_wind_type is None else int(extreme_wind_type)
        self.extreme_wind_speed = None if extreme_wind_speed is None else float(extreme_wind_speed)
        self.extreme_wind_speed_100_years = None if extreme_wind_speed_100_years is None else float(extreme_wind_speed_100_years)
        self.iec_turbulence_method = None if iec_turbulence_method is None else int(iec_turbulence_method)
        self.iec_alpha_sigma = None if iec_alpha_sigma is None else float(iec_alpha_sigma)
        self.iec_turbulence_curtailment_coeff = None if iec_turbulence_curtailment_coeff is None else float(iec_turbulence_curtailment_coeff)
        self.turbulence_max_coeff = None if turbulence_max_coeff is None else float(turbulence_max_coeff)
        self.turbulence_min_coeff = None if turbulence_min_coeff is None else float(turbulence_min_coeff)
        self.turbulence_power_density_threshold = None if turbulence_power_density_threshold is None else float(turbulence_power_density_threshold)
        self.matrix_dir_max = None if matrix_dir_max is None else float(matrix_dir_max)
        self.matrix_dir_step = None if matrix_dir_step is None else float(matrix_dir_step)
        self.matrix_speed_max = None if matrix_speed_max is None else float(matrix_speed_max)
        self.matrix_speed_min = None if matrix_speed_min is None else float(matrix_speed_min)
        self.matrix_speed_step = None if matrix_speed_step is None else float(matrix_speed_step)
        self.weibull_method_mapping = None if weibull_method_mapping is None else int(weibull_method_mapping)
        self.weibull_method_points = None if weibull_method_points is None else int(weibull_method_points)
        raw_params: list[str] = []
        if param:
            raw_params.extend(param)
        if params:
            if isinstance(params, dict):
                raw_params.extend([f"{k}={v}" for k, v in params.items()])
            elif isinstance(params, (list, tuple)):
                raw_params.extend(params)
        self.param: list[str] = list(raw_params)
        self.param_overrides: dict[str, Any] = {}
        # --allow-no-cfd-result：刻意建空综合做占位时的显式逃生口。只跳过「至少一个
        # 完整结果」这条判定；探针读不到（DB_GUARD/unknown）依旧 fail-closed。
        self.allow_no_cfd_result = bool(allow_no_cfd_result)
        # --mapping-type（仅 seed，可重复）：<绘图元素 label|Id>=<机型 名|Id>。
        # 每个绘图元素（MTDElementMapping）在本综合内建一套**独立**的 WRAWTType 快照，
        # 并挂为该绘图的默认机型（生产金样 综合1/3 形状）。未给时只有单机型配置才
        # 自动挂唯一机型；多机型未指定即 fail-closed（不猜）。
        self.mapping_type: list[str] = [str(x) for x in (mapping_type or [])]
        self.mapping_type_map: dict[str, str] = {}
        # --wohler-exponent：仅在显式给定时改写风机元素快照的认证行；克隆/首种子
        # 都支持（生产口径：综合2/3 复制综合1 后只改这一列）。
        self.wohler_exponent = (None if wohler_exponent is None
                                else float(wohler_exponent))
        self.wt_type_version = (wt_type_version or "").strip() or None
        # --element-version / --mapping-version（W29-A4，仅 seed）：原始串保留，
        # validate() 解析成选择器映射；元素/绘图是否存在、版本是否属于所选机型
        # 要等 build 阶段读到配置元素与机型库才知道（那里 fail-closed）。
        self.element_version: list[str] = [str(x) for x in (element_version or [])]
        self.element_version_map: dict[str, str] = {}
        self.mapping_version: list[str] = [str(x) for x in (mapping_version or [])]
        self.mapping_version_map: dict[str, str] = {}

    @staticmethod
    def _parse_seed_pairs(items: list[str], flag: str,
                          issues: list[mw.ImportIssue],
                          noun: str = "测风塔") -> dict[str, str]:
        """`<元素>=<值>` 可重复参数 → {元素选择器: 值}（不改写、不猜，重复即拒）。

        元素选择器（label 或 Id）在 build 阶段才解析到具体元素；这里只做格式与重复
        校验，所以两条不同的选择器指向同一元素时要等 build 阶段按元素解析时才能发现
        （那里再 fail-closed）。
        """
        out: dict[str, str] = {}
        for item in items:
            if "=" not in item:
                issues.append(mw.ImportIssue(
                    mw.ImportCode.INPUT, f"{flag} 格式错误（必须为 元素=值）: {item}"))
                continue
            sel, _, value = item.partition("=")
            sel, value = sel.strip(), value.strip()
            if not sel or not value:
                issues.append(mw.ImportIssue(
                    mw.ImportCode.INPUT, f"{flag} 两侧都不能为空: {item}"))
                continue
            if sel in out:
                issues.append(mw.ImportIssue(
                    mw.ImportCode.INPUT,
                    f"{flag} 重复指定同一{noun} {sel}（不允许后写覆盖先写）"))
                continue
            out[sel] = value
        return out

    def validate(self) -> list[mw.ImportIssue]:
        issues: list[mw.ImportIssue] = []
        if not self.site:
            issues.append(mw.ImportIssue(mw.ImportCode.INPUT, "site 必填（站点 Name 或 Id）"))
        self.extreme_wind_ignore_dirs = _parse_ignore_dirs(
            self.extreme_wind_ignore_dirs_raw, issues)
        if self.stability is not None and self.stability < 0:
            issues.append(mw.ImportIssue(mw.ImportCode.INPUT, "--stability 必须为非负整数"))
        for key, value in (("density", self.density), ("altitude", self.altitude),
                           ("sector-step", self.sector_step)):
            if value is not None and value < 0:
                issues.append(mw.ImportIssue(mw.ImportCode.INPUT, f"--{key} 必须为非负数"))
        if self.height is not None and self.height < 0:
            issues.append(mw.ImportIssue(mw.ImportCode.INPUT, "--height 必须为非负数"))
        if self.large_park_z0 < 0:
            issues.append(mw.ImportIssue(mw.ImportCode.INPUT, "--large-park-z0 必须为非负数"))
        if self.parallel_core is not None and self.parallel_core < 1:
            issues.append(mw.ImportIssue(mw.ImportCode.INPUT, "--parallel-core 必须为正整数"))
        if self.wake_mapping_computation is not None and self.wake_mapping_computation not in (0, 1):
            issues.append(mw.ImportIssue(mw.ImportCode.INPUT, "--wake-mapping-computation 只能是 0 或 1"))
        if self.wake_large_park_computation is not None and self.wake_large_park_computation not in (0, 1):
            issues.append(mw.ImportIssue(mw.ImportCode.INPUT, "--wake-large-park-computation 只能是 0 或 1"))
        if self.strong_wind_threshold is not None and self.strong_wind_threshold < 0:
            issues.append(mw.ImportIssue(mw.ImportCode.INPUT, "--strong-wind-threshold 必须为非负数"))
        if self.rews_rotor_segments is not None and self.rews_rotor_segments < 1:
            issues.append(mw.ImportIssue(mw.ImportCode.INPUT, "--rews-rotor-segments 必须为正整数"))
        if self.extreme_wind_type is not None and self.extreme_wind_type not in (0, 1):
            issues.append(mw.ImportIssue(mw.ImportCode.INPUT, "--extreme-wind-type 只能是 0 或 1"))
        if self.extreme_wind_speed is not None and self.extreme_wind_speed < 0 and abs(self.extreme_wind_speed - (-1.0)) > 1e-6:
            issues.append(mw.ImportIssue(mw.ImportCode.INPUT, "--extreme-wind-speed 必须为非负数（或 -1 哨兵值）"))
        if self.extreme_wind_speed_100_years is not None and self.extreme_wind_speed_100_years < 0 and abs(self.extreme_wind_speed_100_years - (-1.0)) > 1e-6:
            issues.append(mw.ImportIssue(mw.ImportCode.INPUT, "--extreme-wind-speed-100-years 必须为非负数（或 -1 哨兵值）"))
        if self.iec_turbulence_method is not None and self.iec_turbulence_method < 0:
            issues.append(mw.ImportIssue(mw.ImportCode.INPUT, "--iec-turbulence-method 必须为非负整数"))
        if self.iec_alpha_sigma is not None and self.iec_alpha_sigma < 0:
            issues.append(mw.ImportIssue(mw.ImportCode.INPUT, "--iec-alpha-sigma 必须为非负数"))
        if self.iec_turbulence_curtailment_coeff is not None and self.iec_turbulence_curtailment_coeff < 0:
            issues.append(mw.ImportIssue(mw.ImportCode.INPUT, "--iec-turbulence-curtailment-coeff 必须为非负数"))
        for k, v in (("turbulence-max-coeff", self.turbulence_max_coeff),
                    ("turbulence-min-coeff", self.turbulence_min_coeff),
                    ("turbulence-power-density-threshold", self.turbulence_power_density_threshold)):
            if v is not None and v < 0:
                issues.append(mw.ImportIssue(mw.ImportCode.INPUT, f"--{k} 必须为非负数"))
        if self.matrix_dir_max is not None:
            problem = mup_direction_grid.direction_max_problem(self.matrix_dir_max)
            if problem:
                issues.append(mw.ImportIssue(
                    mw.ImportCode.INPUT, "--matrix-dir-max " + problem))
        if self.matrix_dir_step is not None:
            problem = mup_direction_grid.direction_step_problem(self.matrix_dir_step)
            if problem:
                issues.append(mw.ImportIssue(
                    mw.ImportCode.INPUT, "--matrix-dir-step " + problem))
        if self.matrix_speed_max is not None and self.matrix_speed_max <= 0:
            issues.append(mw.ImportIssue(mw.ImportCode.INPUT, "--matrix-speed-max 必须为正数"))
        if self.matrix_speed_min is not None and self.matrix_speed_min < 0:
            issues.append(mw.ImportIssue(mw.ImportCode.INPUT, "--matrix-speed-min 必须为非负数"))
        if self.matrix_speed_min is not None and self.matrix_speed_max is not None and self.matrix_speed_min >= self.matrix_speed_max:
            issues.append(mw.ImportIssue(mw.ImportCode.INPUT, "--matrix-speed-min 必须小于 --matrix-speed-max"))
        if self.matrix_speed_step is not None and self.matrix_speed_step <= 0:
            issues.append(mw.ImportIssue(mw.ImportCode.INPUT, "--matrix-speed-step 必须为正数"))
        if self.weibull_method_mapping is not None and self.weibull_method_mapping < 0:
            issues.append(mw.ImportIssue(mw.ImportCode.INPUT, "--weibull-method-mapping 必须为非负整数"))
        # 2026-12-04 内网：Weibull_MethodPoints=0（0 个拟合点）单独即可让综合失败；
        # 拟合点数没有「0 个点」的业务含义，None 才表示继承。
        if self.weibull_method_points is not None and self.weibull_method_points < 1:
            issues.append(mw.ImportIssue(mw.ImportCode.INPUT, "--weibull-method-points 必须为正整数（≥1；默认 3）"))
        if self.wohler_exponent is not None and self.wohler_exponent <= 0:
            issues.append(mw.ImportIssue(
                mw.ImportCode.INPUT, "--wohler-exponent 必须为正数（S-N 曲线斜率参数）"))
        # --wt-type-version 只对 seed 新建的 WRAWTType 快照有效。克隆路径的版本
        # 来自克隆源，不能在这里替换；用独立错误，避免落入泛化的「仅 seed」提示。
        if self.wt_type_version and self.clone_from:
            issues.append(mw.ImportIssue(
                mw.ImportCode.INPUT,
                "--wt-type-version 与 --clone-from 不能同时使用：克隆综合的 "
                "WRAWTType.Version 来自克隆源；换版本请走 --seed"))
        elif self.wt_type_version and not self.seed:
            issues.append(mw.ImportIssue(
                mw.ImportCode.INPUT,
                "--wt-type-version 只在 --seed 下有效（克隆路径的版本来自克隆源）"))
        # W29-A4：逐元素版本同样只作用于 seed 新建的 WRAWTType 快照；克隆路径的
        # 版本来自克隆源，两个 flag 与 --wt-type-version 同口径（独立错误文案）。
        for flag, values in (("--element-version", self.element_version),
                             ("--mapping-version", self.mapping_version)):
            if values and self.clone_from:
                issues.append(mw.ImportIssue(
                    mw.ImportCode.INPUT,
                    f"{flag} 与 --clone-from 不能同时使用：克隆综合的 WRAWTType.Version "
                    "来自克隆源；换版本请走 --seed"))
            elif values and not self.seed:
                issues.append(mw.ImportIssue(
                    mw.ImportCode.INPUT,
                    f"{flag} 只在 --seed 下有效（克隆路径的版本来自克隆源）"))
        seed_only = (("reference_climatology", self.reference_climatology),
                     ("reference_element", self.reference_element),
                     ("computation_id_from", self.computation_id_from),
                     ("extreme_wind_reference", self.extreme_wind_reference),
                     ("wind_turbine_type", self.wind_turbine_type),
                     ("element_type", self.element_type),
                     ("mapping_type", self.mapping_type),
                     ("element_climatology", self.element_climatology),
                     ("element_height", self.element_height),
                     ("element_use_turbulence", self.element_use_turbulence),
                     ("temporal_element", self.temporal_element))
        if self.seed:
            if self.clone_from:
                issues.append(mw.ImportIssue(mw.ImportCode.INPUT,
                                             "--seed 与 --clone-from 互斥（首种子不克隆）"))
            if not self.reference_climatology:
                issues.append(mw.ImportIssue(mw.ImportCode.INPUT,
                                             "--seed 必填 --reference-climatology（气象参考名）"))
        else:
            for key, value in seed_only:
                if value:
                    issues.append(mw.ImportIssue(
                        mw.ImportCode.INPUT, f"--{key.replace('_', '-')} 只在 --seed 下有效"))

        # --element-type（P1-2，仅 seed）：<风机元素 label|Id>=<机型 名|Id>
        self.element_type_map = {}
        if self.element_type:
            if self.wind_turbine_type:
                issues.append(mw.ImportIssue(
                    mw.ImportCode.INPUT,
                    "--element-type 与 --wind-turbine-type 互斥（前者按元素指定机型，"
                    "同时给两套会打架）"))
            for item in self.element_type:
                if "=" not in item:
                    issues.append(mw.ImportIssue(
                        mw.ImportCode.INPUT, f"--element-type 格式错误（必须为 元素=机型）: {item}"))
                    continue
                elem_sel, _, wt_sel = item.partition("=")
                elem_sel, wt_sel = elem_sel.strip(), wt_sel.strip()
                if not elem_sel or not wt_sel:
                    issues.append(mw.ImportIssue(
                        mw.ImportCode.INPUT, f"--element-type 两侧都不能为空: {item}"))
                    continue
                if elem_sel in self.element_type_map:
                    issues.append(mw.ImportIssue(
                        mw.ImportCode.INPUT,
                        f"--element-type 重复指定同一元素 {elem_sel}（不允许后写覆盖先写）"))
                    continue
                self.element_type_map[elem_sel] = wt_sel

        # --mapping-type（仅 seed）：<绘图元素 label|Id>=<机型 名|Id>。
        # 绘图元素是否存在、两个选择器是否指向同一绘图要等 build 阶段才知道；这里只做
        # 格式/重复校验。可与 --element-type/--wind-turbine-type 同时出现：映射的是
        # 绘图默认机型，与风机元素机型是两套快照（生产金样 1:1）。
        self.mapping_type_map = {}
        if self.mapping_type:
            for item in self.mapping_type:
                if "=" not in item:
                    issues.append(mw.ImportIssue(
                        mw.ImportCode.INPUT, f"--mapping-type 格式错误（必须为 绘图=机型）: {item}"))
                    continue
                map_sel, _, wt_sel = item.partition("=")
                map_sel, wt_sel = map_sel.strip(), wt_sel.strip()
                if not map_sel or not wt_sel:
                    issues.append(mw.ImportIssue(
                        mw.ImportCode.INPUT, f"--mapping-type 两侧都不能为空: {item}"))
                    continue
                if map_sel in self.mapping_type_map:
                    issues.append(mw.ImportIssue(
                        mw.ImportCode.INPUT,
                        f"--mapping-type 重复指定同一绘图元素 {map_sel}（不允许后写覆盖先写）"))
                    continue
                self.mapping_type_map[map_sel] = wt_sel

        # --element-version / --mapping-version（W29-A4，仅 seed）：格式/重复在这里
        # 收口；元素/绘图选择器是否存在、版本是否属于该元素最终选中的机型，要等
        # build 阶段读到配置元素与机型库（那里 fail-closed，不猜默认版本）。
        self.element_version_map = self._parse_seed_pairs(
            self.element_version, "--element-version", issues, noun="风机元素")
        self.mapping_version_map = self._parse_seed_pairs(
            self.mapping_version, "--mapping-version", issues, noun="绘图元素")

        # --element-climatology / --element-height / --element-use-turbulence /
        # --temporal-element（P1-3 seed 侧，仅 --seed）：格式、重复、取值合法性在这里
        # 收口；元素选择器是否存在要等 build 阶段读到配置元素才知道。
        self.climatology_map = self._parse_seed_pairs(
            self.element_climatology, "--element-climatology", issues)
        self.height_map = {}
        raw_heights = self._parse_seed_pairs(
            self.element_height, "--element-height", issues)
        for elem_sel, value in raw_heights.items():
            try:
                meters = float(value)
            except ValueError:
                issues.append(mw.ImportIssue(
                    mw.ImportCode.INPUT,
                    f"--element-height 的值必须是数值米: {elem_sel}={value}"))
                continue
            if meters < 0:
                issues.append(mw.ImportIssue(
                    mw.ImportCode.INPUT,
                    f"--element-height 必须为非负数: {elem_sel}={value}"))
                continue
            self.height_map[elem_sel] = meters
        self.use_turbulence_map = {}
        raw_ti = self._parse_seed_pairs(
            self.element_use_turbulence, "--element-use-turbulence", issues)
        for elem_sel, value in raw_ti.items():
            low = value.strip().lower()
            if low in ("true", "1"):
                self.use_turbulence_map[elem_sel] = True
            elif low in ("false", "0"):
                self.use_turbulence_map[elem_sel] = False
            else:
                issues.append(mw.ImportIssue(
                    mw.ImportCode.INPUT,
                    f"--element-use-turbulence 只能是 true/false: {elem_sel}={value}"))
        self.temporal_elements = []
        seen_temporal: set[str] = set()
        for item in self.temporal_element:
            sel = str(item).strip()
            if not sel:
                issues.append(mw.ImportIssue(
                    mw.ImportCode.INPUT, "--temporal-element 不能为空"))
                continue
            if sel in seen_temporal:
                issues.append(mw.ImportIssue(
                    mw.ImportCode.INPUT,
                    f"--temporal-element 重复指定同一测风塔 {sel}（不允许后写覆盖先写）"))
                continue
            seen_temporal.add(sel)
            self.temporal_elements.append(sel)
        if self.seed and self.temporal_elements and not self.compute_temporal:
            issues.append(mw.ImportIssue(
                mw.ImportCode.INPUT,
                "--temporal-element 只在 --compute-temporal 打开时有效"
                "（未打开就不做时序合成，也就没有参与塔可选）"))

        # --weighting-zone-*（P1-4）：三个参数必须同时给或同时不给；名称/权重/元素
        # 的解析在这里收口，名称解析（测风塔/元素是否在本综合里）要等 build 阶段。
        self.weighting_zone_weights = {}
        self.weighting_zone_elements = []
        zone_requested = bool(self.weighting_zone_name
                              or self.weighting_zone_weights_raw
                              or self.weighting_zone_elements_raw)
        if zone_requested:
            missing = []
            if not self.weighting_zone_name:
                missing.append("--weighting-zone-name")
            if not self.weighting_zone_weights_raw:
                missing.append("--weighting-zone-weights")
            if not self.weighting_zone_elements_raw:
                missing.append("--weighting-zone-elements")
            if missing:
                issues.append(mw.ImportIssue(
                    mw.ImportCode.INPUT,
                    "信任系数/权重区参数必须同时给出（--weighting-zone-name / "
                    "--weighting-zone-weights / --weighting-zone-elements）；缺少: "
                    + ", ".join(missing)))
            else:
                self.weighting_zone_weights = _parse_zone_weights(
                    self.weighting_zone_weights_raw, issues)
                if not self.weighting_zone_weights:
                    issues.append(mw.ImportIssue(
                        mw.ImportCode.INPUT,
                        "--weighting-zone-weights 至少要有一行 测风塔=权重"))
                self.weighting_zone_elements = _parse_zone_elements(
                    self.weighting_zone_elements_raw, issues)
                if not self.weighting_zone_elements:
                    issues.append(mw.ImportIssue(
                        mw.ImportCode.INPUT,
                        "--weighting-zone-elements 至少要有一个元素"))

        # 白名单高级参数校验与提取（--param COL=VALUE）
        self.param_overrides = {}
        seen_param_cols: set[str] = set()
        for item in self.param:
            if not isinstance(item, str) or "=" not in item:
                issues.append(mw.ImportIssue(
                    mw.ImportCode.INPUT, f"--param 格式错误（必须为 COL=VALUE）: {item}"))
                continue
            col, _, val_str = item.partition("=")
            col = col.strip()
            val_str = val_str.strip()
            if not col:
                issues.append(mw.ImportIssue(
                    mw.ImportCode.INPUT, f"--param 列名不能为空: {item}"))
                continue
            if col in seen_param_cols:
                issues.append(mw.ImportIssue(
                    mw.ImportCode.INPUT, f"--param 重复覆盖列 {col}（不允许后写覆盖先写）"))
                continue
            seen_param_cols.add(col)

            # 与专用 flag 重复覆盖检查
            if col in DEDICATED_PARAM_FLAGS:
                flag = DEDICATED_PARAM_FLAGS[col]
                if _is_dedicated_passed(self, col):
                    issues.append(mw.ImportIssue(
                        mw.ImportCode.INPUT, f"--param 列 {col} 与专用 flag {flag} 重复覆盖"))
                else:
                    issues.append(mw.ImportIssue(
                        mw.ImportCode.INPUT, f"--param 列 {col} 已有专用 flag {flag}，禁止通过 --param 覆盖"))
                continue

            # PARAM_PINS 保护
            if col in PARAM_PINS:
                issues.append(mw.ImportIssue(
                    mw.ImportCode.INPUT, f"--param 列 {col} 属于写者固定参数 (PARAM_PINS)，禁止覆盖"))
                continue

            # 白名单检查
            if col not in PARAM_WHITELIST:
                issues.append(mw.ImportIssue(
                    mw.ImportCode.INPUT, f"--param 未知或不允许覆盖的列: {col}"))
                continue
            if col == "SpeedReductionModelPark_KForced":
                # 大风场的 KForced 由模型内部推导；列在 PARAM_PINS 固定为 NULL，
                # 白名单从未暴露。即便内部调用方把列塞进白名单，也必须 fail-closed：
                # 显式 0/False 不能冒充「留空=写者默认」。
                issues.append(mw.ImportIssue(
                    mw.ImportCode.INPUT,
                    "--param SpeedReductionModelPark_KForced 不允许覆盖："
                    "大风场 KForced 由模型推导（PARAM_PINS=NULL），"
                    "留空≠显式 0，请删除该 token"))
                continue

            expected_type = PARAM_WHITELIST[col]
            if expected_type == "int":
                try:
                    int_val = int(val_str)
                    self.param_overrides[col] = int_val
                except ValueError:
                    issues.append(mw.ImportIssue(
                        mw.ImportCode.INPUT,
                        f"--param 列 {col} 类型错误：期望整数 (int)，实际为 '{val_str}'"))
            elif expected_type == "real":
                try:
                    real_val = float(val_str)
                    import math
                    if not math.isfinite(real_val):
                        raise ValueError("not finite")
                    self.param_overrides[col] = real_val
                except ValueError:
                    issues.append(mw.ImportIssue(
                        mw.ImportCode.INPUT,
                        f"--param 列 {col} 类型错误：期望有限数 (real)，实际为 '{val_str}'"))
            elif expected_type == "bit":
                low = val_str.lower()
                if low in ("1", "true"):
                    self.param_overrides[col] = 1
                elif low in ("0", "false"):
                    self.param_overrides[col] = 0
                else:
                    issues.append(mw.ImportIssue(
                        mw.ImportCode.INPUT,
                        f"--param 列 {col} 类型错误：期望布尔位 (bit: 0/1/true/false)，实际为 '{val_str}'"))

        return issues


@dataclass
class WritePlan:
    spec: SynthesisSpec
    db: str
    site_id: str
    site_name: str
    case_id: str
    case_name: str
    analysis_id: str
    computation_object_id: str
    climato_config_id: str
    name: str
    synthesis_number: int
    clone_from_name: str
    clone_from_id: str
    element_count: int
    cpm_count: int
    cpm_insert_count: int
    cfd_count: int
    temporal: bool
    clear_extreme_wind_reference: bool
    overrides: dict
    sql: str
    rollback_sql: str
    # --seed 专有字段（克隆路径保持默认值，既有构造点不受影响）
    mode: str = "clone"
    key_source_name: str = ""     # ComputationId 键映射来源综合（只读键，不读参数/快照）
    key_source_id: str = ""
    # 写后校验用的冻结键映射。零综合时 = PCM 全量；混合来源时 = 借键 + PCM 回退后的
    # 完整期望值（见 build_plan 键映射段）。空 = 按 key_source_id 做 SQL 集合比较。
    pcm_key_map: dict = field(default_factory=dict)
    # 键源综合未覆盖、由 Elements.PersistentComputationModel 回退补键的元素标签（可审计）。
    pcm_fallback_elements: list = field(default_factory=list)
    surface_zone_ids: list = field(default_factory=list)
    surface_count: int = 0
    wt_type_id: str = ""
    wt_type_count: int = 0
    wt_type_library_id: str = ""
    reference_element_id: str = ""
    reference_element_label: str = ""
    # --extreme-wind-reference 的冻结目标（seed）：可指向任一一座已建塔；缺省 (NULL, 0)。
    extreme_wind_reference_element_id: str = ""
    extreme_wind_reference_point: str = ""
    configuration_id: str = ""
    configuration_name: str = ""
    # 克隆路径：新/源曲线集合 Id 成对保存，供写后校验逐对比曲线行数。
    wtt_copy_pairs: list = field(default_factory=list)
    # 克隆路径多塔（P1-3）：全部新气象配置 Id、对应源 Id、以及被 ReferenceClimatology_Id
    # 引用的那一行源 Id。三者顺序一一对应（climato_config_ids[i] ← climato_source_ids[i]）。
    climato_config_ids: list = field(default_factory=list)
    climato_source_ids: list = field(default_factory=list)
    reference_climatology_source_id: str = ""
    # 时序链接行（P2-1 收口）：参与时序合成的塔由**源对象的显式选择**决定（克隆路径按源
    # WRAAnalysis_TemporalClimatology 逐行克隆）或由 --temporal-element 显式指定（seed）。
    # temporal_config_ids[i] ← temporal_source_ids[i]（克隆）；seed 只用前者。
    # 写后校验的期望条数取自这两个列表，不再按「temporal 开关 → 1 条」推断。
    temporal_config_ids: list = field(default_factory=list)
    temporal_source_ids: list = field(default_factory=list)
    # P1-5：写后校验按 (WRAAnalysis_Id, CFD_Id) 精确比对计划冻结的忽略行集合。
    extreme_wind_ignore_cfd_ids: list = field(default_factory=list)
    # seed：参与时序合成的塔元素 Id（与 temporal_config_ids 一一对应；克隆路径为空，
    # 因为源侧只想得到配置 Id）。P2-2：下游从 plan 读「元素→temporal」，不回解 SQL。
    temporal_element_ids: list = field(default_factory=list)
    # seed 多塔（P1-3 seed 侧）：每座测风塔一行气象配置的冻结映射，下游（Launcher/Excel/
    # 报告）直接读这里，不再回解析 SQL 文本。元素→机型映射见 spec.element_type_map。
    climatology_rows: list = field(default_factory=list)
    # 风机元素 → 本综合自己的 WRAWTType 新 Id（写后逐元素回读比对，抓「全挂第一个」）。
    wt_type_map: dict = field(default_factory=dict)
    # 绘图元素 → 本综合自己的 WRAWTType 新 Id（绘图默认机型）。seed 每个绘图元素建一套
    # 独立快照；克隆路径保持空（源形状原样复制）。写后逐元素回读比对。
    mapping_type_map: dict = field(default_factory=dict)
    # 绘图元素 → 机型库 Id（报告/诊断用；不参与写后映射比对）。
    mapping_type_library_map: dict = field(default_factory=dict)
    # seed 多机型（P1-2）：(新 WRAWTType Id, 机型库 Id) 成对，供写后校验逐机型比子树。
    # 2026-11-24 起覆盖全部快照槽位（风机元素每机型一套 + 每个绘图元素一套）。
    wt_type_pairs: list = field(default_factory=list)
    # W29-A4：新快照 Id → WRAWTType.Version（写后校验的存在性查询据此加 Version 条件）
    # 与新快照 Id → 曲线过滤版本（snapshot_version；写后校验用 9 列版本过滤口径）。
    wt_type_expected_versions: dict = field(default_factory=dict)
    wt_type_curve_versions: dict = field(default_factory=dict)
    # --wohler-exponent 实际改写的认证行 Id（风机元素快照；绘图快照不在内）：
    # 写后逐行回读 WohlerExponent 判等，防止 UPDATE 静默落空。
    wohler_cert_ids: list = field(default_factory=list)
    # seed 每个机型库 Id 的版本选择审计：所选版本、来源（explicit / first-by-name /
    # fallback）、可选版本及多版本告警。同一机型在元素/绘图槽位复用同一份记录。
    wt_type_versions: list = field(default_factory=list)
    # P1-4：单组信任系数/权重区（空闲态 = 空串/空集合，既有计划形态不变）。
    weighting_zone_id: str = ""
    weighting_zone_name: str = ""
    weighting_zone_name_literal: str = ""
    weighting_zone_source: str = ""   # "explicit"（用户参数）| "source"（克隆源）
    # [{"selector", "climatology_configuration_id", "weight"}]，供写后按 (Zone, Climatology) 比对
    weighting_zone_weights: list = field(default_factory=list)
    weighting_zone_element_ids: list = field(default_factory=list)  # 目标元素新 Id
    weighting_zone_element_labels: list = field(default_factory=list)
    # 目标元素 Id -> 期望被划入组的 CPM 行数（写后校验 group-by 全等）
    weighting_zone_cpm_rows: dict = field(default_factory=dict)
    weighting_zone_cpm_rows_updated: int = 0
    # 计划级提示（不是错误）：例如「M 个 CFD 对象中仅 K 个有完整结果族」或
    # 「已显式豁免：工况无完整 CFD 结果」。与 warnings（源数据降级/继承告警）分开，
    # 便于下游按「门禁放行条件」精确读取；to_dict 原样带出。
    notes: list = field(default_factory=list)

    def to_dict(self) -> dict:
        d = self.__dict__.copy()
        # A full zero-synthesis PCM key map can exceed 100k JSON tokens; retain the
        # frozen map on the plan object for verification, but summarize it for I/O.
        keys = d.pop("pcm_key_map", None) or {}
        if keys:
            d["pcm_key_elements"] = len(keys)
            d["pcm_key_points"] = sum(len(v) for v in keys.values())
        d["spec"] = self.spec.__dict__
        return d


# --- 库内解析 ------------------------------------------------------------------

def _rows(db: str, sql: str, timeout: int = 600) -> list[list[str]]:
    # 只读解析：连接级瞬时失败可安全重试（2026-12-03 内网综合第 11 步事故）。
    ok, out, err = mw._run_sql(db, "SET NOCOUNT ON;\n" + sql, timeout=timeout,
                               read_only=True)
    if not ok:
        raise RuntimeError(err or out or "sqlcmd failed")
    rows = []
    for line in out.splitlines():
        if line.strip():
            rows.append([p.strip() for p in line.split("|")])
    return rows


def _var_width(db: str, probe_sql: str) -> int:
    """变长列读取前的宽度探测（P1-A 归属边界，见 _clone_literals）。

    单列超过 sqlcmd -y 上限时 mw.var_column_width 抛 RuntimeError：调用方必须停，
    不能退回「按裁剩的值继续」。这层包装同时是给单测的注入缝。
    """
    return mw.var_column_width(db, probe_sql)


def _sized_rows(db: str, sql: str, width: int) -> list[list[str]]:
    """定宽读变长列：-y <width> 且不带 -W（两者互斥，-W 正是 P1-A 的裁剪根因）。"""
    return mw.read_sized_rows(db, sql, width)


def _single(rows: list[list[str]], what: str, db: str) -> list[str]:
    if not rows:
        raise LookupError(f"{what}：库内无匹配（db={db}）")
    if len(rows) > 1:
        raise LookupError(f"{what}：匹配到 {len(rows)} 行，需要唯一（db={db}）")
    return rows[0]


def _resolve_site(db: str, selector: str) -> tuple[str, str]:
    # 站点名是用户/Excel 文本：走 mw._sql_name_or_id（非 ASCII 用 hex，见批次B）。
    # N'中文' 直写经 sqlcmd 的 GBK stdin 通道会被改写，CP=936 下按名解析必查不到。
    rows = _rows(db, "SELECT Id, Name FROM dbo.Sites WHERE " +
                 mw._sql_name_or_id("Name", "Id", selector, id_first=True) + ";")
    if not rows:
        raise LookupError(f"站点不存在: {selector}（db={db}）")
    if len(rows) > 1:
        raise LookupError(f"站点选择器 {selector} 命中 {len(rows)} 行，请用 Id")
    return rows[0][0], rows[0][1]


def _resolve_case(db: str, site_id: str, selector: Optional[str]) -> tuple[str, str, list]:
    rows = _rows(db, "SELECT Id, Name FROM dbo.Cases WHERE Parent_Id=" + _lit(site_id) + ";")
    if not rows:
        raise PreconditionError(f"站点 {site_id} 下没有工况（Cases）：先用 mup_site_import.py 建站点/工况再来")
    if selector:
        hit = [r for r in rows if r[0] == selector or r[1] == selector]
        if not hit:
            names = ", ".join(f"{r[1]}({r[0]})" for r in rows)
            raise LookupError(f"工况 {selector} 不在该站点下；可用: {names}")
        if len(hit) > 1:
            raise LookupError(f"工况选择器 {selector} 命中 {len(hit)} 行，请用 Id")
        return hit[0][0], hit[0][1], rows
    if len(rows) > 1:
        names = ", ".join(f"{r[1]}({r[0]})" for r in rows)
        raise PreconditionError(f"站点有 {len(rows)} 个工况，请用 --case 指定: {names}")
    return rows[0][0], rows[0][1], rows


def _schema_columns(db: str, tables: tuple[tuple[str, dict[str, str]], ...]
                    ) -> dict[str, dict[str, str]]:
    """一次读回多张表的列集合（表名 → {列名: 类型名}）。"""
    names = list(dict.fromkeys(table for table, _ in tables))
    if not names:
        return {}
    rows = _rows(
        db,
        "SELECT t.name, c.name, ty.name FROM sys.columns c "
        "JOIN sys.types ty ON ty.user_type_id=c.user_type_id "
        "JOIN sys.tables t ON t.object_id=c.object_id "
        "WHERE t.name IN (" + ",".join(_lit(name) for name in names) + ") "
        "ORDER BY t.name, c.column_id;")
    actual: dict[str, dict[str, str]] = {name: {} for name in names}
    for row in rows:
        if len(row) < 3:
            # sqlcmd 截断/异常行：宁可 DB_GUARD 也不静默吞掉（列集合是 fail-closed 依据）
            raise RuntimeError("sys.columns 返回行宽 %d，少于 3 列: %r" % (len(row), row))
        actual.setdefault(row[0], {})[row[1]] = row[2]
    return actual


def _check_columns_many(db: str, tables: tuple[tuple[str, dict[str, str]], ...]
                        ) -> Optional[str]:
    """目标表列集合与期望严格全等（fail-closed）；返回第一条不一致的原因。"""
    actual = _schema_columns(db, tables)
    for table, expected in tables:
        found = actual.get(table) or {}
        missing = sorted(set(expected) - set(found))
        extra = sorted(set(found) - set(expected))
        if missing or extra:
            return ("表 %s 列与期望不一致（MUP 版本变化？fail-closed）: "
                    "缺少=%s 多出=%s" % (table, missing, extra))
    return None


def _analyses_of_case(db: str, case_id: str) -> list[dict]:
    rows = _rows(
        db,
        "SELECT a.Id, a.Name, a.SynthesisNumber, a.ComputationObject_Id, "
        "(SELECT COUNT(*) FROM dbo.WRAAnalysisElements e WHERE e.WRAAnalysis_Id=a.Id) "
        "FROM dbo.WRAAnalysis a "
        "JOIN dbo.ComputationObject c ON c.Id=a.ComputationObject_Id "
        "WHERE c.Parent_Id=" + _lit(case_id) + " AND c.Discriminator=" +
        _lit(DISC_WRA_OBJECT) + " ORDER BY a.SynthesisNumber;")
    return [{"id": r[0], "name": r[1], "number": int(r[2]), "co_id": r[3],
             "elements": int(r[4])} for r in rows]


def _existing_analysis_named(db: str, case_id: str, name: str) -> Optional[dict]:
    """按显式综合名找库内既有行（skip 沿用）；名字为空或同名不唯一时返回 None。"""
    text = str(name or "").strip()
    if not text:
        return None
    hits = [a for a in _analyses_of_case(db, case_id) if str(a.get("name") or "") == text]
    return hits[0] if len(hits) == 1 else None


def _pick_clone_source(db: str, case_id: str, case_name: str, spec: SynthesisSpec,
                       config_id: str, config_size: int) -> tuple[dict, Optional[mw.ImportIssue]]:
    analyses = _analyses_of_case(db, case_id)
    if not analyses:
        raise PreconditionError(f"工况 {case_name} 下没有任何既有综合，无法确定克隆源/编号基线：需至少先有 1 个基础综合")

    if spec.clone_from:
        hit = [a for a in analyses
               if a["name"] == spec.clone_from or str(a["number"]) == spec.clone_from
               or a["id"] == spec.clone_from]
        if not hit:
            names = ", ".join(a["name"] for a in analyses)
            raise LookupError(f"--clone-from {spec.clone_from} 不存在；可用: {names}")
        source = hit[0]
        # 覆盖检查：所选配置的每个元素必须被克隆源快照覆盖
        missing = _rows(
            db,
            "SELECT COUNT(*) FROM dbo.Configuration_Element ce "
            "WHERE ce.ConfigurationId=" + _lit(config_id) + " AND NOT EXISTS ("
            "SELECT 1 FROM dbo.WRAAnalysisElements e WHERE e.WRAAnalysis_Id=" +
            _lit(source["id"]) + " AND e.Element_Id=ce.ElementId);")
        if int(missing[0][0]) > 0:
            raise LookupError(
                f"克隆源 {source['name']} 的元素快照未覆盖所选配置 "
                f"（缺 {missing[0][0]} 个元素）；请换 --clone-from 或 --configuration")
        return source, None

    # 默认：找元素集与所选配置完全一致的既有综合（= GUI 同配置路径），取最小序号
    exact = []
    for a in analyses:
        both = _rows(
            db,
            "SELECT COUNT(*) FROM dbo.WRAAnalysisElements e "
            "WHERE e.WRAAnalysis_Id=" + _lit(a["id"]) +
            " AND EXISTS (SELECT 1 FROM dbo.Configuration_Element ce "
            "WHERE ce.ConfigurationId=" + _lit(config_id) + " AND ce.ElementId=e.Element_Id);")
        if int(both[0][0]) == config_size and a["elements"] == config_size:
            exact.append(a)
    if exact:
        return exact[0], None
    names = ", ".join(f"{a['name']}({a['elements']}元素)" for a in analyses)
    raise LookupError(
        f"没有元素集与配置（{config_size} 元素）一致的既有综合可作克隆源；"
        f"可用综合: {names}。请显式 --clone-from")


def _hex_text(token: str) -> Optional[str]:
    """sqlcmd hex 通道解码：'NULL' → None，否则 UTF-16LE hex → 文本。"""
    t = token.strip()
    if t.upper() == "NULL":
        return None
    return bytes.fromhex(t).decode("utf-16-le")


def _clone_literals(db: str, table: str, schema: dict[str, str], where: str,
                    overrides: dict[str, Any]) -> dict[str, str]:
    """读源行（文本列名→sqlcmd 文本），按列类型生成 INSERT 字面量。

    数值列（n）用 SQL Server 自己渲染的文本原样回写（如 9.4999999E-2）——回写值与
    源值逐位一致（侧审 S-P3-3：real/float 抽样 10 列全等，float(53) 全列未穷举，
    写后校验对浮点参数用 1e-6 容差兜底）。
    自由文本列（t，侧审 S-P2-3）经 hex 通道读取：CONVERT(varbinary) 后按 binary→
    nvarchar style 2 渲染 hex，绕开 sqlcmd '|' 列分隔与文本 'NULL' 歧义，Python 侧
    UTF-16LE 解码；任何分隔错位（token 数 ≠ 列数）一律 fail-closed。

    P1-A：hex 是「变长」列，sqlcmd 不带 -y 时按 256 个显示字符裁掉（-W 与 -y 互斥），
    过去一条 145 字符的 Description 会被静默裁成 64 字符照样落库并报 [OK]。现在：
      · 先问 MAX(DATALENGTH) 换算出 -y 宽度，再走定宽通道 read_sized_rows()；
      · 每个 t 列额外带回 DATALENGTH，解码前用 mw.hex_length_reason() 断言
        len(hex)==2×DATALENGTH，不符 ⇒ 抛错（调用方转成 fail-closed，绝不按残缺值克隆）；
      · 单列超过 -y 上限（8000 个显示字符 ⇒ 3996 字节）时 mw.var_column_width 直接抛错，
        这条通道读不完整就必须停，改走 .NET SqlClient 是后续工作，不是静默少读的理由。
    """
    hex_at: dict[str, int] = {}
    len_at: dict[str, int] = {}
    pos_at: dict[str, int] = {}
    cols: list[str] = []
    for name, kind in schema.items():
        pos_at[name] = len(cols)
        if kind != "t":
            cols.append(name)
            continue
        cols.append(f"CASE WHEN {name} IS NULL THEN N'NULL' "
                    f"ELSE CONVERT(nvarchar(max), CONVERT(varbinary(max), {name}), 2) END")
        hex_at[name] = pos_at[name]
        len_at[name] = len(cols)
        # NULL 用 -1 哨兵：hex_length_reason 先认哨兵，不会把 NULL 误判成裁剪。
        cols.append(f"CASE WHEN {name} IS NULL THEN -1 ELSE DATALENGTH({name}) END")
    sql = "SELECT " + ", ".join(cols) + " FROM dbo.{0} WHERE {1};".format(table, where)
    if hex_at:
        probe = ("SELECT ISNULL(MAX(v),0) FROM (" + " UNION ALL ".join(
            "SELECT DATALENGTH({0}) AS v FROM dbo.{1} WHERE {2}".format(col, table, where)
            for col in hex_at) + ") x(v);")
        rows = _sized_rows(db, sql, _var_width(db, probe))
    else:
        rows = _rows(db, sql)
    row = _single(rows, f"{table} 源行（{where}）", db)
    if len(row) != len(schema) + len(hex_at):
        raise LookupError(
            f"{table} 源行 token 数 {len(row)} ≠ 列数+长度列数 {len(schema) + len(hex_at)}"
            f"（文本含 '|' 或渲染异常，fail-closed；db={db}）")
    for col, idx in hex_at.items():
        reason = mw.hex_length_reason(row[idx], row[len_at[col]])
        if reason:
            raise LookupError(f"{table}.{col} 定宽读取不完整：{reason}（fail-closed，"
                              f"没有按残缺值克隆；where={where}）")
    out: dict[str, str] = {}
    for name, kind in schema.items():
        token = row[pos_at[name]]
        if name in overrides:
            out[name] = overrides[name]
        elif kind == "t":
            # 代码页无关落库（2026-11-06）：t 列是 hex 通道解码回来的真文本，克隆源里的
            # 「场区 1」这类非 ASCII 值若按 N'…' 原样写回，GBK 控制台下会静默乱码。
            out[name] = _sql_text_or_null(_hex_text(token))
        elif kind == "s":
            out[name] = _sql_text_or_null(token)
        else:
            if token.strip().upper() == "NULL":
                out[name] = "NULL"
            else:
                # 数值/位：服务端渲染文本回写（int/bit/real/float 均为合法 TSQL 数值字面量）
                float(token)
                out[name] = token
    return out


def _clone_literals_result(db: str, table: str, schema: dict[str, str], where: str,
                           overrides: dict[str, Any]) -> tuple[Optional[dict[str, str]],
                                                               Optional[mw.ImportResult]]:
    """`_clone_literals` 的结果化封装：读不出/被裁剪 ⇒ fail-closed 负载，不让异常穿出 main()。

    build_plan 里这几处原本是裸调用：定宽通道的 RuntimeError（超过 -y 上限）、列错位/裁剪的
    LookupError、以及数值列 float() 的 ValueError 都会一路穿出到进程退出码以外，调用方拿不到
    「未写库」这个事实。统一转成 db_guard(4)：语义是「守卫拦下、库里没动」，不是 verify_failed。
    """
    try:
        return _clone_literals(db, table, schema, where, overrides), None
    except (LookupError, RuntimeError, ValueError) as exc:
        return None, mw.ImportResult(
            False, mw.ImportCode.DB_GUARD,
            "读取克隆源 %s 失败（fail-closed，未写库）: %s" % (table, exc))


def _read_wtt_rows(db: str, source_id: str) -> list[list[str]]:
    """P2-1/P2-2：WRAWTType 的 Version/Name 走与 `_clone_literals` 同口径的定宽 hex 通道。

    其余列是 sqlcmd 文本 token；4 个子树 Id 用 ISNULL 显式渲染 NULL，避免 GUID 列与
    文本协议里的 NULL 关键字混淆。解码前逐列核对 hex 长度，裁断即 fail-closed。
    """
    where = "WRAAnalysis_Id=" + _lit(source_id)
    hex_col = ("CASE WHEN {0} IS NULL THEN N'NULL' ELSE "
               "CONVERT(nvarchar(max), CONVERT(varbinary(max), {0}), 2) END")
    len_col = "CASE WHEN {0} IS NULL THEN -1 ELSE DATALENGTH({0}) END"
    sql = ("SELECT Id, IsRews, " + hex_col.format("Version") + ", " +
           len_col.format("Version") + ", " + hex_col.format("Name") + ", " +
           len_col.format("Name") + ", WindTurbineTypeId, " +
           "ISNULL(CAST(Certification_Id AS nvarchar(256)), N'NULL'), " +
           "ISNULL(CAST(Design_Id AS nvarchar(256)), N'NULL'), " +
           "ISNULL(CAST(PowerCurves_Id AS nvarchar(256)), N'NULL'), " +
           "ISNULL(CAST(ThrustCurves_Id AS nvarchar(256)), N'NULL'), " +
           "TurbulenceIntensity FROM dbo.WRAWTType WHERE " + where +
           " ORDER BY Name, Id;")
    probe = ("SELECT ISNULL(MAX(v),0) FROM (" +
             " UNION ALL ".join(
                 "SELECT DATALENGTH({0}) AS v FROM dbo.WRAWTType WHERE {1}".format(col, where)
                 for col in ("Version", "Name")) + ") x(v);")
    rows = _sized_rows(db, sql, _var_width(db, probe))
    for row in rows:
        if len(row) != 12:
            raise LookupError(
                "WRAWTType 源行 token 数 %d != 12（文本含 '|' 或渲染异常，fail-closed；db=%s）"
                % (len(row), db))
        for col, hex_at, len_at in (("Version", 2, 3), ("Name", 4, 5)):
            reason = mw.hex_length_reason(row[hex_at], row[len_at])
            if reason:
                raise LookupError(
                    "WRAWTType.%s 定宽读取不完整：%s（fail-closed，没有按残缺值克隆；where=%s）"
                    % (col, reason, where))
    return rows


def _read_wtt_rows_result(db: str, source_id: str) -> tuple[Optional[list[list[str]]],
                                                             Optional[mw.ImportResult]]:
    """把定宽通道/解码错误转成「未写库」的 db_guard，不让异常穿出 main()。"""
    try:
        return _read_wtt_rows(db, source_id), None
    except (LookupError, RuntimeError, ValueError) as exc:
        return None, mw.ImportResult(
            False, mw.ImportCode.DB_GUARD,
            "读取克隆源 WRAWTType 失败（fail-closed，未写库）: %s" % exc)


def _has_ti_tisd(db: str, clim_id: str, height: float) -> bool:
    """该气象该高度是否导入了 TI/TISD（ClimatologyHeight_Id 关联）。

    seed（自动判定 + 显式 true 硬门）与 clone（显式覆盖硬门）共用同一条 SQL，
    避免两份文本漂移。用户口径：UseTurbulence 由「该气象是否导入 TI/TISD」决定
    —— 导入了才用。作为自动判定时这是**启发式默认值，不是 GUI 语义的复刻**：
    2026-11-12 的 36 库只读取证里，「UseTurbulence=1 但无 TI/TISD」0 例（正分支
    无反例），但「=0 且有 TI/TISD」有 16 例（同一气象同一高度 0/1 并存），对这些
    历史状态本判定会写 1。要复刻它们用 --element-use-turbulence <塔>=false；详见
    docs/09-规范与手册/综合写者三态与多塔.md §3.2.1。
    """
    rows = _rows(db, (
        "SELECT COUNT(*) FROM dbo.ClimatologyHeights h "
        "WHERE h.Climatology_Id=" + _lit(clim_id) +
        " AND ABS(h.Meter - " + _num(height) + ") < 0.001 AND ("
        "EXISTS (SELECT 1 FROM dbo.ClimatologyTurbulences t "
        "WHERE t.ClimatologyHeight_Id=h.Id) OR "
        "EXISTS (SELECT 1 FROM dbo.ClimatologyTurbulenceStandardDeviations d "
        "WHERE d.ClimatologyHeight_Id=h.Id));"))
    return int(rows[0][0]) > 0


def _guard_wtt_subtree(db: str, row: list[str]) -> Optional[mw.ImportResult]:
    """P2-4：NULL 与「引用行不存在」分别归 INPUT / PRECONDITION，源快照不完整即停。"""
    _old_id, _is_rews, _ver, _ver_len, _name, _name_len, _lib, *rest = row
    cert, design, power, thrust, _ti = rest
    for label, token, table in (("认证", cert, "WTTypeCertification"),
                                ("设计", design, "WTTypeDesign"),
                                ("功率曲线集", power, "WTTypeCurveCollection"),
                                ("推力曲线集", thrust, "WTTypeCurveCollection")):
        if token.strip().upper() == "NULL":
            return mw.ImportResult(
                False, mw.ImportCode.INPUT,
                f"克隆源 WRAWTType 的{label}引用为 NULL，源快照不完整；未写库（fail-closed）")
        n = _rows(db, "SELECT COUNT(*) FROM dbo." + table + " WHERE Id=" + _lit(token) + ";")
        if int(n[0][0]) != 1:
            return mw.ImportResult(
                False, mw.ImportCode.PRECONDITION,
                f"克隆源 WRAWTType 的{label}行 {token} 在 dbo.{table} 不存在，"
                "源快照不完整；未写库（fail-closed）")
    return None


# --- CFD 结果文件门禁（三态：未知 ≠ 空）-----------------------------------------
#
# 「有 DASCFDObject」只证明综合能挂哪些 CFD 行，不证明那些 CFD 算完了。真实负向金样
# `202608_Test`/WT：16 个 `DASCFDObject`，每个 `CFDResultFiles` 计数 = 0、
# `MAX(ExecutionStatus)` = 0（ProcessStatusEnum.Unknown）；正向金样生产 `MUPLocalDb`
# 的 DEMO/WT：16 个对象、每个 9 个结果行、`ExecutionStatus` = 2。旧门禁只看对象是否存在，
# 于是没算完的工况照样能建综合，用户在 GUI 的「对应热稳定度的 CFD 结果」里才发现选不到。
#
# 判据不在本模块另立：`mup_cfd_import.probe_case_result_families` 已经拥有
# `CFDResultFiles × Files.Discriminator` 的 9 族齐套口径（且做了 Case GUID 白名单）。
# 这里只做接线与三态判定：探针读不到 = unknown（fail-closed），不是「没有结果」。

def _probe_cfd_results(db: str, case_id: str) -> mw.ImportResult:
    """只读问一次「本 Case 名下 CFD 的结果族齐套情况」。

    探针本身把查询失败折算成 DB_GUARD；这里再兜一层模块级异常，保证任何失败都
    以 ImportResult 的形状回到判定处，绝不会冒成「读不到 = 0 个齐套」。
    """
    try:
        return mup_cfd_import.probe_case_result_families(db, case_id)
    except Exception as exc:  # noqa: BLE001 - 探针炸了 = unknown，不是 0
        return mw.ImportResult(False, mw.ImportCode.DB_GUARD,
                               "结果登记探针不可用: " + str(exc))


def _count_field(data: dict, key: str) -> Optional[int]:
    """探针负载里的计数：取不到/不是整数 → None（unknown，不折算成 0）。"""
    try:
        return int(str(data.get(key)).strip())
    except (TypeError, ValueError):
        return None


def _judge_cfd_results(probe: mw.ImportResult, cfd_object_count: int,
                       allow_no_cfd_result: bool,
                       notes: list[str]) -> Optional[mw.ImportResult]:
    """三态判定：探针失败 → PRECONDITION；0 个齐套 → PRECONDITION（除非显式豁免）；
    部分齐套 → 放行并记 note；全部齐套 → 放行。

    `cfd_object_count` 是本次（可能按热稳定度过滤后的）DASCFDObject 数。探针的
    `cfd_total` 只统计**至少有一行结果登记**的 CFD，所以 0 文件的对象不会出现在里面；
    取两者较大值作为「M 个 CFD 对象」的口径，避免把 16 个对象里只有 2 个有结果的
    工况说成「2 个对象全齐」。
    """
    if not probe.ok:
        return mw.ImportResult(
            False, mw.ImportCode.PRECONDITION,
            "无法确认 CFD 结果状态：%s（只读探针未给出判定；fail-closed，未写库）"
            % (probe.message or "原因未知"))
    data = probe.data or {}
    total = _count_field(data, "cfd_total")
    complete = _count_field(data, "complete_count")
    if total is None or complete is None:
        return mw.ImportResult(
            False, mw.ImportCode.PRECONDITION,
            "无法确认 CFD 结果状态：只读探针负载缺 cfd_total/complete_count"
            "（fail-closed，未写库）")
    total = max(total, int(cfd_object_count))
    if complete <= 0:
        if allow_no_cfd_result:
            notes.append("已显式豁免：工况无完整 CFD 结果（--allow-no-cfd-result）")
            # 豁免语义不变（仍然放行），但输出必须说清后果：这张综合卡只是占位，
            # 运行期发送/计算会失败（服务层读不到 CFD 结果文件）。
            notes.append("已按 --allow-no-cfd-result 豁免：该综合卡关联 CFD 未算完，"
                         "运行期发送/计算将失败（仅占位用途）")
            return None
        return mw.ImportResult(
            False, mw.ImportCode.PRECONDITION,
            "工况 %d 个 CFD 对象均无结果文件（CFDResultFiles=0 / 未算完）；"
            "先在 MUP 里算完 CFD 再建综合" % int(cfd_object_count))
    if complete < total:
        notes.append("%d 个 CFD 对象中仅 %d 个有完整结果族，其余未算完"
                     % (total, complete))
    return None


# --- 计划 ----------------------------------------------------------------------

def build_plan(spec: SynthesisSpec, db: str,
               on_existing: str = "fail") -> mw.ImportResult:
    if on_existing not in ("fail", "skip"):
        return mw.ImportResult(False, mw.ImportCode.INPUT,
                               "--on-existing 只能是 fail/skip（收到 {!r}）".format(on_existing))
    issues = spec.validate()
    if issues:
        return mw.ImportResult(False, mw.ImportCode.INPUT, "输入不合法", issues=issues)

    # 0) 目标表列集合 fail-closed 校验（一次 IN 查询读回全部表）
    try:
        mismatch = _check_columns_many(db, CLONE_SCHEMA_TABLES)
    except RuntimeError as exc:
        # _rows 在「库读不到」（库不存在/登录失败/sqlcmd 故障）时抛 RuntimeError。
        # 不在这里接住的话异常会一路冒到 main 之外：退出码 1 + 空 message，
        # manifest 只剩「接口退出码 1：」，人看不出为什么失败。其余写者
        # （element/weather/cfd）对同一情形统一是 DB_GUARD + 「无法读取目标库」。
        return mw.ImportResult(False, mw.ImportCode.DB_GUARD,
                               "无法读取目标库: %s" % exc)
    if mismatch is not None:
        # 表列与期望不一致 = MUP 版本变化，同样是 DB_GUARD（原口径）。
        return mw.ImportResult(False, mw.ImportCode.DB_GUARD, mismatch)

    try:
        site_id, site_name = _resolve_site(db, spec.site)
        case_id, case_name, _ = _resolve_case(db, site_id, spec.case)
    except PreconditionError as exc:
        return mw.ImportResult(False, mw.ImportCode.PRECONDITION, str(exc))
    except LookupError as exc:
        return mw.ImportResult(False, mw.ImportCode.INPUT, str(exc))

    # 1) 风机配置（GUI「默认配置」= CaseElementConfiguration 行）
    cfg_rows = _rows(db, "SELECT Id, Name FROM dbo.Configurations WHERE Case_Id=" +
                     _lit(case_id) + " AND Name=" + mw._sql_text(spec.configuration) + ";")
    if not cfg_rows:
        avail = _rows(db, "SELECT Name FROM dbo.Configurations WHERE Case_Id=" +
                      _lit(case_id) + ";")
        names = ", ".join(r[0] for r in avail)
        return mw.ImportResult(False, mw.ImportCode.INPUT,
                               f"配置 {spec.configuration} 不存在；可用: {names}")
    if len(cfg_rows) > 1:
        return mw.ImportResult(False, mw.ImportCode.INPUT,
                               f"配置名 {spec.configuration} 不唯一，请用 Id")
    config_id, config_name = cfg_rows[0]
    config_size = int(_rows(db, "SELECT COUNT(*) FROM dbo.Configuration_Element "
                            "WHERE ConfigurationId=" + _lit(config_id) + ";")[0][0])
    if config_size == 0:
        return mw.ImportResult(False, mw.ImportCode.INPUT, "所选配置没有元素")

    # 1b) --seed：表单直建（无克隆）。分支内自带目标表契约、键映射、气象参考与机型解析。
    if spec.seed:
        try:
            return _build_seed_plan(spec, db, site_id, site_name, case_id, case_name,
                                    config_id, config_name, config_size,
                                    on_existing=on_existing)
        except PreconditionError as exc:
            return mw.ImportResult(False, mw.ImportCode.PRECONDITION, str(exc))
        except LookupError as exc:
            return mw.ImportResult(False, mw.ImportCode.INPUT, str(exc))
        except (RuntimeError, ValueError) as exc:
            return mw.ImportResult(False, mw.ImportCode.DB_GUARD,
                                   "读取种子输入失败（fail-closed，未写库）: %s" % exc)
        except mup_pcm.PcmError as exc:
            return mw.ImportResult(False, mw.ImportCode.PRECONDITION,
                                   f"PCM 键映射不可用（fail-closed，未写库）: {exc}")

    # 2) 克隆源
    try:
        source, warn = _pick_clone_source(db, case_id, case_name, spec, config_id, config_size)
    except PreconditionError as exc:
        return mw.ImportResult(False, mw.ImportCode.PRECONDITION, str(exc))
    except LookupError as exc:
        return mw.ImportResult(False, mw.ImportCode.INPUT, str(exc))
    warnings: list[dict] = [warn.to_dict()] if warn else []

    # 3) CFD 结果链（CFD结果选取）：Case 的 DASCFDObject（可选按热稳定度过滤）
    cfd_filter = ""
    if spec.stability is not None:
        cfd_filter = " AND cfd.Stability=" + _num(spec.stability)
    cfd_rows = _rows(
        db,
        "SELECT co.Id, cfd.Direction, cfd.Stability FROM dbo.ComputationObject co "
        "JOIN dbo.CFD cfd ON cfd.Id=co.CFD_Id WHERE co.Parent_Id=" + _lit(case_id) +
        " AND co.Discriminator=" + _lit(DISC_CFD_OBJECT) + cfd_filter +
        " ORDER BY cfd.Direction;")
    if not cfd_rows:
        return mw.ImportResult(False, mw.ImportCode.PRECONDITION,
                               "工况没有 CFD 计算结果（DASCFDObject）——新建综合必须先有 CFD 结果"
                               + (f"（Stability={spec.stability} 过滤后为空）" if spec.stability is not None else ""))
    cfd_ids = [r[0] for r in cfd_rows]

    # 3b) 结果文件门禁（三态）：对象存在 ≠ 算完了。探针只读复用 mup_cfd_import 的
    # 9 族齐套口径；读不到 = unknown，不能当成「没有结果」也不能当成「有结果」。
    notes: list[str] = []
    gate = _judge_cfd_results(_probe_cfd_results(db, case_id), len(cfd_rows),
                              spec.allow_no_cfd_result, notes)
    if gate:
        return gate

    # 4) 同名/同序号冲突
    new_number = max(a["number"] for a in _analyses_of_case(db, case_id)) + 1
    new_name = spec.name or f"综合{new_number}"
    dup = _rows(
        db,
        "SELECT COUNT(*) FROM dbo.WRAAnalysis a "
        "JOIN dbo.ComputationObject c ON c.Id=a.ComputationObject_Id "
        "WHERE c.Parent_Id=" + _lit(case_id) +
        " AND (a.Name=" + _sql_text(new_name) + " OR a.SynthesisNumber=" + _num(new_number) + ");")
    if int(dup[0][0]) > 0:
        existing_named = _existing_analysis_named(db, case_id, spec.name)
        if on_existing == "skip" and existing_named:
            return mw.ImportResult(
                True, mw.ImportCode.SKIPPED,
                "同名综合「{}」已存在（#{}），按 --on-existing skip 沿用（不新建）"
                .format(existing_named["name"], existing_named["number"]),
                data={"skipped": True, "analysis_id": existing_named["id"],
                      "computation_object_id": existing_named["co_id"],
                      "synthesis_number": existing_named["number"],
                      # 编排器按名称把导出行绑到本链实际综合号：skip 回执没有 plan，
                      # 缺 name 会让导出继续用工作簿里的旧号（可能导错综合）。
                      "name": existing_named["name"],
                      # 发送步按 case 解析对象：skip 回执没有 plan.case_id，缺了会
                      # 退回站点名，已有综合就发不出去（续跑/重跑漏发）。
                      "case_id": case_id})
        return mw.ImportResult(False, mw.ImportCode.CONFLICT,
                               f"同名/同序号综合已存在: {new_name}#{new_number}（fail-closed）")

    # 5) 克隆源快照
    ref, err = _clone_literals_result(db, "WRAAnalysis", T_WRA_ANALYSIS,
                                      "Id=" + _lit(source["id"]), {})
    if err:
        return err
    # 表单外参数锚点（写后回读比对克隆未被覆盖列原样保留）
    ref_params = _rows(
        db, "SELECT Wake_AlphaMax, SpeedReductionModel, Weibull_MethodMapping "
            "FROM dbo.WRAAnalysisParameters WHERE WRAAnalysis_Id=" + _lit(source["id"]) + ";")
    if len(ref_params) != 1:
        return mw.ImportResult(False, mw.ImportCode.INPUT,
                               f"克隆源 {source['name']} 参数行不唯一（fail-closed）")
    ref_anchor = {"Wake_AlphaMax": ref_params[0][0],
                  "SpeedReductionModel": ref_params[0][1],
                  "Weibull_MethodMapping": ref_params[0][2]}
    # 气象配置：克隆源的全部链接行（单塔=1，多塔=N），并标出哪一行被
    # WRAAnalysis.ReferenceClimatology_Id 引用（参考塔那行）。P1-3：过去这里
    # 「链接行必须恰 1 行」直接 fail-closed，多塔综合无法克隆。
    link_rows = _rows(
        db,
        "SELECT l.WRAAnalysisClimatologyConfiguration_Id, "
        "CASE WHEN a.ReferenceClimatology_Id=l.WRAAnalysisClimatologyConfiguration_Id "
        "THEN 1 ELSE 0 END "
        "FROM dbo.WRAAnalysis_ClimatologyConfiguration l "
        "JOIN dbo.WRAAnalysis a ON a.Id=l.WRAAnalysis_Id "
        "WHERE l.WRAAnalysis_Id=" + _lit(source["id"]) +
        " ORDER BY l.WRAAnalysisClimatologyConfiguration_Id;")
    if not link_rows:
        return mw.ImportResult(False, mw.ImportCode.INPUT,
                               f"克隆源 {source['name']} 没有气象配置链接行（fail-closed）")
    src_cc_ids = [r[0] for r in link_rows]
    if len(set(src_cc_ids)) != len(src_cc_ids):
        # P2-5：重复链接行（同一配置被连两次）会在事务内撞主键，错误信息指向 SQL 约束
        # 而不是「源数据重复」。先于 INSERT fail-closed 并说清是源数据问题。
        return mw.ImportResult(
            False, mw.ImportCode.INPUT,
            f"克隆源 {source['name']} 的气象配置链接行重复：{len(src_cc_ids)} 行指向 "
            f"{len(set(src_cc_ids))} 个配置（fail-closed，未写库）")
    # P1-5：0 行合法（GUI「未选择风向，极风速不会被计算」）；有行则逐行复制。
    # 源忽略行目标关闭时「数据层允许但业务无效果」，视为源对象自相矛盾。
    try:
        ignored_cfd_ids = _read_source_ignore_cfd_ids(db, source["id"])
    except LookupError as exc:
        return mw.ImportResult(False, mw.ImportCode.INPUT, str(exc))
    # 克隆目标会按 --stability 过滤 CFD；源忽略行即使在本综合里合法，也必须
    # 仍属于目标要复制的关联集合，否则会把未关联 CFD 写成死数据。
    target_cfd_ids = set(cfd_ids)
    outside_target = [i for i in ignored_cfd_ids if i not in target_cfd_ids]
    if outside_target:
        return mw.ImportResult(
            False, mw.ImportCode.INPUT,
            "克隆源的极风忽略方向不在目标综合的 CFD 关联集合内: "
            + ", ".join(outside_target[:3])
            + "（可能被 --stability 过滤；fail-closed，未写库）")
    ref_hits = [r[0] for r in link_rows if _bool_token(r[1])]
    if len(ref_hits) != 1:
        return mw.ImportResult(
            False, mw.ImportCode.INPUT,
            f"克隆源 {source['name']} 的 ReferenceClimatology_Id 不在其 "
            f"{len(src_cc_ids)} 行气象配置链接内（命中 {len(ref_hits)} 行，fail-closed）")
    src_ref_cc_id = ref_hits[0]
    ref_lp_rows = _rows(db, "SELECT Id FROM dbo.WRAAnalysisLargeParkConfiguration "
                            "WHERE WRAAnalysis_Id=" + _lit(source["id"]) + ";")
    if len(ref_lp_rows) != 1:
        return mw.ImportResult(False, mw.ImportCode.INPUT,
                               f"克隆源 {source['name']} 有 {len(ref_lp_rows)} 行大型风电场配置"
                               "（金样恒 1 行，fail-closed）")
    ref_lp, err = _clone_literals_result(db, "WRAAnalysisLargeParkConfiguration", T_LARGE_PARK,
                                         "Id=" + _lit(ref_lp_rows[0][0]), {})
    if err:
        return err

    elements_rows = _rows(
        db,
        "SELECT Id, Discriminator, Element_Id, WindTurbineType_Id, SurfaceZone_Id "
        "FROM dbo.WRAAnalysisElements WHERE WRAAnalysis_Id=" + _lit(source["id"]) + ";")
    element_ids = [r[0] for r in elements_rows]

    # 读克隆源的机型快照（WRAWTType）：Version/Name 走定宽 hex 通道，不按 -W 截断。
    wtt_rows, err = _read_wtt_rows_result(db, source["id"])
    if err:
        return err
    assert wtt_rows is not None

    cpm_rows = _rows(
        db,
        "SELECT Id, ComputationId, IsNearest, Zone_Id, WRAAnalysisElement_Id, IsRadius "
        "FROM dbo.WRAAnalysisComputationPointConfidenceMethod "
        "WHERE WRAAnalysisElement_Id IN (" + ",".join(_lit(i) for i in element_ids) + ");")
    # 表面区 CPM 行（Element_Id 为空）被 MappingConfiguration.SurfaceZone_Id 引用且跨综合共享：
    # 只引用不复制（金样综合1/3 共享同一行）。
    surface_zone_ids = [r[4] for r in elements_rows if r[4] not in ("NULL",)]
    surface_rows = []
    if surface_zone_ids:
        surface_rows = _rows(
            db, "SELECT Id FROM dbo.WRAAnalysisComputationPointConfidenceMethod WHERE Id IN (" +
            ",".join(_lit(i) for i in surface_zone_ids) + ");")
        if len(surface_rows) != len(set(surface_zone_ids)):
            return mw.ImportResult(False, mw.ImportCode.INPUT,
                                   "克隆源的表面区 CPM 行不完整（fail-closed）")
    cpm_sum = sum(int(r[1]) for r in cpm_rows)
    cpm_distinct = len({r[1] for r in cpm_rows})

    # 6) 新 Id 与覆盖
    analysis_id = str(uuid.uuid4())
    a_lit, cc_link_a = _lit(analysis_id), _lit(analysis_id)
    co_id = str(uuid.uuid4())
    # 每个源气象配置行一个新 Id；参考行的新 Id 就是 WRAAnalysis.ReferenceClimatology_Id。
    new_cc_ids = {src: str(uuid.uuid4()) for src in src_cc_ids}
    cc_id = new_cc_ids[src_ref_cc_id]
    param_id = str(uuid.uuid4())
    lp_id = str(uuid.uuid4())
    outputs_id = str(uuid.uuid4())
    new_element_ids = {old: str(uuid.uuid4()) for old in element_ids}
    new_cpm_ids = {old: str(uuid.uuid4()) for old in (r[0] for r in cpm_rows)}

    # P1-4：源综合的信任系数/权重区（一期单组）。0 组 = 目标不建组；>1 组 fail-closed；
    # 显式 --weighting-zone-* 与源组同时存在时语义含糊（覆盖 or 叠加），一律拒绝。
    src_zone_rows = _rows(
        db, "SELECT Id FROM dbo." + WEIGHTING_ZONE_TABLE +
        " WHERE WRAAnalysis_Id=" + _lit(source["id"]) + " ORDER BY Id;")
    if len(src_zone_rows) > 1:
        return mw.ImportResult(
            False, mw.ImportCode.INPUT,
            f"克隆源 {source['name']} 有 {len(src_zone_rows)} 个信任系数/权重区"
            "（一期只支持单组，fail-closed，未写库）")
    src_zone_id = src_zone_rows[0][0] if src_zone_rows else ""
    if src_zone_id and spec.weighting_zone_name:
        return mw.ImportResult(
            False, mw.ImportCode.INPUT,
            "--weighting-zone-* 与克隆源已有的信任系数/权重区同时存在"
            "（一期不允许覆盖/叠加，fail-closed，未写库）")

    def _insert(table: str, cols: dict[str, str]) -> str:
        names = ", ".join(cols)
        vals = ", ".join(cols[c] for c in cols)
        return f"INSERT INTO dbo.{table} ({names}) VALUES ({vals});"

    # 机型快照深拷贝与 Id 重映射
    wtt_map: dict[str, str] = {}
    new_wtt_cert_ids: list[str] = []
    new_wtt_design_ids: list[str] = []
    new_wtt_curve_coll_ids: list[str] = []
    wtt_copy_pairs: list[tuple[str, str]] = []
    wtt_stmts: list[str] = []
    # --wohler-exponent：只改「风机元素」挂的快照认证行；绘图元素快照保持源值。
    # 元素判别值来自克隆源 WRAAnalysisElements（r[1]=Discriminator, r[3]=WindTurbineType_Id）。
    element_wtt_ids = {r[3] for r in elements_rows
                       if (r[1] or "").strip() == "MTDWRAAnalysisWTConfiguration"
                       and r[3] and r[3].strip().upper() != "NULL"}
    wohler_cert_ids: list[str] = []

    for r in wtt_rows:
        guard = _guard_wtt_subtree(db, r)
        if guard:
            return guard
        (old_wtt_id, is_rews, ver, _ver_len, wtt_name, _name_len,
         wt_lib_id, cert_id, des_id, pow_id, thr_id, ti) = r
        # sqlcmd 文本 token 还原：NULL 不是字符串 'NULL'。
        ver_value = _hex_text(ver)
        name_value = _hex_text(wtt_name)
        new_wtt_id = str(uuid.uuid4())
        new_cert_id = str(uuid.uuid4())
        new_des_id = str(uuid.uuid4())
        new_pow_id = str(uuid.uuid4())
        new_thr_id = str(uuid.uuid4())

        wtt_map[old_wtt_id] = new_wtt_id
        new_wtt_cert_ids.append(new_cert_id)
        new_wtt_design_ids.append(new_des_id)
        new_wtt_curve_coll_ids.extend([new_pow_id, new_thr_id])
        wtt_copy_pairs.extend([(new_pow_id, pow_id), (new_thr_id, thr_id)])

        wtt_stmts.append(_copy_wt_row("WTTypeCertification", new_cert_id, cert_id))
        if spec.wohler_exponent is not None and old_wtt_id in element_wtt_ids:
            wohler_cert_ids.append(new_cert_id)
        wtt_stmts.append(_copy_wt_row("WTTypeDesign", new_des_id, des_id))
        wtt_stmts.append(_copy_wt_row("WTTypeCurveCollection", new_pow_id, pow_id))
        wtt_stmts.append(_copy_curves(new_pow_id, pow_id))
        wtt_stmts.append(_copy_wt_row("WTTypeCurveCollection", new_thr_id, thr_id))
        wtt_stmts.append(_copy_curves(new_thr_id, thr_id))
        wtt_stmts.append(_insert("WRAWTType", {
            "Id": _lit(new_wtt_id),
            # bit 可空：NULL token 保持 SQL NULL，避免 int('NULL') 穿出 build_plan/main。
            "IsRews": "NULL" if is_rews.strip().upper() == "NULL" else _num(int(is_rews)),
            "Version": _sql_text_or_null(ver_value),
            "Name": _sql_text_or_null(name_value),
            "WindTurbineTypeId": _sql_text_or_null(wt_lib_id),
            "Certification_Id": _lit(new_cert_id),
            "Design_Id": _lit(new_des_id),
            "PowerCurves_Id": _lit(new_pow_id),
            "ThrustCurves_Id": _lit(new_thr_id),
            "WRAAnalysis_Id": a_lit,
            "TurbulenceIntensity": ("NULL" if ti.strip().upper() == "NULL"
                                    else _num(float(ti))),
        }))

    for r in elements_rows:
        if r[3] and r[3] not in ("NULL",) and r[3] not in wtt_map:
            return mw.ImportResult(
                False, mw.ImportCode.INPUT,
                f"克隆源元素 {r[0]} 引用的机型快照 {r[3]} 不在克隆源的 WRAWTType 中（fail-closed）")
    if spec.wohler_exponent is not None:
        if not wohler_cert_ids:
            return mw.ImportResult(
                False, mw.ImportCode.INPUT,
                f"克隆源 {source['name']} 没有挂机型快照的风机元素，"
                "--wohler-exponent 没有可修改的认证行（fail-closed，未写库）")
        # 只改风机元素快照的认证行；绘图元素快照保持源值（生产 综合4 形状）。
        wtt_stmts.append(
            "UPDATE dbo.WTTypeCertification SET WohlerExponent=%s WHERE Id IN (%s);"
            % (_num(spec.wohler_exponent),
               ",".join(_lit(i) for i in wohler_cert_ids)))

    params_overrides: dict[str, Any] = {}
    if spec.compute_profiles is not None:
        params_overrides["Global_ComputeWindSpeedProfiles"] = _num(int(spec.compute_profiles))
    if spec.compute_wake is not None:
        params_overrides["Global_ComputeWake"] = _num(int(spec.compute_wake))
    if spec.compute_curtailment is not None:
        params_overrides["Global_ComputeCurtailment"] = _num(int(spec.compute_curtailment))
    if spec.compute_temporal is not None:
        params_overrides["Global_ComputeTemporalSynthesis"] = _num(int(spec.compute_temporal))
    if spec.density is not None:
        params_overrides["Climatology_ReferenceAirDensity"] = _num(spec.density)
    if spec.altitude is not None:
        params_overrides["Climatology_ReferenceAirDensityAltitude"] = _num(spec.altitude)
    if spec.sector_step is not None:
        params_overrides["Global_SectorStep"] = _num(spec.sector_step)
    if spec.compute_iec is not None:
        params_overrides["Global_ComputeIec"] = _num(int(spec.compute_iec))
    if spec.compute_extreme_wind is not None:
        params_overrides["Global_ComputeExtremeWind"] = _num(int(spec.compute_extreme_wind))
    if spec.parallel_core is not None:
        params_overrides["Global_ParallelCore"] = _num(int(spec.parallel_core))
    if spec.wake_mapping_computation is not None:
        params_overrides["Wake_MappingComputation"] = _num(int(spec.wake_mapping_computation))
    if spec.wake_large_park_computation is not None:
        params_overrides["Wake_LargeParkComputation"] = _num(int(spec.wake_large_park_computation))
    if spec.strong_wind_threshold is not None:
        params_overrides["Global_StrongWindThreshold"] = _num(spec.strong_wind_threshold)
    if spec.rews_rotor_segments is not None:
        params_overrides["Global_RewsRotorSegments"] = _num(int(spec.rews_rotor_segments))
    if spec.extreme_wind_type is not None:
        params_overrides["ExtremeWind_Type"] = _num(int(spec.extreme_wind_type))
    if spec.extreme_wind_speed is not None:
        params_overrides["ExtremeWind_ReferenceSpeed"] = _num(spec.extreme_wind_speed)
    if spec.extreme_wind_speed_100_years is not None:
        params_overrides["ExtremeWind_ReferenceSpeed100Years"] = _num(spec.extreme_wind_speed_100_years)
    if spec.iec_turbulence_method is not None:
        params_overrides["IEC_IECTurbulenceMethod"] = _num(int(spec.iec_turbulence_method))
    if spec.iec_alpha_sigma is not None:
        params_overrides["IEC_DefaultAlphaSigma"] = _num(spec.iec_alpha_sigma)
    if spec.iec_turbulence_curtailment_coeff is not None:
        params_overrides["IEC_TurbulenceCoefficientUnderCurtailment"] = _num(spec.iec_turbulence_curtailment_coeff)
    if spec.turbulence_max_coeff is not None:
        params_overrides["Turbulence_MaxTurbulenceThresholdCoefficient"] = _num(spec.turbulence_max_coeff)
    if spec.turbulence_min_coeff is not None:
        params_overrides["Turbulence_MinTurbulenceThresholdCoefficient"] = _num(spec.turbulence_min_coeff)
    if spec.turbulence_power_density_threshold is not None:
        params_overrides["Turbulence_TurbulenceThresholdForPowerDensity"] = _num(spec.turbulence_power_density_threshold)
    if spec.matrix_dir_max is not None:
        params_overrides["MatrixDimensions_DirectionMaxValue"] = _num(spec.matrix_dir_max)
    if spec.matrix_dir_step is not None:
        params_overrides["MatrixDimensions_DirectionStep"] = _num(spec.matrix_dir_step)
    if spec.matrix_speed_max is not None:
        params_overrides["MatrixDimensions_SpeedMaxValue"] = _num(spec.matrix_speed_max)
    if spec.matrix_speed_min is not None:
        params_overrides["MatrixDimensions_SpeedMinValue"] = _num(spec.matrix_speed_min)
    if spec.matrix_speed_step is not None:
        params_overrides["MatrixDimensions_SpeedStep"] = _num(spec.matrix_speed_step)
    if spec.weibull_method_mapping is not None:
        params_overrides["Weibull_MethodMapping"] = _num(int(spec.weibull_method_mapping))
    if spec.weibull_method_points is not None:
        params_overrides["Weibull_MethodPoints"] = _num(int(spec.weibull_method_points))
    # 高级参数白名单覆盖（显式传入时覆写克隆源值）
    for col, val in spec.param_overrides.items():
        params_overrides[col] = _num(val)
    # 克隆值 + 覆盖（WRAAnalysis_Id 覆盖为新分析）
    params_overrides["Id"] = _lit(param_id)
    params_overrides["WRAAnalysis_Id"] = _lit(analysis_id)
    params_lit, err = _clone_literals_result(db, "WRAAnalysisParameters", T_PARAMETERS,
                                             "WRAAnalysis_Id=" + _lit(source["id"]),
                                             params_overrides)
    if err:
        return err
    guard = _guard_parameter_semantics(params_lit, "克隆源 WRAAnalysisParameters")
    if guard:
        return guard
    # 绘图默认机型一致性（2026-11-24）：克隆只复制源形状，源绘图元素为空/机型为空时
    # 开关=1 就是自相矛盾，复制过去只会得到没有输入的绘图计算（fail-closed）。
    src_mapping_rows = [r for r in elements_rows
                        if (r[1] or "").strip() == "MTDWRAAnalysisMappingConfiguration"]
    null_mapping_rows = [r for r in src_mapping_rows
                         if not r[3] or r[3].strip().upper() == "NULL"]
    effective_wake_mapping = _int_token(params_lit.get("Wake_MappingComputation"))
    if effective_wake_mapping == 1 and not src_mapping_rows:
        return mw.ImportResult(
            False, mw.ImportCode.INPUT,
            f"克隆源 {source['name']} 的绘图计算开关 Wake_MappingComputation=1，"
            "但元素快照里没有绘图元素（MTDWRAAnalysisMappingConfiguration）："
            "绘图计算没有输入，克隆会复制坏形状（fail-closed，未写库）")
    if effective_wake_mapping == 1 and null_mapping_rows:
        return mw.ImportResult(
            False, mw.ImportCode.INPUT,
            f"克隆源 {source['name']} 有 {len(null_mapping_rows)} 个绘图元素没有默认机型"
            "（WindTurbineType_Id 为空）且绘图计算开关=1：克隆会复制坏形状。"
            "请先用 --seed 重建或在 GUI 设置绘图默认机型（fail-closed，未写库）")
    if null_mapping_rows:
        warnings.append({"message":
                         f"克隆源 {source['name']} 的 {len(null_mapping_rows)} 个绘图元素"
                         "没有默认机型（WindTurbineType_Id 为空），克隆原样保留。"
                         "GUI 金样（综合1/3）的绘图元素都有默认机型；如需修复请用 --seed "
                         "重建或在 GUI 设置"})
    effective_parallel_core = _int_token(params_lit["Global_ParallelCore"])
    effective_compute_iec = _int_token(params_lit["Global_ComputeIec"])
    compute_extreme_wind = _extreme_wind_enabled(
        params_lit["Global_ComputeExtremeWind"])
    if ignored_cfd_ids and not compute_extreme_wind:
        reason = ("本次显式 --compute-extreme-wind 0 覆盖了源开关"
                  if spec.compute_extreme_wind == 0 else
                  "源对象自相矛盾：数据层有行、业务无效果")
        return mw.ImportResult(
            False, mw.ImportCode.INPUT,
            "克隆源有极风忽略方向行，但目标有效 Global_ComputeExtremeWind=0"
            f"（{reason}；fail-closed，未写库）")
    try:
        extra_ignored_ids = _resolve_ignore_dirs(
            spec.extreme_wind_ignore_dirs, cfd_rows)
    except LookupError as exc:
        return mw.ImportResult(False, mw.ImportCode.INPUT, str(exc))
    ignored_cfd_ids = list(dict.fromkeys(ignored_cfd_ids + extra_ignored_ids))
    guard = _guard_ignore_dirs_enabled(compute_extreme_wind, ignored_cfd_ids)
    if guard:
        return guard

    # P1-1：源行那三列可能为 NULL（且用户未显式传参）。旧实现直接 float("NULL")
    # 抛 ValueError 穿出 build_plan，调用方连「未写库」都拿不到。回退链：
    # 显式值 → 克隆源有效值 → 表单默认；NULL 视为无源值。
    effective_density = _effective_number(
        params_lit, "Climatology_ReferenceAirDensity", DEFAULT_DENSITY,
        warnings, "空气密度")
    effective_altitude = _effective_number(
        params_lit, "Climatology_ReferenceAirDensityAltitude", DEFAULT_ALTITUDE,
        warnings, "参考海拔")
    effective_sector_step = _effective_number(
        params_lit, "Global_SectorStep", DEFAULT_SECTOR_STEP,
        warnings, "分离区输出")
    effective_compute_profiles = _bool_token(params_lit["Global_ComputeWindSpeedProfiles"])
    effective_compute_wake = _bool_token(params_lit["Global_ComputeWake"])
    effective_compute_curtailment = _bool_token(params_lit["Global_ComputeCurtailment"])
    effective_compute_temporal = _bool_token(params_lit["Global_ComputeTemporalSynthesis"])
    # F1（2026-11-18 发送前置核查）：限功率规则行的唯一写者是
    # mup_turbine_import --curtailment-json，克隆路径只继承开关、不克隆规则行。
    # 开关=1 时补一条明确的前置提示（不 fail-closed：先建综合、再跑限功率写者
    # 是合法顺序）。warning 随 result.data["warnings"] 出到 main()。
    note = _curtailment_precondition_note(effective_compute_curtailment)
    if note:
        warnings.append(note)

    # 逐行克隆全部气象配置（P1-3 多塔）。`--use-turbulence` / `--height` 属于「参考点/
    # 气象参考」表单区，只作用于**被 WRAAnalysis.ReferenceClimatology_Id 引用的那一行**；
    # 其余塔行原样继承各自的源值（不因主塔设置而改写从属塔）。
    cc_lits: list[tuple[str, dict[str, str]]] = []
    ref_cc_lit: Optional[dict[str, str]] = None
    for src_cc in src_cc_ids:
        cc_overrides = {"Id": _lit(new_cc_ids[src_cc])}
        if src_cc == src_ref_cc_id:
            if spec.use_turbulence is not None:
                cc_overrides["UseTurbulence"] = _num(int(spec.use_turbulence))
            if spec.height is not None:
                cc_overrides["SelectedHeight"] = _num(spec.height)
        lit, err = _clone_literals_result(db, "WRAAnalysisClimatologyConfiguration",
                                          T_CLIMATO_CONFIG, "Id=" + _lit(src_cc), cc_overrides)
        if err:
            return err
        lit["Id"] = _lit(new_cc_ids[src_cc])
        # P2-4：源行关键列为 NULL 时不能静默克隆 NULL（新综合会变成不可用对象，
        # 而写后校验的 NULL==NULL 还会通过）。只守两处具名缺口：
        #   ① 任意塔行的 Climatology_Id；② 参考塔行的 SelectedHeight。
        # （放显式 --use-turbulence 1 硬门之前：源数据不完整的报错优先出现。）
        if str(lit.get("Climatology_Id", "")).strip().upper() == "NULL":
            return mw.ImportResult(
                False, mw.ImportCode.INPUT,
                f"克隆源 {source['name']} 的气象配置行 {src_cc} 的 Climatology_Id 为 NULL"
                "（源数据不完整，fail-closed，未写库）")
        if (src_cc == src_ref_cc_id
                and str(lit.get("SelectedHeight", "")).strip().upper() == "NULL"):
            return mw.ImportResult(
                False, mw.ImportCode.INPUT,
                f"克隆源 {source['name']} 的参考气象配置行 {src_cc} 的 SelectedHeight 为 NULL"
                "（源数据不完整；可用 --height 显式给值，fail-closed，未写库）")
        cc_lits.append((src_cc, lit))
        if src_cc == src_ref_cc_id:
            ref_cc_lit = lit
    assert ref_cc_lit is not None
    effective_use_turbulence = _bool_token(ref_cc_lit["UseTurbulence"])
    effective_height = _float_token(ref_cc_lit.get("SelectedHeight"))

    # 显式 --use-turbulence 1 但库内没有 TI/TISD：按用户 2026-12-01 口径**不阻断**
    # 综合计算，降级为 UseTurbulence=0 并给提示。厂商帮助（问答第10期）只说明
    # 「没有湍流强度矩阵时该选项不可用」，并没有要求把整个建综合环节判失败。
    if spec.use_turbulence is True:
        raw_clim = _text_from_literal(ref_cc_lit.get("Climatology_Id", ""))
        downgrade_reason = None
        if raw_clim is None:
            downgrade_reason = "参考气象配置行的 Climatology_Id 为 NULL，无法确认 TI/TISD"
        elif not raw_clim:
            downgrade_reason = "参考气象配置行的 Climatology_Id 为空/无法还原，无法确认 TI/TISD"
        elif effective_height is None:
            downgrade_reason = ("参考气象配置行的 SelectedHeight 为 NULL，无法确认 TI/TISD"
                                "；可用 --height 显式给值")
        elif not _has_ti_tisd(db, raw_clim, effective_height):
            downgrade_reason = (
                f"参考气象 {raw_clim} 在高度 {effective_height}m 没有导入湍流强度 TI/TISD"
                "（ClimatologyTurbulences / ClimatologyTurbulenceStandardDeviations 均无行）")
        if downgrade_reason:
            warnings.append({"message":
                             f"已忽略 --use-turbulence 1：克隆源 {source['name']} 的"
                             f"{downgrade_reason}。本次克隆按 UseTurbulence=0 写入，"
                             "综合计算照常进行；如需湍流结果，请先给该气象导入 TI/TISD"})
            ref_cc_lit["UseTurbulence"] = _num(0)
            effective_use_turbulence = False

    # 时序链接行（P2-1）：**temporal 用哪些塔由源对象的显式选择决定**——用户口径是
    # 「计算时序时人为指定参考塔（代表性最好的塔）」或「选时序完全重合的塔」，克隆时
    # 源对象已包含这个显式选择，不需要也不允许从塔数推断。因此逐行克隆源的
    # WRAAnalysis_TemporalClimatology，条数与源一致（1 塔 1 条、多塔按源实际选择）。
    #   · 源 compute_temporal=1 但 0 条链接行 -> 源对象自相矛盾，拒；
    #   · 链接行引用的配置 Id 不在源气象配置集合内 -> 越界，拒；
    #   · 重复链接行 -> 拒（先于 INSERT）。
    # 显式 --no-compute-temporal 仍是最强覆盖：不读、不写链接行（旧行为不变）。
    # 显式 --compute-temporal 打开但源没有选择时，只有单塔可以无歧义地取唯一塔；
    # 多塔无从推断 -> 拒（要求换带时序选择的源，或改用 --seed --temporal-element）。
    temporal_src_ids: list[str] = []
    if effective_compute_temporal:
        t_rows = _rows(
            db,
            "SELECT WRAAnalysisClimatologyConfiguration_Id "
            "FROM dbo.WRAAnalysis_TemporalClimatology WHERE WRAAnalysis_Id=" +
            _lit(source["id"]) + " ORDER BY WRAAnalysisClimatologyConfiguration_Id;")
        t_ids = [r[0] for r in t_rows]
        if len(set(t_ids)) != len(t_ids):
            return mw.ImportResult(
                False, mw.ImportCode.INPUT,
                f"克隆源 {source['name']} 的时序链接行重复：{len(t_ids)} 行指向 "
                f"{len(set(t_ids))} 个配置（fail-closed，未写库）")
        outside = [t for t in t_ids if t not in new_cc_ids]
        if outside:
            return mw.ImportResult(
                False, mw.ImportCode.INPUT,
                f"克隆源 {source['name']} 的时序链接行引用了不在其气象配置集合内的配置 Id "
                f"{', '.join(outside[:3])}（fail-closed，未写库）")
        if t_ids:
            temporal_src_ids = t_ids
            if len(t_ids) < len(src_cc_ids):
                warnings.append({"message":
                                 f"temporal 只连了 {len(t_ids)}/{len(src_cc_ids)} 座塔："
                                 "按源对象的显式选择克隆，未从塔数推断"})
        elif spec.compute_temporal is None:
            return mw.ImportResult(
                False, mw.ImportCode.INPUT,
                f"克隆源 {source['name']} 的 Global_ComputeTemporalSynthesis=1 但没有"
                "WRAAnalysis_TemporalClimatology 链接行（源对象自相矛盾，fail-closed，未写库）")
        elif len(src_cc_ids) == 1:
            # 单塔显式打开时序：唯一一座塔就是参与塔（旧行为）
            temporal_src_ids = [src_cc_ids[0]]
        else:
            return mw.ImportResult(
                False, mw.ImportCode.INPUT,
                f"克隆源 {source['name']} 有 {len(src_cc_ids)} 座塔且没有时序链接行："
                "无法推断参与时序合成的塔（时序塔必须人为指定，fail-closed；"
                "请改用带时序选择的源，或显式 --no-compute-temporal）")

    # 侧审 S-P1-1：默认原样克隆源行 ExtremeWindReference_Id（含 NULL/NOT NULL），
    # 需清空走 --clear-extreme-wind-reference；不再静默置 NULL。
    # P3-F：清空要成对 —— 生产只观测到 (_Id=NULL, PointId=0) 与 (_Id 非空, PointId=非0) 两种形状
    # （WRAAnalysis 5 行：2 行 NULL/0 + 3 行 1157 带点位），(NULL, 非0) 这种「半清空」从未出现，
    # 而 ExtremeWindReferencePointId 仍是非零点位时 GUI 是否忽略 _Id 属 unknown ⇒ 不造未观测形状。
    if spec.clear_extreme_wind_reference:
        ewr_ref_id, ewr_point_id = "NULL", _num(0)
    else:
        ewr_ref_id = ref["ExtremeWindReference_Id"]
        ewr_point_id = ref["ExtremeWindReferencePointId"]
    wra_lit = {
        "Id": _lit(analysis_id),
        # 名称/描述是本次代码页修复的正主：默认名 `综合{N}` 与用户给的中文描述在 GBK
        # 控制台下按 N'…' 直写会落库成乱码，写后校验又用同一种字面量比对（错得一致，
        # 照样 [OK]）。与 --seed 同口径走 _sql_text。
        "Description": _sql_text(spec.description),
        "Name": _sql_text(new_name),
        "SynthesisNumber": _num(new_number),
        "ExtremeWindReferencePointId": ewr_point_id,
        "ExtremeWindReference_Id": ewr_ref_id,
        "ReferenceClimatology_Id": _lit(cc_id),
        "ComputationObject_Id": _lit(co_id),
    }
    co_lit = {
        "Id": _lit(co_id), "Discriminator": _lit(DISC_WRA_OBJECT),
        "Micro_AtlasId": "NULL", "CFD_Id": "NULL", "Parent_Id": _lit(case_id),
    }
    lp_lit = dict(ref_lp)
    lp_lit["Id"] = _lit(lp_id)
    lp_lit["WRAAnalysis_Id"] = _lit(analysis_id)

    # P1-4：单组信任系数/权重区（源克隆，或无源组时的显式参数）。
    zone = None
    if src_zone_id:
        try:
            zone = _plan_source_weighting_zone(
                db, source["name"], src_zone_id, new_cc_ids, new_element_ids,
                cpm_rows, warnings)
        except LookupError as exc:
            return mw.ImportResult(False, mw.ImportCode.INPUT, str(exc))
    elif spec.weighting_zone_name:
        try:
            _guard_no_weighting_zones(db, a_lit)
            labels: dict[str, str] = {}
            if elements_rows:
                label_ids = {r[2] for r in elements_rows
                             if r[2] and r[2].strip().upper() != "NULL"}
                label_ids.update(
                    text for text in
                    (_text_from_literal(lit.get("Element_Id", "NULL"))
                     for _src, lit in cc_lits)
                    if text)
                if label_ids:
                    label_rows = _rows(
                        db, "SELECT Id, Label FROM dbo.Elements WHERE Id IN (" +
                        ",".join(_lit(i) for i in sorted(label_ids)) + ");")
                    labels = {r[0]: r[1] for r in label_rows}
            cpm_counts: dict[str, int] = {}
            for row in cpm_rows:
                new_el = new_element_ids[row[4]]
                cpm_counts[new_el] = cpm_counts.get(new_el, 0) + 1
            zone = _plan_explicit_weighting_zone(
                spec,
                [{"cc_id": new_cc_ids[src_cc],
                  "element_id": _text_from_literal(lit.get("Element_Id", "NULL")),
                  "label": labels.get(_text_from_literal(
                      lit.get("Element_Id", "NULL")), "")}
                 for src_cc, lit in cc_lits],
                [{"new_element_id": new_element_ids[r[0]], "element_id": r[2],
                  "label": labels.get(r[2], "")} for r in elements_rows],
                cpm_counts)
        except LookupError as exc:
            return mw.ImportResult(False, mw.ImportCode.INPUT, str(exc))
    try:
        cpm_zone_tokens = _cpm_zone_literals(
            cpm_rows, src_zone_id, zone, new_element_ids)
    except LookupError as exc:
        return mw.ImportResult(False, mw.ImportCode.INPUT, str(exc))

    # 7) INSERT 语句（FK 安全序）+ 回滚（逆序）
    stmts: list[str] = []
    rollback: list[str] = []

    stmts.append(_insert("ComputationObject", co_lit))
    for _src_cc, cc_lit in cc_lits:
        stmts.append(_insert("WRAAnalysisClimatologyConfiguration", cc_lit))
    stmts.append(_insert("WRAAnalysis", wra_lit))
    if zone:
        stmts.extend(_weighting_zone_statements(a_lit, zone))
    for src_cc, _lit_row in cc_lits:
        stmts.append(_insert("WRAAnalysis_ClimatologyConfiguration",
                             {"WRAAnalysis_Id": a_lit,
                              "WRAAnalysisClimatologyConfiguration_Id":
                                  _lit(new_cc_ids[src_cc])}))
    stmts.append(_insert("WRAAnalysisParameters", params_lit))
    ignored_inserts, ignored_delete = _ignore_dir_statements(a_lit, ignored_cfd_ids)
    stmts.extend(ignored_inserts)
    # 状态输出行：初始置 ExecutionStatus=0 (Ready / 未运行)，避免 GUI 载入强转枚举时因 NULL 抛错
    stmts.append(_insert("WROutputs", {
        "Id": _lit(outputs_id), "ExecutionStatus": _num(0),
        "Date": "NULL", "Hour_Start": "NULL", "Global_Duration": "NULL",
        "Computation_Duration": "NULL", "ErrorCode": "NULL",
        "WRAnalysis_Id": a_lit,
    }))
    # 机型子树先于风机元素：WRAAnalysisElements.WindTurbineType_Id → WRAWTType (FK)
    stmts.extend(wtt_stmts)
    # 元素先于计算点：CPM.WRAAnalysisElement_Id → WRAAnalysisElements（FK）；
    # 表面区 CPM 行（Element_Id 为空，被 MappingConfiguration.SurfaceZone_Id 引用）
    # 跨综合共享、只引用不复制，故无"表面区先于元素"的循环。
    for r in elements_rows:
        wtt_val = wtt_map.get(r[3]) if r[3] and r[3] not in ("NULL",) else None
        stmts.append(_insert("WRAAnalysisElements", {
            "Id": _lit(new_element_ids[r[0]]), "Discriminator": _lit_or_null(r[1]),
            "Element_Id": _lit_or_null(r[2]),
            "WindTurbineType_Id": _lit(wtt_val) if wtt_val else "NULL",
            "WRAAnalysis_Id": a_lit, "SurfaceZone_Id": _lit_or_null(r[4]),
        }))
    for old, new in new_cpm_ids.items():
        src = next(r for r in cpm_rows if r[0] == old)
        stmts.append(_insert("WRAAnalysisComputationPointConfidenceMethod", {
            "Id": _lit(new), "ComputationId": _num(int(src[1])),
            "IsNearest": _num(int(src[2])), "Zone_Id": cpm_zone_tokens[old],
            "WRAAnalysisElement_Id": _lit(new_element_ids[src[4]]),
            "IsRadius": _num(int(src[5])),
        }))
    for cfd in cfd_ids:
        stmts.append(_insert("WRAAnalysis_CFDs",
                             {"WRAAnalysis_Id": a_lit, "CFD_Id": _lit(cfd)}))
    stmts.append(_insert("WRAAnalysisLargeParkConfiguration", lp_lit))
    for t_src in temporal_src_ids:
        stmts.append(_insert("WRAAnalysis_TemporalClimatology",
                             {"WRAAnalysis_Id": cc_link_a,
                              "WRAAnalysisClimatologyConfiguration_Id":
                                  _lit(new_cc_ids[t_src])}))

    if new_wtt_curve_coll_ids:
        curves_lits = ",".join(_lit(i) for i in new_wtt_curve_coll_ids)
        cert_lits = ",".join(_lit(i) for i in new_wtt_cert_ids)
        des_lits = ",".join(_lit(i) for i in new_wtt_design_ids)
        del_wt = [
            f"DELETE FROM dbo.WRAWTType WHERE WRAAnalysis_Id={a_lit};",
            f"DELETE FROM dbo.WTTypeCurve WHERE WTTypeCurveCollection_Id IN ({curves_lits});",
            f"DELETE FROM dbo.WTTypeCurveCollection WHERE Id IN ({curves_lits});",
            f"DELETE FROM dbo.WTTypeDesign WHERE Id IN ({des_lits});",
            f"DELETE FROM dbo.WTTypeCertification WHERE Id IN ({cert_lits});",
        ]
    else:
        del_wt = [f"DELETE FROM dbo.WRAWTType WHERE WRAAnalysis_Id={a_lit};"]

    del_cpm = ("DELETE FROM dbo.WRAAnalysisComputationPointConfidenceMethod "
               "WHERE WRAAnalysisElement_Id IN (" +
               ",".join(_lit(i) for i in new_element_ids.values()) + ");")
    del_elements = ("DELETE FROM dbo.WRAAnalysisElements WHERE WRAAnalysis_Id=" +
                    a_lit + ";")
    rb_zone = _weighting_zone_rollback_statements(zone) if zone else []
    rollback.extend([
        ignored_delete,
        f"DELETE FROM dbo.WRAAnalysis_TemporalClimatology WHERE WRAAnalysis_Id={a_lit};",
        f"DELETE FROM dbo.WRAAnalysisLargeParkConfiguration WHERE WRAAnalysis_Id={a_lit};",
        f"DELETE FROM dbo.WRAAnalysis_CFDs WHERE WRAAnalysis_Id={a_lit};",
        del_cpm,
        *rb_zone,
        del_elements,
        f"DELETE FROM dbo.WROutputs WHERE WRAnalysis_Id={a_lit};",
        *del_wt,
        f"DELETE FROM dbo.WRAAnalysisParameters WHERE WRAAnalysis_Id={a_lit};",
        f"DELETE FROM dbo.WRAAnalysis_ClimatologyConfiguration WHERE WRAAnalysis_Id={a_lit};",
        f"DELETE FROM dbo.WRAAnalysis WHERE Id={a_lit};",
        # 全部新配置行（单塔 1 行、多塔 N 行）一起删
        "DELETE FROM dbo.WRAAnalysisClimatologyConfiguration WHERE Id IN ("
        + ",".join(_lit(i) for i in new_cc_ids.values()) + ");",
        f"DELETE FROM dbo.ComputationObject WHERE Id={_lit(co_id)};",
    ])

    sql = ("SET NOCOUNT ON; SET XACT_ABORT ON; BEGIN TRANSACTION;\n" + "\n".join(stmts)
           + "\nCOMMIT;\n")
    rollback_sql = ("SET NOCOUNT ON; SET XACT_ABORT ON; BEGIN TRANSACTION;\n"
                    + "\n".join(rollback) + "\nCOMMIT;\n")

    plan_spec = SynthesisSpec(
        site=spec.site, case=spec.case, name=new_name, description=spec.description,
        clone_from=source["name"], configuration=spec.configuration,
        stability=spec.stability, density=effective_density, altitude=effective_altitude,
        sector_step=effective_sector_step, use_turbulence=effective_use_turbulence,
        compute_profiles=effective_compute_profiles, compute_wake=effective_compute_wake,
        compute_curtailment=effective_compute_curtailment,
        compute_temporal=effective_compute_temporal,
        compute_iec=spec.compute_iec,
        compute_extreme_wind=spec.compute_extreme_wind,
        height=effective_height,
        clear_extreme_wind_reference=spec.clear_extreme_wind_reference,
        seed=spec.seed, reference_climatology=spec.reference_climatology,
        reference_element=spec.reference_element,
        computation_id_from=spec.computation_id_from,
        large_park_z0=spec.large_park_z0,
        extreme_wind_reference=spec.extreme_wind_reference,
        wind_turbine_type=spec.wind_turbine_type,
        parallel_core=spec.parallel_core,
        wake_mapping_computation=spec.wake_mapping_computation,
        wake_large_park_computation=spec.wake_large_park_computation,
        strong_wind_threshold=spec.strong_wind_threshold,
        rews_rotor_segments=spec.rews_rotor_segments,
        extreme_wind_type=spec.extreme_wind_type,
        extreme_wind_speed=spec.extreme_wind_speed,
        extreme_wind_speed_100_years=spec.extreme_wind_speed_100_years,
        iec_turbulence_method=spec.iec_turbulence_method,
        iec_alpha_sigma=spec.iec_alpha_sigma,
        iec_turbulence_curtailment_coeff=spec.iec_turbulence_curtailment_coeff,
        turbulence_max_coeff=spec.turbulence_max_coeff,
        turbulence_min_coeff=spec.turbulence_min_coeff,
        turbulence_power_density_threshold=spec.turbulence_power_density_threshold,
        matrix_dir_max=spec.matrix_dir_max,
        matrix_dir_step=spec.matrix_dir_step,
        matrix_speed_max=spec.matrix_speed_max,
        matrix_speed_min=spec.matrix_speed_min,
        matrix_speed_step=spec.matrix_speed_step,
        weibull_method_mapping=spec.weibull_method_mapping,
        weibull_method_points=spec.weibull_method_points,
        param=spec.param,
        extreme_wind_ignore_dirs=list(spec.extreme_wind_ignore_dirs),
        weighting_zone_name=spec.weighting_zone_name,
        weighting_zone_weights=dict(spec.weighting_zone_weights),
        weighting_zone_elements=list(spec.weighting_zone_elements),
        wohler_exponent=spec.wohler_exponent,
    )
    plan_spec.param_overrides = dict(spec.param_overrides)
    # 构造器只存 raw（validate 才解析）；plan JSON 冻结的是**用户输入**方向。
    # clone 的实际写入集合是 源忽略行 ∪ 用户方向，见
    # plan.extreme_wind_ignore_cfd_ids（CFD_Id 集合）。
    plan_spec.extreme_wind_ignore_dirs = list(spec.extreme_wind_ignore_dirs)
    plan_spec.weighting_zone_weights = dict(spec.weighting_zone_weights)
    plan_spec.weighting_zone_elements = list(spec.weighting_zone_elements)

    plan = WritePlan(
        spec=plan_spec, db=db, site_id=site_id, site_name=site_name, case_id=case_id,
        case_name=case_name, analysis_id=analysis_id, computation_object_id=co_id,
        climato_config_id=cc_id, name=new_name, synthesis_number=new_number,
        clone_from_name=source["name"], clone_from_id=source["id"],
        element_count=len(element_ids), cpm_count=len(cpm_rows),
        cpm_insert_count=len(new_cpm_ids), cfd_count=len(cfd_ids),
        temporal=effective_compute_temporal,
        clear_extreme_wind_reference=bool(spec.clear_extreme_wind_reference),
        overrides={
            "density": effective_density, "altitude": effective_altitude,
            "sector_step": effective_sector_step, "use_turbulence": effective_use_turbulence,
            "compute_profiles": effective_compute_profiles, "compute_wake": effective_compute_wake,
            "compute_curtailment": effective_compute_curtailment,
            "compute_temporal": effective_compute_temporal,
            "compute_iec": plan_spec.compute_iec, "compute_extreme_wind": plan_spec.compute_extreme_wind,
            "height": effective_height,
            "reference_param_wake": ref_anchor,
            "effective_parallel_core": effective_parallel_core,
            "effective_compute_iec": effective_compute_iec,
        },
        sql=sql, rollback_sql=rollback_sql,
        wt_type_count=len(wtt_rows), wtt_copy_pairs=wtt_copy_pairs,
        wohler_cert_ids=list(wohler_cert_ids),
        climato_config_ids=list(new_cc_ids.values()),
        climato_source_ids=list(src_cc_ids),
        reference_climatology_source_id=src_ref_cc_id,
        temporal_config_ids=[new_cc_ids[t] for t in temporal_src_ids],
        temporal_source_ids=list(temporal_src_ids),
        extreme_wind_ignore_cfd_ids=list(ignored_cfd_ids),
        weighting_zone_id=(zone or {}).get("zone_id", ""),
        weighting_zone_name=(zone or {}).get("name") or "",
        weighting_zone_name_literal=(zone or {}).get("name_literal", ""),
        weighting_zone_source=(zone or {}).get("source", ""),
        weighting_zone_weights=list(zone["weights"]) if zone else [],
        weighting_zone_element_ids=list(zone["element_ids"]) if zone else [],
        weighting_zone_element_labels=list(zone["element_labels"]) if zone else [],
        weighting_zone_cpm_rows=dict(zone["cpm_rows"]) if zone else {},
        weighting_zone_cpm_rows_updated=(sum(zone["cpm_rows"].values())
                                         if zone else 0),
        notes=notes)
    data = {"plan_obj": plan, "plan": plan.to_dict(),
            "cfd_sectors": [{"id": r[0], "direction": int(r[1]), "stability": int(r[2])}
                            for r in cfd_rows],
            "warnings": warnings}
    return mw.ImportResult(True, mw.ImportCode.OK, "写入计划已生成", data=data)


# --- --seed 计划（表单直建，无克隆）---------------------------------------------

def _param_literal(token: str) -> str:
    """dbo.Parameters 的 Value 文本 → SQL 数值/位字面量。

    'True'/'False' 是 .NET bool 的 ToString（落 bit 列）；其余必须是数值。
    枚举名（如 'Maximum'）不在这里解释——对应列走 PARAM_PINS（int↔名映射 Unknown），
    非数值 token 直接抛 ValueError，由调用方转成 fail-closed（绝不猜）。
    """
    text = (token or "").strip()
    low = text.lower()
    if low in ("true", "false"):
        return "1" if low == "true" else "0"
    float(text)
    return text


def _seed_defaults(db: str, mapping: dict[str, str], what: str) -> dict[str, str]:
    """按 列→键 映射从 dbo.Parameters 取全局默认值（只读）。缺键即 PRECONDITION。"""
    keys = sorted(set(mapping.values()))
    rows = _rows(
        db,
        "SELECT [Key], CONVERT(nvarchar(max), [Value]) FROM dbo.Parameters "
        "WHERE Discriminator='MTDDefaultParameter' AND MTDUserObject_Id IS NULL "
        "AND [Key] IN (" + ",".join(_lit(k) for k in keys) + ");")
    by_key = {r[0]: r[1] for r in rows}
    out: dict[str, str] = {}
    for col, key in mapping.items():
        token = by_key.get(key)
        if token is None or not str(token).strip():
            raise PreconditionError(
                f"dbo.Parameters 缺 {what} 默认键 {key}（MUP 默认参数不全，fail-closed，未写库）")
        out[col] = _param_literal(token)
    return out


def _seed_no_pcm_message(case_name: str, missing: list[str]) -> str:
    """Zero-synthesis case: name the exact elements whose PCM keys are absent."""
    labels = ", ".join(missing[:10]) + (" …" if len(missing) > 10 else "")
    return (f"工况 {case_name} 下没有任何既有综合；{len(missing)} 个非绘图元素缺 "
            "Elements.PersistentComputationModel 计算点键（" + labels + "）。"
            "修复：先运行 mup_element_import --pcm --ground-elevation <label>=<地面高程> "
            "补写 PCM，或在 MUP GUI 中观测/生成计算模型后再重试；本接口不分配新键、未写库。")


def _seed_wt_type(db: str, selector: Optional[str] = None,
                  version_selector: Optional[str] = None) -> dict:
    """解析机型（库 WTType）并校验存量：快照要引用的 4 个子对象必须现存。

    selector：机型名或 Id；None 时要求库内唯一机型（P1-2 之前的行为）。
    version_selector：WTTypeVersion.Name 或 Id；None 时保持 Name TOP1。
    """
    lib = _rows(db, "SELECT Id, Name FROM dbo.WTType ORDER BY Name;")
    if not lib:
        raise PreconditionError("库里没有风机机型（WTType）：先用 mup_turbine_import.py 导入机型再来")
    if selector:
        hit = [r for r in lib if r[1] == selector or r[0] == selector]
        if not hit:
            names = ", ".join(f"{r[1]}({r[0]})" for r in lib)
            raise LookupError(f"机型 {selector} 不存在；可用: {names}")
        if len(hit) > 1:
            raise LookupError(f"机型名 {selector} 不唯一，请用 Id")
        chosen = hit[0]
    elif len(lib) == 1:
        chosen = lib[0]
    else:
        names = ", ".join(f"{r[1]}({r[0]})" for r in lib)
        raise LookupError(f"库里有 {len(lib)} 个机型，请用 --wind-turbine-type 指定: {names}")

    wt_id, wt_name = chosen[0], chosen[1]
    extant = _rows(db, "SELECT COUNT(*) FROM dbo.WTType WHERE Id=" + _lit(wt_id) + ";")
    if int(extant[0][0]) != 1:
        raise PreconditionError(f"机型库行 {wt_name}({wt_id}) 已不存在（dangling），fail-closed")
    refs = _rows(
        db,
        "SELECT ISNULL(Certification_Id,'NULL'), ISNULL(Design_Id,'NULL'), "
        "ISNULL(PowerCurves_Id,'NULL'), ISNULL(ThrustCurves_Id,'NULL') "
        "FROM dbo.WTType WHERE Id=" + _lit(wt_id) + ";")
    if not refs:
        raise PreconditionError(f"读不到机型 {wt_name} 的子对象引用（fail-closed）")
    cert, design, power, thrust = refs[0]
    for label, token, table in (("认证", cert, "WTTypeCertification"),
                                ("设计", design, "WTTypeDesign"),
                                ("功率曲线集", power, "WTTypeCurveCollection"),
                                ("推力曲线集", thrust, "WTTypeCurveCollection")):
        if token.strip().upper() == "NULL":
            raise PreconditionError(f"机型 {wt_name} 缺{label}引用，无法建快照（fail-closed）")
        n = _rows(db, "SELECT COUNT(*) FROM dbo." + table + " WHERE Id=" + _lit(token) + ";")
        if int(n[0][0]) != 1:
            raise PreconditionError(
                f"机型 {wt_name} 的{label}行 {token} 在 dbo.{table} 不存在（dangling），fail-closed")
    version_rows = _rows(
        db, "SELECT Name, Id, ISNULL(Type,0) FROM dbo.WTTypeVersion WHERE WTType_Id="
        + _lit(wt_id) + " ORDER BY Name, Id;")
    # WTTypeVersion.Type（0=性能、1=噪声）：性能曲线快照只认性能版本；噪声版本
    # 只用于给出更准确的报错（同 mup_turbine_import 的 Type 门）。
    versions = [r for r in version_rows if _int_token(r[2]) in (None, 0)]
    noise_versions = [r for r in version_rows if _int_token(r[2]) == 1]
    available = [f"{r[0]}({r[1]})" for r in versions]
    warning = None
    if version_selector:
        hit = [r for r in versions
               if r[0] == version_selector or r[1] == version_selector]
        if not hit:
            noise_hit = [r for r in noise_versions
                         if r[0] == version_selector or r[1] == version_selector]
            if noise_hit:
                raise LookupError(
                    f"机型 {wt_name}({wt_id}) 的版本 {version_selector} 是噪声版本行"
                    "（Type=1），不能作为性能曲线版本；可用性能版本: "
                    + (", ".join(available) if available else "（无性能版本行）"))
            raise LookupError(
                f"机型 {wt_name}({wt_id}) 没有版本 {version_selector}；可用版本: "
                + (", ".join(available) if available else "（无 WTTypeVersion 行）")
                + "（--wt-type-version 可用 Name 或 Id；fail-closed，不回退 TOP1）")
        if len(hit) > 1:
            raise LookupError(
                f"机型 {wt_name}({wt_id}) 的版本 {version_selector} 命中 "
                f"{len(hit)} 行，Name 不唯一；请改用版本 Id: "
                + ", ".join(f"{r[0]}({r[1]})" for r in hit))
        selected = hit[0]
        version_source = "explicit"
    elif versions:
        selected = versions[0]
        version_source = "first-by-name"
        if len(versions) > 1:
            warning = (
                f"机型 {wt_name}({wt_id}) 有 {len(versions)} 个版本，未指定 "
                f"--wt-type-version，按 Name 排序取首项 {selected[0]}({selected[1]})；"
                "可用版本: " + ", ".join(available)
                + "。如不是目标版本，请显式指定 --wt-type-version（Name 或 Id）")
    else:
        selected = None
        version_source = "fallback"

    # 曲线侧事实（owner = mup_turbine_import.curve_version_counts）：快照实际拷贝
    # 哪些曲线行由 WTTypeCurve.Version 决定。三档（fail-closed 优先）：
    #   ① 曲线侧多套版本：所选版本必须在功率曲线里有行，快照只拷该版本；
    #   ② 曲线侧恰好一套且与所选一致：只拷该版本（结果与整集合相同，但显式）；
    #   ③ 曲线侧无版本标注 / 与所选不一致：维持旧行为整集合拷贝 + 警告。
    snapshot_version: Optional[str] = None
    curve_warning = None
    version_text = selected[0] if selected else WRA_WT_VERSION_FALLBACK
    curve_versions: dict[str, list[str]] = {}
    if selected is not None:
        try:
            power_counts = turbine_io.curve_version_counts(db, power, query_rows=_rows)
            thrust_counts = turbine_io.curve_version_counts(db, thrust, query_rows=_rows)
        except Exception as exc:  # noqa: BLE001 —— 版本事实读不到就 fail-closed
            raise PreconditionError(
                f"无法读取机型 {wt_name} 的曲线版本事实: {exc}（fail-closed）")
        curve_versions = {"power": sorted(power_counts),
                          "thrust": sorted(thrust_counts)}
        distinct = sorted({text for text in set(power_counts) | set(thrust_counts)
                           if str(text or "").strip()})
        wanted = str(selected[0] or "").strip().casefold()

        def _matching(counts: dict) -> list[str]:
            return [text for text in counts
                    if str(text).strip().casefold() == wanted]

        matches = [text for text in distinct if str(text).strip().casefold() == wanted]
        power_rows = sum(count for text, count in power_counts.items()
                         if str(text).strip().casefold() == wanted)
        if len(distinct) > 1:
            if not power_rows:
                raise PreconditionError(
                    f"机型 {wt_name}({wt_id}) 的曲线侧有 {len(distinct)} 套版本"
                    f"（{', '.join(distinct)}），所选 {selected[0]!r} 在功率曲线里 0 条："
                    "综合快照会拷进别的版本曲线或写出 0 曲线版本（fail-closed；"
                    "请用 --wt-type-version 选曲线侧存在的版本）")
            snapshot_version = (_matching(power_counts)
                                or _matching(thrust_counts))[0]
        elif len(distinct) == 1 and matches:
            snapshot_version = matches[0]
        elif len(distinct) == 1:
            curve_warning = (
                f"机型 {wt_name} 的曲线侧只有版本 {distinct[0]!r}，与所选 "
                f"{selected[0]!r} 不一致：快照仍按整集合拷贝（与旧行为一致）；"
                "请核对曲线 Version 与 --wt-type-version")
        else:
            curve_warning = (
                f"机型 {wt_name} 的功率/推力曲线没有 Version 标注：快照按整集合拷贝"
                "（无法按版本过滤）")
        if snapshot_version is not None and snapshot_version != selected[0]:
            curve_warning = (
                f"版本行名 {selected[0]!r} 与曲线侧原文 {snapshot_version!r} 不一致："
                "WRAWTType.Version 与快照曲线都使用曲线侧原文")
            version_text = snapshot_version
    return {
        "id": wt_id, "name": wt_name,
        "version": version_text,
        "version_row_name": selected[0] if selected else "",
        "version_id": selected[1] if selected else "",
        "version_source": version_source,
        "version_count": len(versions),
        "available_versions": available,
        "version_warning": warning,
        "snapshot_version": snapshot_version,
        "curve_versions": curve_versions,
        "curve_warning": curve_warning,
        "cert": cert, "design": design, "power": power, "thrust": thrust,
    }


def _seed_slot_key(wt: dict) -> tuple:
    """元素快照槽位键：机型库 Id + WTTypeVersion Id（无版本行时为空串）。

    W29-A4：同一机型选用不同版本的元素各建一套 WRAWTType 子树；库内没有
    WTTypeVersion 行时 version_id=""，同机型的元素仍共用一套（保持旧行为）。
    绘图槽位不按此键去重——每个绘图元素仍各建一套（键为 "mapping:" + element_id）。
    """
    return (str(wt["id"]), str(wt.get("version_id") or ""))


def _resolve_seed_element_types(db: str, turbine_elements: list[dict],
                                mapping: dict[str, str],
                                version_selector: Optional[str] = None,
                                version_mapping: Optional[dict[str, str]] = None,
                                default_type_selector: Optional[str] = None
                                ) -> tuple[dict[str, dict], list[dict]]:
    """--element-type / --element-version：逐风机元素解析「机型 + 版本」快照来源。

    返回 (element_id → 已解析机型 dict, 按 (机型库 Id, 版本 Id) 去重保序的快照列表)。
    fail-closed：元素选择器不是本配置的风机元素、同一元素被指定两次、
    --element-type 有风机元素没被映射（列出元素名）、--element-version 的版本
    不属于该元素最终选中的机型（列该机型可用版本）——不猜默认机型/版本。
    """
    by_selector: dict[str, dict] = {}
    for e in turbine_elements:
        by_selector.setdefault(e["label"], e)
        by_selector.setdefault(e["element_id"], e)

    def _parse_by_element(pairs: dict[str, str], flag: str) -> dict[str, str]:
        """选择器映射 → element_id 映射；未知/同元素重复选择器 fail-closed。"""
        out: dict[str, str] = {}
        unknown: list[str] = []
        duplicates: list[str] = []
        for elem_sel, value in pairs.items():
            elem = by_selector.get(elem_sel)
            if elem is None:
                unknown.append(elem_sel)
                continue
            if elem["element_id"] in out:
                duplicates.append(elem_sel)
                continue
            out[elem["element_id"]] = value
        if unknown:
            names = ", ".join(f"{e['label']}({e['element_id']})" for e in turbine_elements)
            raise LookupError(
                f"{flag} 里的 {', '.join(unknown)} 不是本配置的风机元素；可用: {names}")
        if duplicates:
            raise LookupError(
                f"{flag} 里同一风机元素被指定了多次: {', '.join(duplicates)}（fail-closed）")
        return out

    type_by_element = _parse_by_element(mapping, "--element-type")
    version_by_element = _parse_by_element(
        version_mapping or {}, "--element-version")
    if mapping:
        unmapped = [e["label"] for e in turbine_elements
                    if e["element_id"] not in type_by_element]
        if unmapped:
            raise LookupError(
                f"--element-type 未覆盖 {len(unmapped)} 个风机元素: "
                + ", ".join(unmapped[:10]) + (" …" if len(unmapped) > 10 else "")
                + "（每个风机元素都必须指定机型，fail-closed）")

    cache: dict[tuple, dict] = {}
    wts: dict[tuple, dict] = {}          # (机型库 Id, 版本 Id) -> 机型（去重、保序）
    wt_by_element: dict[str, dict] = {}
    for elem in turbine_elements:
        eid = elem["element_id"]
        type_sel = type_by_element.get(eid, default_type_selector)
        ver_sel = version_by_element.get(eid, version_selector)
        cache_key = (type_sel or "", ver_sel or "")
        if cache_key not in cache:
            cache[cache_key] = _seed_wt_type(db, type_sel, ver_sel)
        resolved = cache[cache_key]
        wt_by_element[eid] = resolved
        wts.setdefault(_seed_slot_key(resolved), resolved)
    return wt_by_element, list(wts.values())


def _resolve_seed_mapping_types(db: str, mapping_elements: list[dict],
                                mapping: dict[str, str], wts: list[dict],
                                version_selector: Optional[str] = None,
                                version_mapping: Optional[dict[str, str]] = None
                                ) -> tuple[dict[str, dict], dict[tuple, dict], list[dict]]:
    """--mapping-type / --mapping-version：绘图元素 → 独立快照（机型 + 版本）。

    返回 (绘图 element_id → 已解析机型 dict, (机型库 Id, 版本 Id) → 机型 dict, warnings)。
    生产金样（综合1/3）：每张综合 2 行 WRAWTType —— 1 行给风机元素、1 行只给绘图；
    两行可指向同一库机型。故绘图机型不复用元素快照，由调用方按槽位各建独立快照。

    规则（不猜）：
      · 显式选择器按绘图元素 label/Id 解析；未知/同一绘图被指定两次 → LookupError；
      · 给了机型或版本映射但配置没有绘图元素 → LookupError；
      · 未被显式覆盖的绘图：仅当「风机元素机型集合 ∪ 显式绘图机型集合」恰 1 个时
        自动挂它（版本取该绘图自己的 --mapping-version，未给沿用全局），否则
        fail-closed 并列出待指定的绘图元素；
      · 显式绘图机型不在风机元素集合内 → 不拒绝，记 warning（可能刻意如此）。
    """
    if not mapping_elements:
        if mapping or version_mapping:
            raise LookupError(
                "--mapping-type/--mapping-version 给了映射，但所选配置没有绘图元素"
                "（MTDElementMapping）；去掉该参数或换含绘图的配置（fail-closed）")
        return {}, {}, []

    by_selector: dict[str, dict] = {}
    for e in mapping_elements:
        by_selector.setdefault(e["label"], e)
        by_selector.setdefault(e["element_id"], e)

    def _parse_by_element(pairs: dict[str, str], flag: str) -> dict[str, str]:
        out: dict[str, str] = {}
        unknown: list[str] = []
        duplicates: list[str] = []
        for elem_sel, value in pairs.items():
            elem = by_selector.get(elem_sel)
            if elem is None:
                unknown.append(elem_sel)
                continue
            if elem["element_id"] in out:
                duplicates.append(elem_sel)
                continue
            out[elem["element_id"]] = value
        if unknown:
            names = ", ".join(f"{e['label']}({e['element_id']})" for e in mapping_elements)
            raise LookupError(
                f"{flag} 里的 {', '.join(unknown)} 不是本配置的绘图元素；可用: {names}")
        if duplicates:
            raise LookupError(
                f"{flag} 里同一绘图元素被指定了多次: {', '.join(duplicates)}（fail-closed）")
        return out

    type_by_element = _parse_by_element(mapping, "--mapping-type")
    version_by_element = _parse_by_element(version_mapping or {}, "--mapping-version")

    cache: dict[tuple, dict] = {}
    libs: dict[tuple, dict] = {}
    mapping_by_element: dict[str, dict] = {}

    def _resolve(wt_sel: Optional[str], ver_sel: Optional[str]) -> dict:
        cache_key = (wt_sel or "", ver_sel or "")
        if cache_key not in cache:
            cache[cache_key] = _seed_wt_type(db, wt_sel, ver_sel)
        return cache[cache_key]

    for e in mapping_elements:
        eid = e["element_id"]
        if eid in type_by_element:
            resolved = _resolve(type_by_element[eid],
                                version_by_element.get(eid, version_selector))
            mapping_by_element[eid] = resolved
            libs[_seed_slot_key(resolved)] = resolved

    element_libs = {wt["id"] for wt in wts}
    union = element_libs | {r["id"] for r in libs.values()}
    missing = [e for e in mapping_elements if e["element_id"] not in mapping_by_element]
    if missing:
        if len(union) != 1:
            names = ", ".join(f"{e['label']}({e['element_id']})" for e in missing)
            avail = ", ".join(f"{w['name']}({w['id']})" for w in wts)
            raise LookupError(
                f"配置有 {len(mapping_elements)} 个绘图元素，本综合用了 {len(union)} 个机型，"
                f"--mapping-type 未指定: {names}；风机元素机型: {avail}。"
                "请用 --mapping-type <绘图>=<机型> 逐个指定"
                "（Excel mapping-types / Launcher 高级映射；不猜默认机型，fail-closed）")
        only = next(iter(union))
        for e in missing:
            resolved = _resolve(only, version_by_element.get(e["element_id"],
                                                             version_selector))
            mapping_by_element[e["element_id"]] = resolved
            libs[_seed_slot_key(resolved)] = resolved

    warnings: list[dict] = []
    for e in mapping_elements:
        wt = mapping_by_element[e["element_id"]]
        if wt["id"] not in element_libs:
            warnings.append({"message":
                             f"绘图 {e['label']} 的默认机型 {wt['name']}({wt['id']}) "
                             "没有被任何风机元素使用，请确认这是有意的"})
    return mapping_by_element, libs, warnings


def _build_seed_plan(spec: SynthesisSpec, db: str, site_id: str, site_name: str,
                     case_id: str, case_name: str, config_id: str, config_name: str,
                     config_size: int,
                     on_existing: str = "fail") -> mw.ImportResult:
    """--seed：不克隆任何源综合，按表单语义现场生成写入计划。

    参数 = dbo.Parameters 全局默认键(56 列映射) + pin 常量(15) + 表单旗；
    元素快照 = Configuration_Element ⋈ Elements 现场生成；
    气象参考行/表面区行/机型快照（含认证/设计/曲线子树）自建；
    ComputationId 只从本 case 既有综合借键（唯一硬 Unknown，见模块头注）。
    """
    warnings: list[dict] = []
    notes: list[str] = []

    # 0) --seed 专有表列契约（克隆路径不查这些表；与克隆路径同一次 IN 查询口径）
    try:
        mismatch = _check_columns_many(db, SEED_SCHEMA_TABLES)
    except RuntimeError as exc:
        # 同 build_plan 的克隆路径：库读不到 → DB_GUARD + 明确原因，
        # 不让异常冒到 main 之外变成「exit 1 + 空 message」。
        return mw.ImportResult(False, mw.ImportCode.DB_GUARD,
                               "无法读取目标库: %s" % exc)
    if mismatch is not None:
        return mw.ImportResult(False, mw.ImportCode.DB_GUARD, mismatch)

    # 1) 配置元素 = 元素快照的现场来源
    el_rows = _rows(
        db,
        "SELECT ce.ElementId, el.Label, el.Discriminator FROM dbo.Configuration_Element ce "
        "JOIN dbo.Elements el ON el.Id=ce.ElementId WHERE ce.ConfigurationId=" +
        _lit(config_id) + " ORDER BY el.Label;")
    if len(el_rows) != config_size:
        raise PreconditionError(
            f"配置 {config_name} 元素数在计划期间变化（配置 {config_size} → 实读 {len(el_rows)}），请重跑")
    elements: list[dict] = []
    for element_id, label, disc in el_rows:
        snapshot_disc = ELEMENT_SNAPSHOT_DISCRIMINATORS.get(disc)
        if snapshot_disc is None:
            raise LookupError(
                f"配置元素 {label}({element_id}) 的判别 {disc} 不在综合快照映射内（fail-closed）")
        elements.append({"element_id": element_id, "label": label,
                         "discriminator": disc, "snapshot": snapshot_disc})
    turbine_elements = [e for e in elements if e["discriminator"] == "MTDElementWindTurbine"]
    mast_elements = [e for e in elements if e["discriminator"] == "MTDElementMast"]
    mapping_elements = [e for e in elements if e["discriminator"] == "MTDElementMapping"]
    if not turbine_elements or not mast_elements:
        raise PreconditionError(
            "所选配置缺机型元素（MTDElementWindTurbine）或测风塔元素（MTDElementMast），"
            "无法建综合（fail-closed）")
    ids_sql = ",".join(_lit(e["element_id"]) for e in elements)

    # 2) CFD 结果链（CFD结果选取）：Case 的 DASCFDObject（可选按热稳定度过滤）
    cfd_filter = ""
    if spec.stability is not None:
        cfd_filter = " AND cfd.Stability=" + _num(spec.stability)
    cfd_rows = _rows(
        db,
        "SELECT co.Id, cfd.Direction, cfd.Stability FROM dbo.ComputationObject co "
        "JOIN dbo.CFD cfd ON cfd.Id=co.CFD_Id WHERE co.Parent_Id=" + _lit(case_id) +
        " AND co.Discriminator=" + _lit(DISC_CFD_OBJECT) + cfd_filter +
        " ORDER BY cfd.Direction;")
    if not cfd_rows:
        raise PreconditionError(
            "工况没有 CFD 计算结果（DASCFDObject）——新建综合必须先有 CFD 结果"
            + (f"（Stability={spec.stability} 过滤后为空）" if spec.stability is not None else ""))
    cfd_ids = [r[0] for r in cfd_rows]

    # 2b) 结果文件门禁（三态）：与克隆路径同一个判据/同一段报文；seed 分支保持
    # 「内部 raise PreconditionError、build_plan 统一折算 PRECONDITION」的既有约定。
    gate = _judge_cfd_results(_probe_cfd_results(db, case_id), len(cfd_rows),
                              spec.allow_no_cfd_result, notes)
    if gate:
        raise PreconditionError(gate.message)

    # 3) 键映射来源：既有综合沿用借键路径；零综合时 PCM 才是 ComputationId 母体。
    analyses = _analyses_of_case(db, case_id)
    key_map: dict[str, list[str]] = {}
    pcm_key_map: dict[str, list[int]] = {}
    pcm_fallback_elements: list[str] = []
    if not analyses:
        needed = [e["element_id"] for e in elements
                  if e["discriminator"] != "MTDElementMapping"]
        try:
            pcm_keys = mup_pcm.read_key_map(db, needed)
        except mup_pcm.PcmError as exc:
            raise PreconditionError(
                f"零综合 case 读取 Elements.PersistentComputationModel 失败（fail-closed）: {exc}；"
                "先运行 mup_element_import --pcm 补写 PCM，或在 GUI 观测/生成计算模型；未写库")
        missing = [e["label"] for e in elements
                   if e["discriminator"] != "MTDElementMapping"
                   and not pcm_keys.get(e["element_id"])]
        if missing:
            raise PreconditionError(_seed_no_pcm_message(case_name, missing))
        all_keys = [cid for eid in needed for cid in pcm_keys[eid]]
        if len(all_keys) != len(set(all_keys)):
            raise PreconditionError(
                "零综合 case 的 Elements.PersistentComputationModel 含重复 ComputationId；"
                "键必须全库唯一，先修复 PCM 再重建综合（fail-closed，未写库）")
        key_map = {eid: [str(cid) for cid in pcm_keys[eid]] for eid in needed}
        pcm_key_map = {eid: list(pcm_keys[eid]) for eid in needed}
        key_src = {"id": "", "number": 0,
                   "name": "Elements.PersistentComputationModel"}
        warnings.append({"message": "零综合 case：ComputationId 键映射来自 "
                                    "Elements.PersistentComputationModel（PCM 母体）"})
    else:
        coverage = _rows(
            db,
            "SELECT a.Id, a.SynthesisNumber, a.Name, COUNT(DISTINCT e.Element_Id) "
            "FROM dbo.WRAAnalysis a JOIN dbo.ComputationObject co ON co.Id=a.ComputationObject_Id "
            "LEFT JOIN dbo.WRAAnalysisElements e ON e.WRAAnalysis_Id=a.Id "
            "AND e.Element_Id IN (" + ids_sql + ") "
            "WHERE co.Parent_Id=" + _lit(case_id) + " AND co.Discriminator=" +
            _lit(DISC_WRA_OBJECT) + " GROUP BY a.Id, a.SynthesisNumber, a.Name "
            "ORDER BY COUNT(DISTINCT e.Element_Id) DESC, a.SynthesisNumber;")
        if spec.computation_id_from:
            sel = spec.computation_id_from
            hit = [r for r in coverage if r[2] == sel or str(r[1]) == sel or r[0] == sel]
            if not hit:
                avail = ", ".join(f"{r[2]}(#{r[1]})" for r in coverage)
                raise LookupError(f"--computation-id-from {sel} 不存在于工况 {case_name}；可用: {avail}")
            chosen_src = hit[0]
        else:
            chosen_src = coverage[0]
            if len(coverage) > 1:
                warnings.append({"message":
                                 f"ComputationId 键映射默认取覆盖最全的综合 {chosen_src[2]}"
                                 f"（{chosen_src[3]}/{len(elements)} 元素）；可用 --computation-id-from 指定"})
        key_src = {"id": chosen_src[0], "number": int(chosen_src[1]), "name": chosen_src[2]}
        key_rows = _rows(
            db,
            "SELECT e.Element_Id, CONVERT(varchar(20), c.ComputationId) "
            "FROM dbo.WRAAnalysisElements e LEFT JOIN "
            "dbo.WRAAnalysisComputationPointConfidenceMethod c ON c.WRAAnalysisElement_Id=e.Id "
            "WHERE e.WRAAnalysis_Id=" + _lit(key_src["id"]) +
            " AND e.Element_Id IN (" + ids_sql + ") ORDER BY e.Element_Id, c.ComputationId;")
        for element_id, token in key_rows:
            if token is None or token.strip().upper() == "NULL":
                continue
            key_map.setdefault(element_id, []).append(token)
        missing = [e for e in elements
                   if e["discriminator"] != "MTDElementMapping" and not key_map.get(e["element_id"])]
        if missing:
            # 2026-11-24：既有综合只快照它创建时的元素；常见「先有 1 个旧综合，后来
            # 加风机/测风塔」——新元素在键源里没有 CPM 行。PCM 是 ComputationId 的
            # 权威母体（零综合分支同源），因此只对缺失元素回退 PCM；PCM 也缺才
            # fail-closed。借键 + PCM 混用时，最终键集合必须全库唯一。
            src_name = key_src["name"]
            need_ids = [e["element_id"] for e in missing]
            try:
                pcm_keys = mup_pcm.read_key_map(db, need_ids)
            except mup_pcm.PcmError as exc:
                labels = ", ".join(e["label"] for e in missing[:10]) + (
                    " …" if len(missing) > 10 else "")
                raise PreconditionError(
                    f"键映射源 {src_name} 未覆盖 {len(missing)} 个元素（{labels}），"
                    "且回退读取 Elements.PersistentComputationModel 失败（fail-closed）: "
                    f"{exc}；先运行 mup_element_import --pcm --ground-elevation "
                    "<label>=<地面高程> 补写 PCM，或在 MUP GUI 中观测/生成计算模型，或"
                    "用 --computation-id-from 指定覆盖更全的既有综合；未写库")
            still = [e for e in missing if not pcm_keys.get(e["element_id"])]
            if still:
                labels = ", ".join(e["label"] for e in still[:10]) + (
                    " …" if len(still) > 10 else "")
                raise PreconditionError(
                    f"键映射源 {src_name} 未覆盖 {len(missing)} 个元素，且其中 "
                    f"{len(still)} 个在 Elements.PersistentComputationModel 里也没有键"
                    f"（{labels}）：先运行 mup_element_import --pcm --ground-elevation "
                    "<label>=<地面高程> 补写 PCM，或在 MUP GUI 中观测/生成计算模型，或"
                    "用 --computation-id-from 指定覆盖更全的既有综合；"
                    "本接口不分配新键、未写库")
            for element in missing:
                eid = element["element_id"]
                key_map[eid] = [str(cid) for cid in pcm_keys[eid]]
            # 冻结完整期望键映射：写后校验逐对比较（不再看键源综合的 SQL 集合）。
            pcm_key_map = {eid: [int(cid) for cid in ids]
                           for eid, ids in key_map.items()}
            pcm_fallback_elements = [e["label"] for e in missing]
            key_src["name"] = src_name + " + PCM({} 元素)".format(len(missing))
            warnings.append({"message":
                             f"键映射源 {src_name} 未覆盖 {len(missing)} 个元素"
                             f"（{', '.join(pcm_fallback_elements[:10])}"
                             f"{' …' if len(pcm_fallback_elements) > 10 else ''}）；"
                             "这些元素的 ComputationId 已从 "
                             "Elements.PersistentComputationModel（PCM）回退补齐"})
        all_keys = [cid for ids in key_map.values() for cid in ids]
        if len(all_keys) != len(set(all_keys)):
            raise PreconditionError(
                "目标元素的 ComputationId 键存在重复（借键 + PCM 混合后必须全库唯一）；"
                "请修复键源/PCM 后重试（fail-closed，未写库）")

    # 4) 测风塔气象：一塔一气象（用户口径）。参考塔的气象来自 --reference-climatology；
    #    其余塔必须用 --element-climatology 显式指定（气象名可能很长、包含元素名，但不猜）。
    if not (spec.reference_climatology and spec.reference_climatology.strip()):
        raise PreconditionError("--seed 必须指定 --reference-climatology")

    def _elem_of(sel: str, flag: str) -> dict:
        hit = [e for e in mast_elements if e["label"] == sel or e["element_id"] == sel]
        if not hit:
            names = ", ".join(f"{e['label']}({e['element_id']})" for e in mast_elements)
            raise LookupError(f"{flag} 的 {sel} 不是本配置里的测风塔；可用: {names}")
        if len(hit) > 1:
            raise LookupError(f"{flag} 的 {sel} 命中 {len(hit)} 座测风塔，请用元素 Id")
        return hit[0]

    def _resolve_pairs(raw: dict, flag: str) -> dict[str, str]:
        """selector 映射 → 元素 element_id 映射（未知元素/同一元素两次都 fail-closed）。"""
        out: dict[str, str] = {}
        for sel, value in raw.items():
            element = _elem_of(sel, flag)
            if element["element_id"] in out:
                raise LookupError(
                    f"{flag} 里同一测风塔被指定了多次: {sel}（fail-closed）")
            out[element["element_id"]] = value
        return out

    clim_map = _resolve_pairs(spec.climatology_map, "--element-climatology")
    height_map = _resolve_pairs(spec.height_map, "--element-height")
    use_turbulence_map = _resolve_pairs(spec.use_turbulence_map,
                                       "--element-use-turbulence")
    # 每塔一行 vs 旧单塔路径：显式给了任一按塔参数，或配置本来就有多座塔 -> 每塔一行。
    per_tower = bool(clim_map or height_map or use_turbulence_map
                     or spec.temporal_elements or len(mast_elements) > 1)
    if len(mast_elements) > 1 and not clim_map:
        names = ", ".join(f"{e['label']}({e['element_id']})" for e in mast_elements)
        raise LookupError(
            f"配置里有 {len(mast_elements)} 座测风塔：必须用 --element-climatology 给每座塔"
            "指定气象（一塔一气象，不靠名字猜）；可用塔: " + names)

    # 5) 参考塔元素：--reference-element 显式指定；单塔即那座塔；多塔时允许把
    #    `--element-climatology` 里**唯一省略的那一座**当参考塔（它的气象沿用
    #    --reference-climatology），否则必须显式指定 —— 不猜。
    if spec.reference_element:
        ref_element = _elem_of(spec.reference_element, "--reference-element")
    elif len(mast_elements) == 1:
        ref_element = mast_elements[0]
    else:
        omitted = [e for e in mast_elements if e["element_id"] not in clim_map]
        if len(omitted) != 1:
            names = ", ".join(f"{e['label']}({e['element_id']})" for e in mast_elements)
            raise LookupError(
                f"配置里有 {len(mast_elements)} 座测风塔，请用 --reference-element 指定气象"
                "参考塔，或在 --element-climatology 里只省略参考塔一座；可用塔: " + names)
        ref_element = omitted[0]

    tower_elements = mast_elements if per_tower else [ref_element]
    # 参考塔以外的每一座都必须显式映射气象（一塔一气象，不拿参考气象兜底猜 ——
    # 真实数据里元素名与气象名不对应，如 Mast1 ↔ C1831）。
    missing_clim = [e["label"] for e in tower_elements
                    if e["element_id"] != ref_element["element_id"]
                    and e["element_id"] not in clim_map]
    if missing_clim:
        raise LookupError(
            f"--element-climatology 未覆盖 {len(missing_clim)} 座测风塔: "
            + ", ".join(missing_clim[:10]) + (" …" if len(missing_clim) > 10 else "")
            + "（一塔一气象，必须显式指定，fail-closed；参考塔可省略）")

    # 5b) 每座塔的气象 / 高度 / UseTurbulence：全部显式给出或由库内数据唯一确定。
    clim_cache: dict[str, tuple[str, str]] = {}

    def _clim_of(selector: str) -> tuple[str, str]:
        if selector not in clim_cache:
            rows = _rows(db, "SELECT Id, Name FROM dbo.Climatologies WHERE " +
                         mw._sql_name_or_id("Name", "Id", selector) + ";")
            if not rows:
                avail = ", ".join(r[0] for r in _rows(
                    db, "SELECT Name FROM dbo.Climatologies ORDER BY Name;"))
                raise LookupError(f"气象参考 {selector} 不存在；可用: {avail}")
            if len(rows) > 1:
                raise LookupError(f"气象参考 {selector} 不唯一，请用 Id")
            clim_cache[selector] = (rows[0][0], rows[0][1])
        return clim_cache[selector]

    heights_cache: dict[str, list[float]] = {}

    def _heights_of(clim_id: str, label: str) -> list[float]:
        if clim_id not in heights_cache:
            heights_cache[clim_id] = [float(r[0]) for r in _rows(
                db, "SELECT Meter FROM dbo.ClimatologyHeights WHERE Climatology_Id=" +
                _lit(clim_id) + " ORDER BY Meter;")]
        heights = heights_cache[clim_id]
        if not heights:
            raise PreconditionError(
                f"气象 {label} 没有高度行（ClimatologyHeights）："
                "先用 mup_weather_import.py 导入")
        return heights

    def _has_turbulence(clim_id: str, height: float) -> bool:
        """该气象该高度是否导入了 TI/TISD（模块级 `_has_ti_tisd` 的 seed 闭包薄封装）。"""
        return _has_ti_tisd(db, clim_id, height)

    climato_rows: list[dict] = []
    for element in tower_elements:
        is_ref = element["element_id"] == ref_element["element_id"]
        clim_selector = clim_map.get(element["element_id"], spec.reference_climatology)
        clim_id, clim_name = _clim_of(clim_selector)
        heights = _heights_of(clim_id, clim_name)
        if element["element_id"] in height_map:
            height = height_map[element["element_id"]]
            if not any(abs(h - height) < 1e-6 for h in heights):
                raise LookupError(
                    f"--element-height {element['label']}={height} 不在气象 {clim_name} "
                    f"的高度集 {heights} 内")
        elif is_ref and spec.height is not None:
            height = spec.height
            if not any(abs(h - height) < 1e-6 for h in heights):
                raise LookupError(
                    f"--height {height} 不在气象参考 {spec.reference_climatology} "
                    f"的高度集 {heights} 内")
        elif len(heights) == 1:
            height = heights[0]
        elif is_ref:
            raise LookupError(
                f"--height 必填：气象参考 {spec.reference_climatology} 有 "
                f"{len(heights)} 个高度 {heights}")
        else:
            raise LookupError(
                f"--element-height 必填：测风塔 {element['label']} 的气象 {clim_name} 有 "
                f"{len(heights)} 个高度 {heights}（无法判断用哪个，fail-closed）")
        # UseTurbulence 优先级：按塔显式覆盖（最具体，参考塔同样生效）→
        # --use-turbulence（只对参考行，且该塔未出现在按塔映射时兜底）→
        # TI/TISD 自动判定。单塔旧路径（没有任何按塔参数）保持「未勾即 0」且不查
        # TI 表。2026-12-02 内网：生成器同时写了标量 false（模板残留）和参考塔
        # 按塔 true，旧顺序让标量压掉按塔值，参考塔静默变 0——按塔值更具体，优先。
        # 显式 true 但库内没有 TI/TISD 时**只提示并降级为 0**（2026-12-01 用户口径）：
        # 没有实测湍流矩阵的项目很常见，不能让综合建项失败；显式 false 永远允许。
        # explicit_true 在每个胜出分支内赋值，与优先级链严格同源：两条显式通道
        # （按塔 map 与参考行 --use-turbulence）都受门约束。
        explicit_true = False
        if element["element_id"] in use_turbulence_map:
            use_turbulence = use_turbulence_map[element["element_id"]]
            explicit_true = use_turbulence
        elif is_ref and spec.use_turbulence is not None:
            use_turbulence = bool(spec.use_turbulence)
            explicit_true = use_turbulence
        elif per_tower:
            use_turbulence = _has_turbulence(clim_id, height)
        else:
            use_turbulence = False
        if explicit_true and not _has_turbulence(clim_id, height):
            # 用户 2026-12-01 口径：库内没有 TI/TISD 时只提示并自动取消勾选，
            # 不阻断综合计算（真实项目存在「有气象但没有实测湍流矩阵」的情况）。
            if element["element_id"] in use_turbulence_map:
                off_hint = f"--element-use-turbulence {element['label']}=false"
            else:
                off_hint = "--use-turbulence 0（参考行兜底值）"
            warnings.append({"message":
                             f"测风塔 {element['label']} 要求 UseTurbulence=1，但气象 {clim_name} "
                             f"在高度 {height}m 没有导入湍流强度 TI/TISD（ClimatologyTurbulences / "
                             "ClimatologyTurbulenceStandardDeviations 均无行）。已自动按 "
                             "UseTurbulence=0 写入，综合计算照常进行。如需湍流结果："
                             "① 先用 mup_weather_import.py 导入该气象该高度的 TI/TISD；"
                             f"② 或显式关闭（{off_hint}）消除此提示"})
            use_turbulence = False
        keys = key_map.get(element["element_id"]) or []
        if len(keys) != 1:
            raise PreconditionError(
                f"测风塔 {element['label']} 在键映射源 {key_src['name']} 里有 "
                f"{len(keys)} 个计算点（金样塔=1），fail-closed")
        climato_rows.append({
            "element_id": element["element_id"], "element_label": element["label"],
            "climatology_id": clim_id, "climatology_name": clim_name,
            "height": height, "use_turbulence": use_turbulence,
            "computation_id": int(keys[0]), "cc_id": str(uuid.uuid4())})

    row_by_element = {r["element_id"]: r for r in climato_rows}
    ref_row = row_by_element[ref_element["element_id"]]
    height = ref_row["height"]

    # 6) 机型快照：逐风机元素解析「机型 + 版本」。未给 --element-type 时由
    #    default_type_selector 走「全库唯一机型/--wind-turbine-type」单机型行为；
    #    给了 --element-type 则按元素映射到多个机型（P1-2）；--element-version 可
    #    进一步按元素选版本（同一机型不同版本各建一套快照，W29-A4）。
    wt_by_element, wts = _resolve_seed_element_types(
        db, turbine_elements, spec.element_type_map, spec.wt_type_version,
        version_mapping=spec.element_version_map,
        default_type_selector=spec.wind_turbine_type)

    # 6b) 绘图默认机型：生产金样 综合1/3 的每个绘图元素都挂本综合独立的 WRAWTType
    #     快照（即使与风机元素同一库机型，也是两行）。单机型配置未显式给映射时自动
    #     挂唯一机型；多机型未给全即 fail-closed（不猜）。--mapping-version 同理按
    #     绘图元素选版本。
    mapping_by_element, mapping_libs, mapping_warnings = _resolve_seed_mapping_types(
        db, mapping_elements, spec.mapping_type_map, wts, spec.wt_type_version,
        version_mapping=spec.mapping_version_map)
    warnings.extend(mapping_warnings)
    # 版本审计按 (机型库 Id, 版本 Id) 去重；同一机型的不同版本各有一条记录，
    # 同一 (机型,版本) 用于元素/绘图槽位时只告警一次。
    all_libs: dict[tuple, dict] = {}
    for wt in list(wts) + list(mapping_libs.values()):
        all_libs.setdefault(_seed_slot_key(wt), wt)
    for wt in all_libs.values():
        if wt.get("version_warning"):
            warnings.append({"message": wt["version_warning"]})
        if wt.get("curve_warning"):
            warnings.append({"message": wt["curve_warning"]})
        if wt["version_source"] == "fallback":
            warnings.append({"message":
                             f"机型 {wt['name']} 没有 WTTypeVersion 行，版本名用兜底 "
                             f"{WRA_WT_VERSION_FALLBACK}"})
    # 同一机型在本综合出现多个版本：数据层形状已按版本建快照，但 MUP 计算/导出
    # 是否按元素取对应曲线**未实测**（UNKNOWN）——只告警，不阻断。
    by_library: dict[str, list[dict]] = {}
    for wt in all_libs.values():
        by_library.setdefault(str(wt["id"]), []).append(wt)
    for variants in by_library.values():
        if len(variants) > 1:
            warnings.append({"message":
                "同一机型 {}（{}）在本综合使用了 {} 个版本（{}）：已按 (机型,版本) 各建一套 "
                "WRAWTType 快照；MUP 综合/导出的按元素取曲线行为未实测（UNKNOWN），"
                "请先在副本库用 GUI 与综合结果验证。".format(
                    variants[0]["name"], variants[0]["id"], len(variants),
                    "、".join(sorted(v["version"] for v in variants)))})

    # 7) 同名/同序号冲突（与克隆路径同口径）
    new_number = max([a["number"] for a in analyses] + [0]) + 1
    new_name = spec.name or f"综合{new_number}"
    dup = _rows(
        db,
        "SELECT COUNT(*) FROM dbo.WRAAnalysis a "
        "JOIN dbo.ComputationObject c ON c.Id=a.ComputationObject_Id "
        "WHERE c.Parent_Id=" + _lit(case_id) +
        " AND (a.Name=" + _sql_text(new_name) + " OR a.SynthesisNumber=" + _num(new_number) + ");")
    if int(dup[0][0]) > 0:
        existing_named = _existing_analysis_named(db, case_id, spec.name)
        if on_existing == "skip" and existing_named:
            return mw.ImportResult(
                True, mw.ImportCode.SKIPPED,
                "同名综合「{}」已存在（#{}），按 --on-existing skip 沿用（不新建）"
                .format(existing_named["name"], existing_named["number"]),
                data={"skipped": True, "analysis_id": existing_named["id"],
                      "computation_object_id": existing_named["co_id"],
                      "synthesis_number": existing_named["number"],
                      # 编排器按名称把导出行绑到本链实际综合号：skip 回执没有 plan，
                      # 缺 name 会让导出继续用工作簿里的旧号（可能导错综合）。
                      "name": existing_named["name"],
                      # 发送步按 case 解析对象：skip 回执没有 plan.case_id，缺了会
                      # 退回站点名，已有综合就发不出去（续跑/重跑漏发）。
                      "case_id": case_id})
        return mw.ImportResult(False, mw.ImportCode.CONFLICT,
                               f"同名/同序号综合已存在: {new_name}#{new_number}（fail-closed）")

    # 8) 新 Id
    analysis_id = str(uuid.uuid4())
    co_id = str(uuid.uuid4())
    # 参考塔那行的新 Id 就是 WRAAnalysis.ReferenceClimatology_Id（每塔一行，各有新 Id）。
    cc_id = ref_row["cc_id"]
    param_id = str(uuid.uuid4())
    lp_id = str(uuid.uuid4())
    # 快照槽位：每个不同 (机型库 Id, 版本 Id) 一个「元素槽位」；每个绘图元素再各一个
    # 「绘图槽位」（即使机型库 Id 相同也独立一套，复刻生产金样 1:1）。
    snapshot_slots: list[dict] = (
        [{"key": _seed_slot_key(wt), "library": wt, "role": "element"}
         for wt in wts]
        + [{"key": "mapping:" + e["element_id"],
            "library": mapping_by_element[e["element_id"]],
            "role": "mapping"}
           for e in mapping_elements])
    wt_type_ids = {s["key"]: str(uuid.uuid4()) for s in snapshot_slots}
    wt_cert_ids = {s["key"]: str(uuid.uuid4()) for s in snapshot_slots}
    # --wohler-exponent（seed）：只收集「元素槽位」（风机元素机型）的认证行；
    # 绘图槽位保持机型库原值（生产 综合4 的绘图默认机型认证不跟着改）。
    wohler_cert_ids = [wt_cert_ids[s["key"]] for s in snapshot_slots
                       if s["role"] == "element"] if spec.wohler_exponent is not None else []
    if spec.wohler_exponent is not None and not wohler_cert_ids:
        return mw.ImportResult(
            False, mw.ImportCode.INPUT,
            "本综合没有风机元素机型快照，--wohler-exponent 没有可修改的认证行"
            "（fail-closed，未写库）")
    wt_design_ids = {s["key"]: str(uuid.uuid4()) for s in snapshot_slots}
    wt_power_ids = {s["key"]: str(uuid.uuid4()) for s in snapshot_slots}
    wt_thrust_ids = {s["key"]: str(uuid.uuid4()) for s in snapshot_slots}
    new_element_ids = {e["element_id"]: str(uuid.uuid4()) for e in elements}
    surface_ids = [str(uuid.uuid4()) for _ in mapping_elements]
    surface_of = {e["element_id"]: sid for e, sid in zip(mapping_elements, surface_ids)}

    # 9) 参数：默认键 + pin + 表单旗
    seed_density = spec.density if spec.density is not None else DEFAULT_DENSITY
    seed_altitude = spec.altitude if spec.altitude is not None else DEFAULT_ALTITUDE
    seed_sector_step = spec.sector_step if spec.sector_step is not None else DEFAULT_SECTOR_STEP
    seed_use_turbulence = bool(ref_row["use_turbulence"])
    seed_compute_profiles = bool(spec.compute_profiles) if spec.compute_profiles is not None else False
    seed_compute_wake = bool(spec.compute_wake) if spec.compute_wake is not None else False
    seed_compute_curtailment = bool(spec.compute_curtailment) if spec.compute_curtailment is not None else False
    seed_compute_temporal = bool(spec.compute_temporal) if spec.compute_temporal is not None else False
    # F1（2026-11-18 发送前置核查）：seed 路径同样只写开关、不写限功率约束行；
    # 开关=1 时补一条明确的前置提示（规则由 mup_turbine_import --curtailment-json 写）。
    note = _curtailment_precondition_note(seed_compute_curtailment)
    if note:
        warnings.append(note)

    param_lit = _seed_defaults(
        db, {c: k for c, k in PARAM_DEFAULTS_KEY.items() if c not in PARAM_PINS},
        "WRAAnalysisParameters")
    param_lit.update(PARAM_PINS)
    param_lit["Climatology_ReferenceAirDensity"] = _num(seed_density)
    param_lit["Climatology_ReferenceAirDensityAltitude"] = _num(seed_altitude)
    param_lit["Global_SectorStep"] = _num(seed_sector_step)
    param_lit["Global_ComputeWindSpeedProfiles"] = _num(int(seed_compute_profiles))
    param_lit["Global_ComputeWake"] = _num(int(seed_compute_wake))
    param_lit["Global_ComputeCurtailment"] = _num(int(seed_compute_curtailment))
    param_lit["Global_ComputeTemporalSynthesis"] = _num(int(seed_compute_temporal))
    if spec.compute_iec is not None:
        param_lit["Global_ComputeIec"] = _num(int(spec.compute_iec))
    if spec.compute_extreme_wind is not None:
        param_lit["Global_ComputeExtremeWind"] = _num(int(spec.compute_extreme_wind))
    if spec.parallel_core is not None:
        param_lit["Global_ParallelCore"] = _num(int(spec.parallel_core))
    if spec.wake_mapping_computation is not None:
        param_lit["Wake_MappingComputation"] = _num(int(spec.wake_mapping_computation))
    if spec.wake_large_park_computation is not None:
        param_lit["Wake_LargeParkComputation"] = _num(int(spec.wake_large_park_computation))
    if spec.strong_wind_threshold is not None:
        param_lit["Global_StrongWindThreshold"] = _num(spec.strong_wind_threshold)
    if spec.rews_rotor_segments is not None:
        param_lit["Global_RewsRotorSegments"] = _num(int(spec.rews_rotor_segments))
    if spec.extreme_wind_type is not None:
        param_lit["ExtremeWind_Type"] = _num(int(spec.extreme_wind_type))
    if spec.extreme_wind_speed is not None:
        param_lit["ExtremeWind_ReferenceSpeed"] = _num(spec.extreme_wind_speed)
    if spec.extreme_wind_speed_100_years is not None:
        param_lit["ExtremeWind_ReferenceSpeed100Years"] = _num(spec.extreme_wind_speed_100_years)
    if spec.iec_turbulence_method is not None:
        param_lit["IEC_IECTurbulenceMethod"] = _num(int(spec.iec_turbulence_method))
    if spec.iec_alpha_sigma is not None:
        param_lit["IEC_DefaultAlphaSigma"] = _num(spec.iec_alpha_sigma)
    if spec.iec_turbulence_curtailment_coeff is not None:
        param_lit["IEC_TurbulenceCoefficientUnderCurtailment"] = _num(spec.iec_turbulence_curtailment_coeff)
    if spec.turbulence_max_coeff is not None:
        param_lit["Turbulence_MaxTurbulenceThresholdCoefficient"] = _num(spec.turbulence_max_coeff)
    if spec.turbulence_min_coeff is not None:
        param_lit["Turbulence_MinTurbulenceThresholdCoefficient"] = _num(spec.turbulence_min_coeff)
    if spec.turbulence_power_density_threshold is not None:
        param_lit["Turbulence_TurbulenceThresholdForPowerDensity"] = _num(spec.turbulence_power_density_threshold)
    if spec.matrix_dir_max is not None:
        param_lit["MatrixDimensions_DirectionMaxValue"] = _num(spec.matrix_dir_max)
    if spec.matrix_dir_step is not None:
        param_lit["MatrixDimensions_DirectionStep"] = _num(spec.matrix_dir_step)
    if spec.matrix_speed_max is not None:
        param_lit["MatrixDimensions_SpeedMaxValue"] = _num(spec.matrix_speed_max)
    if spec.matrix_speed_min is not None:
        param_lit["MatrixDimensions_SpeedMinValue"] = _num(spec.matrix_speed_min)
    if spec.matrix_speed_step is not None:
        param_lit["MatrixDimensions_SpeedStep"] = _num(spec.matrix_speed_step)
    if spec.weibull_method_mapping is not None:
        param_lit["Weibull_MethodMapping"] = _num(int(spec.weibull_method_mapping))
    if spec.weibull_method_points is not None:
        param_lit["Weibull_MethodPoints"] = _num(int(spec.weibull_method_points))
    # 高级参数白名单覆盖（显式传入时覆写默认值）
    for col, val in spec.param_overrides.items():
        param_lit[col] = _num(val)
    param_lit["Id"] = _lit(param_id)
    param_lit["WRAAnalysis_Id"] = _lit(analysis_id)
    guard = _guard_parameter_semantics(param_lit, "本综合参数（dbo.Parameters 默认键 + 表单旗）")
    if guard:
        return guard
    # 9b) 绘图计算开关必须有输入：开关=1 而配置没有绘图元素 = 绘图计算无输入，
    #     MUP 侧行为未定义（生产金样 综合1/3 的开关=0、但绘图默认机型仍非空）。
    effective_wake_mapping = _int_token(param_lit.get("Wake_MappingComputation"))
    if effective_wake_mapping == 1 and not mapping_elements:
        origin = ("--wake-mapping-computation 1"
                  if spec.wake_mapping_computation == 1 else
                  "dbo.Parameters 默认键 WRAAnalysisWakeParameters_MappingComputation=1")
        raise PreconditionError(
            f"配置 {config_name} 没有绘图元素（MTDElementMapping），但绘图计算开关=1"
            f"（来源: {origin}）：绘图计算没有输入。请改用含绘图元素的配置，或显式 "
            "--wake-mapping-computation 0（fail-closed，未写库）")
    effective_parallel_core = _int_token(param_lit["Global_ParallelCore"])
    effective_compute_iec = _int_token(param_lit["Global_ComputeIec"])
    seed_compute_extreme_wind = _extreme_wind_enabled(
        param_lit["Global_ComputeExtremeWind"])
    try:
        ignored_cfd_ids = _resolve_ignore_dirs(spec.extreme_wind_ignore_dirs, cfd_rows)
    except LookupError as exc:
        return mw.ImportResult(False, mw.ImportCode.INPUT, str(exc))
    guard = _guard_ignore_dirs_enabled(seed_compute_extreme_wind, ignored_cfd_ids)
    if guard:
        return guard

    # 10) 大型风电场配置（默认键 + Z0 参数化 + 名 '场区 1' + 无推力曲线）
    lp_lit = _seed_defaults(db, LARGE_PARK_DEFAULT_KEYS, "WRAAnalysisLargeParkConfiguration")
    lp_lit.update({
        "Id": _lit(lp_id),
        "LargeParkParameters_Z0": _num(spec.large_park_z0),
        "LargeParkThrustCurve_Id": "NULL",
        "WRAAnalysis_Id": _lit(analysis_id),
        "LargeParkParameters_Name": _sql_text(DEFAULT_LARGE_PARK_NAME),
    })

    # 11) 极风参考：缺省 (NULL,0)；给了元素则 (该塔 Element_Id, 该塔计算点)。
    #     P1-3 seed 侧：每塔都有自己的配置行，因此可指向任一一座已建塔（不再限参考塔）。
    if spec.extreme_wind_reference:
        sel = spec.extreme_wind_reference
        hit = [e for e in mast_elements if e["label"] == sel or e["element_id"] == sel]
        if not hit:
            names = ", ".join(f"{e['label']}({e['element_id']})" for e in mast_elements)
            raise LookupError(f"--extreme-wind-reference {sel} 不是本配置里的测风塔；可用: {names}")
        ewr_row = row_by_element.get(hit[0]["element_id"])
        if ewr_row is None:
            raise LookupError(
                f"--extreme-wind-reference {sel} 没有对应的气象配置行（本综合只给 "
                + ", ".join(r["element_label"] for r in climato_rows)
                + " 建了行，fail-closed）")
        ewr_ref, ewr_point = _lit(ewr_row["element_id"]), _num(ewr_row["computation_id"])
    else:
        ewr_ref, ewr_point = "NULL", _num(0)

    # 12) 写入语句（FK 安全序）+ 逆序回滚
    stmts: list[str] = []
    rollback: list[str] = []
    a_lit = _lit(analysis_id)

    def _insert(table: str, cols: dict) -> str:
        return ("INSERT INTO dbo.%s (%s) VALUES (%s);" % (
            table, ", ".join(cols), ", ".join(cols[c] for c in cols)))

    stmts.append(_insert("ComputationObject", {
        "Id": _lit(co_id), "Discriminator": _lit(DISC_WRA_OBJECT),
        "Micro_AtlasId": "NULL", "CFD_Id": "NULL", "Parent_Id": _lit(case_id)}))
    # 每座测风塔 1 行气象配置（单塔旧路径时就是参考塔那 1 行）。
    # AlphaSigmaCoefficient 的 GUI 语义（2026-11-30 IL 取证，
    # MTDWRAAnalysisClimatologyViewModel.SetAndFillFromAsync/ApplyToModel）：勾选态由
    # 「非空 AlphaSigmaCoefficient 的配置行数」反推——0 行=默认、1 行=某测风塔、
    # ≥2 行=组合。所以 ≥2 塔必须逐行写 1.0（组合；GUI 组合模式对没有自身 AlphaSigma
    # 的气象项按 1.0 填充），单塔写 NULL（默认）。IEC_DefaultAlphaSigma（Parameters
    # 默认键，0.2）与这一列无关，不要拿它填。
    alpha_sigma = "1.0" if len(climato_rows) >= 2 else "NULL"
    for row in climato_rows:
        stmts.append(_insert("WRAAnalysisClimatologyConfiguration", {
            "Id": _lit(row["cc_id"]), "ComputationId": _num(row["computation_id"]),
            "UseTurbulence": _num(int(row["use_turbulence"])),
            "SelectedHeight": _num(row["height"]),
            "AlphaSigmaCoefficient": alpha_sigma,
            "Climatology_Id": _lit(row["climatology_id"]),
            "Element_Id": _lit(row["element_id"])}))
    stmts.append(_insert("WRAAnalysis", {
        "Id": a_lit, "Description": _sql_text(spec.description), "Name": _sql_text(new_name),
        "SynthesisNumber": _num(new_number),
        "ExtremeWindReferencePointId": ewr_point, "ExtremeWindReference_Id": ewr_ref,
        "ReferenceClimatology_Id": _lit(cc_id), "ComputationObject_Id": _lit(co_id)}))
    for row in climato_rows:
        stmts.append(_insert("WRAAnalysis_ClimatologyConfiguration", {
            "WRAAnalysis_Id": a_lit,
            "WRAAnalysisClimatologyConfiguration_Id": _lit(row["cc_id"])}))
    stmts.append(_insert("WRAAnalysisParameters", param_lit))
    ignored_inserts, ignored_delete = _ignore_dir_statements(a_lit, ignored_cfd_ids)
    stmts.extend(ignored_inserts)
    # 状态输出行：初始置 ExecutionStatus=0 (Ready / 未运行)
    outputs_id = str(uuid.uuid4())
    stmts.append(_insert("WROutputs", {
        "Id": _lit(outputs_id), "ExecutionStatus": _num(0),
        "Date": "NULL", "Hour_Start": "NULL", "Global_Duration": "NULL",
        "Computation_Duration": "NULL", "ErrorCode": "NULL",
        "WRAnalysis_Id": a_lit,
    }))
    # 机型子树：每个快照槽位一套「认证/设计/两条曲线集与曲线」，全部落自己的 Id
    # （综合5 的真实 GUI 形状；P1-2 多机型时每个 WTG 各一套；绘图元素各一套独立快照）。
    for slot in snapshot_slots:
        wt = slot["library"]
        key = slot["key"]
        lib_id = wt["id"]
        new_cert_id = wt_cert_ids[key]
        new_design_id = wt_design_ids[key]
        new_power_id = wt_power_ids[key]
        new_thrust_id = wt_thrust_ids[key]
        stmts.append(_copy_wt_row("WTTypeCertification", new_cert_id, wt["cert"]))
        if spec.wohler_exponent is not None and slot["role"] == "element":
            stmts.append(
                "UPDATE dbo.WTTypeCertification SET WohlerExponent=%s WHERE Id=%s;"
                % (_num(spec.wohler_exponent), _lit(new_cert_id)))
        stmts.append(_copy_wt_row("WTTypeDesign", new_design_id, wt["design"]))
        stmts.append(_copy_wt_row("WTTypeCurveCollection", new_power_id, wt["power"]))
        stmts.append(_copy_curves(new_power_id, wt["power"],
                                  wt.get("snapshot_version")))
        stmts.append(_copy_wt_row("WTTypeCurveCollection", new_thrust_id, wt["thrust"]))
        stmts.append(_copy_curves(new_thrust_id, wt["thrust"],
                                  wt.get("snapshot_version")))
        stmts.append(_insert("WRAWTType", {
            "Id": _lit(wt_type_ids[key]), "IsRews": _num(0),
            "Version": _sql_text(wt["version"]),
            "Name": _sql_text(wt["name"]), "WindTurbineTypeId": _lit(lib_id),
            "Certification_Id": _lit(new_cert_id), "Design_Id": _lit(new_design_id),
            "PowerCurves_Id": _lit(new_power_id), "ThrustCurves_Id": _lit(new_thrust_id),
            "WRAAnalysis_Id": a_lit, "TurbulenceIntensity": _num(-100.0)}))
    # 表面区 CPM 行（全零、Element_Id 为空；被 MappingConfiguration.SurfaceZone_Id 引用）
    for sid in surface_ids:
        stmts.append(_insert("WRAAnalysisComputationPointConfidenceMethod", {
            "Id": _lit(sid), "ComputationId": _num(0), "IsNearest": _num(0),
            "Zone_Id": "NULL", "WRAAnalysisElement_Id": "NULL", "IsRadius": _num(0)}))
    # 元素快照（判别映射：风机/塔/绘图）；风机元素按 --element-type 映射挂各自机型快照，
    # 绘图元素挂自己的独立快照（绘图默认机型），测风塔保持 NULL。
    for e in elements:
        if e["discriminator"] == "MTDElementWindTurbine":
            wt_type_lit = _lit(wt_type_ids[_seed_slot_key(wt_by_element[e["element_id"]])])
        elif e["discriminator"] == "MTDElementMapping":
            wt_type_lit = _lit(wt_type_ids["mapping:" + e["element_id"]])
        else:
            wt_type_lit = "NULL"
        stmts.append(_insert("WRAAnalysisElements", {
            "Id": _lit(new_element_ids[e["element_id"]]),
            "Discriminator": _lit(e["snapshot"]),
            "Element_Id": _lit(e["element_id"]),
            "WindTurbineType_Id": wt_type_lit,
            "WRAAnalysis_Id": a_lit,
            "SurfaceZone_Id": (_lit(surface_of[e["element_id"]])
                               if e["element_id"] in surface_of else "NULL")}))
    # 元素 CPM：ComputationId 借键；IsNearest/IsRadius=0、Zone_Id=NULL 为双金样形状
    cpm_points = 0
    for e in elements:
        if e["discriminator"] == "MTDElementMapping":
            continue
        for cid in key_map[e["element_id"]]:
            cpm_points += 1
            stmts.append(_insert("WRAAnalysisComputationPointConfidenceMethod", {
                "Id": _lit(str(uuid.uuid4())), "ComputationId": _num(int(cid)),
                "IsNearest": _num(0), "Zone_Id": "NULL",
                "WRAAnalysisElement_Id": _lit(new_element_ids[e["element_id"]]),
                "IsRadius": _num(0)}))
    # P1-4：单组信任系数/权重区（显式参数）。INSERT 形状 = 1 行 Zone + N 行 Weight，
    # 随后把目标元素的全部 CPM 计算点 UPDATE 进该组（元素/CPM 行已先落库）。
    zone = None
    if spec.weighting_zone_name:
        try:
            _guard_no_weighting_zones(db, a_lit)
            zone = _plan_explicit_weighting_zone(
                spec,
                [{"cc_id": r["cc_id"], "element_id": r["element_id"],
                  "label": r["element_label"]} for r in climato_rows],
                [{"new_element_id": new_element_ids[e["element_id"]],
                  "element_id": e["element_id"], "label": e["label"]}
                 for e in elements],
                {new_element_ids[e["element_id"]]: len(key_map[e["element_id"]])
                 for e in elements if e["discriminator"] != "MTDElementMapping"})
        except LookupError as exc:
            return mw.ImportResult(False, mw.ImportCode.INPUT, str(exc))
        stmts.extend(_weighting_zone_statements(a_lit, zone))
        stmts.extend(_weighting_zone_update_statements(zone))
    for cfd in cfd_ids:
        stmts.append(_insert("WRAAnalysis_CFDs",
                             {"WRAAnalysis_Id": a_lit, "CFD_Id": _lit(cfd)}))
    stmts.append(_insert("WRAAnalysisLargeParkConfiguration", lp_lit))
    # 时间序列综合：参与塔由 --temporal-element 显式指定（用户口径：计算时序时**人为
    # 指定**参考塔，通常是代表性最好的塔，或选时序完全重合的塔）。单塔缺省即参考塔
    # （旧行为）；多塔缺省 fail-closed —— 不从塔数推断。
    temporal_rows: list[dict] = []
    if seed_compute_temporal:
        if spec.temporal_elements:
            selected: list[dict] = []
            for sel in spec.temporal_elements:
                element = _elem_of(sel, "--temporal-element")
                row = row_by_element.get(element["element_id"])
                if row is None:
                    raise LookupError(
                        f"--temporal-element {sel} 没有对应的气象配置行；本综合只给 "
                        + ", ".join(r["element_label"] for r in climato_rows)
                        + " 建了行（fail-closed）")
                if any(x["element_id"] == row["element_id"] for x in selected):
                    raise LookupError(
                        f"--temporal-element 重复指定同一测风塔 {sel}（fail-closed）")
                selected.append(row)
        elif len(mast_elements) > 1:
            names = ", ".join(f"{e['label']}({e['element_id']})" for e in mast_elements)
            raise LookupError(
                f"配置里有 {len(mast_elements)} 座测风塔：--compute-temporal 打开时必须用 "
                "--temporal-element 指定参与时序合成的塔（参考塔必须人为指定，无法推断）: "
                + names)
        else:
            selected = [ref_row]
        # 参考塔参与硬门（厂商问答第03期问题3）：时序合成默认必须含第一座塔（参考塔），
        # 显式选择把它排除就拒。逐塔行已在 selected 里，参考行 cc_id 唯一可判。
        selected_ids = {r["element_id"] for r in selected}
        if ref_row["element_id"] not in selected_ids:
            names = ", ".join(f"{r['element_label']}({r['element_id']})" for r in selected)
            ref_label = ref_row["element_label"]
            # 气象归因按参考塔的映射方式措辞：参考塔被 --element-climatology 显式映射时
            # 说「映射的气象」，只有沿 --reference-climatology 继承时才归因到它。
            if ref_element["element_id"] in clim_map:
                clim_attr = f"--element-climatology 给它映射的气象 {ref_row['climatology_name']}"
            else:
                clim_attr = f"--reference-climatology 指向它的气象 {ref_row['climatology_name']}"
            raise LookupError(
                f"temporal 参与塔必须包含参考塔 {ref_label}"
                f"({ref_row['element_id']})：{clim_attr}，但 --temporal-element 只选了 {names}。"
                "厂商口径（问答第03期问题3）：第一座塔默认参与时序合成。两个修复方向："
                f"① 把 {ref_label} 加进 --temporal-element；② 或用 --reference-element "
                "把参考塔改为已选中的塔，并相应调整 --element-climatology / "
                "--reference-climatology 使其一致（只改 --reference-climatology 无效，"
                "参考塔由 --reference-element / 映射省略规则决定）。（fail-closed，未写库）")
        temporal_rows = selected
        for row in temporal_rows:
            stmts.append(_insert("WRAAnalysis_TemporalClimatology", {
                "WRAAnalysis_Id": a_lit,
                "WRAAnalysisClimatologyConfiguration_Id": _lit(row["cc_id"])}))

    el_lit = ",".join(_lit(v) for v in new_element_ids.values())
    surface_lit = ",".join(_lit(s) for s in surface_ids) or "NULL"
    # 单塔（旧路径）保持逐字不变的 `WHERE Id=` 形状；多塔一次删全部新行。
    cc_id_list = [r["cc_id"] for r in climato_rows]
    rb_zone = _weighting_zone_rollback_statements(zone) if zone else []
    if len(cc_id_list) == 1:
        del_cc = ("DELETE FROM dbo.WRAAnalysisClimatologyConfiguration WHERE Id="
                  + _lit(cc_id_list[0]) + ";")
    else:
        del_cc = ("DELETE FROM dbo.WRAAnalysisClimatologyConfiguration WHERE Id IN ("
                  + ",".join(_lit(i) for i in cc_id_list) + ");")
    rollback.extend([
        ignored_delete,
        f"DELETE FROM dbo.WRAAnalysis_TemporalClimatology WHERE WRAAnalysis_Id={a_lit};",
        f"DELETE FROM dbo.WRAAnalysisLargeParkConfiguration WHERE WRAAnalysis_Id={a_lit};",
        f"DELETE FROM dbo.WRAAnalysis_CFDs WHERE WRAAnalysis_Id={a_lit};",
        "DELETE FROM dbo.WRAAnalysisComputationPointConfidenceMethod "
        f"WHERE WRAAnalysisElement_Id IN ({el_lit});",
        *rb_zone,
        f"DELETE FROM dbo.WRAAnalysisElements WHERE WRAAnalysis_Id={a_lit};",
        # 表面区 CPM 行必须在元素之后删：WRAAnalysisElements.SurfaceZone_Id 引用它
        f"DELETE FROM dbo.WRAAnalysisComputationPointConfidenceMethod WHERE Id IN ({surface_lit});",
        f"DELETE FROM dbo.WROutputs WHERE WRAnalysis_Id={a_lit};",
        f"DELETE FROM dbo.WRAWTType WHERE WRAAnalysis_Id={a_lit};",
        "DELETE FROM dbo.WTTypeCurve WHERE WTTypeCurveCollection_Id IN ("
        + ",".join(_lit(i) for i in
                   list(wt_power_ids.values()) + list(wt_thrust_ids.values())) + ");",
        "DELETE FROM dbo.WTTypeCurveCollection WHERE Id IN ("
        + ",".join(_lit(i) for i in
                   list(wt_power_ids.values()) + list(wt_thrust_ids.values())) + ");",
        "DELETE FROM dbo.WTTypeDesign WHERE Id IN ("
        + ",".join(_lit(i) for i in wt_design_ids.values()) + ");",
        "DELETE FROM dbo.WTTypeCertification WHERE Id IN ("
        + ",".join(_lit(i) for i in wt_cert_ids.values()) + ");",
        f"DELETE FROM dbo.WRAAnalysisParameters WHERE WRAAnalysis_Id={a_lit};",
        f"DELETE FROM dbo.WRAAnalysis_ClimatologyConfiguration WHERE WRAAnalysis_Id={a_lit};",
        f"DELETE FROM dbo.WRAAnalysis WHERE Id={a_lit};",
        del_cc,
        f"DELETE FROM dbo.ComputationObject WHERE Id={_lit(co_id)};",
    ])

    sql = ("SET NOCOUNT ON; SET XACT_ABORT ON; BEGIN TRANSACTION;\n" + "\n".join(stmts)
           + "\nCOMMIT;\n")
    rollback_sql = ("SET NOCOUNT ON; SET XACT_ABORT ON; BEGIN TRANSACTION;\n"
                    + "\n".join(rollback) + "\nCOMMIT;\n")

    plan_spec = SynthesisSpec(
        site=spec.site, case=spec.case, name=new_name, description=spec.description,
        clone_from=key_src["name"], configuration=spec.configuration,
        stability=spec.stability, density=seed_density, altitude=seed_altitude,
        sector_step=seed_sector_step, use_turbulence=seed_use_turbulence,
        compute_profiles=seed_compute_profiles, compute_wake=seed_compute_wake,
        compute_curtailment=seed_compute_curtailment,
        compute_temporal=seed_compute_temporal,
        compute_iec=spec.compute_iec,
        compute_extreme_wind=spec.compute_extreme_wind,
        height=height,
        clear_extreme_wind_reference=False,
        seed=True, reference_climatology=spec.reference_climatology,
        reference_element=ref_element["label"],
        computation_id_from=spec.computation_id_from,
        large_park_z0=spec.large_park_z0,
        extreme_wind_reference=spec.extreme_wind_reference,
        wind_turbine_type=spec.wind_turbine_type,
        parallel_core=1 if spec.parallel_core is None else spec.parallel_core,
        wake_mapping_computation=0 if spec.wake_mapping_computation is None else spec.wake_mapping_computation,
        wake_large_park_computation=0 if spec.wake_large_park_computation is None else spec.wake_large_park_computation,
        strong_wind_threshold=10.0 if spec.strong_wind_threshold is None else spec.strong_wind_threshold,
        rews_rotor_segments=10 if spec.rews_rotor_segments is None else spec.rews_rotor_segments,
        extreme_wind_type=0 if spec.extreme_wind_type is None else spec.extreme_wind_type,
        extreme_wind_speed=-1.0 if spec.extreme_wind_speed is None else spec.extreme_wind_speed,
        extreme_wind_speed_100_years=spec.extreme_wind_speed_100_years,
        iec_turbulence_method=spec.iec_turbulence_method,
        iec_alpha_sigma=0.2 if spec.iec_alpha_sigma is None else spec.iec_alpha_sigma,
        iec_turbulence_curtailment_coeff=0.0 if spec.iec_turbulence_curtailment_coeff is None else spec.iec_turbulence_curtailment_coeff,
        turbulence_max_coeff=5.0 if spec.turbulence_max_coeff is None else spec.turbulence_max_coeff,
        turbulence_min_coeff=0.2 if spec.turbulence_min_coeff is None else spec.turbulence_min_coeff,
        turbulence_power_density_threshold=1.5 if spec.turbulence_power_density_threshold is None else spec.turbulence_power_density_threshold,
        matrix_dir_max=360.0 if spec.matrix_dir_max is None else spec.matrix_dir_max,
        matrix_dir_step=1.0 if spec.matrix_dir_step is None else spec.matrix_dir_step,
        matrix_speed_max=60.0 if spec.matrix_speed_max is None else spec.matrix_speed_max,
        matrix_speed_min=0.1 if spec.matrix_speed_min is None else spec.matrix_speed_min,
        matrix_speed_step=0.1 if spec.matrix_speed_step is None else spec.matrix_speed_step,
        weibull_method_mapping=2 if spec.weibull_method_mapping is None else spec.weibull_method_mapping,
        weibull_method_points=3 if spec.weibull_method_points is None else spec.weibull_method_points,
        param=spec.param,
        element_type=list(spec.element_type),
        mapping_type=list(spec.mapping_type),
        extreme_wind_ignore_dirs=list(spec.extreme_wind_ignore_dirs),
        weighting_zone_name=spec.weighting_zone_name,
        weighting_zone_weights=dict(spec.weighting_zone_weights),
        weighting_zone_elements=list(spec.weighting_zone_elements),
        wohler_exponent=spec.wohler_exponent,
        wt_type_version=spec.wt_type_version,
    )
    plan_spec.param_overrides = dict(spec.param_overrides)
    # 构造器只存 raw（validate 才解析）；plan JSON 要冻结「实际写入的方向集合」。
    plan_spec.extreme_wind_ignore_dirs = list(spec.extreme_wind_ignore_dirs)
    # P2-2：元素→机型映射冻结在 plan 上（下游从 plan 读，不解析 SQL）。
    plan_spec.element_type_map = dict(spec.element_type_map)
    plan_spec.mapping_type_map = dict(spec.mapping_type_map)
    plan_spec.weighting_zone_weights = dict(spec.weighting_zone_weights)
    plan_spec.weighting_zone_elements = list(spec.weighting_zone_elements)

    plan = WritePlan(
        spec=plan_spec, db=db, site_id=site_id, site_name=site_name, case_id=case_id,
        case_name=case_name, analysis_id=analysis_id, computation_object_id=co_id,
        climato_config_id=cc_id, name=new_name, synthesis_number=new_number,
        clone_from_name=key_src["name"], clone_from_id=key_src["id"],
        element_count=len(elements), cpm_count=cpm_points + len(surface_ids),
        cpm_insert_count=cpm_points + len(surface_ids),
        cfd_count=len(cfd_ids), temporal=seed_compute_temporal,
        clear_extreme_wind_reference=False,
        overrides={
            "density": seed_density, "altitude": seed_altitude,
            "sector_step": seed_sector_step, "use_turbulence": seed_use_turbulence,
            "compute_profiles": seed_compute_profiles, "compute_wake": seed_compute_wake,
            "compute_curtailment": seed_compute_curtailment,
            "compute_temporal": seed_compute_temporal,
            "compute_iec": plan_spec.compute_iec,
            "compute_extreme_wind": plan_spec.compute_extreme_wind,
            "height": height, "large_park_z0": spec.large_park_z0,
            "reference_param_wake": {},
            "effective_parallel_core": effective_parallel_core,
            "effective_compute_iec": effective_compute_iec,
        },
        sql=sql, rollback_sql=rollback_sql,
        mode="seed", key_source_name=key_src["name"], key_source_id=key_src["id"],
        pcm_key_map=pcm_key_map, pcm_fallback_elements=list(pcm_fallback_elements),
        surface_zone_ids=list(surface_ids), surface_count=len(surface_ids),
        wt_type_id=wt_type_ids[_seed_slot_key(wts[0])],
        wt_type_count=len(snapshot_slots),
        wt_type_library_id=wts[0]["id"],
        wt_type_pairs=[(wt_type_ids[s["key"]], s["library"]["id"])
                       for s in snapshot_slots],
        wt_type_expected_versions={wt_type_ids[s["key"]]: s["library"]["version"]
                                   for s in snapshot_slots},
        wt_type_curve_versions={wt_type_ids[s["key"]]: s["library"]["snapshot_version"]
                                for s in snapshot_slots
                                if s["library"].get("snapshot_version") is not None},
        wt_type_versions=[
            {"library_id": wt["id"], "library_name": wt["name"],
             "version": wt["version"], "version_id": wt.get("version_id", ""),
             "version_row_name": wt.get("version_row_name", ""),
             "snapshot_version": wt.get("snapshot_version"),
             "curve_versions": dict(wt.get("curve_versions") or {}),
             "source": wt["version_source"],
             "version_count": wt.get("version_count", 0),
             "available_versions": list(wt.get("available_versions") or []),
             "warning": wt.get("version_warning"),
             "curve_warning": wt.get("curve_warning")}
            for wt in all_libs.values()
        ],
        wohler_cert_ids=list(wohler_cert_ids),
        reference_element_id=ref_element["element_id"],
        reference_element_label=ref_element["label"],
        extreme_wind_reference_element_id=(ewr_row["element_id"]
                                           if spec.extreme_wind_reference else ""),
        extreme_wind_reference_point=_num(ewr_row["computation_id"])
        if spec.extreme_wind_reference else "",
        configuration_id=config_id, configuration_name=config_name,
        # P1-3 seed 侧：每塔一行气象配置的冻结映射 + 时序选择 + 元素→新快照映射。
        climato_config_ids=[r["cc_id"] for r in climato_rows],
        climatology_rows=[dict(r) for r in climato_rows],
        temporal_config_ids=[r["cc_id"] for r in temporal_rows],
        temporal_element_ids=[r["element_id"] for r in temporal_rows],
        extreme_wind_ignore_cfd_ids=list(ignored_cfd_ids),
        wt_type_map={eid: wt_type_ids[_seed_slot_key(wt)]
                     for eid, wt in wt_by_element.items()},
        mapping_type_map={eid: wt_type_ids["mapping:" + eid]
                          for eid in mapping_by_element},
        mapping_type_library_map={eid: wt["id"]
                                  for eid, wt in mapping_by_element.items()},
        weighting_zone_id=(zone or {}).get("zone_id", ""),
        weighting_zone_name=(zone or {}).get("name") or "",
        weighting_zone_name_literal=(zone or {}).get("name_literal", ""),
        weighting_zone_source=(zone or {}).get("source", ""),
        weighting_zone_weights=list(zone["weights"]) if zone else [],
        weighting_zone_element_ids=list(zone["element_ids"]) if zone else [],
        weighting_zone_element_labels=list(zone["element_labels"]) if zone else [],
        weighting_zone_cpm_rows=dict(zone["cpm_rows"]) if zone else {},
        weighting_zone_cpm_rows_updated=(sum(zone["cpm_rows"].values())
                                         if zone else 0),
        notes=notes)
    data = {"plan_obj": plan, "plan": plan.to_dict(),
            "cfd_sectors": [{"id": r[0], "direction": int(r[1]), "stability": int(r[2])}
                            for r in cfd_rows],
            "warnings": warnings}
    return mw.ImportResult(True, mw.ImportCode.OK, "写入计划已生成（--seed，表单直建）", data=data)


# --- 写后校验 ------------------------------------------------------------------

def _verify(db: str, plan: WritePlan) -> mw.ImportResult:
    if getattr(plan, "mode", "clone") == "seed":
        return _verify_seed(db, plan)
    a = _lit(plan.analysis_id)
    expected_ignored = list(getattr(plan, "extreme_wind_ignore_cfd_ids", []) or [])
    checks: dict[str, bool] = {}
    wz_rows_updated = 0
    try:
        # 气象配置可能是 1 行（单塔）或 N 行（多塔）：两者都按「全部新 Id」计数。
        cc_ids = list(plan.climato_config_ids) or [plan.climato_config_id]
        cc_id_lits = ",".join(_lit(i) for i in cc_ids)
        counts = _rows(db, (
            "SELECT "
            f"(SELECT COUNT(*) FROM dbo.ComputationObject WHERE Id={_lit(plan.computation_object_id)}"
            f" AND Discriminator={_lit(DISC_WRA_OBJECT)} AND Parent_Id={_lit(plan.case_id)}),"
            f"(SELECT COUNT(*) FROM dbo.WRAAnalysis WHERE Id={a} AND Name={_sql_text(plan.name)}"
            f" AND SynthesisNumber={plan.synthesis_number}"
            f" AND ReferenceClimatology_Id={_lit(plan.climato_config_id)}"
            f" AND ComputationObject_Id={_lit(plan.computation_object_id)}),"
            f"(SELECT COUNT(*) FROM dbo.WRAAnalysisParameters WHERE WRAAnalysis_Id={a}),"
            f"(SELECT COUNT(*) FROM dbo.WRAAnalysisClimatologyConfiguration WHERE Id IN ({cc_id_lits})),"
            f"(SELECT COUNT(*) FROM dbo.WRAAnalysis_ClimatologyConfiguration WHERE WRAAnalysis_Id={a}"
            f" AND WRAAnalysisClimatologyConfiguration_Id IN ({cc_id_lits})),"
            f"(SELECT COUNT(*) FROM dbo.WRAAnalysisElements WHERE WRAAnalysis_Id={a}),"
            f"(SELECT COUNT(*) FROM dbo.WRAAnalysisComputationPointConfidenceMethod"
            f" WHERE WRAAnalysisElement_Id IN (SELECT Id FROM dbo.WRAAnalysisElements"
            f" WHERE WRAAnalysis_Id={a})),"
            f"(SELECT COUNT(*) FROM dbo.WRAAnalysis_CFDs WHERE WRAAnalysis_Id={a}),"
            f"(SELECT COUNT(*) FROM dbo.WRAAnalysisLargeParkConfiguration WHERE WRAAnalysis_Id={a}),"
            f"(SELECT COUNT(*) FROM dbo.WRAAnalysis_TemporalClimatology WHERE WRAAnalysis_Id={a}),"
            f"(SELECT COUNT(*) FROM dbo.WROutputs WHERE WRAnalysis_Id={a} "
            "AND ExecutionStatus=0 AND ErrorCode IS NULL AND Date IS NULL),"
            f"(SELECT COUNT(*) FROM dbo.WRAWTType WHERE WRAAnalysis_Id={a});"))
        n_cc = len(cc_ids)
        expected_temporal = list(getattr(plan, "temporal_config_ids", []) or [])
        expected = [1, 1, 1, n_cc, n_cc, plan.element_count, plan.cpm_insert_count,
                    plan.cfd_count, 1, len(expected_temporal),
                    1, plan.wt_type_count]
        got = [int(v) for v in counts[0]]
        checks["counts"] = got == expected
        # P2-1：temporal 链接行逐行比对映射（新配置 Id ↔ 源配置 Id 经 new_cc_ids 转写）。
        # 期望集合来自源的显式选择（或显式 --no-compute-temporal 后的空集），不按塔数推断。
        if expected_temporal:
            got_temporal = [r[0] for r in _rows(db, (
                "SELECT WRAAnalysisClimatologyConfiguration_Id "
                "FROM dbo.WRAAnalysis_TemporalClimatology WHERE WRAAnalysis_Id=" + a + ";"))]
            checks["temporal_links"] = sorted(got_temporal) == sorted(expected_temporal)
        # P3-1/P3-4：独立记录 WROutputs 未计算行形状，旧校验只靠 counts 差分无区分力。
        outputs = _rows(db, (
            "SELECT COUNT(*) FROM dbo.WROutputs WHERE WRAnalysis_Id=" + a +
            " AND ExecutionStatus=0 AND ErrorCode IS NULL AND Date IS NULL;"))
        checks["wroutputs_uncomputed"] = int(outputs[0][0]) == 1
        checks["extreme_wind_ignored_directions"] = _verify_ignore_dirs(
            db, a, expected_ignored)
        wz_checks, wz_rows_updated = _verify_weighting_zone(db, plan, a)
        checks.update(wz_checks)

        # 风机机型引用必须指向本综合自己的 WRAWTType 快照行（禁止跨综合引用）
        el_wt = _rows(db, (
            f"SELECT COUNT(*) FROM dbo.WRAAnalysisElements WHERE WRAAnalysis_Id={a} "
            "AND WindTurbineType_Id IS NOT NULL "
            f"AND WindTurbineType_Id NOT IN (SELECT Id FROM dbo.WRAWTType WHERE WRAAnalysis_Id={a});"))
        checks["elements_wt_internal"] = int(el_wt[0][0]) == 0

        # P2-2/P2-5：逐列比对克隆源文本/NULL 语义，并核对新子树与曲线行数。
        wtt_src = _lit(plan.clone_from_id)
        values_new = ("SELECT Name, Version, WindTurbineTypeId FROM dbo.WRAWTType "
                      f"WHERE WRAAnalysis_Id={a}")
        values_src = ("SELECT Name, Version, WindTurbineTypeId FROM dbo.WRAWTType "
                      f"WHERE WRAAnalysis_Id={wtt_src}")
        wtt = _rows(db, (
            "SELECT "
            f"(SELECT COUNT(*) FROM dbo.WRAWTType WHERE WRAAnalysis_Id={a}),"
            f"(SELECT COUNT(*) FROM dbo.WRAWTType WHERE WRAAnalysis_Id={wtt_src}),"
            "(SELECT COUNT(*) FROM (" + values_new + " EXCEPT " + values_src +
            ") d) + (SELECT COUNT(*) FROM (" + values_src + " EXCEPT " +
            values_new + ") d),"
            f"(SELECT COUNT(*) FROM dbo.WRAWTType WHERE WRAAnalysis_Id={a} "
            "AND Certification_Id IS NOT NULL AND Design_Id IS NOT NULL "
            "AND PowerCurves_Id IS NOT NULL AND ThrustCurves_Id IS NOT NULL),"
            f"(SELECT COUNT(*) FROM dbo.WRAWTType WHERE WRAAnalysis_Id={a} "
            "AND (SELECT COUNT(*) FROM dbo.WTTypeCertification WHERE Id=Certification_Id)=1 "
            "AND (SELECT COUNT(*) FROM dbo.WTTypeDesign WHERE Id=Design_Id)=1 "
            "AND (SELECT COUNT(*) FROM dbo.WTTypeCurveCollection "
            "WHERE Id IN (PowerCurves_Id, ThrustCurves_Id))=2),"
            "(SELECT COUNT(x.ref) FROM dbo.WRAWTType w CROSS APPLY (VALUES "
            "(w.Certification_Id), (w.Design_Id), (w.PowerCurves_Id), "
            f"(w.ThrustCurves_Id)) x(ref) WHERE w.WRAAnalysis_Id={a} "
            "AND x.ref IS NOT NULL);"))
        w = [int(v) for v in wtt[0]]
        checks["wt_type_values_match_source"] = bool(
            w[0] == plan.wt_type_count and w[1] == plan.wt_type_count
            and w[2] == 0)
        pairs = list(getattr(plan, "wtt_copy_pairs", []))
        checks["wt_type_snapshot"] = bool(
            w[3] == plan.wt_type_count and w[4] == plan.wt_type_count
            and w[5] == 4 * plan.wt_type_count
            and len(pairs) == 2 * plan.wt_type_count)
        for new_collection, source_collection in pairs:
            n_new = _rows(db, "SELECT COUNT(*) FROM dbo.WTTypeCurve "
                          "WHERE WTTypeCurveCollection_Id=" + _lit(new_collection) + ";")
            n_src = _rows(db, "SELECT COUNT(*) FROM dbo.WTTypeCurve "
                          "WHERE WTTypeCurveCollection_Id=" + _lit(source_collection) + ";")
            checks["wt_curve_count_%s" % new_collection] = (
                int(n_new[0][0]) == int(n_src[0][0]))

        # --wohler-exponent：风机元素快照认证行逐行等于目标值（未指定则无此项）。
        wohler_ok = _verify_wohler_exponent(db, plan)
        if wohler_ok is not None:
            checks["wohler_exponent"] = wohler_ok

        # CFD 链接必须是工况现役 DASCFDObject
        cfd_ok = _rows(db, (
            f"SELECT COUNT(*) FROM dbo.WRAAnalysis_CFDs r WHERE r.WRAAnalysis_Id={a} "
            "AND EXISTS (SELECT 1 FROM dbo.ComputationObject co JOIN dbo.CFD cfd "
            "ON cfd.Id=co.CFD_Id WHERE co.Id=r.CFD_Id AND co.Parent_Id=" +
            _lit(plan.case_id) + " AND co.Discriminator=" + _lit(DISC_CFD_OBJECT) + ");"))
        checks["cfds_resolve"] = int(cfd_ok[0][0]) == plan.cfd_count

        # CPM 计算点键与克隆源逐点一致（同一物理元素同键）
        cpm_ok = _rows(db, (
            "SELECT ISNULL(SUM(ComputationId),0), COUNT(DISTINCT ComputationId) "
            "FROM dbo.WRAAnalysisComputationPointConfidenceMethod "
            "WHERE WRAAnalysisElement_Id IN (SELECT Id FROM dbo.WRAAnalysisElements "
            f"WHERE WRAAnalysis_Id={a});"))
        src_ok = _rows(db, (
            "SELECT ISNULL(SUM(ComputationId),0), COUNT(DISTINCT ComputationId) "
            "FROM dbo.WRAAnalysisComputationPointConfidenceMethod "
            "WHERE WRAAnalysisElement_Id IN (SELECT Id FROM dbo.WRAAnalysisElements "
            f"WHERE WRAAnalysis_Id={_lit(plan.clone_from_id)});"))
        checks["cpm_ids_match_source"] = (cpm_ok[0][0] == src_ok[0][0]
                                          and cpm_ok[0][1] == src_ok[0][1])

        # 元素集 = 克隆源元素集
        el_ok = _rows(db, (
            "SELECT COUNT(*) FROM dbo.WRAAnalysisElements e WHERE e.WRAAnalysis_Id=" + a +
            " AND EXISTS (SELECT 1 FROM dbo.WRAAnalysisElements s "
            "WHERE s.WRAAnalysis_Id=" + _lit(plan.clone_from_id) +
            " AND s.Element_Id=e.Element_Id AND s.Discriminator=e.Discriminator);"))
        checks["elements_match_source"] = int(el_ok[0][0]) == plan.element_count

        # G5（2026-11-19 加固）：克隆源 Element_Id 悬空必须拦住。
        # WRAAnalysisElements 只复制引用、不写元素本体（clone 路径），克隆源快照坏掉时
        # 写出来的 WRAAnalysisElements.Element_Id 指向已不存在的 dbo.Elements 行（或 NULL），
        # 运行期 getMemoryEstimation 取元素会拿到 null ⇒ NRE。
        # 旧校验只比元素集「行数/键与源一致」，悬空引用照样通过；这里显式扫悬空计数，
        # 非 0 即判 VERIFY 失败 → apply_plan 走既有自动回滚路径（fail-closed）。
        # seed 路径不查：seed 的元素来自配置元素，天然有引用（_verify_seed 单独实现）。
        dangling = _rows(db, (
            "SELECT COUNT(*) FROM dbo.WRAAnalysisElements e WHERE e.WRAAnalysis_Id=" + a +
            " AND (e.Element_Id IS NULL OR NOT EXISTS (SELECT 1 FROM dbo.Elements el"
            " WHERE el.Id=e.Element_Id));"))
        checks["elements_resolve"] = int(dangling[0][0]) == 0

        # 气象配置逐行逐列（多塔 P1-3：新→源 Id 成对比较）。
        #   · 参考行：Climatology_Id/Element_Id/ComputationId 沿用源；UseTurbulence 与
        #     SelectedHeight 用有效值（表单覆盖后的值，未覆盖即源值）。
        #   · 其余塔行：五列全部与各自的源行一致（主塔设置不改写从属塔）。
        cc_rows = _rows(db, (
            "SELECT Id, UseTurbulence, SelectedHeight, Climatology_Id, Element_Id, ComputationId "
            "FROM dbo.WRAAnalysisClimatologyConfiguration WHERE Id IN (" +
            cc_id_lits + ");"))
        cc_src_rows = _rows(db, (
            "SELECT c.Id, c.UseTurbulence, c.SelectedHeight, c.Climatology_Id, c.Element_Id, "
            "c.ComputationId FROM dbo.WRAAnalysis_ClimatologyConfiguration l "
            "JOIN dbo.WRAAnalysisClimatologyConfiguration c "
            "ON c.Id=l.WRAAnalysisClimatologyConfiguration_Id WHERE l.WRAAnalysis_Id=" +
            _lit(plan.clone_from_id) + ";"))
        checks["climato_config"] = bool(cc_rows and cc_src_rows)
        if checks["climato_config"]:
            if plan.climato_config_ids:
                # 多塔：按 Id 精确配对，不能只比行数
                checks["climato_config"] = bool(
                    len(cc_rows) == len(plan.climato_config_ids) == len(cc_src_rows))
                new_by_id = {r[0]: r for r in cc_rows}
                src_by_id = {r[0]: r for r in cc_src_rows}
                for new_id, src_id in zip(plan.climato_config_ids, plan.climato_source_ids):
                    n_row, s_row = new_by_id.get(new_id), src_by_id.get(src_id)
                    if n_row is None or s_row is None:
                        checks["climato_config"] = False
                        break
                    # Climatology_Id / Element_Id / ComputationId 必须沿用同一源行
                    if not (n_row[3] == s_row[3] and n_row[4] == s_row[4]
                            and _token_matches(n_row[5], s_row[5])):
                        checks["climato_config"] = False
                        break
                    if src_id == plan.reference_climatology_source_id:
                        # 参考行：UseTurbulence/SelectedHeight 取有效值
                        if int(n_row[1]) != int(bool(plan.spec.use_turbulence)):
                            checks["climato_config"] = False
                            break
                        if (plan.spec.height is not None
                                and not _token_matches(n_row[2], _num(plan.spec.height))):
                            checks["climato_config"] = False
                            break
                    else:
                        # 从属塔行：原样继承各自的源值
                        if (int(n_row[1]) != int(s_row[1])
                                or not _token_matches(n_row[2], s_row[2])):
                            checks["climato_config"] = False
                            break
            else:
                # 旧式计划（未记录成对 Id）沿用单行比较口径
                checks["climato_config"] = bool(
                    cc_rows[0][3] == cc_src_rows[0][3] and cc_rows[0][4] == cc_src_rows[0][4]
                    and cc_rows[0][5] == cc_src_rows[0][5]
                    and int(cc_rows[0][1]) == int(bool(plan.spec.use_turbulence))
                    and (plan.spec.height is not None
                         or cc_rows[0][2] == cc_src_rows[0][2]))

        # 参考气象配置必须指向新链接集合里的那一行（多塔时最容易错的就是「指向源 Id」）
        checks["climato_reference_in_links"] = int(_rows(db, (
            f"SELECT COUNT(*) FROM dbo.WRAAnalysis a "
            f"JOIN dbo.WRAAnalysis_ClimatologyConfiguration l ON l.WRAAnalysis_Id=a.Id "
            f"WHERE a.Id={a} AND a.ReferenceClimatology_Id={_lit(plan.climato_config_id)} "
            "AND l.WRAAnalysisClimatologyConfiguration_Id=a.ReferenceClimatology_Id;"
        ))[0][0]) == 1

        # 参数：覆盖项 + 表单外克隆锚点 + 克隆源整体列级抽查
        pr = _rows(db, (
            "SELECT Climatology_ReferenceAirDensity, Climatology_ReferenceAirDensityAltitude, "
            "Global_SectorStep, Global_ComputeWindSpeedProfiles, Global_ComputeWake, "
            "Global_ComputeCurtailment, Global_ComputeTemporalSynthesis, Wake_AlphaMax, "
            "SpeedReductionModel, Weibull_MethodMapping, Global_ParallelCore, "
            "Global_ComputeIec FROM dbo.WRAAnalysisParameters "
            f"WHERE WRAAnalysis_Id={a};"))
        o = plan.spec
        anchor = plan.overrides["reference_param_wake"]
        # S-P3-3：real(24) 存储误差 <1e-7（sqlcmd 以 17 位有效数字渲染），浮点参数用
        # 容差比对；标志位/整数列仍取整严格相等。
        checks["params"] = bool(pr) and (
            abs(float(pr[0][0]) - float(o.density)) < 1e-6
            and abs(float(pr[0][1]) - float(o.altitude)) < 1e-6
            and abs(float(pr[0][2]) - float(o.sector_step)) < 1e-6
            and int(pr[0][3]) == int(o.compute_profiles)
            and int(pr[0][4]) == int(o.compute_wake)
            and int(pr[0][5]) == int(o.compute_curtailment)
            and int(pr[0][6]) == int(o.compute_temporal)
            and (_token_matches(pr[0][7], _num(o.param_overrides["Wake_AlphaMax"])) if "Wake_AlphaMax" in o.param_overrides
                 else pr[0][7] == anchor["Wake_AlphaMax"])
            and pr[0][8] == anchor["SpeedReductionModel"]
            and (_token_matches(pr[0][9], _num(int(o.weibull_method_mapping))) if o.weibull_method_mapping is not None
                 else pr[0][9] == anchor["Weibull_MethodMapping"])
            # E1/E2（2026-11-18）：两列的有效写入值必须与 build_plan 守卫判定的
            # 最终值一致。整数列回读通常是 '4'，防御 '4.0' 用 _int_token 而非 int()。
            and _int_token(pr[0][10]) == int(plan.overrides["effective_parallel_core"])
            and _int_token(pr[0][11]) == int(plan.overrides["effective_compute_iec"]))

        # 如果克隆时覆盖了新标量参数，对覆盖列进行针对性校验
        col_spec_map = [
            ("Global_ParallelCore", o.parallel_core, lambda v: _num(int(v))),
            ("Wake_MappingComputation", o.wake_mapping_computation, lambda v: _num(int(v))),
            ("Wake_LargeParkComputation", o.wake_large_park_computation, lambda v: _num(int(v))),
            ("Global_StrongWindThreshold", o.strong_wind_threshold, lambda v: _num(v)),
            ("Global_RewsRotorSegments", o.rews_rotor_segments, lambda v: _num(int(v))),
            ("ExtremeWind_Type", o.extreme_wind_type, lambda v: _num(int(v))),
            ("ExtremeWind_ReferenceSpeed", o.extreme_wind_speed, lambda v: _num(v)),
            ("ExtremeWind_ReferenceSpeed100Years", o.extreme_wind_speed_100_years, lambda v: _num(v)),
            ("IEC_IECTurbulenceMethod", o.iec_turbulence_method, lambda v: _num(int(v))),
            ("IEC_DefaultAlphaSigma", o.iec_alpha_sigma, lambda v: _num(v)),
            ("IEC_TurbulenceCoefficientUnderCurtailment", o.iec_turbulence_curtailment_coeff, lambda v: _num(v)),
            ("Turbulence_MaxTurbulenceThresholdCoefficient", o.turbulence_max_coeff, lambda v: _num(v)),
            ("Turbulence_MinTurbulenceThresholdCoefficient", o.turbulence_min_coeff, lambda v: _num(v)),
            ("Turbulence_TurbulenceThresholdForPowerDensity", o.turbulence_power_density_threshold, lambda v: _num(v)),
            ("MatrixDimensions_DirectionMaxValue", o.matrix_dir_max, lambda v: _num(v)),
            ("MatrixDimensions_DirectionStep", o.matrix_dir_step, lambda v: _num(v)),
            ("MatrixDimensions_SpeedMaxValue", o.matrix_speed_max, lambda v: _num(v)),
            ("MatrixDimensions_SpeedMinValue", o.matrix_speed_min, lambda v: _num(v)),
            ("MatrixDimensions_SpeedStep", o.matrix_speed_step, lambda v: _num(v)),
            ("Weibull_MethodPoints", o.weibull_method_points, lambda v: _num(int(v))),
        ]
        active_cols = [(col, fn(val)) for col, val, fn in col_spec_map if val is not None]
        for col, val in o.param_overrides.items():
            active_cols.append((col, _num(val)))
        if active_cols:
            q_cols = ", ".join(c for c, _ in active_cols)
            extra_pr = _rows(db, f"SELECT {q_cols} FROM dbo.WRAAnalysisParameters WHERE WRAAnalysis_Id={a};")
            if not extra_pr or len(extra_pr[0]) != len(active_cols):
                checks["params"] = False
            else:
                checks["params"] = checks["params"] and all(_token_matches(got, exp) for got, (_, exp) in zip(extra_pr[0], active_cols))

        # 极风参考（侧审 S-P1-1 + P3-F）：默认两列与克隆源一致；显式清空时两列成对
        # (_Id=NULL, PointId=0)。生产只有 (NULL,0) 与 (非空,非0) 两种形状，半清空
        # （_Id=NULL 但 PointId 仍是非零点位）是生产未观测形状 ⇒ 必须当成校验失败。
        ew = _rows(db, (
            "SELECT ExtremeWindReferencePointId, ExtremeWindReference_Id "
            f"FROM dbo.WRAAnalysis WHERE Id={a};"))
        ew_src = _rows(db, (
            "SELECT ExtremeWindReferencePointId, ExtremeWindReference_Id "
            f"FROM dbo.WRAAnalysis WHERE Id={_lit(plan.clone_from_id)};"))
        if plan.clear_extreme_wind_reference:
            checks["extreme_wind_reference"] = bool(ew) and ew[0][1].strip().upper() == "NULL"
            checks["extreme_wind_reference_point_zeroed"] = bool(ew) and _is_zero_number(ew[0][0])
        else:
            checks["extreme_wind_reference"] = bool(ew and ew_src) and (
                ew[0][1] == ew_src[0][1] and ew[0][0] == ew_src[0][0])

        # 编号基线仍成立（并发保护）
        num_ok = _rows(db, (
            "SELECT COUNT(*) FROM dbo.WRAAnalysis a JOIN dbo.ComputationObject c "
            "ON c.Id=a.ComputationObject_Id WHERE c.Parent_Id=" + _lit(plan.case_id) +
            " AND a.SynthesisNumber=" + _num(plan.synthesis_number) +
            " AND a.Id<>" + a + ";"))
        checks["number_unique"] = int(num_ok[0][0]) == 0
    except Exception as exc:
        return mw.ImportResult(False, mw.ImportCode.VERIFY, f"写后校验查询失败: {exc}")

    bad = [k for k, v in checks.items() if not v]
    if bad:
        return mw.ImportResult(False, mw.ImportCode.VERIFY,
                               "写后校验不一致: " + ", ".join(sorted(bad)),
                               data={"failed": bad, "checks": checks,
                                     "weighting_zone_rows_updated": wz_rows_updated})
    return mw.ImportResult(True, mw.ImportCode.OK, "写后校验通过",
                           data={"checks": checks,
                                 "weighting_zone_rows_updated": wz_rows_updated})


def _is_int_token(token: str) -> bool:
    """纯整数字面量（含符号）判定；用于整数列严格比对，避免被相对容差放松。"""
    return token.lstrip("+-").isdigit()


def _token_matches(token: Any, expected: str) -> bool:
    """写后回读 token 与期望字面量比对。

    NULL 严格；整数 token 按整数严格相等（int 列回读无舍入）；其余数值按
    「绝对 1e-6 或相对 1e-6」容差——`real` 只有约 7 位十进制有效数字，
    大数量级小数（如 50500.7 回读 50500.699）在纯绝对容差下会被误判失败。
    其余文本全等。
    """
    raw = str(token if token is not None else "").strip()
    exp = str(expected).strip()
    if exp.upper() == "NULL":
        return raw.upper() == "NULL"
    if _is_int_token(raw) and _is_int_token(exp):
        return int(raw) == int(exp)
    try:
        rawn = float(raw)
        expn = float(exp)
    except ValueError:
        return raw == exp
    return abs(rawn - expn) <= max(1e-6, 1e-6 * abs(expn))


def _verify_seed(db: str, plan: WritePlan) -> mw.ImportResult:
    """--seed 写后校验：不与任何源综合比内容，只比「键集合 / 默认+旗 / 自建形状」。

    与克隆路径的差别：
      · 元素集比的是所选配置（不是克隆源快照）；
      · CPM 比的是 (Element_Id, ComputationId) 集合与键映射源逐对相等（双向 EXCEPT）；
      · 机型行比的是库机型 id + 4 个子对象子树行数（自建、非共享）。
    """
    a = _lit(plan.analysis_id)
    spec = plan.spec
    expected_ignored = list(getattr(plan, "extreme_wind_ignore_cfd_ids", []) or [])
    surface_lit = ",".join(_lit(s) for s in plan.surface_zone_ids) or "NULL"
    cfg = _lit(plan.configuration_id)
    # 多塔：每塔一行气象配置 + 每塔一行链接；单塔时这两组就是旧的 1 行。
    climato_rows = list(getattr(plan, "climatology_rows", []) or [])
    cc_ids = ([r["cc_id"] for r in climato_rows]
              or list(getattr(plan, "climato_config_ids", []) or [plan.climato_config_id]))
    cc_id_lits = ",".join(_lit(i) for i in cc_ids)
    expected_temporal = list(getattr(plan, "temporal_config_ids", []) or [])
    checks: dict[str, bool] = {}
    wz_rows_updated = 0
    try:
        counts = _rows(db, (
            "SELECT "
            f"(SELECT COUNT(*) FROM dbo.ComputationObject WHERE Id={_lit(plan.computation_object_id)}"
            f" AND Discriminator={_lit(DISC_WRA_OBJECT)} AND Parent_Id={_lit(plan.case_id)}),"
            f"(SELECT COUNT(*) FROM dbo.WRAAnalysis WHERE Id={a} AND Name={_sql_text(plan.name)}"
            f" AND SynthesisNumber={plan.synthesis_number}"
            f" AND ReferenceClimatology_Id={_lit(plan.climato_config_id)}"
            f" AND ComputationObject_Id={_lit(plan.computation_object_id)}),"
            f"(SELECT COUNT(*) FROM dbo.WRAAnalysisParameters WHERE WRAAnalysis_Id={a}),"
            f"(SELECT COUNT(*) FROM dbo.WRAAnalysisClimatologyConfiguration"
            f" WHERE Id IN ({cc_id_lits})),"
            f"(SELECT COUNT(*) FROM dbo.WRAAnalysis_ClimatologyConfiguration WHERE WRAAnalysis_Id={a}"
            f" AND WRAAnalysisClimatologyConfiguration_Id IN ({cc_id_lits})),"
            f"(SELECT COUNT(*) FROM dbo.WRAAnalysisElements WHERE WRAAnalysis_Id={a}),"
            "(SELECT COUNT(*) FROM dbo.WRAAnalysisComputationPointConfidenceMethod "
            f"WHERE WRAAnalysisElement_Id IN (SELECT Id FROM dbo.WRAAnalysisElements"
            f" WHERE WRAAnalysis_Id={a}) OR Id IN ({surface_lit})),"
            f"(SELECT COUNT(*) FROM dbo.WRAAnalysis_CFDs WHERE WRAAnalysis_Id={a}),"
            f"(SELECT COUNT(*) FROM dbo.WRAAnalysisLargeParkConfiguration WHERE WRAAnalysis_Id={a}),"
            f"(SELECT COUNT(*) FROM dbo.WRAAnalysis_TemporalClimatology WHERE WRAAnalysis_Id={a}),"
            f"(SELECT COUNT(*) FROM dbo.WROutputs WHERE WRAnalysis_Id={a} "
            "AND ExecutionStatus=0 AND ErrorCode IS NULL AND Date IS NULL);"))
        n_cc = len(cc_ids)
        expected = [1, 1, 1, n_cc, n_cc, plan.element_count, plan.cpm_insert_count,
                    plan.cfd_count, 1, len(expected_temporal), 1]
        checks["counts"] = [int(v) for v in counts[0]] == expected
        # 时序链接行的逐行映射（参与塔 = --temporal-element / 单塔参考塔，不从塔数推断）
        if expected_temporal:
            got_temporal = [r[0] for r in _rows(db, (
                "SELECT WRAAnalysisClimatologyConfiguration_Id "
                "FROM dbo.WRAAnalysis_TemporalClimatology WHERE WRAAnalysis_Id=" + a + ";"))]
            checks["temporal_links"] = sorted(got_temporal) == sorted(expected_temporal)
        outputs = _rows(db, (
            "SELECT COUNT(*) FROM dbo.WROutputs WHERE WRAnalysis_Id=" + a +
            " AND ExecutionStatus=0 AND ErrorCode IS NULL AND Date IS NULL;"))
        checks["wroutputs_uncomputed"] = int(outputs[0][0]) == 1
        checks["extreme_wind_ignored_directions"] = _verify_ignore_dirs(
            db, a, expected_ignored)
        wz_checks, wz_rows_updated = _verify_weighting_zone(db, plan, a)
        checks.update(wz_checks)

        cfd_ok = _rows(db, (
            f"SELECT COUNT(*) FROM dbo.WRAAnalysis_CFDs r WHERE r.WRAAnalysis_Id={a} "
            "AND EXISTS (SELECT 1 FROM dbo.ComputationObject co JOIN dbo.CFD cfd "
            "ON cfd.Id=co.CFD_Id WHERE co.Id=r.CFD_Id AND co.Parent_Id=" +
            _lit(plan.case_id) + " AND co.Discriminator=" + _lit(DISC_CFD_OBJECT) + ");"))
        checks["cfds_resolve"] = int(cfd_ok[0][0]) == plan.cfd_count

        # 元素集 = 所选配置（不是克隆源）
        el_ok = _rows(db, (
            "SELECT COUNT(*) FROM dbo.WRAAnalysisElements e WHERE e.WRAAnalysis_Id=" + a +
            " AND EXISTS (SELECT 1 FROM dbo.Configuration_Element ce WHERE ce.ConfigurationId=" +
            cfg + " AND ce.ElementId=e.Element_Id);"))
        checks["elements_match_configuration"] = int(el_ok[0][0]) == plan.element_count

        # CPM 键：与键映射源逐对相等（双向差集为空）。零综合时源是 PCM，
        # 不是某个已删除/不存在的综合 Id，故直接用计划期冻结的键集合比 CPM。
        new_set = ("SELECT e.Element_Id, c.ComputationId FROM dbo.WRAAnalysisElements e "
                   "JOIN dbo.WRAAnalysisComputationPointConfidenceMethod c "
                   "ON c.WRAAnalysisElement_Id=e.Id WHERE e.WRAAnalysis_Id=" + a)
        if plan.pcm_key_map:
            actual = _rows(db, "SELECT e.Element_Id, CONVERT(varchar(20), c.ComputationId) "
                           "FROM dbo.WRAAnalysisElements e JOIN "
                           "dbo.WRAAnalysisComputationPointConfidenceMethod c "
                           "ON c.WRAAnalysisElement_Id=e.Id WHERE e.WRAAnalysis_Id=" + a + ";")
            got: dict[str, list[int]] = {}
            for eid, cid in actual:
                got.setdefault(eid, []).append(int(cid))
            checks["cpm_keys_match_source"] = (
                {k: sorted(v) for k, v in got.items()} ==
                {k: sorted(v) for k, v in plan.pcm_key_map.items()})
        else:
            src_set = ("SELECT e.Element_Id, c.ComputationId FROM dbo.WRAAnalysisElements e "
                       "JOIN dbo.WRAAnalysisComputationPointConfidenceMethod c "
                       "ON c.WRAAnalysisElement_Id=e.Id WHERE e.WRAAnalysis_Id=" +
                       _lit(plan.key_source_id) +
                       " AND e.Element_Id IN (SELECT ElementId FROM dbo.Configuration_Element "
                       "WHERE ConfigurationId=" + cfg + ")")
            key_ok = _rows(db, (
                "SELECT (SELECT COUNT(*) FROM (" + new_set + " EXCEPT " + src_set + ") x),"
                " (SELECT COUNT(*) FROM (" + src_set + " EXCEPT " + new_set + ") y);"))
            checks["cpm_keys_match_source"] = (int(key_ok[0][0]) == 0 and int(key_ok[0][1]) == 0)

        # 气象配置：逐行逐列比对计划期冻结的每塔映射（单塔时就是旧的那 1 行）。
        # 参考行 = WRAAnalysis.ReferenceClimatology_Id 指向的那行（plan.climato_config_id）。
        cc = _rows(db, (
            "SELECT Id, UseTurbulence, SelectedHeight, Climatology_Id, Element_Id, "
            "ComputationId, AlphaSigmaCoefficient "
            "FROM dbo.WRAAnalysisClimatologyConfiguration WHERE Id IN (" + cc_id_lits + ");"))
        expected_cc = ({r["cc_id"]: r for r in climato_rows} if climato_rows else
                       {plan.climato_config_id: {
                           "cc_id": plan.climato_config_id,
                           "use_turbulence": spec.use_turbulence,
                           "height": plan.overrides["height"],
                           "climatology_id": None,
                           "element_id": plan.reference_element_id,
                           "computation_id": None}})
        # 组合态判据与写入同源：≥2 塔逐行 1.0，单塔/旧路径 NULL（GUI 由非空行数
        # 反推 默认/某塔/组合；单塔写 1.0 会被 GUI 误判成「某测风塔」）。
        alpha_expected = 1.0 if len(climato_rows) >= 2 else None
        by_id = {r[0]: r for r in cc}
        checks["climato_config"] = bool(cc) and len(cc) == len(expected_cc)
        for cc_id_value, exp in expected_cc.items():
            got = by_id.get(cc_id_value)
            if got is None:
                checks["climato_config"] = False
                break
            if int(got[1]) != int(bool(exp["use_turbulence"])):
                checks["climato_config"] = False
                break
            if not _token_matches(got[2], _num(exp["height"])):
                checks["climato_config"] = False
                break
            if str(got[3]).strip().upper() == "NULL":
                checks["climato_config"] = False
                break
            if got[4] != exp["element_id"]:
                checks["climato_config"] = False
                break
            if exp["climatology_id"] is not None and got[3] != exp["climatology_id"]:
                checks["climato_config"] = False
                break
            if (exp["computation_id"] is not None
                    and not _token_matches(got[5], _num(exp["computation_id"]))):
                checks["climato_config"] = False
                break
            if alpha_expected is None:
                if str(got[6]).strip().upper() != "NULL":
                    checks["climato_config"] = False
                    break
            elif not _token_matches(got[6], _num(alpha_expected)):
                checks["climato_config"] = False
                break

        # 参数：默认键/表单旗/pin 的抽样列
        pr = _rows(db, (
            "SELECT Climatology_ReferenceAirDensity, Climatology_ReferenceAirDensityAltitude, "
            "Global_SectorStep, Global_ComputeWindSpeedProfiles, Global_ComputeWake, "
            "Global_ComputeCurtailment, Global_ComputeTemporalSynthesis, Global_ComputeIec, "
            "Global_ComputeExtremeWind, Wake_SpeedReductionSuperpositionType, "
            "Wake_AddedTurbulenceSuperpositionType, Climatology_ElementWeightingNbNearestPoint, "
            "Climatology_SurfaceWeightingNbNearestPoint, SpeedReductionModel, TurbulenceModel, "
            "ExtremeWind_ReferenceSpeed100Years, SpeedReductionModelPark_KForced, "
            "Global_ParallelCore "
            "FROM dbo.WRAAnalysisParameters WHERE WRAAnalysis_Id=" + a + ";"))
        # dbo.Parameters 默认键：ComputeIec=True→1、ComputeExtremeWind=False→0
        iec = "1" if spec.compute_iec is None else _num(int(spec.compute_iec))
        ewind = "0" if spec.compute_extreme_wind is None else _num(int(spec.compute_extreme_wind))
        ew_100 = _num(spec.extreme_wind_speed_100_years) if spec.extreme_wind_speed_100_years is not None else PARAM_PINS["ExtremeWind_ReferenceSpeed100Years"]
        p_expect = [
            _num(spec.density), _num(spec.altitude), _num(spec.sector_step),
            _num(int(spec.compute_profiles)), _num(int(spec.compute_wake)),
            _num(int(spec.compute_curtailment)), _num(int(spec.compute_temporal)),
            iec, ewind,
            PARAM_PINS["Wake_SpeedReductionSuperpositionType"],
            PARAM_PINS["Wake_AddedTurbulenceSuperpositionType"],
            PARAM_PINS["Climatology_ElementWeightingNbNearestPoint"],
            PARAM_PINS["Climatology_SurfaceWeightingNbNearestPoint"],
            PARAM_PINS["SpeedReductionModel"], PARAM_PINS["TurbulenceModel"],
            ew_100,
            PARAM_PINS["SpeedReductionModelPark_KForced"],
            # E1（2026-11-18）：写入值必须等于 build_plan 守卫判定的最终值
            # （默认键 1 之外的合法值，如显式覆盖/默认键非 1）。
            _num(int(plan.overrides["effective_parallel_core"])),
        ]
        checks["params"] = bool(pr) and all(
            _token_matches(got, exp) for got, exp in zip(pr[0], p_expect))

        # 如果 seed 时指定了新标量参数，对覆盖列进行针对性校验
        col_spec_map = [
            ("Global_ParallelCore", spec.parallel_core, lambda v: _num(int(v))),
            ("Wake_MappingComputation", spec.wake_mapping_computation, lambda v: _num(int(v))),
            ("Wake_LargeParkComputation", spec.wake_large_park_computation, lambda v: _num(int(v))),
            ("Global_StrongWindThreshold", spec.strong_wind_threshold, lambda v: _num(v)),
            ("Global_RewsRotorSegments", spec.rews_rotor_segments, lambda v: _num(int(v))),
            ("ExtremeWind_Type", spec.extreme_wind_type, lambda v: _num(int(v))),
            ("ExtremeWind_ReferenceSpeed", spec.extreme_wind_speed, lambda v: _num(v)),
            ("IEC_IECTurbulenceMethod", spec.iec_turbulence_method, lambda v: _num(int(v))),
            ("IEC_DefaultAlphaSigma", spec.iec_alpha_sigma, lambda v: _num(v)),
            ("IEC_TurbulenceCoefficientUnderCurtailment", spec.iec_turbulence_curtailment_coeff, lambda v: _num(v)),
            ("Turbulence_MaxTurbulenceThresholdCoefficient", spec.turbulence_max_coeff, lambda v: _num(v)),
            ("Turbulence_MinTurbulenceThresholdCoefficient", spec.turbulence_min_coeff, lambda v: _num(v)),
            ("Turbulence_TurbulenceThresholdForPowerDensity", spec.turbulence_power_density_threshold, lambda v: _num(v)),
            ("MatrixDimensions_DirectionMaxValue", spec.matrix_dir_max, lambda v: _num(v)),
            ("MatrixDimensions_DirectionStep", spec.matrix_dir_step, lambda v: _num(v)),
            ("MatrixDimensions_SpeedMaxValue", spec.matrix_speed_max, lambda v: _num(v)),
            ("MatrixDimensions_SpeedMinValue", spec.matrix_speed_min, lambda v: _num(v)),
            ("MatrixDimensions_SpeedStep", spec.matrix_speed_step, lambda v: _num(v)),
            ("Weibull_MethodMapping", spec.weibull_method_mapping, lambda v: _num(int(v))),
            ("Weibull_MethodPoints", spec.weibull_method_points, lambda v: _num(int(v))),
        ]
        active_cols = [(col, fn(val)) for col, val, fn in col_spec_map if val is not None]
        for col, val in spec.param_overrides.items():
            active_cols.append((col, _num(val)))
        if active_cols:
            q_cols = ", ".join(c for c, _ in active_cols)
            extra_pr = _rows(db, f"SELECT {q_cols} FROM dbo.WRAAnalysisParameters WHERE WRAAnalysis_Id={a};")
            if not extra_pr or len(extra_pr[0]) != len(active_cols):
                checks["params"] = False
            else:
                checks["params"] = checks["params"] and all(_token_matches(got, exp) for got, (_, exp) in zip(extra_pr[0], active_cols))

        # 机型快照：每个机型一套自有行 + 认证/设计/两条曲线子树（行数与库侧一致）。
        # P1-2 多机型时逐对（新快照 Id, 机型库 Id）校验，不是只看第一套。
        pairs = list(getattr(plan, "wt_type_pairs", []) or
                     [(plan.wt_type_id, plan.wt_type_library_id)])
        checks["wt_type_snapshot"] = len(pairs) == plan.wt_type_count
        # W29-A4：版本过滤口径。旧计划（无这两个字典）继续用整集合 7 列查询；
        # 记录过期望版本时存在性查询加 Version 条件；记录过曲线过滤版本时用 9 列
        # 查询（额外抓「快照里混进别的版本曲线」）。
        expected_versions = dict(getattr(plan, "wt_type_expected_versions", {}) or {})
        curve_versions = dict(getattr(plan, "wt_type_curve_versions", {}) or {})
        for new_wt_id, lib_wt_id in pairs:
            version_clause = ""
            if new_wt_id in expected_versions:
                version_clause = " AND Version=" + _sql_text(
                    expected_versions[new_wt_id])
            if new_wt_id in curve_versions:
                filter_lit = _sql_text(curve_versions[new_wt_id])
                wt = _rows(db, (
                    "SELECT "
                    f"(SELECT COUNT(*) FROM dbo.WRAWTType WHERE Id={_lit(new_wt_id)}"
                    f" AND WRAAnalysis_Id={a} AND WindTurbineTypeId={_lit(lib_wt_id)}"
                    + version_clause
                    + " AND Certification_Id IS NOT NULL AND Design_Id IS NOT NULL),"
                    "(SELECT COUNT(*) FROM dbo.WTTypeCertification WHERE Id=(SELECT Certification_Id "
                    f"FROM dbo.WRAWTType WHERE Id={_lit(new_wt_id)})),"
                    "(SELECT COUNT(*) FROM dbo.WTTypeDesign WHERE Id=(SELECT Design_Id "
                    f"FROM dbo.WRAWTType WHERE Id={_lit(new_wt_id)})),"
                    "(SELECT COUNT(*) FROM dbo.WTTypeCurve WHERE WTTypeCurveCollection_Id=("
                    f"SELECT PowerCurves_Id FROM dbo.WRAWTType WHERE Id={_lit(new_wt_id)})),"
                    "(SELECT COUNT(*) FROM dbo.WTTypeCurve WHERE WTTypeCurveCollection_Id=("
                    f"SELECT PowerCurves_Id FROM dbo.WTType WHERE Id={_lit(lib_wt_id)})"
                    f" AND Version={filter_lit}),"
                    "(SELECT COUNT(*) FROM dbo.WTTypeCurve WHERE WTTypeCurveCollection_Id=("
                    f"SELECT ThrustCurves_Id FROM dbo.WRAWTType WHERE Id={_lit(new_wt_id)})),"
                    "(SELECT COUNT(*) FROM dbo.WTTypeCurve WHERE WTTypeCurveCollection_Id=("
                    f"SELECT ThrustCurves_Id FROM dbo.WTType WHERE Id={_lit(lib_wt_id)})"
                    f" AND Version={filter_lit}),"
                    "(SELECT COUNT(*) FROM dbo.WTTypeCurve WHERE WTTypeCurveCollection_Id=("
                    f"SELECT PowerCurves_Id FROM dbo.WRAWTType WHERE Id={_lit(new_wt_id)})"
                    f" AND Version<>{filter_lit}),"
                    "(SELECT COUNT(*) FROM dbo.WTTypeCurve WHERE WTTypeCurveCollection_Id=("
                    f"SELECT ThrustCurves_Id FROM dbo.WRAWTType WHERE Id={_lit(new_wt_id)})"
                    f" AND Version<>{filter_lit});"))
            else:
                wt = _rows(db, (
                    "SELECT "
                    f"(SELECT COUNT(*) FROM dbo.WRAWTType WHERE Id={_lit(new_wt_id)}"
                    f" AND WRAAnalysis_Id={a} AND WindTurbineTypeId={_lit(lib_wt_id)}"
                    + version_clause
                    + " AND Certification_Id IS NOT NULL AND Design_Id IS NOT NULL),"
                    "(SELECT COUNT(*) FROM dbo.WTTypeCertification WHERE Id=(SELECT Certification_Id "
                    f"FROM dbo.WRAWTType WHERE Id={_lit(new_wt_id)})),"
                    "(SELECT COUNT(*) FROM dbo.WTTypeDesign WHERE Id=(SELECT Design_Id "
                    f"FROM dbo.WRAWTType WHERE Id={_lit(new_wt_id)})),"
                    "(SELECT COUNT(*) FROM dbo.WTTypeCurve WHERE WTTypeCurveCollection_Id=("
                    f"SELECT PowerCurves_Id FROM dbo.WRAWTType WHERE Id={_lit(new_wt_id)})),"
                    "(SELECT COUNT(*) FROM dbo.WTTypeCurve WHERE WTTypeCurveCollection_Id=("
                    f"SELECT PowerCurves_Id FROM dbo.WTType WHERE Id={_lit(lib_wt_id)})),"
                    "(SELECT COUNT(*) FROM dbo.WTTypeCurve WHERE WTTypeCurveCollection_Id=("
                    f"SELECT ThrustCurves_Id FROM dbo.WRAWTType WHERE Id={_lit(new_wt_id)})),"
                    "(SELECT COUNT(*) FROM dbo.WTTypeCurve WHERE WTTypeCurveCollection_Id=("
                    f"SELECT ThrustCurves_Id FROM dbo.WTType WHERE Id={_lit(lib_wt_id)}));"))
            if not wt:
                checks["wt_type_snapshot"] = False
                break
            w = [int(v) for v in wt[0]]
            if new_wt_id in curve_versions:
                if not (w[0] == 1 and w[1] == 1 and w[2] == 1
                        and w[3] == w[4] and w[5] == w[6]
                        and w[7] == 0 and w[8] == 0):
                    checks["wt_type_snapshot"] = False
                    break
            elif not (w[0] == 1 and w[1] == 1 and w[2] == 1
                      and w[3] == w[4] and w[5] == w[6]):
                checks["wt_type_snapshot"] = False
                break

        # --wohler-exponent：风机元素快照认证行逐行等于目标值（未指定则无此项）。
        wohler_ok = _verify_wohler_exponent(db, plan)
        if wohler_ok is not None:
            checks["wohler_exponent"] = wohler_ok

        # 每个风机元素必须挂在**计划冻结的那一个**机型快照上（P2-3）：
        # 不是「挂在本综合任一快照上」——那种断言抓不到「所有风机元素全挂第一个」。
        expected_wt = dict(getattr(plan, "wt_type_map", {}) or {})
        if expected_wt:
            got_wt = _rows(db, (
                "SELECT e.Element_Id, e.WindTurbineType_Id FROM dbo.WRAAnalysisElements e "
                f"WHERE e.WRAAnalysis_Id={a} AND "
                "e.Discriminator=N'MTDWRAAnalysisWTConfiguration';"))
            checks["elements_wt_map"] = (
                {r[0]: r[1] for r in got_wt} == expected_wt)
        else:
            # 旧式计划（未冻结映射）退回「挂在本综合自己的某个快照上」的弱断言。
            checks["elements_wt_internal"] = int(_rows(db, (
                f"SELECT COUNT(*) FROM dbo.WRAAnalysisElements WHERE WRAAnalysis_Id={a} "
                "AND Discriminator=N'MTDWRAAnalysisWTConfiguration' "
                "AND (WindTurbineType_Id IS NULL OR WindTurbineType_Id NOT IN "
                f"(SELECT Id FROM dbo.WRAWTType WHERE WRAAnalysis_Id={a}));"))[0][0]) == 0

        # 每个绘图元素必须挂在**计划冻结的**那个独立快照上，且不能回退成 NULL
        # （生产金样 综合1/3：绘图默认机型非空；surface_count = 绘图元素数）。
        expected_mapping = dict(getattr(plan, "mapping_type_map", {}) or {})
        if expected_mapping or plan.surface_count:
            got_mapping = {r[0]: r[1] for r in _rows(db, (
                "SELECT e.Element_Id, "
                "ISNULL(CONVERT(nvarchar(64), e.WindTurbineType_Id), N'NULL') "
                "FROM dbo.WRAAnalysisElements e "
                f"WHERE e.WRAAnalysis_Id={a} AND "
                "e.Discriminator=N'MTDWRAAnalysisMappingConfiguration';"))}
            checks["elements_mapping_map"] = (
                bool(expected_mapping)
                and len(got_mapping) == plan.surface_count
                and got_mapping == expected_mapping)

        # 表面区行：全零、Element_Id 为空
        sp = _rows(db, (
            "SELECT COUNT(*), ISNULL(SUM(ComputationId),0),"
            " ISNULL(SUM(CONVERT(int, IsNearest)),0), ISNULL(SUM(CONVERT(int, IsRadius)),0),"
            " ISNULL(SUM(CASE WHEN Zone_Id IS NULL THEN 1 ELSE 0 END),0),"
            " ISNULL(SUM(CASE WHEN WRAAnalysisElement_Id IS NULL THEN 1 ELSE 0 END),0) "
            "FROM dbo.WRAAnalysisComputationPointConfidenceMethod "
            "WHERE Id IN (" + surface_lit + ");"))
        s = [int(v) for v in sp[0]]
        checks["surface_zone_rows"] = (s[0] == plan.surface_count
                                       and s[1] == 0 and s[2] == 0 and s[3] == 0
                                       and s[4] == plan.surface_count
                                       and s[5] == plan.surface_count)

        # 大型风电场配置：Z0/名称/无推力曲线 + 默认键值
        lp = _rows(db, (
            "SELECT LargeParkParameters_Z0, LargeParkParameters_Name, "
            "ISNULL(LargeParkThrustCurve_Id,'NULL'), LargeParkParameters_HMean, "
            "LargeParkParameters_DMean FROM dbo.WRAAnalysisLargeParkConfiguration "
            "WHERE WRAAnalysis_Id=" + a + ";"))
        checks["large_park"] = bool(lp) and (
            abs(float(lp[0][0]) - float(spec.large_park_z0)) < 1e-6
            and lp[0][1] == DEFAULT_LARGE_PARK_NAME
            and lp[0][2].strip().upper() == "NULL"
            and float(lp[0][3]) > 0 and float(lp[0][4]) > 0)

        # 极风参考：缺省 (NULL,0)；给了元素则 (该塔 Element_Id, 该塔计算点)。可在任意
        # 已建塔之间选择，所以期望值取自计划冻结的目标（不是「参考塔」）。
        ew = _rows(db, (
            "SELECT ExtremeWindReferencePointId, ExtremeWindReference_Id "
            "FROM dbo.WRAAnalysis WHERE Id=" + a + ";"))
        if not ew:
            checks["extreme_wind_reference"] = False
        elif spec.extreme_wind_reference:
            expected_ewr_element = plan.extreme_wind_reference_element_id
            expected_ewr_point = plan.extreme_wind_reference_point
            checks["extreme_wind_reference"] = bool(
                expected_ewr_element and expected_ewr_point
                and ew[0][1] == expected_ewr_element
                and _token_matches(ew[0][0], expected_ewr_point))
        else:
            checks["extreme_wind_reference"] = (
                ew[0][1].strip().upper() == "NULL" and _is_zero_number(ew[0][0]))

        num_ok = _rows(db, (
            "SELECT COUNT(*) FROM dbo.WRAAnalysis a JOIN dbo.ComputationObject c "
            "ON c.Id=a.ComputationObject_Id WHERE c.Parent_Id=" + _lit(plan.case_id) +
            " AND a.SynthesisNumber=" + _num(plan.synthesis_number) + " AND a.Id<>" + a + ";"))
        checks["number_unique"] = int(num_ok[0][0]) == 0
    except Exception as exc:
        return mw.ImportResult(False, mw.ImportCode.VERIFY, f"写后校验查询失败: {exc}")

    bad = [k for k, v in checks.items() if not v]
    if bad:
        return mw.ImportResult(False, mw.ImportCode.VERIFY,
                               "写后校验不一致: " + ", ".join(sorted(bad)),
                               data={"failed": bad, "checks": checks,
                                     "weighting_zone_rows_updated": wz_rows_updated})
    return mw.ImportResult(True, mw.ImportCode.OK, "写后校验通过（--seed）",
                           data={"checks": checks,
                                 "weighting_zone_rows_updated": wz_rows_updated})


def apply_plan(db: str, plan: WritePlan,
               allow_prod: bool = False) -> mw.ImportResult:
    if mw.is_prod_db(db) and not allow_prod:
        return mw.ImportResult(False, mw.ImportCode.DB_GUARD,
                               f"拒绝写生产库 {db}；请用副本库，或显式 --danger-write-prod")
    if not mw.is_prod_db(db) and not apply_ok(db):
        return mw.ImportResult(False, mw.ImportCode.DB_GUARD, f"目标库不在允许列表: {db}")
    ok, out, err = mw._run_sql(db, plan.sql, timeout=600)  # 1755 行级 INSERT，LocalDB 冷启可能 >120s
    if not ok:
        return mw.ImportResult(False, mw.ImportCode.DB_WRITE, f"写库失败: {err or out}")
    verified = _verify(db, plan)
    if not verified.ok:
        # S-P2-5：校验失败说明已提交的事务内容与计划漂移，自动回滚并把结果写进负载。
        rb_ok, rb_out, rb_err = mw._run_sql(db, plan.rollback_sql)
        data = dict(verified.data or {})
        data["rollback"] = {"executed": True, "ok": bool(rb_ok),
                            "output": (rb_out or "")[-2000:], "error": rb_err}
        data["verify_message"] = verified.message
        detail = "（%s）" % verified.message if verified.message else ""
        if rb_ok:
            return mw.ImportResult(False, mw.ImportCode.VERIFY,
                                   "写后校验失败%s，已自动回滚" % detail, data=data)
        return mw.ImportResult(False, mw.ImportCode.VERIFY,
                               "写后校验失败%s且自动回滚失败（需人工介入）" % detail, data=data)
    return verified


# --- 编排 ----------------------------------------------------------------------

def run(spec: SynthesisSpec, db: str, apply: bool = False,
        out_dir: Optional[Path] = None,
        allow_prod: bool = False,
        on_existing: str = "fail") -> mw.ImportResult:
    # 生产库默认拒绝；主库发送综合计算是业务必需，只有显式 --danger-write-prod 才放行。
    # 公开 API 与 CLI 走同一守卫。
    if apply and mw.is_prod_db(db) and not allow_prod:
        return mw.ImportResult(False, mw.ImportCode.DB_GUARD,
                               f"拒绝写生产库 {db}；请用副本库，或显式 --danger-write-prod")
    if apply and not mw.is_prod_db(db) and not apply_ok(db):
        return mw.ImportResult(False, mw.ImportCode.DB_GUARD, f"目标库不在允许列表: {db}")

    # S-P3-1：默认产物目录改系统临时目录，不再落仓库工作区。
    work = Path(out_dir or (Path(tempfile.gettempdir()) / "mup_synthesis_import"))
    work.mkdir(parents=True, exist_ok=True)

    planned = build_plan(spec, db, on_existing=on_existing)
    if not planned.ok:
        return planned
    if planned.code == mw.ImportCode.SKIPPED:
        return planned
    plan: WritePlan = planned.data["plan_obj"]

    (work / "plan.json").write_text(json.dumps(planned.data["plan"], ensure_ascii=False,
                                               indent=2, default=str), encoding="utf-8")
    (work / "apply.sql").write_text(plan.sql, encoding="utf-8")
    (work / "rollback.sql").write_text(plan.rollback_sql, encoding="utf-8")

    if not apply:
        return mw.ImportResult(True, mw.ImportCode.OK, "dry-run 完成（未写库）",
                               data={"plan": plan.to_dict(), "out_dir": str(work),
                                     "cfd_sectors": planned.data["cfd_sectors"],
                                     "warnings": planned.data.get("warnings")})

    applied = apply_plan(db, plan, allow_prod=allow_prod)
    if not applied.ok:
        return mw.ImportResult(False, applied.code, applied.message, data={
            "plan": plan.to_dict(), "rollback": str(work / "rollback.sql"),
            "out_dir": str(work), "verify": applied.data,
            "cfd_sectors": planned.data["cfd_sectors"],
            "warnings": planned.data.get("warnings")})
    return mw.ImportResult(True, mw.ImportCode.OK, "写入并校验通过", data={
        "plan": plan.to_dict(), "verify": applied.data, "out_dir": str(work),
        "cfd_sectors": planned.data["cfd_sectors"],
        "warnings": planned.data.get("warnings")})


# --- CLI ----------------------------------------------------------------------

def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="综合(WRA Analysis)对象数据层落库：默认克隆既有综合的元素/计算点快照；"
                    "--seed 走表单直建（首种子，参数取 dbo.Parameters 默认键，键映射取既有综合；"
                    "零综合时取 Elements.PersistentComputationModel）。只建对象，不触发计算。")
    p.add_argument("--site", required=True, help="站点 Name 或 Id（如 DEMO）")
    p.add_argument("--case", help="工况 Name 或 Id（站点仅 1 个工况时可省）")
    p.add_argument("--name", help="综合名称（默认 综合{max+1}）")
    p.add_argument("--description", help="描述（默认 NULL，金样口径）")
    p.add_argument("--clone-from", help="克隆源综合（名称/序号/Id；默认选元素集与配置一致的）")
    p.add_argument("--configuration", default=DEFAULT_CONFIGURATION,
                   help=f"风机配置名（默认 {DEFAULT_CONFIGURATION}=GUI「默认配置」）")
    p.add_argument("--stability", type=int, help="CFD 热稳定度过滤（缺省链接全部扇区）")
    p.add_argument("--density", type=float, default=None,
                   help=f"空气密度 kg/m3（默认继承克隆源；seed 默认 {DEFAULT_DENSITY}）")
    p.add_argument("--altitude", type=float, default=None,
                   help=f"参考海拔 m（默认继承克隆源；seed 默认 {DEFAULT_ALTITUDE}）")
    p.add_argument("--sector-step", type=float, default=None,
                   help=f"分离区输出（度，默认继承克隆源；seed 默认 {DEFAULT_SECTOR_STEP}）")
    p.add_argument("--height", type=float, help="气象参考高度 m（默认克隆源值）")
    p.add_argument("--use-turbulence", action=argparse.BooleanOptionalAction, default=None,
                   help="使用湍流数据（默认继承克隆源；seed 默认不勾）")
    p.add_argument("--compute-profiles", action=argparse.BooleanOptionalAction, default=None,
                   help="对所有风机点计算风廓线（默认继承克隆源；seed 默认不勾）")
    p.add_argument("--compute-wake", action=argparse.BooleanOptionalAction, default=None,
                   help="计算尾流效应（默认继承克隆源；seed 默认不勾）")
    p.add_argument("--compute-curtailment", action=argparse.BooleanOptionalAction, default=None,
                   help="计算限功率（默认继承克隆源；seed 默认不勾）")
    p.add_argument("--compute-temporal", action=argparse.BooleanOptionalAction, default=None,
                   help="时间序列综合（默认继承克隆源；seed 默认不勾；勾选才写 TemporalClimatology 链接行）")
    p.add_argument("--compute-iec", type=int, choices=(0, 1), default=None,
                   help="计算 IEC（缺省沿用克隆源）")
    p.add_argument("--compute-extreme-wind", type=int, choices=(0, 1), default=None,
                   help="计算极风（缺省沿用克隆源）")
    p.add_argument("--extreme-wind-ignore-dirs", default=None,
                   metavar="DEG[,DEG;DEG...]",
                   help="极风忽略方向（度，逗号/分号分隔；支持 22.5 与 22 两种写法；"
                        "仅在有效 Global_ComputeExtremeWind=1 时写入；0 条即合法空状态；"
                        "clone 时与源忽略行取并集；GUI 0° 对应库内 360，传 0 会无候选 fail-closed）")
    p.add_argument("--clear-extreme-wind-reference", dest="clear_extreme_wind_reference",
                   action="store_true",
                   help="清空 ExtremeWindReference_Id（默认原样克隆源行该列，含 NULL/NOT NULL）")
    p.add_argument("--parallel-core", type=int, default=None, help="并行核数（正整数，默认 1）")
    p.add_argument("--wake-mapping-computation", type=int, choices=(0, 1), default=None,
                   help="计算绘图尾流效应（0 或 1）")
    p.add_argument("--wake-large-park-computation", type=int, choices=(0, 1), default=None,
                   help="计算大风场尾流效应（0 或 1）")
    p.add_argument("--strong-wind-threshold", type=float, default=None, help="强风阈值 m/s（默认 10.0）")
    p.add_argument("--rews-rotor-segments", type=int, default=None, help="REWS 转子分段数（正整数，默认 10）")
    p.add_argument("--extreme-wind-type", type=int, choices=(0, 1), default=None,
                   help="极风速类型：0=平均风速(10分钟)，1=阵风(3秒)")
    p.add_argument("--extreme-wind-speed", type=float, default=None, help="极风速 50年回归风速 m/s")
    p.add_argument("--extreme-wind-speed-100-years", type=float, default=None,
                   help="极风速 100年回归风速 m/s")
    p.add_argument("--iec-turbulence-method", type=int, default=None,
                   help="IEC 湍流方法（整数；默认继承克隆源，seed 钉引擎默认 0）")
    p.add_argument("--iec-alpha-sigma", type=float, default=None,
                   help="IEC 默认 AlphaSigma（默认继承克隆源/dbo.Parameters 默认键；内网生产 0.25）")
    p.add_argument("--iec-turbulence-curtailment-coeff", type=float, default=None,
                   help="限功率条件下的湍流贡献系数（默认继承；软件默认 0）")
    p.add_argument("--turbulence-max-coeff", type=float, default=None,
                   help="最大湍流阈值系数（默认继承；软件默认 5）")
    p.add_argument("--turbulence-min-coeff", type=float, default=None,
                   help="最小湍流阈值系数（默认继承；软件默认 0.2）")
    p.add_argument("--turbulence-power-density-threshold", type=float, default=None,
                   help="功率密度湍流阈值（默认继承；软件默认 1.5）")
    p.add_argument("--matrix-dir-max", type=float, default=None, help="矩阵风向最大值（必须 360；方向轴是完整圆盘）")
    p.add_argument("--matrix-dir-step", type=float, default=None, help="矩阵风向步长（默认 1.0）")
    p.add_argument("--matrix-speed-max", type=float, default=None, help="矩阵风速最大值（默认 60.0）")
    p.add_argument("--matrix-speed-min", type=float, default=None, help="矩阵风速最小值（默认 0.1）")
    p.add_argument("--matrix-speed-step", type=float, default=None, help="矩阵风速步长（默认 0.1）")
    p.add_argument("--weibull-method-mapping", type=int, default=None, help="Weibull 方法(绘图)（默认 2）")
    p.add_argument("--weibull-method-points", type=int, default=None, help="Weibull 方法(点)（默认 3）")
    p.add_argument("--param", action="append", default=[],
                   help="高级参数白名单覆盖 COL=VALUE（可重复；仅限数值/bit白名单列）")
    # --seed：首种子表单直建（不克隆）
    p.add_argument("--seed", action="store_true",
                   help="表单直建（首种子）：参数取 dbo.Parameters 默认键 + 表单旗，"
                        "有既有综合时借键（键源未覆盖的元素回退 Elements.PersistentComputationModel）；"
                        "零综合时全部读 PCM（不克隆）")
    p.add_argument("--reference-climatology",
                   help="--seed 必填：气象参考名（dbo.Climatologies.Name，如 testMESO）")
    p.add_argument("--reference-element",
                   help="--seed 可选：气象参考塔元素名/Id（配置多塔时指定；缺省沿用键映射源的参考塔）")
    p.add_argument("--computation-id-from",
                   help="--seed 可选：键映射来源综合（名称/序号/Id；缺省取元素覆盖最全的）；"
                        "键源未覆盖的元素回退 Elements.PersistentComputationModel")
    p.add_argument("--large-park-z0", type=float, default=DEFAULT_LARGE_PARK_Z0,
                   help=f"--seed 大型风电场 Z0（默认 {DEFAULT_LARGE_PARK_Z0}，双金样观测）")
    p.add_argument("--extreme-wind-reference",
                   help="--seed 可选：极风参考塔元素名（缺省 (NULL,0)，综合1/3 形状）")
    p.add_argument("--wind-turbine-type",
                   help="--seed 可选：机型（库 WTType 名/Id；库内唯一机型时自动取）")
    p.add_argument("--element-type", action="append", default=None, metavar="ELEMENT=WTG",
                   help="--seed 可选（可重复）：按风机元素指定机型 "
                        "<风机元素 label|Id>=<机型 名|Id>；与 --wind-turbine-type 互斥。"
                        "每个风机元素都必须映射到机型（未映射即 fail-closed）")
    p.add_argument("--element-version", action="append", default=None,
                   metavar="ELEMENT=VERSION",
                   help="--seed 可选（可重复）：按风机元素指定机型版本 "
                        "<风机元素 label|Id>=<WTTypeVersion Name|Id>；未给出的元素沿用 "
                        "--wt-type-version；版本必须属于该元素所选机型（fail-closed）")
    p.add_argument("--mapping-version", action="append", default=None,
                   metavar="MAPPING=VERSION",
                   help="--seed 可选（可重复）：按绘图元素指定默认机型版本 "
                        "<绘图元素 label|Id>=<WTTypeVersion Name|Id>；未给出的绘图沿用 "
                        "--wt-type-version；版本必须属于该绘图默认机型（fail-closed）")
    p.add_argument("--mapping-type", action="append", default=None, metavar="MAPPING=WTG",
                   help="--seed 可选（可重复）：按绘图元素指定默认机型 "
                        "<绘图元素 label|Id>=<机型 名|Id>。每个绘图元素建一套独立的 "
                        "WRAWTType 快照（生产金样 综合1/3 形状）。单机型配置可省略（自动挂 "
                        "唯一机型）；多机型配置未给全即 fail-closed")
    p.add_argument("--element-climatology", action="append", default=None,
                   metavar="ELEMENT=CLIMATOLOGY",
                   help="--seed 可选（可重复）：按测风塔元素指定气象 "
                        "<塔元素 label|Id>=<气象 名|Id>。配置有多座塔时必填；参考塔可省略"
                        "（沿用 --reference-climatology）。一塔一气象，不靠名字猜")
    p.add_argument("--element-height", action="append", default=None, metavar="ELEMENT=METERS",
                   help="--seed 可选（可重复）：该塔选哪个气象高度 <塔元素>=<米>。"
                        "未给时该气象恰 1 个高度才可省略；多高度即 fail-closed")
    p.add_argument("--element-use-turbulence", action="append", default=None,
                   metavar="ELEMENT=true|false",
                   help="--seed 可选（可重复）：显式覆盖该塔的 UseTurbulence。未给时按"
                        "启发式默认判定（该气象该高度有 TI/TISD 行即 1，否则 0）；"
                        "该默认不是 GUI 语义复刻（真库有 16/193 条「=0 且有 TI/TISD」），"
                        "要复刻这些历史值请显式传 false")
    p.add_argument("--temporal-element", action="append", default=None, metavar="ELEMENT",
                   help="--seed 可选（可重复）：--compute-temporal 打开时参与时序合成的测风塔"
                        "（塔元素 label|Id）。单塔缺省即参考塔；多塔必须显式给")
    # P1-4：单组信任系数/权重区（三个参数必须同时给或同时不给）
    p.add_argument("--weighting-zone-name",
                   help="信任系数/权重区组名（一期单组；与 --weighting-zone-weights / "
                        "--weighting-zone-elements 必须同时给出）")
    p.add_argument("--weighting-zone-weights", action="append", default=None,
                   metavar="MAST=WEIGHT[,MAST=WEIGHT...]",
                   help="信任系数权重（可重复；键=测风塔元素 label|Id，值=有限非负数）。"
                        "允许部分塔不给权重，但至少一行")
    p.add_argument("--weighting-zone-elements", action="append", default=None,
                   metavar="ELEMENT[,ELEMENT...]",
                   help="划入该信任系数组的元素（可重复；元素 label|Id，逗号/分号分隔）")
    p.add_argument("--allow-no-cfd-result", dest="allow_no_cfd_result",
                   action="store_true",
                   help="豁免「工况必须有完整 CFD 结果」门禁（默认 false）：刻意建空综合"
                        "做占位时才用；结果登记探针读不到（unknown）仍 fail-closed，"
                        "plan.notes 会记「已显式豁免」")
    p.add_argument("--wohler-exponent", type=float, default=None,
                   help="改写风机元素机型快照的 WTTypeCertification.WohlerExponent"
                        "（seed 与 clone 都有效；绘图元素快照不动）。生产口径：复制综合1 后"
                        "分别改成 4/10 得到 m=4/m=10 的综合")
    p.add_argument("--wt-type-version",
                   help="--seed 可选：WRAWTType 快照版本（dbo.WTTypeVersion.Name 或 Id）。"
                        "对本次 seed 用到的每个机型精确匹配；未给时保持按 Name TOP1，"
                        "多版本会告警。clone 路径拒绝（版本来自克隆源）")
    p.add_argument("--db", required=True,
                   help="目标数据库名（生产库 MUPLocalDb 默认拒绝；"
                        "--danger-write-prod 才放行）")
    p.add_argument("--apply", action="store_true", help="真正写库（默认 dry-run）")
    p.add_argument("--danger-write-prod", action="store_true",
                   help="允许写生产库 MUPLocalDb（需人工授权；主库发送综合计算时用）")
    p.add_argument("--out-dir")
    p.add_argument("--on-existing", dest="on_existing", default="fail",
                   choices=("fail", "skip"),
                   help="同名综合已存在时：fail=拒绝（缺省）/ skip=沿用已有综合")
    p.add_argument("--json", action="store_true", help="输出 JSON")
    return p


def main(argv: Optional[list[str]] = None) -> int:
    args = _build_parser().parse_args(argv)
    spec = SynthesisSpec(
        site=args.site, case=args.case, name=args.name, description=args.description,
        clone_from=args.clone_from, configuration=args.configuration,
        stability=args.stability, density=args.density, altitude=args.altitude,
        sector_step=args.sector_step, use_turbulence=args.use_turbulence,
        compute_profiles=args.compute_profiles, compute_wake=args.compute_wake,
        compute_curtailment=args.compute_curtailment,
        compute_temporal=args.compute_temporal,
        compute_iec=None if args.compute_iec is None else bool(args.compute_iec),
        compute_extreme_wind=None if args.compute_extreme_wind is None
        else bool(args.compute_extreme_wind),
        height=args.height,
        clear_extreme_wind_reference=args.clear_extreme_wind_reference,
        seed=args.seed, reference_climatology=args.reference_climatology,
        reference_element=args.reference_element,
        computation_id_from=args.computation_id_from,
        large_park_z0=args.large_park_z0,
        extreme_wind_reference=args.extreme_wind_reference,
        wind_turbine_type=args.wind_turbine_type,
        parallel_core=args.parallel_core,
        wake_mapping_computation=args.wake_mapping_computation,
        wake_large_park_computation=args.wake_large_park_computation,
        strong_wind_threshold=args.strong_wind_threshold,
        rews_rotor_segments=args.rews_rotor_segments,
        extreme_wind_type=args.extreme_wind_type,
        extreme_wind_speed=args.extreme_wind_speed,
        extreme_wind_speed_100_years=args.extreme_wind_speed_100_years,
        iec_turbulence_method=args.iec_turbulence_method,
        iec_alpha_sigma=args.iec_alpha_sigma,
        iec_turbulence_curtailment_coeff=args.iec_turbulence_curtailment_coeff,
        turbulence_max_coeff=args.turbulence_max_coeff,
        turbulence_min_coeff=args.turbulence_min_coeff,
        turbulence_power_density_threshold=args.turbulence_power_density_threshold,
        matrix_dir_max=args.matrix_dir_max,
        matrix_dir_step=args.matrix_dir_step,
        matrix_speed_max=args.matrix_speed_max,
        matrix_speed_min=args.matrix_speed_min,
        matrix_speed_step=args.matrix_speed_step,
        weibull_method_mapping=args.weibull_method_mapping,
        weibull_method_points=args.weibull_method_points,
        param=args.param,
        element_type=args.element_type,
        element_version=args.element_version,
        mapping_version=args.mapping_version,
        mapping_type=args.mapping_type,
        element_climatology=args.element_climatology,
        element_height=args.element_height,
        element_use_turbulence=args.element_use_turbulence,
        temporal_element=args.temporal_element,
        extreme_wind_ignore_dirs=args.extreme_wind_ignore_dirs,
        weighting_zone_name=args.weighting_zone_name,
        weighting_zone_weights=args.weighting_zone_weights,
        weighting_zone_elements=args.weighting_zone_elements,
        allow_no_cfd_result=args.allow_no_cfd_result,
        wohler_exponent=args.wohler_exponent,
        wt_type_version=args.wt_type_version)
    result = run(spec, args.db, apply=args.apply,
                 out_dir=Path(args.out_dir) if args.out_dir else None,
                 allow_prod=args.danger_write_prod,
                 on_existing=args.on_existing)
    if args.json:
        print(json.dumps(result.to_dict(), ensure_ascii=False, indent=2, default=str))
    else:
        print(("[OK] " if result.ok else "[FAIL] ") + result.message)
        plan = result.data.get("plan")
        if plan:
            print(f"  analysis_id={plan.get('analysis_id', '')}")
            print(f"  name={plan.get('name', '')} number={plan.get('synthesis_number', '')}")
            if plan.get("mode") == "seed":
                print(f"  key_source={plan.get('key_source_name', '')}"
                      f" reference={plan.get('reference_element_label', '')}"
                      f" elements={plan.get('element_count', '')}"
                      f" cpm={plan.get('cpm_insert_count', '')}/{plan.get('cpm_count', '')}"
                      f" cfds={plan.get('cfd_count', '')}")
            else:
                print(f"  clone_from={plan.get('clone_from_name', '')}"
                      f" elements={plan.get('element_count', '')}"
                      f" cpm={plan.get('cpm_insert_count', '')}/{plan.get('cpm_count', '')}"
                      f" cfds={plan.get('cfd_count', '')}")
        for w in result.data.get("warnings") or []:
            print("  warn: " + w.get("message", ""))
        for note in (plan or {}).get("notes") or []:
            print("  note: " + str(note))
        for issue in result.issues:
            print("  issue: " + issue.code + " " + issue.message)
    return result.exit_code()


if __name__ == "__main__":
    raise SystemExit(main())
