# encoding: utf-8
"""mup_cfd_import 单元测试（不写库、不启动 GUI/HASP、不触发计算）。

覆盖：气象风频矩阵 → CFD.Direction 的金样规则复现（生产 16 个风向）、表单值 → 快照键值、
输入与前置门（风向空/越界、稳定度、Atlas、无地形、无绘图、无测风塔元素）、
写入 SQL 的行配对与回滚范围、写后校验能发现问题、生产库/非白名单库拒写、
计算作业优先级拒绝静默丢弃，以及 blob .NET 宿主的往返自检（真跑，缺 PowerShell 时跳过）。
"""
import argparse
import base64
import contextlib
import hashlib
import json
import os
import shutil
import sys
import tempfile
import threading
import unittest
import unittest.mock
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import mup_cfd_import as cf
import mup_context_db
import mup_site_import as site_import
import mup_weather_import as mw

SITE_ID = "276b9616-655b-4ec5-a52b-539e01519489"
SITE_CENTER_X, SITE_CENTER_Y = "43554124.0", "5145316.0"
# 测试站点中心在 EPSG:4531 下反算 = 46.4407244°N；MUP 的 rlat 写法是
# round(6) → 夹 ±[10,85] → float32 → 9 位有效数字文本（_mup_rlat_text），
# 所以快照里应写 "46.4407234"（不是 46.4407244）。
SITE_LAT = "46.4407234"
CASE_ID = "3fda28d9-ba92-4aec-b7cf-a099350aed3a"
CLIM_ID = "e61119b7-6d3c-4a04-9b6a-6d1a5e2c0001"
TEMPLATE_ID = "31ca750d-cc60-4af1-99f6-53da268c6e80"
FAKE_BLOB = b"BINARYFORMATTER-FIXTURE-BYTES"
FAKE_SHA = hashlib.sha256(FAKE_BLOB).hexdigest().upper()
COPY_DB = "MUPLocalDb_mapcfd_verify"

# 生产 C1831-125m 气象对象的 PersistedPercentagesOfWindFrequencyPerDirection 原文
# （2026-11-04 用 .NET SqlClient 从 dbo.ClimatologyFrequenciesContainers 取回）
PCT_C1831_125M = (
    "0|1.780061;22.5|3.051297;45|5.570564;67.5|4.793238;90|3.918124;112.5|3.961217;"
    "135|3.309853;157.5|2.131433;180|2.380045;202.5|3.720892;225|8.701417;"
    "247.5|29.55333;270|15.11395;292.5|6.599817;315|3.903207;337.5|1.51156;")

# 生产 DEMO 案例里 16 个 CFD.Direction：与上面的扇区一一对应（金样）
GOLDEN_DIRECTIONS = [22, 45, 67, 90, 112, 135, 157, 180, 202, 225, 247, 270, 292, 315, 337, 360]

# dbo.Parameters 里 DAS_/NSParameters_ 默认值的代表性子集（真库形状在下面合成完整表）
DEFAULTS = {
    "DAS_InitialResolution_Horizontal": "25",
    "DAS_InitialResolution_Vertical": "4",
    "DAS_ExpansionCoefficient_Horizontal": "1.1",
    "DAS_NumberIterations": "25",
    "DAS_NumberThreads": "1",
    "DAS_ConvergenceMonitoring": "True",
    "DAS_AutomaticCVG": "False",
    "DAS_ForceAllIteration": "False",
    "DAS_TurbulenceModel_Type": "KL",
    "DAS_Stability": "2",
    "NSParameters_nfirst": "10",
    "NSParameters_ratiomax": "100",
    "NSParameters_coefzdomain": "5",
    "NSParameters_kl_nbrelax": "1",
    "NSParameters_kl_falsdt": "500",
    "NSParameters_kl_falsdtk": "500",
    "NSParameters_kl_relin": "0.3",
    "NSParameters_kl_relink": "0.3",
    "NSParameters_rlat": "45",
}

# 真库形状（2026-11-05 逐键核对生产 dbo.Parameters）：117 个金样快照键里只有
# GOLDEN_SNAPSHOT_CONSTANTS 那 5 个没有默认值行，其余 112 个都有。mock 必须同构，
# 否则 built-fresh 路径测的是「假库缺键」而不是真库行为。
_REPRESENTATIVE = dict(DEFAULTS)
DEFAULTS = {key: "0" for key in list(cf.GOLDEN_DAS_KEYS) + list(cf.GOLDEN_NS_KEYS)
            if key not in cf.GOLDEN_SNAPSHOT_CONSTANTS}
DEFAULTS.update(_REPRESENTATIVE)
for _key in cf.GOLDEN_SNAPSHOT_CONSTANTS:
    DEFAULTS.pop(_key, None)


def meso_row(resolution: object, classes_text: object) -> list[str]:
    """中尺度数据行 = [水平分辨率, DATALENGTH 哨兵, 稳定度类集合 hex]（_query_rows 按 '|' 切列）。"""
    if classes_text is None:
        return [str(resolution), "-1", "NULL"]
    raw = str(classes_text).encode("utf-16-le")
    return [str(resolution), str(len(raw)), raw.hex().upper()]


def db_rows(env_rows=None, mapping_rows=None, element_rows=None, existing_rows=None,
            site_rows=None, case_rows=None, clim_rows=None, params=None,
            taken_rows=None, config_rows=None, meso_rows=None):
    """按 SQL 语义返回行的 mock；显式传 [] 表示查不到，None 表示用金样默认。

    形参收 **_kw：读通道现在带 timeout/var_width（P1-A 定宽通道），mock 不参与那些细节。
    """
    def inner(db, sql, **_kw):
        table = DEFAULTS if params is None else params
        if "MAX(DATALENGTH(Value))" in sql:
            # 变长列定宽探测：mock 也要按「字节数」回答，否则探测不到宽就等于没测到通道
            return [[str(max([2 * len(v) for v in table.values()] + [0]))]]
        if "FROM dbo.Parameters" in sql:
            # 生产读取走 hex 通道（值里可能有 '|'），mock 同构：键 + DATALENGTH + hex
            return [[key, str(2 * len(value)), value.encode("utf-16-le").hex().upper()]
                    for key, value in sorted(table.items())]
        if "SELECT DISTINCT c.Direction" in sql:
            # (Direction, Stability) 重复拒闸门的读取（P2-D）：默认库里没有占用
            return [] if taken_rows is None else taken_rows
        if "FROM dbo.Sites" in sql:
            # 站点行带投影 WKT：NSParameters_rlat 由站点中心纬度反算（见 SITE_LAT）
            return ([[SITE_ID, "test", SITE_CENTER_X, SITE_CENTER_Y,
                      site_import.OFFICIAL_WKT_4531]] if site_rows is None else site_rows)
        if "FROM dbo.Cases" in sql:
            return [[CASE_ID, "testWT Case"]] if case_rows is None else case_rows
        if "MTDSiteMesoMicroCouplingData" in sql:
            # 中尺度耦合数据（dbo.EnvironmentData）：只有勾了耦合才查
            return [] if meso_rows is None else meso_rows
        if "dbo.Case_EnvironmentDatas" in sql:
            if env_rows is not None:
                return env_rows
            return [["MTDSiteOrographyData"], ["MTDSiteRoughnessDataWithDatabase"]]
        if "dbo.ComputationObject" in sql:
            return [["0"]] if existing_rows is None else existing_rows
        if "FROM dbo.Configurations" in sql:
            # C-05 闸门：Case 的默认配置行（GUI「默认配置」= CaseElementConfiguration）。
            # 金样库里三个 Case 都有这行（W1 J4），默认按「有」回答。
            return [["1"]] if config_rows is None else config_rows
        if "FROM dbo.Climatologies" in sql:
            return [] if clim_rows == [] else (clim_rows or [[
                CLIM_ID, "C1831", CLIM_ID, "125", CLIM_ID, "-1", "100", CLIM_ID]])
        if "SELECT COUNT(*) FROM dbo.Elements" in sql:
            if "MTDElementMapping" in sql:
                return [["1"]] if mapping_rows is None else mapping_rows
            return [["5"]] if element_rows is None else element_rows
        if "FROM dbo.CFD" in sql:
            # 只有点名的模板才查库（--template-cfd Id 精确一行）；默认路径不读既有快照
            return [[TEMPLATE_ID]] if ("'%s'" % TEMPLATE_ID) in sql else []
        return []
    return inner


def blob_result(**kv_extra) -> mw.ImportResult:
    kv = {"SOURCE": "template", "SAME_AS_TEMPLATE": "False", "PART1_COUNT": "40",
          "PART2_COUNT": "77", "RT_PART1_COUNT": "40", "RT_PART2_COUNT": "77",
          "BLOB_LEN": str(len(FAKE_BLOB)), "BLOB_SHA": FAKE_SHA,
          "RT_PART1_TYPE": "System.Collections.Generic.List`1[[System.Collections."
                           "Generic.KeyValuePair`2", "ROUNDTRIP_MISMATCH": "0",
          "TEMPLATE_ONLY_KEYS": "DAS_ResolutionCoef"}
    kv.update(kv_extra)
    return mw.ImportResult(True, mw.ImportCode.OK, "ok",
                           data={"blob": FAKE_BLOB, "sha": FAKE_SHA, "kv": kv})


def blob_default(pairs_payload, work_dir, timeout=120) -> mw.ImportResult:
    # 宿主会按「有没有模板文件」如实回报 SOURCE，mock 也要跟着走，否则 built-fresh
    # 分支的备注文案根本不会被测到
    return blob_result(SOURCE="template" if pairs_payload.get("template") else "built-fresh")


def readback_ok(db, rows, timeout=180) -> mw.ImportResult:
    """模拟「库内 blob 反解回来的键值就是计划请求的那些」的直证结果。

    真正的反解在副本库重跑里做（需要 .NET 宿主 + 库内字节）；单测只关心 _verify 有没有
    把这条与 SHA 无关的断言接上、以及断言失败时会不会判失败。
    """
    checks: dict[str, bool] = {}
    for row in rows:
        tag = str(row["id"])[:8]
        checks["readback_row_" + tag] = True
        checks["readback_streams_" + tag] = True
        checks["readback_type_" + tag] = True
        checks["readback_pairs_" + tag] = True
    return mw.ImportResult(True, mw.ImportCode.OK, "库内参数快照内容直证通过",
                           data={"checks": checks, "readback": {}})


def readback_pairs_bad(db, rows, timeout=180) -> mw.ImportResult:
    """模拟并发污染后的真实结局：库里的 blob 反解出的是**别人**的表单项。"""
    checks: dict[str, bool] = {}
    detail: dict[str, dict[str, object]] = {}
    for row in rows:
        tag = str(row["id"])[:8]
        bad = sorted(row["expected"])
        checks["readback_row_" + tag] = True
        checks["readback_streams_" + tag] = True
        checks["readback_type_" + tag] = True
        checks["readback_pairs_" + tag] = False
        detail[str(row["id"])] = {"bad": len(bad), "bad_keys": ";".join(bad)}
    return mw.ImportResult(False, mw.ImportCode.VERIFY, "库内参数快照内容与计划请求的表单项不一致",
                           data={"checks": checks, "readback": detail})


def verify_row(row, plan, sha=None, parent=None, micro_atlas="") -> list:
    """_verify 主查询的一行读数（9 列，末列是 ComputationObject.Micro_AtlasId）。"""
    return [row["cfd_id"], row["direction"], row["stability"], cf.DISC_CFD_CONTAINER,
            sha or FAKE_SHA, len(plan.blob), row["computation_id"],
            parent or plan.case_id, micro_atlas]


def make_cfd_outputs_row(cfd_id, outputs_id, status=0, mesh="NULL", convergence="NULL",
                         date="NULL", hour_start="NULL", global_duration="NULL",
                         computation_duration="NULL", error_code="NULL",
                         auto_convergence_step="NULL") -> list:
    """CFDOutputs 行形状（与 _verify 查询的 11 列一一对应）。"""
    return [cfd_id, outputs_id, str(status), mesh, convergence,
            date, hour_start, global_duration, computation_duration,
            error_code, auto_convergence_step]


def make_post_cfd_outputs_row(cfd_id, post_id, status=0, date="NULL",
                              hour_start="NULL", global_duration="NULL",
                              computation_duration="NULL", error_code="NULL") -> list:
    """PostCFDOutputs 行形状（与 _verify 查询的 8 列一一对应）。"""
    return [cfd_id, post_id, str(status), date, hour_start,
            global_duration, computation_duration, error_code]


def outputs_rows_for(plan, status=0, outputs=None, post=None):
    """两个 Outputs 表的读数（行形状与 _verify 扩列后的一致）。

    默认是「健康」读数：每个容器（主行 + Atlas 行组）恰 1 行、Id 是计划 GUID、
    ExecutionStatus=0，其余结果列均为 SQL NULL（文本 'NULL'）；
    outputs/post 显式传值用于构造缺行/多行/非 0/被覆盖/结果列非 NULL 的异常场景。
    """
    containers = [(row["cfd_id"], row["outputs_id"], row["post_outputs_id"])
                  for row in plan.rows]
    containers += [(a["atlas_cfd_id"], a["outputs_id"], a["post_outputs_id"])
                   for a in plan.atlas_rows]
    out_rows = outputs if outputs is not None else [
        make_cfd_outputs_row(cfd_id, outputs_id, status=status)
        for cfd_id, outputs_id, _ in containers]
    post_rows = post if post is not None else [
        make_post_cfd_outputs_row(cfd_id, post_id, status=status)
        for cfd_id, _, post_id in containers]
    return out_rows, post_rows


def verify_dispatch(main_rows, plan, status=0, outputs=None, post=None, atlas_rows=None):
    """_verify 发出的四类查询按 SQL 形状分发：主 CFD 行 / Atlas 行组 / 两个 Outputs 表。"""
    out_rows, post_rows = outputs_rows_for(plan, status=status, outputs=outputs, post=post)

    def inner(db, sql, **_kw):
        if "FROM dbo.CFDOutputs" in sql:
            return out_rows
        if "FROM dbo.PostCFDOutputs" in sql:
            return post_rows
        if atlas_rows is not None and "dbo.CFDAtlas" in sql:
            return atlas_rows
        return main_rows
    return inner


def hex_row(key: str, value: str) -> list:
    """按生产读通道的列形状造一行默认值：键 + DATALENGTH(字节) + hex。"""
    # nvarchar 的 DATALENGTH 就是 UTF-16LE 的字节数（2 字节/字符）
    return [key, str(len(value.encode("utf-16-le"))), value.encode("utf-16-le").hex().upper()]


def params_rows(rows):
    """回答 _default_parameters 的两条查询：先探测最大字节数，再按 -y 定宽读数据。"""
    def inner(db, sql, **_kw):
        if "MAX(DATALENGTH(Value))" in sql:
            return [[str(max([int(r[1]) for r in rows if len(r) > 1] or [0]))]]
        return rows
    return inner


@contextlib.contextmanager
def offline(build=None, **row_kwargs):
    """只读探测 + blob 宿主全 mock：测试只关心计划与 SQL 装配。"""
    ok = mw.ImportResult(True, mw.ImportCode.OK, "ok", data={"size": 8682})
    with unittest.mock.patch.object(mw, "_query_rows", side_effect=db_rows(**row_kwargs)), \
            unittest.mock.patch.object(cf, "_download_blob", return_value=ok), \
            unittest.mock.patch.object(cf, "_dotnet_scalar_to_file",
                                       return_value=mw.ImportResult(
                                           True, mw.ImportCode.OK, "ok",
                                           data={"text": PCT_C1831_125M})), \
            unittest.mock.patch.object(cf, "_readback_blob_pairs", side_effect=readback_ok), \
            unittest.mock.patch.object(cf, "build_blob",
                                       side_effect=blob_default if build is None else build):
        yield


def plan_for(**kwargs) -> mw.ImportResult:
    row_kwargs = {key: kwargs.pop(key) for key in
                  ("env_rows", "mapping_rows", "element_rows", "existing_rows", "site_rows",
                   "case_rows", "clim_rows", "params", "taken_rows",
                   "config_rows", "meso_rows") if key in kwargs}
    on_existing = kwargs.pop("on_existing", "fail")
    target = cf.CfdSpec(**kwargs)
    with offline(**row_kwargs):
        return cf.build_plan(target, COPY_DB, on_existing=on_existing)


class TestWindRoseProvenance(unittest.TestCase):
    """风向/热稳定度来自气象对象的风频矩阵，不是 Climatology 名称本身。"""

    def test_percentage_text_decodes_sixteen_sectors(self):
        pairs = cf._decode_percentages(PCT_C1831_125M)
        self.assertEqual(len(pairs), 16)
        self.assertEqual(pairs[0], (0.0, 1.780061))
        self.assertEqual(pairs[-1][0], 337.5)

    def test_sector_to_direction_reproduces_production_golden(self):
        # 金样规则 trunc(扇区起点 + 扇区宽)：0→22 … 337.5→360
        dirs = cf._sector_directions(cf._decode_percentages(PCT_C1831_125M))
        self.assertEqual(dirs, GOLDEN_DIRECTIONS)

    def test_zero_frequency_sector_is_dropped(self):
        pairs = cf._decode_percentages(PCT_C1831_125M)
        muted = [(start, 0.0 if start == 247.5 else pct) for start, pct in pairs]
        dirs = cf._sector_directions(muted)
        self.assertNotIn(270, dirs)                     # 247.5 扇区被清零
        self.assertEqual(len(dirs), 15)

    def test_empty_or_garbage_text_yields_nothing(self):
        self.assertEqual(cf._decode_percentages(""), [])
        self.assertEqual(cf._decode_percentages("not-a-rose"), [])
        self.assertEqual(cf._sector_directions([]), [])

    def test_base64_wrapped_channel_is_accepted(self):
        wrapped = base64.b64encode(PCT_C1831_125M.encode("utf-8")).decode("ascii")
        self.assertEqual(len(cf._decode_percentages(wrapped)), 16)


class TestFormValueTranslation(unittest.TestCase):
    def test_booleans_and_numbers_follow_blob_style(self):
        self.assertEqual(cf._form_value("DAS_ConvergenceMonitoring", "true"), "True")
        self.assertEqual(cf._form_value("DAS_AutomaticCVG", "false"), "False")
        self.assertEqual(cf._form_value("DAS_NumberIterations", "25"), "25")
        self.assertEqual(cf._form_value("DAS_ExpansionCoefficient_Horizontal", "1.1"), "1.1")
        self.assertEqual(cf._form_value("DAS_MesoMicroCouplingMode", "None"), "None")

    def test_collect_overrides_maps_form_fields_to_keys(self):
        args = argparse.Namespace(min_h_res="25", iterations="25",
                                  convergence_monitoring="true",
                                  sets=["NSParameters_nfirst=10"])
        got = cf._collect_overrides(args)
        self.assertEqual(got["DAS_InitialResolution_Horizontal"], "25")
        self.assertEqual(got["DAS_NumberIterations"], "25")
        self.assertEqual(got["DAS_ConvergenceMonitoring"], "True")
        self.assertEqual(got["NSParameters_nfirst"], "10")

    def test_convergence_threshold_lands_on_the_das_key(self):
        # UI 锚点 DASParameters_NumericUpDownWithWarning_ConvergenceThreshold
        # ⇔ 快照键 DAS_ConvergenceThreshold（默认表 95，应用下限键 90）
        args = argparse.Namespace(convergence_threshold="95", sets=[])
        self.assertEqual(cf._collect_overrides(args), {"DAS_ConvergenceThreshold": "95"})

    def test_set_without_equals_is_rejected(self):
        with self.assertRaises(ValueError):
            cf._collect_overrides(argparse.Namespace(sets=["DAS_Stability"]))

    def test_unknown_parameter_key_is_input_error(self):
        res = plan_for(site="test", directions=[22], overrides={"Whatever": "1"})
        self.assertFalse(res.ok)
        self.assertEqual(res.code, mw.ImportCode.INPUT)

    def test_key_outside_golden_snapshot_set_is_rejected_by_default(self):
        """2026-11-14：前缀合法但不在金样键集合里的键写进 blob 后 MUP 未必读，
        属于「看起来成功、实际没生效」⇒ 默认 fail-closed。"""
        res = plan_for(site="test", directions=[22],
                       overrides={"DAS_NotInGoldenSet": "1"})
        self.assertFalse(res.ok)
        self.assertEqual(res.code, mw.ImportCode.INPUT)
        self.assertTrue(any("--allow-unknown-params" in issue.message
                            for issue in res.issues), res.issues)

    def test_allow_unknown_params_opts_in(self):
        res = plan_for(site="test", directions=[22],
                       overrides={"DAS_NotInGoldenSet": "1"}, allow_unknown_params=True)
        self.assertTrue(res.ok, res.message)

    def test_golden_snapshot_keys_need_no_opt_in(self):
        res = plan_for(site="test", directions=[22],
                       overrides={"DAS_InitialResolution_Horizontal": "33"})
        self.assertTrue(res.ok, res.message)

    def test_cli_flag_reaches_spec(self):
        parser = cf._build_parser()
        args = parser.parse_args(["--site", "test", "--db", "MUPLocalDb_x_verify",
                                  "--allow-unknown-params"])
        self.assertTrue(args.allow_unknown_params)
        self.assertFalse(parser.parse_args(["--site", "test", "--db", "MUPLocalDb_x_verify"])
                         .allow_unknown_params)

    def test_excel_column_forwards_opt_in_flag(self):
        import mup_excel_build as eb
        row = {"site": "test", "directions": "22", "set": "DAS_NotInGoldenSet=1",
               "allow-unknown-params": True, "_row": 2}
        argv = eb.build_argv("cfd", [row], "MUPLocalDb_x_verify", False, "test",
                             [Path.cwd()], None, None)[0]
        self.assertIn("--allow-unknown-params", argv)
        row["allow-unknown-params"] = False
        argv = eb.build_argv("cfd", [row], "MUPLocalDb_x_verify", False, "test",
                             [Path.cwd()], None, None)[0]
        self.assertNotIn("--allow-unknown-params", argv)

    def test_turbulence_model_enum_normalised_to_canonical_spelling(self):
        """KL/KEPs/keps 都是同一语义：写库前统一成 KL/KEPS（_collect_overrides 一处）。"""
        for raw, canon in (("KL", "KL"), ("keps", "KEPS"), ("KEPs", "KEPS")):
            args = argparse.Namespace(turbulence_model=raw, sets=[])
            self.assertEqual(cf._collect_overrides(args),
                             {"DAS_TurbulenceModel_Type": canon})

    def test_turbulence_model_kl_and_keps_pass_validation(self):
        # 生产库 dbo.Parameters 实测只有 KL；KEPS 无生产样本，白名单按界面语义。
        res = plan_for(site="test", directions=[22],
                       overrides={"DAS_TurbulenceModel_Type": "KEPS"})
        self.assertTrue(res.ok, res.message)
        res = plan_for(site="test", directions=[22],
                       overrides={"DAS_TurbulenceModel_Type": "KL"})
        self.assertTrue(res.ok, res.message)

    def test_turbulence_model_outside_enum_is_input_error(self):
        res = plan_for(site="test", directions=[22],
                       overrides={"DAS_TurbulenceModel_Type": "foo"})
        self.assertFalse(res.ok)
        self.assertEqual(res.code, mw.ImportCode.INPUT)
        self.assertTrue(any("KL / KEPS" in issue.message for issue in res.issues),
                        res.issues)

    def test_allow_unknown_enum_opts_in_and_notes(self):
        """--allow-unknown-enum 逃生口：集合外值照写，plan note 记「不在已知枚举集合」。"""
        res = plan_for(site="test", directions=[22],
                       overrides={"DAS_TurbulenceModel_Type": "foo"},
                       allow_unknown_enum=True)
        self.assertTrue(res.ok, res.message)
        notes = (res.data.get("plan") or {}).get("notes", [])
        self.assertTrue(any("不在已知枚举集合" in note for note in notes), notes)

    def test_allow_unknown_enum_without_turbulence_model_adds_no_note(self):
        """只开逃生口、没填 turbulence-model：不得产生「正在照写某值」的假 note。

        回归：旧实现条件用 `(overrides or {})` 兜底、note 正文却直接
        `spec.overrides.get(...)`，实测写出
        「DAS_TurbulenceModel_Type=None 不在已知枚举集合…照写」。
        """
        res = plan_for(site="test", directions=[22], allow_unknown_enum=True)
        self.assertTrue(res.ok, res.message)
        notes = (res.data.get("plan") or {}).get("notes", [])
        self.assertFalse(any("不在已知枚举集合" in note for note in notes), notes)

    def test_allow_unknown_enum_with_whitelisted_model_adds_no_note(self):
        """白名单内的值即使开着逃生口也不该记「集合外」note。"""
        res = plan_for(site="test", directions=[22],
                       overrides={"DAS_TurbulenceModel_Type": "KL"},
                       allow_unknown_enum=True)
        self.assertTrue(res.ok, res.message)
        notes = (res.data.get("plan") or {}).get("notes", [])
        self.assertFalse(any("不在已知枚举集合" in note for note in notes), notes)

    def test_cli_flag_allow_unknown_enum_reaches_spec(self):
        parser = cf._build_parser()
        args = parser.parse_args(["--site", "test", "--db", COPY_DB,
                                  "--allow-unknown-enum"])
        self.assertTrue(args.allow_unknown_enum)
        self.assertFalse(parser.parse_args(["--site", "test", "--db", COPY_DB])
                         .allow_unknown_enum)

    def test_excel_column_forwards_allow_unknown_enum(self):
        import mup_excel_build as eb
        row = {"site": "test", "directions": "22", "turbulence-model": "foo",
               "allow-unknown-enum": True, "_row": 2}
        argv = eb.build_argv("cfd", [row], COPY_DB, False, "test",
                             [Path.cwd()], None, None)[0]
        self.assertIn("--allow-unknown-enum", argv)
        row["allow-unknown-enum"] = False
        argv = eb.build_argv("cfd", [row], COPY_DB, False, "test",
                             [Path.cwd()], None, None)[0]
        self.assertNotIn("--allow-unknown-enum", argv)


class TestPlanShape(unittest.TestCase):
    def test_directions_come_from_climatology_and_stability_from_the_form_default(self):
        # 校准：UI 锚点 DASParameters_ComboBoxWithWarning_Stability 实测 “2 - 中性”，
        # dbo.Parameters 默认 DAS_Stability=2，DEMO 金样也用 2；
        # 而站点气象分桶是 -1（未按稳定度分类），两者不是一套编号 ⇒ 默认取表单默认。
        captured = {}

        def record(pairs_payload, work_dir, timeout=120):
            captured["pairs"] = pairs_payload
            captured["work_dir"] = work_dir
            return blob_default(pairs_payload, work_dir, timeout)

        with offline(build=record):
            res = cf.build_plan(cf.CfdSpec(site="test"), COPY_DB)
        self.assertTrue(res.ok, res.message)
        plan = res.data["plan"]
        self.assertEqual(plan["directions"], GOLDEN_DIRECTIONS)
        self.assertEqual(plan["stability"], 2)
        self.assertEqual(plan["row_count"], 16)
        # 默认路径是自建：不读库里既有 CFD 对象当模板
        self.assertEqual(plan["template_source"], "built-fresh")
        self.assertEqual(plan["template_cfd_id"], "")
        self.assertEqual(plan["blob_sha256"], FAKE_SHA)
        self.assertIn("风频矩阵", " ".join(plan["notes"]))
        joined = " ".join(plan["notes"])
        self.assertIn("表单默认", joined)
        self.assertIn("分桶", joined)          # -1 与 2 的差异要显式说出来
        self.assertEqual(captured["pairs"]["template"], "")
        self.assertIn({"k": "NSParameters_rlat", "v": SITE_LAT},
                      captured["pairs"]["ns_overrides"])
        # 目录形状 = <tmp>/mup_cfd_import/<pid>-<uuid>：并发调用不再共用同一个
        # pairs.json / 宿主产物（P1-B）
        scratch = Path(captured["work_dir"])
        self.assertEqual(scratch.parent.name, "mup_cfd_import")
        self.assertTrue(scratch.name.startswith("%d-" % os.getpid()))
        self.assertGreater(len(scratch.name), len("%d-" % os.getpid()))

    def test_explicit_stability_beats_the_form_default(self):
        with offline():
            res = cf.build_plan(cf.CfdSpec(site="test", directions=[22], stability=-1), COPY_DB)
        self.assertTrue(res.ok, res.message)
        self.assertEqual(res.data["plan"]["stability"], -1)

    def test_one_cfd_row_paired_with_one_computation_row(self):
        res = plan_for(site="test", directions=[22, 247])
        plan = res.data["plan"]
        self.assertEqual(len(plan["cfd_ids"]), 2)
        self.assertEqual(len(plan["computation_ids"]), 2)
        self.assertNotEqual(plan["cfd_ids"], plan["computation_ids"])

    def test_atlas_off_writes_no_atlas_row(self):
        res = plan_for(site="test", directions=[22])
        self.assertEqual(res.data["plan_obj"].atlas_rows, [])
        self.assertNotIn("dbo.CFDAtlas", res.data["plan_obj"].sql)
        self.assertIn(",NULL);", res.data["plan_obj"].sql)   # 不勾 Atlas 时 Micro_AtlasId = NULL

    def test_atlas_needs_explicit_unverified_ack(self):
        # 实测：只写 CFDAtlas 会被 FK_CFDAtlas_CFD 拒；本库也没有 Atlas 金样 ⇒ 默认拒绝
        res = plan_for(site="test", directions=[22], atlas=True, atlas_nb_micro_x=4,
                       atlas_nb_micro_y=5)
        self.assertFalse(res.ok)
        self.assertEqual(res.code, mw.ImportCode.INPUT)
        self.assertTrue(any("--allow-unverified-atlas" in i.message for i in res.issues))

    def test_atlas_on_writes_the_three_row_group(self):
        res = plan_for(site="test", directions=[22, 247], atlas=True, atlas_nb_micro_x=4,
                       atlas_nb_micro_y=5, allow_unverified_atlas=True)
        self.assertTrue(res.ok, res.message)
        plan = res.data["plan_obj"]
        self.assertEqual(len(plan.atlas_rows), 2)
        sql = plan.sql
        self.assertEqual(sql.count("INSERT INTO dbo.CFDAtlas (Id,NbMicroX,NbMicroY) VALUES"), 2)
        self.assertEqual(sql.count("'DASAtlasDataContainer'"), 2)
        self.assertEqual(sql.count("'DASAtlasObject'"), 2)
        for atlas in plan.atlas_rows:
            # TPT：CFD 父行与 CFDAtlas 子表共用同一个 Id
            self.assertIn("'DASAtlasDataContainer',%d,%d," % (atlas["direction"],
                                                              atlas["stability"]), sql)
            self.assertIn("N'%s',4,5);" % atlas["atlas_cfd_id"], sql)
            # 计算对象的 Micro_AtlasId 指向 Atlas 的 CFD 父行 Id
            self.assertIn(atlas["atlas_cfd_id"] + "');", sql)
        # 删除顺序必须按 FK：ComputationObject → CFDAtlas → CFD
        rb = plan.rollback_sql
        self.assertLess(rb.index("dbo.ComputationObject"), rb.index("dbo.CFDAtlas"))
        self.assertLess(rb.index("dbo.CFDAtlas"), rb.index("dbo.CFD WHERE"))
        for atlas in plan.atlas_rows:
            self.assertIn(atlas["atlas_computation_id"], rb)

    def test_atlas_without_micro_counts_is_input_error(self):
        res = plan_for(site="test", directions=[22], atlas=True, allow_unverified_atlas=True)
        self.assertFalse(res.ok)
        self.assertEqual(res.code, mw.ImportCode.INPUT)

    def test_form_overrides_reach_the_blob_payload(self):
        captured = {}

        def record(pairs_payload, work_dir, timeout=120):
            captured["pairs"] = pairs_payload
            return blob_default(pairs_payload, work_dir, timeout)

        with offline(build=record):
            res = cf.build_plan(cf.CfdSpec(
                site="test", directions=[22], stability=2,
                overrides={"DAS_ExpansionCoefficient_Horizontal": "1.1",
                           "NSParameters_nfirst": "10"}), COPY_DB)
        self.assertTrue(res.ok, res.message)
        pairs = captured["pairs"]
        self.assertIn({"k": "DAS_ExpansionCoefficient_Horizontal", "v": "1.1"},
                      pairs["das_overrides"])
        self.assertIn({"k": "NSParameters_nfirst", "v": "10"}, pairs["ns_overrides"])
        self.assertIn({"k": "DAS_Stability", "v": "2"}, pairs["das_overrides"])
        # 自建路径：底稿是 dbo.Parameters 用户默认值（整表 40+77），表单值覆盖在 overrides 里
        self.assertEqual([item["k"] for item in pairs["das_base"]], list(cf.GOLDEN_DAS_KEYS))
        self.assertEqual([item["k"] for item in pairs["ns_base"]], list(cf.GOLDEN_NS_KEYS))

    def test_explicit_template_still_supplies_the_base(self):
        """--template-cfd 保留为迁移/对照用途：点名时底稿就是那份快照，不再铺默认表。"""
        captured = {}

        def record(pairs_payload, work_dir, timeout=120):
            captured["pairs"] = pairs_payload
            return blob_default(pairs_payload, work_dir, timeout)

        with offline(build=record):
            res = cf.build_plan(cf.CfdSpec(site="test", directions=[22],
                                           template_cfd_id=TEMPLATE_ID), COPY_DB)
        self.assertTrue(res.ok, res.message)
        pairs = captured["pairs"]
        self.assertEqual(Path(pairs["template"]).name, "template_%s.bin" % TEMPLATE_ID)
        # 模板为基时不再整表铺 dbo.Parameters：否则会把 profile 型键
        # （如 DAS_ExpansionCoefficient_Vertical='1.05|1.1|1.1'）压成标量
        self.assertEqual(pairs["das_base"], [])
        self.assertEqual(pairs["ns_base"], [])
        self.assertEqual(res.data["plan"]["template_source"], "template")
        self.assertEqual(res.data["plan"]["template_cfd_id"], TEMPLATE_ID)
        joined = " ".join(res.data["plan"]["notes"])
        self.assertIn("底稿", joined)
        self.assertIn("模板站点的纬度", joined)

    def test_without_template_the_base_comes_from_db_defaults(self):
        captured = {}

        def record(pairs_payload, work_dir, timeout=120):
            captured["pairs"] = pairs_payload
            return blob_result(SOURCE="built-fresh", TPL_KEY_COUNT="0")

        with offline(build=record):
            res = cf.build_plan(cf.CfdSpec(site="test", directions=[22]), COPY_DB)
        self.assertTrue(res.ok, res.message)
        pairs = captured["pairs"]
        self.assertEqual(pairs["template"], "")
        self.assertIn({"k": "DAS_NumberIterations", "v": "25"}, pairs["das_base"])
        self.assertIn({"k": "NSParameters_nfirst", "v": "10"}, pairs["ns_base"])

    def test_template_only_keys_are_surfaced_as_notes(self):
        res = plan_for(site="test", directions=[22], template_cfd_id=TEMPLATE_ID)
        self.assertTrue(any("DAS_ResolutionCoef" in n for n in res.data["plan"]["notes"]),
                        res.data["plan"]["notes"])

    def test_default_path_never_reads_an_existing_cfd_object(self):
        """库里有既有 CFD 行也不当模板：默认路径不查 dbo.CFD（内网 120s 超时就是从这来的）。"""
        seen = []
        base = db_rows()

        def inner(db, sql, **_kw):
            seen.append(sql)
            if "FROM dbo.CFD" in sql and "WHERE Id=" in sql:
                return [[TEMPLATE_ID]]          # 就算库里有，也不该被问到
            return base(db, sql, **_kw)

        with unittest.mock.patch.object(mw, "_query_rows", side_effect=inner), \
                unittest.mock.patch.object(cf, "_download_blob",
                                           return_value=mw.ImportResult(
                                               True, mw.ImportCode.OK, "ok",
                                               data={"size": 8682})), \
                unittest.mock.patch.object(cf, "_dotnet_scalar_to_file",
                                           return_value=mw.ImportResult(
                                               True, mw.ImportCode.OK, "ok",
                                               data={"text": PCT_C1831_125M})), \
                unittest.mock.patch.object(cf, "_readback_blob_pairs", side_effect=readback_ok), \
                unittest.mock.patch.object(cf, "build_blob",
                                           side_effect=blob_default):
            res = cf.build_plan(cf.CfdSpec(site="test", directions=[22]), COPY_DB)
        self.assertTrue(res.ok, res.message)
        self.assertEqual(res.data["plan"]["template_source"], "built-fresh")
        self.assertFalse([sql for sql in seen if "FROM dbo.CFD" in sql and "WHERE Id=" in sql],
                         "默认路径不该按 Id 读既有 CFD 行（也不该自动抽样）")

    def test_duplicate_and_unsorted_directions_are_normalised(self):
        res = plan_for(site="test", directions=[247, 22, 22, 360])
        self.assertEqual(res.data["plan"]["directions"], [22, 247, 360])

    def test_existing_computation_objects_are_noted_not_fatal(self):
        res = plan_for(site="test", directions=[22], existing_rows=[["16"]])
        self.assertTrue(res.ok, res.message)
        self.assertTrue(any("追加" in n for n in res.data["plan"]["notes"]),
                        res.data["plan"]["notes"])

    def test_missing_roughness_is_noted(self):
        res = plan_for(site="test", directions=[22], env_rows=[["MTDSiteOrographyData"]])
        self.assertTrue(res.ok, res.message)
        self.assertTrue(any("粗糙度" in n for n in res.data["plan"]["notes"]),
                        res.data["plan"]["notes"])

    def test_base_class_roughness_row_is_not_reported_missing(self):
        """文件型基类行 MTDSiteRoughnessData 也是粗糙度数据，不该被报成「未挂粗糙度」。

        旧判据只认带对照表子类 MTDSiteRoughnessDataWithDatabase ⇒ 挂了文件型基类行的
        Case 会拿到一条假的「未挂粗糙度，CFD 地面粗糙度将走默认」备注
        （2026-11-23 codebuddy P1-2 相邻项）。
        """
        res = plan_for(site="test", directions=[22],
                       env_rows=[["MTDSiteOrographyData"], ["MTDSiteRoughnessData"]])
        self.assertTrue(res.ok, res.message)
        self.assertFalse(any("未挂粗糙度" in n for n in res.data["plan"]["notes"]),
                         res.data["plan"]["notes"])


class TestInputGuards(unittest.TestCase):
    def test_convergence_threshold_must_be_a_percentage(self):
        for bad in ("150", "0", "abc"):
            res = plan_for(site="test", directions=[22],
                           overrides={"DAS_ConvergenceThreshold": bad})
            self.assertFalse(res.ok, bad)
            self.assertEqual(res.code, mw.ImportCode.INPUT)
        res = plan_for(site="test", directions=[22],
                       overrides={"DAS_ConvergenceThreshold": "95"})
        self.assertTrue(res.ok, res.message)

    def test_integer_snapshot_keys_reject_non_numbers(self):
        # 把关 P1-2：DAS_NumberIterations / DAS_NumberThreads 在 MUP 侧按 int 解释。
        # _form_value 只是格式化器（float() 失败就原样返回文本），所以「abc」必须在
        # validate 就被挡住 —— 否则 GUI 和 CLI 都会把读不出的值写进参数快照。
        for key in cf.INTEGER_SNAPSHOT_KEYS:
            for bad in ("abc", "", "0", "-3", "10.5", "1e3", "007", "  "):
                res = plan_for(site="test", directions=[22], overrides={key: bad})
                self.assertFalse(res.ok, "%s=%r" % (key, bad))
                self.assertEqual(res.code, mw.ImportCode.INPUT)
                self.assertTrue(any(key in i.message for i in res.issues),
                                "%s=%s 的报错必须点名键" % (key, bad))
            for good in ("1", "25", " 100 "):
                res = plan_for(site="test", directions=[22], overrides={key: good})
                self.assertTrue(res.ok, "%s=%s: %s" % (key, good, res.message))

    def test_integer_snapshot_gate_covers_both_channels(self):
        # 同一条门要同时管住表单键与 --set 直通键：两者都落在 spec.overrides 里。
        res = plan_for(site="test", directions=[22],
                       overrides={"DAS_NumberIterations": "abc",
                                  "NSParameters_icycle": "not-a-number"})
        self.assertEqual(res.code, mw.ImportCode.INPUT)
        self.assertTrue(any("DAS_NumberIterations" in i.message for i in res.issues))
        # NSParameters_ 不是本轮设门的键：非数字不该由它报错（只查 DAS 整数键）
        self.assertEqual(len([i for i in res.issues
                              if "需要是正整数" in i.message]), 1)

    def test_empty_direction_list_is_rejected(self):
        # GUI 里「0 个选中」= 不产生计算对象，脚本也不该静默写 0 行
        res = plan_for(site="test", directions=[])
        self.assertFalse(res.ok)
        self.assertEqual(res.code, mw.ImportCode.INPUT)
        self.assertTrue(any("风向列表为空" in i.message for i in res.issues))

    def test_out_of_range_direction_is_rejected(self):
        self.assertEqual(plan_for(site="test", directions=[999]).code, mw.ImportCode.INPUT)

    def test_stability_below_minus_one_is_rejected(self):
        self.assertEqual(plan_for(site="test", directions=[22], stability=-2).code,
                         mw.ImportCode.INPUT)

    def test_missing_site_name_is_rejected(self):
        self.assertEqual(plan_for(site="").code, mw.ImportCode.INPUT)

    def test_db_name_must_be_bare_identifier(self):
        self.assertFalse(cf._check_db_name("MUPLocalDb; DROP TABLE x").ok)
        self.assertTrue(cf._check_db_name(COPY_DB).ok)

    def test_unknown_site_is_db_guard(self):
        res = plan_for(site="test", site_rows=[])
        self.assertEqual(res.code, mw.ImportCode.DB_GUARD)

    def test_missing_case_is_precondition_not_db_guard(self):
        # P4：站点下没有 Case 属「缺前置条件」（precondition_missing/7），不是库守卫；
        # 与 mup_mapping_import.py 同口径，编排层按 code 分辨「去补工况」与「换库名重试」。
        res = plan_for(site="test", case_rows=[])
        self.assertEqual(res.code, mw.ImportCode.PRECONDITION)
        self.assertEqual(res.exit_code(), 7)
        self.assertIn("mup_site_import.py", res.message)
        self.assertTrue(any(i.detail.get("missing") == "dbo.Cases" for i in res.issues),
                        res.issues)


class TestPreconditionGates(unittest.TestCase):
    """CFD 前置：地形（环境数据）+ 绘图 Mapping + 测风塔/风机元素。"""

    def test_missing_orography_blocks_and_points_to_terrain_script(self):
        res = plan_for(site="test", directions=[22], env_rows=[])
        # 缺前置条件不是重名冲突（P4）：编排层要能按 code 分辨「去补地形」与「换个名字再来」
        self.assertEqual(res.code, mw.ImportCode.PRECONDITION)
        self.assertEqual(res.exit_code(), 7)
        self.assertIn("mup_terrain_import.py", res.message)

    def test_missing_mapping_blocks_and_points_to_mapping_script(self):
        res = plan_for(site="test", directions=[22], mapping_rows=[["0"]])
        self.assertEqual(res.code, mw.ImportCode.PRECONDITION)
        self.assertIn("mup_mapping_import.py", res.message)

    def test_missing_mast_or_turbine_blocks(self):
        self.assertEqual(plan_for(site="test", directions=[22], element_rows=[["0"]]).code,
                         mw.ImportCode.PRECONDITION)

    def test_missing_default_config_blocks_and_names_runtime_consequence(self):
        """C-05：Case 缺默认配置行 ⇒ 运行期 case.Elements 抛「序列不包含任何匹配元素」。"""
        res = plan_for(site="test", directions=[22], config_rows=[["0"]])
        self.assertEqual(res.code, mw.ImportCode.PRECONDITION)
        self.assertEqual(res.exit_code(), 7)
        self.assertIn("CaseElementConfiguration", res.message)
        self.assertIn("序列不包含任何匹配元素", res.message)
        self.assertIn("mup_site_import.py", res.message)

    def test_default_config_present_does_not_block(self):
        """金样库三个 Case 都有该行（W1 J4）：这条闸门不得误伤现网形态。"""
        res = plan_for(site="test", directions=[22])
        self.assertTrue(res.ok, res.message)

    def test_default_config_query_failure_is_db_guard(self):
        """查询失败按既有 DB_GUARD 风格处理，不吞异常、也不当成「没有配置行」。"""
        base = db_rows()

        def inner(db, sql, **kw):
            if "FROM dbo.Configurations" in sql:
                raise RuntimeError("sqlcmd 超时")
            return base(db, sql, **kw)

        with unittest.mock.patch.object(mw, "_query_rows", side_effect=inner), \
                unittest.mock.patch.object(cf, "build_blob", side_effect=blob_default):
            res = cf.build_plan(cf.CfdSpec(site="test", directions=[22]), COPY_DB)
        self.assertEqual(res.code, mw.ImportCode.DB_GUARD)
        self.assertIn("读取前置数据失败", res.message)

    def test_allow_flags_downgrade_the_gates(self):
        self.assertFalse(plan_for(site="test", directions=[22], env_rows=[]).ok)
        res = plan_for(site="test", directions=[22], env_rows=[], require_environment=False)
        self.assertTrue(res.ok, res.message)
        res = plan_for(site="test", directions=[22], mapping_rows=[["0"]], require_mapping=False)
        self.assertTrue(res.ok, res.message)
        res = plan_for(site="test", directions=[22], element_rows=[["0"]], require_element=False)
        self.assertTrue(res.ok, res.message)

    def test_no_wind_rose_candidates_asks_for_explicit_directions(self):
        res = plan_for(site="test", clim_rows=[])
        self.assertEqual(res.code, mw.ImportCode.PRECONDITION)
        self.assertIn("--directions", res.message)

    def test_wind_direction_error_names_the_same_name_rule(self):
        """G-04 文案：自动风向靠 Climatologies.Name == 测风塔 Elements.Label 关联。"""
        res = plan_for(site="test", clim_rows=[])
        self.assertEqual(res.code, mw.ImportCode.PRECONDITION)
        self.assertIn("Climatologies.Name", res.message)
        self.assertIn("Elements.Label", res.message)
        self.assertIn("--climatology", res.message)

    def test_climatology_filter_can_empty_the_candidates(self):
        res = plan_for(site="test", climatology="NOT_THERE")
        self.assertEqual(res.code, mw.ImportCode.PRECONDITION)

    def test_empty_parameters_table_is_db_guard(self):
        res = plan_for(site="test", directions=[22], params={})
        self.assertEqual(res.code, mw.ImportCode.DB_GUARD)


class TestWrittenSqlAndRollback(unittest.TestCase):
    def test_insert_pairs_cfd_and_computation_rows_in_one_transaction(self):
        res = plan_for(site="test", directions=[22, 247], stability=2)
        plan = res.data["plan_obj"]
        sql = plan.sql
        self.assertTrue(sql.startswith("SET NOCOUNT ON; SET XACT_ABORT ON; BEGIN TRANSACTION;"))
        self.assertIn("COMMIT;", sql)
        self.assertEqual(sql.count("INSERT INTO dbo.CFD ("), 2)
        self.assertEqual(sql.count("INSERT INTO dbo.ComputationObject ("), 2)
        self.assertIn("INSERT INTO dbo.CFD (Id,Discriminator,Direction,Stability,"
                      "Parameters_PersistedParameters) VALUES (N'%s',N'%s',22,2,%s);"
                      % (plan.rows[0]["cfd_id"], cf.DISC_CFD_CONTAINER,
                         mw._sql_hex(FAKE_BLOB)), sql)
        self.assertIn("INSERT INTO dbo.ComputationObject (Id,Discriminator,Parent_Id,CFD_Id,"
                      "Micro_AtlasId) VALUES (N'%s',N'%s',N'%s',N'%s',NULL);"
                      % (plan.rows[0]["computation_id"], cf.DISC_COMPUTATION,
                         CASE_ID, plan.rows[0]["cfd_id"]), sql)

    def test_rollback_only_touches_our_own_ids(self):
        res = plan_for(site="test", directions=[22, 247])
        plan = res.data["plan_obj"]
        rb = plan.rollback_sql
        self.assertIn("DELETE FROM dbo.ComputationObject WHERE Id IN", rb)
        self.assertIn("DELETE FROM dbo.CFD WHERE Id IN", rb)
        self.assertNotIn("Parent_Id", rb)
        self.assertNotIn("Direction", rb)
        self.assertNotIn("Sites", rb)
        for row in plan.rows:
            self.assertIn(row["computation_id"], rb)
            self.assertIn(row["cfd_id"], rb)

    def test_atlas_rollback_includes_atlas_table(self):
        res = plan_for(site="test", directions=[22], atlas=True, atlas_nb_micro_x=2,
                       atlas_nb_micro_y=3, allow_unverified_atlas=True)
        rb = res.data["plan_obj"].rollback_sql
        self.assertIn("DELETE FROM dbo.CFDAtlas", rb)
        self.assertEqual(rb.count("dbo.CFD WHERE Id IN"), 1)


class TestOutputsPlaceholderRows(unittest.TestCase):
    """创建期占位行（2026-11-08 CFD UI 复盘 §4.2）：每个 CFD 容器 1 行 CFDOutputs +
    1 行 PostCFDOutputs，ExecutionStatus=0，与 CFD/ComputationObject 同事务同回滚。

    背景：MUP 实体构造函数创建任一 CFD 容器时硬编码带这两行；GUI 页面加载对
    Outputs.ExecutionStatus 无 null 防护，缺行 = NRE = 列表全空（弹窗归因 UNKNOWN）。
    """

    def test_plan_pairs_each_cfd_with_two_outputs_guids(self):
        res = plan_for(site="test", directions=[22, 247])
        plan = res.data["plan_obj"]
        for row in plan.rows:
            self.assertNotEqual(row["outputs_id"], row["cfd_id"])       # 金样：Id ≠ CFD.Id
            self.assertNotEqual(row["post_outputs_id"], row["cfd_id"])
        self.assertEqual(len({row["outputs_id"] for row in plan.rows}), 2)
        self.assertEqual(res.data["plan"]["outputs_ids"],
                         [row["outputs_id"] for row in plan.rows])
        self.assertEqual(res.data["plan"]["post_outputs_ids"],
                         [row["post_outputs_id"] for row in plan.rows])

    def test_insert_sql_writes_one_placeholder_pair_per_cfd(self):
        res = plan_for(site="test", directions=[22, 247])
        plan = res.data["plan_obj"]
        sql = plan.sql
        self.assertEqual(sql.count("INSERT INTO dbo.CFDOutputs ("), 2)
        self.assertEqual(sql.count("INSERT INTO dbo.PostCFDOutputs ("), 2)
        for row in plan.rows:
            self.assertIn(
                "INSERT INTO dbo.CFDOutputs (Id,Mesh,Convergence,ExecutionStatus,Date,"
                "Hour_Start,Global_Duration,Computation_Duration,ErrorCode,CFD_Id,"
                "AutoConvergenceStep) VALUES (N'%s',NULL,NULL,0,NULL,NULL,NULL,NULL,NULL,"
                "N'%s',NULL);" % (row["outputs_id"], row["cfd_id"]), sql)
            self.assertIn(
                "INSERT INTO dbo.PostCFDOutputs (Id,ExecutionStatus,Date,Hour_Start,"
                "Global_Duration,Computation_Duration,ErrorCode,CFD_Id) VALUES ("
                "N'%s',0,NULL,NULL,NULL,NULL,NULL,N'%s');"
                % (row["post_outputs_id"], row["cfd_id"]), sql)
        # 与 CFD/ComputationObject 同一条事务：整批提交或整批回滚
        self.assertTrue(sql.startswith("SET NOCOUNT ON; SET XACT_ABORT ON; BEGIN TRANSACTION;"))
        self.assertEqual(sql.count("BEGIN TRANSACTION"), 1)
        self.assertEqual(sql.count("COMMIT;"), 1)

    def test_atlas_rows_also_get_placeholder_pairs(self):
        # Atlas 也是 CFD 容器（TPT 父类构造函数同样带 Outputs），行组同构
        res = plan_for(site="test", directions=[22], atlas=True, atlas_nb_micro_x=2,
                       atlas_nb_micro_y=3, allow_unverified_atlas=True)
        plan = res.data["plan_obj"]
        sql = plan.sql
        self.assertEqual(sql.count("INSERT INTO dbo.CFDOutputs ("), 2)
        self.assertEqual(sql.count("INSERT INTO dbo.PostCFDOutputs ("), 2)
        atlas = plan.atlas_rows[0]
        self.assertIn("N'%s',NULL,NULL,0,NULL,NULL,NULL,NULL,NULL,N'%s',NULL);"
                      % (atlas["outputs_id"], atlas["atlas_cfd_id"]), sql)
        self.assertIn("N'%s',0,NULL,NULL,NULL,NULL,NULL,N'%s');"
                      % (atlas["post_outputs_id"], atlas["atlas_cfd_id"]), sql)

    def test_rollback_deletes_outputs_before_parents(self):
        # FK 顺序：CFDOutputs/PostCFDOutputs（按父键 CFD_Id 清理）先删，再 ComputationObject，再 CFD
        res = plan_for(site="test", directions=[22, 247])
        plan = res.data["plan_obj"]
        rb = plan.rollback_sql
        self.assertIn("DELETE FROM dbo.CFDOutputs WHERE CFD_Id IN (", rb)
        self.assertIn("DELETE FROM dbo.PostCFDOutputs WHERE CFD_Id IN (", rb)
        self.assertNotIn("DELETE FROM dbo.CFDOutputs WHERE Id IN", rb)
        self.assertNotIn("DELETE FROM dbo.PostCFDOutputs WHERE Id IN", rb)
        self.assertLess(rb.index("DELETE FROM dbo.CFDOutputs"),
                        rb.index("DELETE FROM dbo.ComputationObject"))
        self.assertLess(rb.index("DELETE FROM dbo.PostCFDOutputs"),
                        rb.index("DELETE FROM dbo.ComputationObject"))
        self.assertLess(rb.index("DELETE FROM dbo.ComputationObject"),
                        rb.index("DELETE FROM dbo.CFD WHERE"))
        for row in plan.rows:
            self.assertIn(row["cfd_id"], rb)
            self.assertNotIn(row["outputs_id"], rb)
            self.assertNotIn(row["post_outputs_id"], rb)

    def test_atlas_rollback_covers_atlas_placeholders(self):
        # C3: Atlas 行组的占位行同样由父键 CFD_Id 清理
        res = plan_for(site="test", directions=[22], atlas=True, atlas_nb_micro_x=2,
                       atlas_nb_micro_y=3, allow_unverified_atlas=True)
        plan = res.data["plan_obj"]
        rb = plan.rollback_sql
        atlas = plan.atlas_rows[0]
        self.assertIn(atlas["atlas_cfd_id"], rb)
        self.assertNotIn(atlas["outputs_id"], rb)
        self.assertNotIn(atlas["post_outputs_id"], rb)
        self.assertEqual(rb.count("DELETE FROM dbo.CFDOutputs"), 1)
        self.assertEqual(rb.count("DELETE FROM dbo.PostCFDOutputs"), 1)

    def test_rollback_deletes_by_cfd_id_and_omits_outputs_ids(self):
        # C3: CFDOutputs/PostCFDOutputs DELETE 使用 WHERE CFD_Id IN，且 Id 清单不出现
        res = plan_for(site="test", directions=[22, 247], atlas=True, atlas_nb_micro_x=2,
                       atlas_nb_micro_y=3, allow_unverified_atlas=True)
        plan = res.data["plan_obj"]
        rb = plan.rollback_sql
        all_cfd_ids = [row["cfd_id"] for row in plan.rows] + [a["atlas_cfd_id"] for a in plan.atlas_rows]
        all_outputs_ids = [row["outputs_id"] for row in plan.rows] + [a["outputs_id"] for a in plan.atlas_rows]
        all_post_ids = [row["post_outputs_id"] for row in plan.rows] + [a["post_outputs_id"] for a in plan.atlas_rows]

        self.assertIn("DELETE FROM dbo.CFDOutputs WHERE CFD_Id IN (", rb)
        self.assertIn("DELETE FROM dbo.PostCFDOutputs WHERE CFD_Id IN (", rb)
        self.assertNotIn("DELETE FROM dbo.CFDOutputs WHERE Id IN", rb)
        self.assertNotIn("DELETE FROM dbo.PostCFDOutputs WHERE Id IN", rb)

        # 所有容器的 cfd_id 必须出现在回滚脚本中
        for cfd_id in all_cfd_ids:
            self.assertIn(cfd_id, rb)

        # 任何 outputs_id / post_outputs_id 均不得出现在回滚脚本中（C3 避免误导与失效）
        for oid in all_outputs_ids:
            self.assertNotIn(oid, rb)
        for pid in all_post_ids:
            self.assertNotIn(pid, rb)

    def test_rollback_heals_foreign_covered_outputs_id(self):
        # C3: 构造「行 Id 被覆盖、CFD_Id 仍指向本容器」的场景，证明该 DELETE 仍能命中自愈
        res = plan_for(site="test", directions=[22])
        plan = res.data["plan_obj"]
        target_cfd = plan.rows[0]["cfd_id"]
        planned_outputs_id = plan.rows[0]["outputs_id"]
        foreign_outputs_id = "ffffffff-9999-4444-8888-000000000000"

        # 模拟库内行：Id 被覆盖成了 foreign_outputs_id，但 CFD_Id 仍是指向本容器
        # 若按 Id 删除：WHERE Id IN ('planned_outputs_id') -> 删不到 foreign 行 -> 留下孤儿 -> 随后的 DELETE CFD 报 FK 违规
        # 若按 CFD_Id 删除：WHERE CFD_Id IN ('target_cfd') -> 无论其 Id 是什么，均能被清理
        rb = plan.rollback_sql
        cfd_outputs_stmt = [s for s in rb.splitlines() if "FROM dbo.CFDOutputs" in s][0]
        self.assertIn("WHERE CFD_Id IN", cfd_outputs_stmt)
        self.assertIn(target_cfd, cfd_outputs_stmt)
        self.assertNotIn(planned_outputs_id, cfd_outputs_stmt)
        self.assertNotIn(foreign_outputs_id, cfd_outputs_stmt)
        self.assertIn(mw._sql_literal(target_cfd), cfd_outputs_stmt)

    def test_is_sql_null_semantics(self):
        # 单元级：断言 _is_sql_null 严格区分 SQL NULL 与空串/零值（锁住「空串不是 SQL NULL」）
        self.assertTrue(cf._is_sql_null(None))
        self.assertTrue(cf._is_sql_null("NULL"))
        self.assertTrue(cf._is_sql_null("NULL "))
        self.assertTrue(cf._is_sql_null("null"))
        self.assertTrue(cf._is_sql_null(" null \n"))
        self.assertFalse(cf._is_sql_null(""))
        self.assertFalse(cf._is_sql_null("   "))
        self.assertFalse(cf._is_sql_null("0"))


class TestWriteGuardAndVerify(unittest.TestCase):
    def test_apply_refuses_production(self):
        res = plan_for(site="test", directions=[22])
        got = cf.apply_plan("MUPLocalDb", res.data["plan_obj"])
        self.assertEqual(got.code, mw.ImportCode.DB_GUARD)
        self.assertTrue(mw.is_prod_db("MUPLocalDb"))

    def test_apply_refuses_non_whitelisted_copy(self):
        res = plan_for(site="test", directions=[22])
        self.assertEqual(cf.apply_plan("MUPLocalDb_somethingelse",
                                       res.data["plan_obj"]).code, mw.ImportCode.DB_GUARD)

    def test_run_refuses_before_planning(self):
        with unittest.mock.patch.object(cf, "build_plan",
                                        side_effect=AssertionError("不应被调用")):
            got = cf.run(cf.CfdSpec(site="test", directions=[22]), "MUPLocalDb", apply=True)
        self.assertEqual(got.code, mw.ImportCode.DB_GUARD)

    def test_verify_accepts_matching_rows(self):
        res = plan_for(site="test", directions=[22, 247])
        plan = res.data["plan_obj"]
        rows = [verify_row(row, plan) for row in plan.rows]
        with unittest.mock.patch.object(mw, "_query_rows",
                                        side_effect=verify_dispatch(rows, plan)), \
                unittest.mock.patch.object(cf, "_readback_blob_pairs", side_effect=readback_ok):
            got = cf._verify(COPY_DB, plan)
        self.assertTrue(got.ok, got.message)
        self.assertEqual(got.data["blob_len"], len(plan.blob))
        self.assertEqual(got.data["rows"], 2)
        self.assertEqual(got.data["outputs_containers"], 2)
        self.assertTrue(any(k.startswith("readback_pairs_") for k in got.data["checks"]),
                        "SHA 无关的内容直证必须进了校验负载")
        self.assertIn("DAS_Stability", got.data["asserted_form_keys"])
        for row in plan.rows:
            tag = row["cfd_id"][:8]
            self.assertTrue(got.data["checks"]["outputs_null_" + tag])
            self.assertTrue(got.data["checks"]["post_null_" + tag])

    def test_verify_catches_silent_parent_change(self):
        res = plan_for(site="test", directions=[22, 247])
        plan = res.data["plan_obj"]
        rows = [verify_row(row, plan, parent="00000000-0000-4000-8000-000000000000")
                for row in plan.rows]
        with unittest.mock.patch.object(mw, "_query_rows",
                                        side_effect=verify_dispatch(rows, plan)), \
                unittest.mock.patch.object(cf, "_readback_blob_pairs", side_effect=readback_ok):
            got = cf._verify(COPY_DB, plan)
        self.assertEqual(got.code, mw.ImportCode.VERIFY)

    def test_verify_catches_missing_row(self):
        res = plan_for(site="test", directions=[22, 247])
        plan = res.data["plan_obj"]
        rows = [verify_row(plan.rows[0], plan)]
        with unittest.mock.patch.object(mw, "_query_rows",
                                        side_effect=verify_dispatch(rows, plan)), \
                unittest.mock.patch.object(cf, "_readback_blob_pairs", side_effect=readback_ok):
            self.assertEqual(cf._verify(COPY_DB, plan).code, mw.ImportCode.VERIFY)

    def test_verify_catches_blob_drift(self):
        res = plan_for(site="test", directions=[22])
        plan = res.data["plan_obj"]
        rows = [verify_row(plan.rows[0], plan, sha="0" * 64)]
        with unittest.mock.patch.object(mw, "_query_rows",
                                        side_effect=verify_dispatch(rows, plan)), \
                unittest.mock.patch.object(cf, "_readback_blob_pairs", side_effect=readback_ok):
            self.assertEqual(cf._verify(COPY_DB, plan).code, mw.ImportCode.VERIFY)

    def test_verify_catches_wrong_micro_atlas_link(self):
        # P3-G：勾 Atlas 时 ComputationObject.Micro_AtlasId 必须等于配对 Atlas 的 CFD Id
        res = plan_for(site="test", directions=[22], atlas=True, atlas_nb_micro_x=4,
                       atlas_nb_micro_y=5, allow_unverified_atlas=True)
        plan = res.data["plan_obj"]
        rows = [verify_row(plan.rows[0], plan,
                           micro_atlas="00000000-0000-4000-8000-000000000000")]
        atlas_rows = [[plan.atlas_rows[0]["atlas_cfd_id"], cf.DISC_ATLAS_CONTAINER,
                       plan.spec.atlas_nb_micro_x, plan.spec.atlas_nb_micro_y,
                       plan.atlas_rows[0]["atlas_computation_id"], ""]]
        with unittest.mock.patch.object(
                mw, "_query_rows",
                side_effect=verify_dispatch(rows, plan, atlas_rows=atlas_rows)), \
                unittest.mock.patch.object(cf, "_readback_blob_pairs", side_effect=readback_ok):
            got = cf._verify(COPY_DB, plan)
        self.assertEqual(got.code, mw.ImportCode.VERIFY)
        self.assertFalse(got.data["checks"]["atlas_link_" + plan.rows[0]["cfd_id"][:8]])

    def test_verify_accepts_atlas_link_when_correct(self):
        res = plan_for(site="test", directions=[22], atlas=True, atlas_nb_micro_x=4,
                       atlas_nb_micro_y=5, allow_unverified_atlas=True)
        plan = res.data["plan_obj"]
        rows = [verify_row(plan.rows[0], plan,
                           micro_atlas=plan.atlas_rows[0]["atlas_cfd_id"])]
        atlas_rows = [[plan.atlas_rows[0]["atlas_cfd_id"], cf.DISC_ATLAS_CONTAINER,
                       plan.spec.atlas_nb_micro_x, plan.spec.atlas_nb_micro_y,
                       plan.atlas_rows[0]["atlas_computation_id"], ""]]
        with unittest.mock.patch.object(
                mw, "_query_rows",
                side_effect=verify_dispatch(rows, plan, atlas_rows=atlas_rows)), \
                unittest.mock.patch.object(cf, "_readback_blob_pairs", side_effect=readback_ok):
            got = cf._verify(COPY_DB, plan)
        self.assertTrue(got.ok, got.message)

    def test_verify_catches_contaminated_blob_content_without_sha_proof(self):
        # P1-B：库里 blob 的 SHA 与计划一致（并发时两边同时错），但反解出来的表单项是别人的
        res = plan_for(site="test", directions=[22],
                       overrides={"DAS_InitialResolution_Horizontal": "33"})
        plan = res.data["plan_obj"]
        rows = [verify_row(plan.rows[0], plan)]
        with unittest.mock.patch.object(mw, "_query_rows",
                                        side_effect=verify_dispatch(rows, plan)), \
                unittest.mock.patch.object(cf, "_readback_blob_pairs",
                                           side_effect=readback_pairs_bad):
            got = cf._verify(COPY_DB, plan)
        self.assertEqual(got.code, mw.ImportCode.VERIFY)
        self.assertIn("DAS_InitialResolution_Horizontal",
                      got.data["readback"][plan.rows[0]["cfd_id"]]["bad_keys"])

    def test_verify_fails_when_plan_declares_no_form_pairs(self):
        # 「没有断言可跑」不能等于「通过」：expected_pairs 为空必须显式失败
        res = plan_for(site="test", directions=[22])
        plan = res.data["plan_obj"]
        plan.expected_pairs = {}
        rows = [verify_row(plan.rows[0], plan)]
        with unittest.mock.patch.object(mw, "_query_rows",
                                        side_effect=verify_dispatch(rows, plan)), \
                unittest.mock.patch.object(cf, "_readback_blob_pairs",
                                           side_effect=AssertionError("不该被调用")):
            got = cf._verify(COPY_DB, plan)
        self.assertEqual(got.code, mw.ImportCode.VERIFY)
        self.assertFalse(got.data["checks"]["expected_pairs_declared"])

    def test_verify_catches_missing_outputs_row(self):
        # 缺行 = GUI NRE 的根源：一个容器没有 CFDOutputs 行就必须判失败
        res = plan_for(site="test", directions=[22, 247])
        plan = res.data["plan_obj"]
        rows = [verify_row(row, plan) for row in plan.rows]
        outputs = [
            make_cfd_outputs_row(row["cfd_id"], row["outputs_id"])
            for row in plan.rows[:1]
        ]
        with unittest.mock.patch.object(
                mw, "_query_rows", side_effect=verify_dispatch(rows, plan, outputs=outputs)), \
                unittest.mock.patch.object(cf, "_readback_blob_pairs", side_effect=readback_ok):
            got = cf._verify(COPY_DB, plan)
        self.assertEqual(got.code, mw.ImportCode.VERIFY)
        self.assertFalse(got.data["checks"]["outputs_count_" + plan.rows[1]["cfd_id"][:8]])

    def test_verify_catches_duplicated_outputs_row(self):
        # 多行也 fail-closed：不变量是「恰好 1 行」
        res = plan_for(site="test", directions=[22, 247])
        plan = res.data["plan_obj"]
        rows = [verify_row(row, plan) for row in plan.rows]
        outputs = [
            make_cfd_outputs_row(row["cfd_id"], row["outputs_id"])
            for row in plan.rows
        ]
        outputs.append(
            make_cfd_outputs_row(plan.rows[0]["cfd_id"],
                                 "ffffffff-0000-0000-0000-000000000000")
        )
        with unittest.mock.patch.object(
                mw, "_query_rows", side_effect=verify_dispatch(rows, plan, outputs=outputs)), \
                unittest.mock.patch.object(cf, "_readback_blob_pairs", side_effect=readback_ok):
            got = cf._verify(COPY_DB, plan)
        self.assertEqual(got.code, mw.ImportCode.VERIFY)
        self.assertFalse(got.data["checks"]["outputs_count_" + plan.rows[0]["cfd_id"][:8]])

    def test_verify_catches_nonzero_execution_status(self):
        # 非 0：ExecutionStatus=2 会把没算过的对象显示成「算完了」（伪造计算结果）
        res = plan_for(site="test", directions=[22])
        plan = res.data["plan_obj"]
        rows = [verify_row(plan.rows[0], plan)]
        with unittest.mock.patch.object(
                mw, "_query_rows", side_effect=verify_dispatch(rows, plan, status=2)), \
                unittest.mock.patch.object(cf, "_readback_blob_pairs", side_effect=readback_ok):
            got = cf._verify(COPY_DB, plan)
        self.assertEqual(got.code, mw.ImportCode.VERIFY)
        self.assertFalse(got.data["checks"]["outputs_status_" + plan.rows[0]["cfd_id"][:8]])
        self.assertFalse(got.data["checks"]["post_status_" + plan.rows[0]["cfd_id"][:8]])

    def test_verify_catches_foreign_outputs_row(self):
        # 行被别人的 GUID 覆盖（CFD_Id 对但 Id 不是计划里那个）也不放行
        res = plan_for(site="test", directions=[22])
        plan = res.data["plan_obj"]
        rows = [verify_row(plan.rows[0], plan)]
        outputs = [
            make_cfd_outputs_row(plan.rows[0]["cfd_id"],
                                 "ffffffff-0000-0000-0000-000000000000")
        ]
        with unittest.mock.patch.object(
                mw, "_query_rows", side_effect=verify_dispatch(rows, plan, outputs=outputs)), \
                unittest.mock.patch.object(cf, "_readback_blob_pairs", side_effect=readback_ok):
            got = cf._verify(COPY_DB, plan)
        self.assertEqual(got.code, mw.ImportCode.VERIFY)
        self.assertFalse(got.data["checks"]["outputs_id_" + plan.rows[0]["cfd_id"][:8]])

    def test_verify_catches_cfd_outputs_non_null_date(self):
        # C5: CFDOutputs 结果列（如 Date）非 NULL 必须判失败，防伪造计算结果
        res = plan_for(site="test", directions=[22])
        plan = res.data["plan_obj"]
        rows = [verify_row(plan.rows[0], plan)]
        outputs = [make_cfd_outputs_row(plan.rows[0]["cfd_id"], plan.rows[0]["outputs_id"],
                                        date="2026-11-09 10:00:00")]
        with unittest.mock.patch.object(
                mw, "_query_rows", side_effect=verify_dispatch(rows, plan, outputs=outputs)), \
                unittest.mock.patch.object(cf, "_readback_blob_pairs", side_effect=readback_ok):
            got = cf._verify(COPY_DB, plan)
        self.assertEqual(got.code, mw.ImportCode.VERIFY)
        tag = plan.rows[0]["cfd_id"][:8]
        self.assertFalse(got.data["checks"]["outputs_null_" + tag])
        self.assertTrue(got.data["checks"]["outputs_count_" + tag])
        self.assertTrue(got.data["checks"]["outputs_id_" + tag])
        self.assertTrue(got.data["checks"]["outputs_status_" + tag])
        self.assertTrue(got.data["checks"]["post_null_" + tag])

    def test_verify_catches_post_cfd_outputs_non_null_error_code(self):
        # C5: PostCFDOutputs 结果列（如 ErrorCode）非 NULL 必须判失败
        res = plan_for(site="test", directions=[22])
        plan = res.data["plan_obj"]
        rows = [verify_row(plan.rows[0], plan)]
        post = [make_post_cfd_outputs_row(plan.rows[0]["cfd_id"], plan.rows[0]["post_outputs_id"],
                                           error_code="1001")]
        with unittest.mock.patch.object(
                mw, "_query_rows", side_effect=verify_dispatch(rows, plan, post=post)), \
                unittest.mock.patch.object(cf, "_readback_blob_pairs", side_effect=readback_ok):
            got = cf._verify(COPY_DB, plan)
        self.assertEqual(got.code, mw.ImportCode.VERIFY)
        tag = plan.rows[0]["cfd_id"][:8]
        self.assertFalse(got.data["checks"]["post_null_" + tag])
        self.assertTrue(got.data["checks"]["post_count_" + tag])
        self.assertTrue(got.data["checks"]["post_id_" + tag])
        self.assertTrue(got.data["checks"]["post_status_" + tag])
        self.assertTrue(got.data["checks"]["outputs_null_" + tag])

    def test_verify_catches_empty_string_result_column_as_non_null(self):
        # 路径级：构造 CFDOutputs 某结果列返回 ''（空串非 SQL NULL），断言 _verify 失败且 outputs_null_<tag> 为 False
        res = plan_for(site="test", directions=[22])
        plan = res.data["plan_obj"]
        rows = [verify_row(plan.rows[0], plan)]
        # 生产读通道：sqlcmd 对空文本返回 ''，对 NULL 返回 'NULL'；若结果列为 '' 必须判违规
        outputs = [make_cfd_outputs_row(plan.rows[0]["cfd_id"], plan.rows[0]["outputs_id"],
                                        error_code="")]
        with unittest.mock.patch.object(
                mw, "_query_rows", side_effect=verify_dispatch(rows, plan, outputs=outputs)), \
                unittest.mock.patch.object(cf, "_readback_blob_pairs", side_effect=readback_ok):
            got = cf._verify(COPY_DB, plan)
        self.assertEqual(got.code, mw.ImportCode.VERIFY)
        tag = plan.rows[0]["cfd_id"][:8]
        self.assertFalse(got.data["checks"]["outputs_null_" + tag])
        self.assertTrue(got.data["checks"]["outputs_count_" + tag])
        self.assertTrue(got.data["checks"]["outputs_id_" + tag])
        self.assertTrue(got.data["checks"]["outputs_status_" + tag])
        self.assertTrue(got.data["checks"]["post_null_" + tag])

    def test_verify_catches_atlas_cfd_outputs_non_null_mesh(self):
        # C5: Atlas 行组的 CFDOutputs.Mesh 非 NULL 也必须 fail-closed
        res = plan_for(site="test", directions=[22], atlas=True, atlas_nb_micro_x=4,
                       atlas_nb_micro_y=5, allow_unverified_atlas=True)
        plan = res.data["plan_obj"]
        rows = [verify_row(plan.rows[0], plan,
                           micro_atlas=plan.atlas_rows[0]["atlas_cfd_id"])]
        atlas_rows = [[plan.atlas_rows[0]["atlas_cfd_id"], cf.DISC_ATLAS_CONTAINER,
                       plan.spec.atlas_nb_micro_x, plan.spec.atlas_nb_micro_y,
                       plan.atlas_rows[0]["atlas_computation_id"], ""]]
        # 主行正常，Atlas 行的 Mesh 被污染为非 NULL
        main_cfd_id = plan.rows[0]["cfd_id"]
        main_out_id = plan.rows[0]["outputs_id"]
        atlas_cfd_id = plan.atlas_rows[0]["atlas_cfd_id"]
        atlas_out_id = plan.atlas_rows[0]["outputs_id"]
        outputs = [
            make_cfd_outputs_row(main_cfd_id, main_out_id),
            make_cfd_outputs_row(atlas_cfd_id, atlas_out_id, mesh="0x010203"),
        ]
        with unittest.mock.patch.object(
                mw, "_query_rows",
                side_effect=verify_dispatch(rows, plan, outputs=outputs, atlas_rows=atlas_rows)), \
                unittest.mock.patch.object(cf, "_readback_blob_pairs", side_effect=readback_ok):
            got = cf._verify(COPY_DB, plan)
        self.assertEqual(got.code, mw.ImportCode.VERIFY)
        self.assertTrue(got.data["checks"]["outputs_null_" + main_cfd_id[:8]])
        self.assertFalse(got.data["checks"]["outputs_null_" + atlas_cfd_id[:8]])

    def test_verify_accepts_matching_rows_with_atlas(self):
        # C5: 正常路径（新建 + Atlas）全部结果列为 NULL 时 verify 顺利通过
        res = plan_for(site="test", directions=[22], atlas=True, atlas_nb_micro_x=4,
                       atlas_nb_micro_y=5, allow_unverified_atlas=True)
        plan = res.data["plan_obj"]
        rows = [verify_row(plan.rows[0], plan,
                           micro_atlas=plan.atlas_rows[0]["atlas_cfd_id"])]
        atlas_rows = [[plan.atlas_rows[0]["atlas_cfd_id"], cf.DISC_ATLAS_CONTAINER,
                       plan.spec.atlas_nb_micro_x, plan.spec.atlas_nb_micro_y,
                       plan.atlas_rows[0]["atlas_computation_id"], ""]]
        with unittest.mock.patch.object(
                mw, "_query_rows",
                side_effect=verify_dispatch(rows, plan, atlas_rows=atlas_rows)), \
                unittest.mock.patch.object(cf, "_readback_blob_pairs", side_effect=readback_ok):
            got = cf._verify(COPY_DB, plan)
        self.assertTrue(got.ok, got.message)
        self.assertEqual(got.data["outputs_containers"], 2)
        main_tag = plan.rows[0]["cfd_id"][:8]
        atlas_tag = plan.atlas_rows[0]["atlas_cfd_id"][:8]
        self.assertTrue(got.data["checks"]["outputs_null_" + main_tag])
        self.assertTrue(got.data["checks"]["post_null_" + main_tag])
        self.assertTrue(got.data["checks"]["outputs_null_" + atlas_tag])
        self.assertTrue(got.data["checks"]["post_null_" + atlas_tag])

    def test_verify_catches_post_outputs_missing_row(self):
        # PostCFDOutputs 同一不变量：缺行单独判失败（outputs 健康也不行）
        res = plan_for(site="test", directions=[22])
        plan = res.data["plan_obj"]
        rows = [verify_row(plan.rows[0], plan)]
        with unittest.mock.patch.object(
                mw, "_query_rows",
                side_effect=verify_dispatch(rows, plan, post=[])), \
                unittest.mock.patch.object(cf, "_readback_blob_pairs", side_effect=readback_ok):
            got = cf._verify(COPY_DB, plan)
        self.assertEqual(got.code, mw.ImportCode.VERIFY)
        self.assertFalse(got.data["checks"]["post_count_" + plan.rows[0]["cfd_id"][:8]])
        self.assertTrue(got.data["checks"]["outputs_count_" + plan.rows[0]["cfd_id"][:8]])

    def test_outputs_query_failure_is_verify_failure_not_pass(self):
        # 读通道失败必须报失败，不能折算成「没有断言所以通过」
        res = plan_for(site="test", directions=[22])
        plan = res.data["plan_obj"]
        rows = [verify_row(plan.rows[0], plan)]

        def outputs_boom(db, sql, **_kw):
            if "FROM dbo.CFDOutputs" in sql:
                raise RuntimeError("sqlcmd not found")
            return []
        with unittest.mock.patch.object(mw, "_query_rows", side_effect=outputs_boom), \
                unittest.mock.patch.object(cf, "_readback_blob_pairs",
                                           side_effect=AssertionError("不该被调用")):
            got = cf._verify(COPY_DB, plan)
        self.assertEqual(got.code, mw.ImportCode.VERIFY)
        self.assertIn("Outputs 写后校验查询失败", got.message)

    def test_write_failure_is_reported_as_db_write(self):
        res = plan_for(site="test", directions=[22])
        with unittest.mock.patch.object(mw, "_run_sql", return_value=(False, "", "boom")):
            got = cf.apply_plan(COPY_DB, res.data["plan_obj"])
        self.assertEqual(got.code, mw.ImportCode.DB_WRITE)

    def test_blob_host_failure_propagates(self):
        def failing(pairs_payload, work_dir, timeout=120):
            return mw.ImportResult(False, mw.ImportCode.VERIFY, "blob 反解自检有 1 个键值与期望不符")
        with offline(build=failing):
            res = cf.build_plan(cf.CfdSpec(site="test", directions=[22]), COPY_DB)
        self.assertEqual(res.code, mw.ImportCode.VERIFY)


class TestRunArtifactsAndCli(unittest.TestCase):
    def test_dry_run_leaves_plan_sql_and_blob_behind(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            with offline():
                got = cf.run(cf.CfdSpec(site="test", directions=[22, 247]), COPY_DB,
                             apply=False, out_dir=out)
            self.assertTrue(got.ok, got.message)
            self.assertIn("dry-run", got.message)
            work = Path(got.data["out_dir"])
            for name in ("plan.json", "apply.sql", "rollback.sql", "cfd_params.bin"):
                self.assertTrue((work / name).is_file(), name)
            self.assertEqual((work / "cfd_params.bin").read_bytes(), FAKE_BLOB)
            # P1-B：产物目录必须是本次调用独占的 <out>/mup_cfd_import/<pid>-<uuid>，
            # 而不是共享的 <out> 本身 —— 否则并发 apply 会互盖 rollback.sql/cfd_params.bin。
            self.assertEqual(work.parent, out / "mup_cfd_import")
            self.assertNotEqual(work, out)
            self.assertEqual(Path(got.data["work_dir"]), work)
            self.assertEqual(Path(got.data["blob"]), work / "cfd_params.bin")
            self.assertEqual(Path(got.data["rollback"]), work / "rollback.sql")

    def test_default_artifact_dir_is_not_shared_between_runs(self):
        """不带 --out-dir 时两个并发 run 的产物路径也必须不同（P1-B 残留面）。"""
        with tempfile.TemporaryDirectory() as tmp:
            seen = []
            with unittest.mock.patch.object(tempfile, "gettempdir", return_value=str(tmp)):
                for _ in range(2):
                    with offline():
                        got = cf.run(cf.CfdSpec(site="test", directions=[22]), COPY_DB,
                                     apply=False, out_dir=None)
                    self.assertTrue(got.ok, got.message)
                    seen.append(Path(got.data["out_dir"]))
            self.assertEqual(len({str(p) for p in seen}), 2, seen)
            self.assertEqual({p.parent.name for p in seen}, {"mup_cfd_import"})
            self.assertEqual({p.parent.parent for p in seen}, {Path(tmp)})

    def test_cli_refuses_to_drop_job_priority(self):
        rc = cf.main(["--site", "test", "--directions", "22", "--db", COPY_DB,
                      "--job-priority", "low"])
        self.assertEqual(rc, 2)

    def test_cli_parses_full_form_into_plan(self):
        argv = ["--site", "test", "--directions", "0,22,45", "--stability", "-1",
                "--min-h-res", "25", "--min-v-res", "4", "--exp-coef-h", "1.1",
                "--iterations", "25", "--threads", "1", "--convergence-monitoring", "true",
                "--auto-cvg", "false", "--force-all-iteration", "false",
                "--meso-micro-coupling", "None", "--set", "NSParameters_nfirst=10",
                "--db", COPY_DB, "--out-dir", tempfile.gettempdir()]
        with offline() as _ctx:
            with unittest.mock.patch("builtins.print"):
                rc = cf.main(argv)
        self.assertEqual(rc, 0)

    def test_cli_rejects_non_integer_iterations_and_threads(self):
        # --iterations/--threads 是「无类型字符串」（把关 P1-2 同源）：整数门落在
        # CfdSpec.validate()，CLI 不必加 type=int 也能拒，且拒在计划期（不写库）。
        for flag, key in (("--iterations", "DAS_NumberIterations"),
                          ("--threads", "DAS_NumberThreads")):
            argv = ["--site", "test", "--directions", "22", "--db", COPY_DB,
                    "--out-dir", tempfile.gettempdir(), flag, "abc"]
            with offline():
                with unittest.mock.patch("builtins.print") as printer:
                    rc = cf.main(argv)
            self.assertEqual(rc, 2, flag)
            printed = "\n".join(str(call) for call in printer.call_args_list)
            self.assertIn(key, printed)
            self.assertIn("需要是正整数", printed)

class TestBlobHost(unittest.TestCase):
    def test_profile_valued_defaults_survive_the_pipe_column_separator(self):
        # dbo.Parameters 的 kl_coefcd/kl_cmu 值本身就带 '|'：
        # 用 '|' 切列的读取通道会把它截成 '1.30'，所以必须走 hex 通道
        value = "1.30|1.05|1.0|1.0|1.0|1.0|1.0|0.95|0.9|0.85"
        rows = [hex_row("NSParameters_kl_coefcd", value), hex_row("DAS_Stability", "2")]
        with unittest.mock.patch.object(mw, "_query_rows", side_effect=params_rows(rows)) as qr:
            got = cf._default_parameters(COPY_DB)
        self.assertTrue(got.ok, got.message)
        params = got.data["params"]
        self.assertEqual(params["NSParameters_kl_coefcd"], value)
        self.assertEqual(params["DAS_Stability"], "2")
        self.assertIn("CONVERT(varchar(max)", qr.call_args[0][1])
        self.assertIn("DATALENGTH(Value)", qr.call_args[0][1])

    def test_default_row_missing_datalength_column_is_not_guessed(self):
        # 旧的两列读数（没有 DATALENGTH）不能继续被接受：那是 P1-A 静默截断的来源
        rows = [["DAS_Stability", "3200"]]
        with unittest.mock.patch.object(mw, "_query_rows", side_effect=params_rows(rows)):
            got = cf._default_parameters(COPY_DB)
        self.assertFalse(got.ok)
        self.assertEqual(got.code, mw.ImportCode.VERIFY)

    def test_default_108_char_profile_is_read_in_full(self):
        # 生产 NSParameters_kl_cmu 真值 = 108 字符 / 10 段；默认通道只读回 64 字符 / 6 段
        value = ("0.02022549|0.01315743|0.01472236|0.01825944|0.02210621|0.02653888|"
                 "0.0298916|0.03274137|0.03031528|0.01277354")
        self.assertEqual(len(value), 108)
        rows = [hex_row("NSParameters_kl_cmu", value)]
        with unittest.mock.patch.object(mw, "_query_rows", side_effect=params_rows(rows)):
            got = cf._default_parameters(COPY_DB)
        self.assertTrue(got.ok, got.message)
        read_back = got.data["params"]["NSParameters_kl_cmu"]
        self.assertEqual(len(read_back), 108)
        self.assertEqual(len(read_back.split("|")), 10)

    def test_truncated_default_value_fails_closed_instead_of_decoding_partial(self):
        # 读通道若又裁剪（hex 短于 2*DATALENGTH），必须整体失败，不能拿残值拼快照
        value = ("0.02022549|0.01315743|0.01472236|0.01825944|0.02210621|0.02653888|"
                 "0.0298916|0.03274137|0.03031528|0.01277354")
        row = hex_row("NSParameters_kl_cmu", value)
        row[2] = row[2][:128]            # 模拟显示宽裁剪：只剩 64 个字符 / 6 段
        with unittest.mock.patch.object(mw, "_query_rows", side_effect=params_rows([row])):
            got = cf._default_parameters(COPY_DB)
        self.assertFalse(got.ok)
        self.assertEqual(got.code, mw.ImportCode.VERIFY)
        self.assertIn("裁剪", got.message)

    def test_odd_hex_length_is_refused(self):
        row = ["DAS_Odd", "6", "30002"]   # 奇数个 hex 字符 ⇒ 不可能是完整字节序列
        with unittest.mock.patch.object(mw, "_query_rows", side_effect=params_rows([row])):
            got = cf._default_parameters(COPY_DB)
        self.assertEqual(got.code, mw.ImportCode.VERIFY)

    def test_non_hex_cell_is_kept_verbatim_after_length_check(self):
        # 长度对得上但不是 hex（例如库里的值是手写的文本）：保留原样，不静默丢键
        row = ["DAS_Odd", "2", "zzzz"]     # 4 个 hex 字符 = 2*DATALENGTH，长度自洽但不是合法 hex
        with unittest.mock.patch.object(mw, "_query_rows", side_effect=params_rows([row])):
            got = cf._default_parameters(COPY_DB)
        self.assertTrue(got.ok, got.message)
        self.assertEqual(got.data["params"]["DAS_Odd"], "zzzz")

    def test_fresh_blob_roundtrips_as_two_keyvalue_lists(self):
        # 无模板路径：纯 Python 写 NRBF，产物要能反解成 List<KeyValuePair> 且键值与期望一致
        # （以前这里要求 powershell；2026-11-27 起自建路径不再启动宿主）
        pairs = {"template": "",
                 "das_base": [{"k": "DAS_InitialResolution_Horizontal", "v": "25"},
                              {"k": "DAS_NumberIterations", "v": "25"}],
                 "ns_base": [{"k": "NSParameters_nfirst", "v": "10"}],
                 "das_overrides": [{"k": "DAS_Stability", "v": "-1"}],
                 "ns_overrides": []}
        with tempfile.TemporaryDirectory() as tmp:
            got = cf.build_blob(pairs, Path(tmp))
        self.assertTrue(got.ok, got.message)
        kv = got.data["kv"]
        self.assertEqual(kv["SOURCE"], "built-fresh")
        self.assertEqual(kv["ROUNDTRIP_MISMATCH"], "0")
        self.assertIn("System.Collections.Generic.List", kv["RT_PART1_TYPE"])
        self.assertEqual(int(kv["RT_PART1_COUNT"]), 3)
        self.assertEqual(int(kv["RT_PART2_COUNT"]), 1)
        self.assertEqual(int(kv["PART1_COUNT"]), 3)

    def test_fresh_path_spawns_no_subprocess(self):
        # 自建路径的价值就是去掉 PowerShell 冷启动：任何子进程都算回归
        pairs = {"template": "", "das_base": [{"k": "DAS_A", "v": "1"}],
                 "ns_base": [], "das_overrides": [], "ns_overrides": []}
        with tempfile.TemporaryDirectory() as tmp:
            with unittest.mock.patch.object(
                    cf.subprocess, "run",
                    side_effect=AssertionError("自建 blob 不应启动子进程")):
                got = cf.build_blob(pairs, Path(tmp))
        self.assertTrue(got.ok, got.message)
        self.assertEqual(got.data["kv"]["ROUNDTRIP_MISMATCH"], "0")

    @unittest.skipUnless(shutil.which("powershell"), "本机没有 powershell")
    def test_fresh_blob_matches_host_bytes(self):
        # 同一载荷：纯 Python 产物必须与 .NET BinaryFormatter 宿主逐字节相同
        pairs = {"template": "",
                 "das_base": [{"k": "DAS_A", "v": "1"}, {"k": "DAS_中文", "v": "值 空格"},
                              {"k": "DAS_C", "v": ""}],
                 "ns_base": [{"k": "NS_A", "v": "4"}],
                 "das_overrides": [{"k": "DAS_A", "v": "11"}, {"k": "DAS_New", "v": "x"}],
                 "ns_overrides": []}
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            mine = cf.build_blob(pairs, work / "py")
            host = cf._build_blob_host(pairs, work / "ps")
        self.assertTrue(mine.ok, mine.message)
        self.assertTrue(host.ok, host.message)
        self.assertEqual(mine.data["blob"], host.data["blob"])
        self.assertEqual(mine.data["sha"], host.data["sha"])
        for key in ("PART1_COUNT", "PART2_COUNT", "BLOB_LEN", "ROUNDTRIP_MISMATCH"):
            self.assertEqual(mine.data["kv"][key], host.data["kv"][key], key)

    @unittest.skipUnless(shutil.which("powershell"), "本机没有 powershell")
    def test_template_path_reuses_the_same_list_instance(self):
        # 模板路径：不改任何值时应与模板逐字节相同（SAME_AS_TEMPLATE=True）
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            tpl = work / "tpl.bin"
            pairs = {"template": "",
                     "das_base": [{"k": "DAS_NumberIterations", "v": "25"}],
                     "ns_base": [{"k": "NSParameters_nfirst", "v": "10"}],
                     "das_overrides": [], "ns_overrides": []}
            seed = cf.build_blob(pairs, work / "seed")
            self.assertTrue(seed.ok, seed.message)
            tpl.write_bytes(seed.data["blob"])
            got = cf.build_blob({"template": str(tpl), "das_base": [], "ns_base": [],
                                 "das_overrides": [], "ns_overrides": []}, work)
        self.assertTrue(got.ok, got.message)
        kv = got.data["kv"]
        self.assertEqual(kv["SOURCE"], "template")
        self.assertEqual(str(kv["SAME_AS_TEMPLATE"]).lower(), "true")
        self.assertEqual(got.data["sha"], seed.data["sha"])

    @unittest.skipUnless(shutil.which("powershell"), "本机没有 powershell")
    def test_roundtrip_mismatch_is_refused(self):
        # 宿主自检失败时不能返回 ok，否则会把读不回参数的 blob 写进库
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            (work / "artifacts").mkdir()
            (work / "artifacts" / "result.txt").write_text(
                "STATUS=OK\nSOURCE=built-fresh\nROUNDTRIP_MISMATCH=2\nRT_PART1_TYPE="
                "System.Collections.Generic.List`1\n", encoding="utf-8")
            fake = unittest.mock.Mock(returncode=0, stderr=b"", stdout=b"")
            with unittest.mock.patch.object(cf.subprocess, "run", return_value=fake):
                got = cf._build_blob_host({"template": "", "das_base": [], "ns_base": [],
                                           "das_overrides": [], "ns_overrides": []}, work)
        self.assertFalse(got.ok)
        self.assertEqual(got.code, mw.ImportCode.VERIFY)

    @unittest.skipUnless(shutil.which("powershell"), "本机没有 powershell")
    def test_truncated_second_stream_is_refused(self):
        # 类型仍是 List 但条数对不上：第二段流被截断时也不能放行
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            (work / "artifacts").mkdir()
            (work / "artifacts" / "result.txt").write_text(
                "STATUS=OK\nSOURCE=built-fresh\nROUNDTRIP_MISMATCH=0\nRT_PART1_TYPE="
                "System.Collections.Generic.List`1\nPART1_COUNT=40\nRT_PART1_COUNT=40\n"
                "PART2_COUNT=77\nRT_PART2_COUNT=12\n", encoding="utf-8")
            fake = unittest.mock.Mock(returncode=0, stderr=b"", stdout=b"")
            with unittest.mock.patch.object(cf.subprocess, "run", return_value=fake):
                got = cf._build_blob_host({"template": "", "das_base": [], "ns_base": [],
                                           "das_overrides": [], "ns_overrides": []}, work)
        self.assertFalse(got.ok)
        self.assertEqual(got.code, mw.ImportCode.VERIFY)

    @unittest.skipUnless(shutil.which("powershell"), "本机没有 powershell")
    def test_missing_blob_artifact_is_refused(self):
        # result.txt 说 OK 但产物没落盘：不能当作成功
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            (work / "artifacts").mkdir()
            (work / "artifacts" / "result.txt").write_text(
                "STATUS=OK\nSOURCE=built-fresh\nROUNDTRIP_MISMATCH=0\nRT_PART1_TYPE="
                "System.Collections.Generic.List`1\nPART1_COUNT=1\nRT_PART1_COUNT=1\n"
                "PART2_COUNT=0\nRT_PART2_COUNT=0\nBLOB_LEN=8\nBLOB_SHA=ZZ\n",
                encoding="utf-8")
            fake = unittest.mock.Mock(returncode=0, stderr=b"", stdout=b"")
            with unittest.mock.patch.object(cf.subprocess, "run", return_value=fake):
                got = cf._build_blob_host({"template": "", "das_base": [], "ns_base": [],
                                           "das_overrides": [], "ns_overrides": []}, work)
        self.assertFalse(got.ok)
        self.assertEqual(got.code, mw.ImportCode.COMPUTE)


class TestScratchIsolation(unittest.TestCase):
    """P1-B：blob 工作目录每次独占，并发不能互相污染，模板取不回就停。"""

    def test_no_automatic_template_sampling_query(self):
        # 2026-11-26 的内网 120s 超时来自「自动在库里找最长 blob 当模板」；
        # 2026-11-27 起默认自建，连这条读都不该再发（没有点名就返回空）。
        seen = []

        def inner(db, sql, **_kw):
            seen.append(sql)
            return db_rows()(db, sql, **_kw)

        with unittest.mock.patch.object(mw, "_query_rows", side_effect=inner):
            self.assertEqual(cf._explicit_template(COPY_DB, ""), "")
        self.assertEqual(seen, [], "没有点名模板就不该查库")

    def test_template_explicit_id_is_resolved_by_exact_lookup(self):
        with unittest.mock.patch.object(mw, "_query_rows",
                                        side_effect=db_rows()):
            self.assertEqual(cf._explicit_template(COPY_DB, TEMPLATE_ID), TEMPLATE_ID)
            self.assertEqual(cf._explicit_template(COPY_DB, "no-such-id"), "")

    def test_fresh_work_dir_is_unique_per_call(self):
        a = cf._fresh_work_dir(Path("out"))
        b = cf._fresh_work_dir(Path("out"))
        self.assertNotEqual(a, b)
        self.assertEqual(a.parent.name, "mup_cfd_import")
        self.assertEqual(a.parent.parent, Path("out"))

    def test_concurrent_plans_keep_their_own_requested_values(self):
        # 复刻实机污染场景：两个线程同风向同稳定度、不同表单项，各自必须拿到自己的值
        recorded = []
        lock = threading.Lock()

        def record(pairs_payload, work_dir, timeout=120):
            want = {item["k"]: item["v"] for item in pairs_payload["das_overrides"]}
            blob = json.dumps(want, sort_keys=True).encode("utf-8")
            with lock:
                recorded.append((str(work_dir), dict(want)))
            return mw.ImportResult(True, mw.ImportCode.OK, "ok",
                                   data={"blob": blob,
                                         "sha": hashlib.sha256(blob).hexdigest().upper(),
                                         "kv": {"SOURCE": "template", "PART1_COUNT": "40",
                                                "PART2_COUNT": "77", "RT_PART1_COUNT": "40",
                                                "RT_PART2_COUNT": "77", "ROUNDTRIP_MISMATCH": "0",
                                                "RT_PART1_TYPE": "System.Collections.Generic.List`1"}})

        specs = [cf.CfdSpec(site="test", directions=[88], stability=13,
                            overrides={"DAS_InitialResolution_Horizontal": str(h),
                                       "DAS_InitialResolution_Vertical": str(v)})
                 for h, v in ((11, 2), (33, 4))]
        with tempfile.TemporaryDirectory() as tmp:
            with offline(build=record):
                threads = [threading.Thread(target=cf.build_plan, args=(spec, COPY_DB),
                                            kwargs={"out_dir": Path(tmp)}) for spec in specs]
                for th in threads:
                    th.start()
                for th in threads:
                    th.join()
        self.assertEqual(len(recorded), 2)
        self.assertEqual(len({item[0] for item in recorded}), 2, "两个并发调用共用了 blob 工作目录")
        by_value = {item[1]["DAS_InitialResolution_Horizontal"] for item in recorded}
        self.assertEqual(by_value, {"11", "33"}, "有请求的表单项被别人的 pairs 覆盖了")

    def test_scratch_dir_is_removed_after_success(self):
        with tempfile.TemporaryDirectory() as tmp:
            with offline():
                res = cf.build_plan(cf.CfdSpec(site="test", directions=[22]), COPY_DB,
                                    out_dir=Path(tmp))
            self.assertTrue(res.ok, res.message)
            leftover = list((Path(tmp) / "mup_cfd_import").glob("*")) \
                if (Path(tmp) / "mup_cfd_import").exists() else []
            self.assertEqual(leftover, [], "成功路径要清掉本次的独占工作目录")

    def test_template_download_failure_is_not_downgraded_to_built_fresh(self):
        # P1-B/P3-H：点名了模板却取不回来就停，不能静默改用少键的自建快照
        bad = mw.ImportResult(False, mw.ImportCode.COMPUTE, "读取模板 blob 失败: boom")
        with offline():
            with unittest.mock.patch.object(cf, "_download_blob", return_value=bad):
                res = cf.build_plan(cf.CfdSpec(site="test", directions=[22],
                                               template_cfd_id=TEMPLATE_ID), COPY_DB)
        self.assertFalse(res.ok)
        self.assertEqual(res.code, mw.ImportCode.COMPUTE)
        self.assertIn("拒绝退化成 built-fresh", res.message)

    def test_explicit_template_that_does_not_exist_is_refused(self):
        res = plan_for(site="test", directions=[22], template_cfd_id="no-such-cfd")
        self.assertFalse(res.ok)
        self.assertEqual(res.code, mw.ImportCode.INPUT)
        self.assertIn("--template-cfd", res.message)


class TestDuplicateAndCaseGates(unittest.TestCase):
    """P2-D 重复拒 + P2-E 多工况必须显式 --case。"""

    def test_same_direction_and_stability_is_rejected(self):
        res = plan_for(site="test", directions=[22], stability=2, taken_rows=[["22", "2"]])
        self.assertFalse(res.ok)
        self.assertEqual(res.code, mw.ImportCode.CONFLICT)
        self.assertIn("Direction, Stability", res.message)
        self.assertEqual(res.data["clash"], [[22, 2]])

    def test_on_existing_skip_all_clashing_reports_skipped(self):
        """--on-existing skip：唯一风向已占用时沿用，不新建、不报错。"""
        res = plan_for(site="test", directions=[22], stability=2,
                       taken_rows=[["22", "2"]], on_existing="skip")
        self.assertTrue(res.ok, res.message)
        self.assertEqual(res.code, mw.ImportCode.SKIPPED)
        self.assertEqual(res.exit_code(), 0)
        self.assertTrue(res.data["skipped"])
        self.assertNotIn("plan_obj", res.data)

    def test_on_existing_skip_partial_builds_only_missing_directions(self):
        """部分冲突时只补没算过的那几个风向，已占用的沿用。"""
        res = plan_for(site="test", directions=[22, 45], stability=2,
                       taken_rows=[["22", "2"]], on_existing="skip")
        self.assertTrue(res.ok, res.message)
        self.assertEqual(res.data["plan"]["directions"], [45])
        self.assertEqual(res.data["plan"]["row_count"], 1)
        self.assertTrue(any("沿用已有 CFD 风向" in n for n in res.data["plan"]["notes"]),
                        res.data["plan"]["notes"])

    def test_same_direction_other_stability_is_allowed(self):
        # (22,7) 已占用不等于 (22,2) 已占用：不同稳定度是不同计算对象，不能误拒
        res = plan_for(site="test", directions=[22], stability=2, taken_rows=[["22", "7"]])
        self.assertTrue(res.ok, res.message)

    def test_other_direction_is_allowed(self):
        res = plan_for(site="test", directions=[45], stability=2, taken_rows=[["22", "2"]])
        self.assertTrue(res.ok, res.message)

    def test_duplicate_inside_one_batch_collapses_to_one_row(self):
        res = plan_for(site="test", directions=[22, 22, 22], stability=2)
        self.assertTrue(res.ok, res.message)
        self.assertEqual(res.data["plan"]["row_count"], 1)

    def test_multiple_cases_without_case_selector_fails_closed(self):
        rows = [[CASE_ID, "WT Case"], ["11111111-2222-3333-4444-555555555555", "AAlphaSecond"]]
        res = plan_for(site="test", directions=[22], case_rows=rows)
        self.assertFalse(res.ok)
        self.assertEqual(res.code, mw.ImportCode.PRECONDITION)
        self.assertIn("--case", res.message)
        self.assertIn("AAlphaSecond", res.message)

    def test_case_selector_picks_the_named_case(self):
        second = "11111111-2222-3333-4444-555555555555"
        rows = [[CASE_ID, "WT Case"], [second, "AAlphaSecond"]]
        res = plan_for(site="test", case="AAlphaSecond", directions=[22], case_rows=rows)
        self.assertTrue(res.ok, res.message)
        self.assertEqual(res.data["plan"]["case_id"], second)

    def test_unknown_case_selector_is_input_error(self):
        rows = [[CASE_ID, "WT Case"], ["11111111-2222-3333-4444-555555555555", "AAlphaSecond"]]
        res = plan_for(site="test", case="NOT_THERE", directions=[22], case_rows=rows)
        self.assertEqual(res.code, mw.ImportCode.INPUT)

    def test_duplicate_site_selector_asks_for_id(self):
        res = plan_for(site="test", directions=[22],
                       site_rows=[["1", "test", "1.0", "2.0"], ["2", "test", "3.0", "4.0"]])
        self.assertEqual(res.code, mw.ImportCode.INPUT)
        self.assertIn("Sites.Id", res.message)


class TestBuiltFreshGoldenKeys(unittest.TestCase):
    """P3-H：自建快照键集合与金样同为 40+77（2026-11-27 起这是默认路径）。"""

    def test_base_covers_every_golden_key(self):
        captured = {}

        def record(pairs_payload, work_dir, timeout=120):
            captured["pairs"] = pairs_payload
            return blob_default(pairs_payload, work_dir, timeout)
        with offline(build=record):
            res = cf.build_plan(cf.CfdSpec(site="test", directions=[22]), COPY_DB)
        self.assertTrue(res.ok, res.message)
        self.assertEqual([item["k"] for item in captured["pairs"]["das_base"]],
                         list(cf.GOLDEN_DAS_KEYS))
        self.assertEqual([item["k"] for item in captured["pairs"]["ns_base"]],
                         list(cf.GOLDEN_NS_KEYS))
        values = {item["k"]: item["v"] for item in captured["pairs"]["das_base"]}
        for key, value in cf.GOLDEN_SNAPSHOT_CONSTANTS.items():
            self.assertEqual(values[key], value)

    def test_missing_golden_key_without_constant_is_refused(self):
        # 少键快照不能写进库：宁可停下也不写一个键集合不同构的快照
        def short_rows(db, sql, **_kw):
            if "MAX(DATALENGTH(Value))" in sql:
                return [["216"]]
            if "FROM dbo.Parameters" in sql:
                return [hex_row("DAS_Stability", "2")]
            return db_rows()(db, sql, **_kw)
        with offline():
            with unittest.mock.patch.object(mw, "_query_rows", side_effect=short_rows):
                res = cf.build_plan(cf.CfdSpec(site="test", directions=[22]), COPY_DB)
        self.assertFalse(res.ok)
        self.assertEqual(res.code, mw.ImportCode.VERIFY)
        self.assertIn("不同构", res.message)

    def test_built_fresh_notes_name_the_native_creation_path(self):
        with offline():
            res = cf.build_plan(cf.CfdSpec(site="test", directions=[22]), COPY_DB)
        joined = " ".join(res.data["plan"]["notes"])
        self.assertIn("MUP 原生创建路径自建", joined)
        self.assertIn("不读库里既有 CFD 对象", joined)
        self.assertIn("117 个键", joined)      # 逐键对照的结论要摆在 plan 里
        self.assertNotIn("沿用模板快照的值", joined)

    def test_rlat_is_the_site_center_latitude(self):
        """NSParameters_rlat 不是照抄默认值 45，而是站点中心纬度（MUP 自产快照也这么写）。"""
        captured = {}

        def record(pairs_payload, work_dir, timeout=120):
            captured["pairs"] = pairs_payload
            return blob_default(pairs_payload, work_dir, timeout)

        with offline(build=record):
            res = cf.build_plan(cf.CfdSpec(site="test", directions=[22]), COPY_DB)
        self.assertTrue(res.ok, res.message)
        ns = {item["k"]: item["v"] for item in captured["pairs"]["ns_overrides"]}
        self.assertEqual(ns["NSParameters_rlat"], SITE_LAT)
        joined = " ".join(res.data["plan"]["notes"])
        self.assertIn("站点中心纬度", joined)
        # 与实现无关的锚：站点 test 的中心在 EPSG:4531 下反算 ≈ 46.4407244°N，
        # MUP 的 rlat 文本口径（round(6)→float32→9 位）应得 "46.4407234"
        geo = mup_context_db.projected_to_geographic(
            site_import.OFFICIAL_WKT_4531, float(SITE_CENTER_X), float(SITE_CENTER_Y))
        self.assertAlmostEqual(geo[1], 46.440724, places=6)
        self.assertEqual(SITE_LAT, "46.4407234")

    def test_rlat_text_reproduces_the_mup_golden_string(self):
        """钉住 MUP 的 rlat 写法：DEMO 站点中心反算 28.5920533 → 快照里是 28.5920525。

        28.5920525 = float32(round(28.5920532686, 6)) 的 9 位有效数字文本，取自
        MUPLocalDb 里 16 行 MUP 自产快照（`DASVMCfdParameters::get_Rlat` 的口径）。
        """
        self.assertEqual(cf._mup_rlat_text(28.592053268623484), "28.5920525")
        # 夹上下限也是 MUP 的写法：|纬度| 被夹进 [10, 85]
        self.assertEqual(cf._mup_rlat_text(5.0), "10")
        self.assertEqual(cf._mup_rlat_text(-30.1234567), "-30.123457")

    def test_explicit_rlat_override_beats_the_derived_value(self):
        captured = {}

        def record(pairs_payload, work_dir, timeout=120):
            captured["pairs"] = pairs_payload
            return blob_default(pairs_payload, work_dir, timeout)

        with offline(build=record):
            res = cf.build_plan(cf.CfdSpec(site="test", directions=[22],
                                           overrides={"NSParameters_rlat": "28.5"}), COPY_DB)
        self.assertTrue(res.ok, res.message)
        ns = {item["k"]: item["v"] for item in captured["pairs"]["ns_overrides"]}
        self.assertEqual(ns["NSParameters_rlat"], "28.5")

    def test_site_without_projection_keeps_the_default_and_says_so(self):
        rows = [[SITE_ID, "test", SITE_CENTER_X, SITE_CENTER_Y, "NULL"]]
        res = plan_for(site="test", directions=[22], site_rows=rows)
        self.assertTrue(res.ok, res.message)
        joined = " ".join(res.data["plan"]["notes"])
        self.assertIn("站点纬度反算不出来", joined)
        self.assertIn("--set NSParameters_rlat", joined)
        self.assertEqual(res.data["plan"]["expected_pairs"]["NSParameters_rlat"], "45")

    def test_plan_records_the_requested_form_pairs(self):
        res = plan_for(site="test", directions=[22], stability=7,
                       overrides={"DAS_InitialResolution_Horizontal": "33"})
        self.assertEqual(res.data["plan"]["expected_pairs"]["DAS_Stability"], "7")
        self.assertEqual(res.data["plan"]["expected_pairs"]["DAS_InitialResolution_Horizontal"],
                         "33")


class TestMesoMicroCoupling(unittest.TestCase):
    """中微尺度耦合按 MUP 创建路径派生（CreateCfds IL 113–204；默认不写，保持库默认值）。"""

    def test_not_requested_writes_nothing(self):
        res = plan_for(site="test", directions=[22])
        self.assertTrue(res.ok, res.message)
        pairs = res.data["plan"]["expected_pairs"]
        self.assertEqual(pairs["DAS_MesoMicroCouplingMode"], "None")   # 金样常量
        self.assertEqual(pairs["DAS_WRFResolution_MMC"], "0")          # dbo.Parameters 默认
        self.assertFalse(any("中微尺度耦合" in n for n in res.data["plan"]["notes"]))

    def test_default_path_does_not_query_meso_rows(self):
        seen = []
        base = db_rows()

        def inner(db, sql, **_kw):
            seen.append(sql)
            return base(db, sql, **_kw)

        with offline(), unittest.mock.patch.object(mw, "_query_rows", side_effect=inner):
            res = cf.build_plan(cf.CfdSpec(site="test", directions=[22]), COPY_DB)
        self.assertTrue(res.ok, res.message)
        self.assertFalse([s for s in seen if "MesoMicro" in s],
                         "没勾耦合不该查中尺度数据（不制造无谓的库读）")

    def test_in_the_domain_derives_mode_and_wrf_resolution(self):
        res = plan_for(site="test", directions=[22], meso_rows=[meso_row(3000.0, "1|2")],
                       overrides={"DAS_MesoMicroCouplingMode": "InTheDomain"})
        self.assertTrue(res.ok, res.message)
        pairs = res.data["plan"]["expected_pairs"]
        self.assertEqual(pairs["DAS_MesoMicroCouplingMode"], "InTheDomain")
        self.assertEqual(pairs["DAS_WRFResolution_MMC"], "3000")
        self.assertIn("中微尺度耦合已启用", " ".join(res.data["plan"]["notes"]))

    def test_alias_forms_are_normalised(self):
        res = plan_for(site="test", directions=[22], meso_rows=[meso_row(900, "1|2")],
                       overrides={"DAS_MesoMicroCouplingMode": "on"})
        self.assertTrue(res.ok, res.message)
        self.assertEqual(res.data["plan"]["expected_pairs"]["DAS_MesoMicroCouplingMode"],
                         "InTheDomain")

    def test_stability_the_meso_data_cannot_supply_falls_back_to_none(self):
        # 稳定度 2 要求类集合含 1（IL b__2）；只有 0|2 时 MUP 写回 None 且不写分辨率
        res = plan_for(site="test", directions=[22], meso_rows=[meso_row(3000, "0|2")],
                       overrides={"DAS_MesoMicroCouplingMode": "InTheDomain"})
        self.assertTrue(res.ok, res.message)
        pairs = res.data["plan"]["expected_pairs"]
        self.assertEqual(pairs["DAS_MesoMicroCouplingMode"], "None")
        self.assertEqual(pairs["DAS_WRFResolution_MMC"], "0")
        self.assertIn("退回不耦合", " ".join(res.data["plan"]["notes"]))

    def test_in_the_domain_without_site_meso_data_is_refused(self):
        # MUP 在同样情形会 First() 空集合抛异常：这里 fail-closed，不写半吊子的耦合快照
        res = plan_for(site="test", directions=[22], meso_rows=[],
                       overrides={"DAS_MesoMicroCouplingMode": "InTheDomain"})
        self.assertFalse(res.ok)
        self.assertEqual(res.code, mw.ImportCode.INPUT)
        self.assertIn("中尺度数据", res.message)

    def test_unknown_mode_text_is_refused(self):
        res = plan_for(site="test", directions=[22],
                       overrides={"DAS_MesoMicroCouplingMode": "Banana"})
        self.assertFalse(res.ok)
        self.assertEqual(res.code, mw.ImportCode.INPUT)
        self.assertIn("不认识", res.message)

    def test_inlet_boundary_is_written_verbatim_without_derivation(self):
        res = plan_for(site="test", directions=[22], meso_rows=[meso_row(3000, "1|2")],
                       overrides={"DAS_MesoMicroCouplingMode": "InletBoundary"})
        self.assertTrue(res.ok, res.message)
        pairs = res.data["plan"]["expected_pairs"]
        self.assertEqual(pairs["DAS_MesoMicroCouplingMode"], "InletBoundary")
        self.assertEqual(pairs["DAS_WRFResolution_MMC"], "0")
        self.assertIn("CFD 编辑器", " ".join(res.data["plan"]["notes"]))

    def test_explicit_wrf_resolution_beats_the_derived_value(self):
        res = plan_for(site="test", directions=[22], meso_rows=[meso_row(3000, "1|2")],
                       overrides={"DAS_MesoMicroCouplingMode": "InTheDomain",
                                  "DAS_WRFResolution_MMC": "500"})
        self.assertTrue(res.ok, res.message)
        self.assertEqual(res.data["plan"]["expected_pairs"]["DAS_WRFResolution_MMC"], "500")

    def test_site_level_rows_are_used_when_the_case_link_is_absent(self):
        base = db_rows()

        def inner(db, sql, **_kw):
            if "MTDSiteMesoMicroCouplingData" in sql:
                # Case 挂载查不到，退回站点行
                return [] if "Case_EnvironmentDatas" in sql else [meso_row(2500, "1|2")]
            return base(db, sql, **_kw)

        with offline(), unittest.mock.patch.object(mw, "_query_rows", side_effect=inner):
            res = cf.build_plan(cf.CfdSpec(site="test", directions=[22], overrides={
                "DAS_MesoMicroCouplingMode": "InTheDomain"}), COPY_DB)
        self.assertTrue(res.ok, res.message)
        self.assertEqual(res.data["plan"]["expected_pairs"]["DAS_WRFResolution_MMC"], "2500")

    def test_mode_aliases(self):
        for text, want in (("on", "InTheDomain"), ("是", "InTheDomain"), ("1", "InTheDomain"),
                           ("off", "None"), ("否", "None"), ("0", "None"),
                           ("None", "None"), ("", "None")):
            self.assertEqual(cf._normalize_meso_mode(text)[0], want, text)
        self.assertIsNone(cf._normalize_meso_mode("nope")[0])

    def test_stability_classes_parsing(self):
        # 格式 = MTD.Data.Model.PersistableIntCollection：'|' 连接整数，空集合是空串
        self.assertEqual(cf._parse_meso_stability_classes("1|2|3"), [1, 2, 3])
        self.assertEqual(cf._parse_meso_stability_classes(""), [])
        self.assertEqual(cf._parse_meso_stability_classes(None), [])
        self.assertEqual(cf._parse_meso_stability_classes("NULL"), [])
        self.assertIsNone(cf._parse_meso_stability_classes("1|x"))
        self.assertIsNone(cf._parse_meso_stability_classes("1||2"))

    def test_stability_coupling_rule_matches_the_mup_predicate(self):
        # IL：sv<2 看类集合含 2；sv==2 看含 1；sv>2 看含 0（谓词是「无效」）
        self.assertTrue(cf._meso_stability_is_coupled(2, [1, 2]))
        self.assertFalse(cf._meso_stability_is_coupled(2, [0, 2]))
        self.assertTrue(cf._meso_stability_is_coupled(1, [2]))
        self.assertFalse(cf._meso_stability_is_coupled(0, [1]))
        self.assertTrue(cf._meso_stability_is_coupled(3, [0]))
        self.assertFalse(cf._meso_stability_is_coupled(3, [1, 2]))
        self.assertFalse(cf._meso_stability_is_coupled(2, []))

    def test_single_text_matches_the_mup_nine_digit_format(self):
        self.assertEqual(cf._single_text(28.592052459716797), "28.5920525")
        self.assertEqual(cf._single_text(3000.0), "3000")
        self.assertEqual(cf._single_text(2500.0), "2500")


class TestReadbackParsing(unittest.TestCase):
    """库内 blob 直证的读数折成判定：与 SHA 无关的那条断言（P1-B 自检补位）。"""

    ROWS = [{"id": "aaaa1111-2222-3333-4444-555555555555",
             "expected": {"DAS_Stability": "2", "DAS_InitialResolution_Horizontal": "33"}}]

    def kv(self, **over):
        rid = self.ROWS[0]["id"]
        base = {"STATUS": "OK", "META_" + rid: "8682|3189|40|77",
                "BAD_" + rid: "0", "ABSENT_" + rid: "0"}
        base.update(over)
        return base

    def test_matching_pairs_pass(self):
        got = cf._parse_readback_kv(self.kv(), self.ROWS)
        self.assertTrue(got.ok, got.message)

    def test_wrong_value_fails_with_key_name(self):
        rid = self.ROWS[0]["id"]
        got = cf._parse_readback_kv(
            self.kv(**{"BAD_" + rid: "1",
                       "BADKEYS_" + rid: "DAS_InitialResolution_Horizontal!=11"}), self.ROWS)
        self.assertEqual(got.code, mw.ImportCode.VERIFY)
        self.assertIn("DAS_InitialResolution_Horizontal!=11",
                      got.data["readback"][rid]["bad_keys"])

    def test_absent_expected_key_fails(self):
        rid = self.ROWS[0]["id"]
        got = cf._parse_readback_kv(self.kv(**{"ABSENT_" + rid: "1",
                                               "ABSENTKEYS_" + rid: "DAS_Stability"}), self.ROWS)
        self.assertEqual(got.code, mw.ImportCode.VERIFY)

    def test_missing_row_fails(self):
        self.assertEqual(cf._parse_readback_kv({"STATUS": "OK"}, self.ROWS).code,
                         mw.ImportCode.VERIFY)

    def test_non_list_stream_fails(self):
        rid = self.ROWS[0]["id"]
        self.assertEqual(cf._parse_readback_kv(self.kv(**{"NOTLIST1_" + rid: "Object[]"}),
                                               self.ROWS).code, mw.ImportCode.VERIFY)

    def test_empty_streams_fail(self):
        rid = self.ROWS[0]["id"]
        self.assertEqual(cf._parse_readback_kv(self.kv(**{"META_" + rid: "8682|3189|0|0"}),
                                               self.ROWS).code, mw.ImportCode.VERIFY)

    def test_missing_counters_are_not_guessed_as_zero(self):
        kv = self.kv()
        kv.pop("BAD_" + self.ROWS[0]["id"])
        self.assertEqual(cf._parse_readback_kv(kv, self.ROWS).code, mw.ImportCode.VERIFY)


class TestApplyAutoRollback(unittest.TestCase):
    """P2-C：CFD 写后校验失败要自动执行 rollback.sql 并写进负载（综合/元素已有）。"""

    def test_verify_failure_triggers_rollback(self):
        res = plan_for(site="test", directions=[22])
        plan = res.data["plan_obj"]
        failed = mw.ImportResult(False, mw.ImportCode.VERIFY, "写后校验不一致",
                                 data={"checks": {"dir_ae38a3ff": False}})
        calls = []

        def fake_run(db, sql, timeout=120, var_width=None):
            calls.append(sql)
            return (True, "", "")
        with unittest.mock.patch.object(mw, "_run_sql", side_effect=fake_run), \
                unittest.mock.patch.object(cf, "_verify", return_value=failed):
            got = cf.apply_plan(COPY_DB, plan)
        self.assertEqual(got.code, mw.ImportCode.VERIFY)
        self.assertIn("已自动回滚", got.message)
        self.assertTrue(got.data["rollback"]["executed"])
        self.assertTrue(got.data["rollback"]["ok"])
        self.assertEqual(len(calls), 2)
        self.assertIn("DELETE FROM dbo.CFDOutputs", calls[1])
        self.assertIn("DELETE FROM dbo.ComputationObject", calls[1])
        self.assertIn("DELETE FROM dbo.CFD", calls[1])
        # 回滚 FK 顺序：占位行先于父行（CFDOutputs.CFD_Id → CFD.Id）
        self.assertLess(calls[1].index("DELETE FROM dbo.CFDOutputs"),
                        calls[1].index("DELETE FROM dbo.ComputationObject"))

    def test_rollback_failure_is_reported_as_manual_intervention(self):
        res = plan_for(site="test", directions=[22])
        plan = res.data["plan_obj"]
        failed = mw.ImportResult(False, mw.ImportCode.VERIFY, "写后校验不一致", data={})
        with unittest.mock.patch.object(mw, "_run_sql",
                                        side_effect=[(True, "", ""), (False, "", "locked")]), \
                unittest.mock.patch.object(cf, "_verify", return_value=failed):
            got = cf.apply_plan(COPY_DB, plan)
        self.assertEqual(got.code, mw.ImportCode.VERIFY)
        self.assertIn("需人工介入", got.message)
        self.assertFalse(got.data["rollback"]["ok"])
        self.assertEqual(got.data["rollback"]["error"], "locked")

    def test_write_failure_does_not_run_rollback(self):
        # 事务内失败已由 XACT_ABORT 整批回滚，再跑一次 DELETE 只会掩盖真实原因
        res = plan_for(site="test", directions=[22])
        plan = res.data["plan_obj"]
        calls = []

        def fake_run(db, sql, timeout=120, var_width=None):
            calls.append(sql)
            return (False, "", "Msg 2627")
        with unittest.mock.patch.object(mw, "_run_sql", side_effect=fake_run):
            got = cf.apply_plan(COPY_DB, plan)
        self.assertEqual(got.code, mw.ImportCode.DB_WRITE)
        self.assertEqual(len(calls), 1)
        self.assertNotIn("rollback", got.data)

    def test_run_reports_rollback_artifact_and_verify_payload(self):
        res = plan_for(site="test", directions=[22])
        plan = res.data["plan_obj"]
        failed = mw.ImportResult(False, mw.ImportCode.VERIFY, "写后校验失败，已自动回滚",
                                 data={"rollback": {"executed": True, "ok": True}})
        with tempfile.TemporaryDirectory() as tmp:
            with offline():
                with unittest.mock.patch.object(cf, "apply_plan", return_value=failed):
                    got = cf.run(cf.CfdSpec(site="test", directions=[22]), COPY_DB, apply=True,
                                 out_dir=Path(tmp))
            self.assertEqual(got.code, mw.ImportCode.VERIFY)
            work = Path(got.data["out_dir"])
            self.assertEqual(got.data["rollback"], str(work / "rollback.sql"))
            self.assertTrue((work / "rollback.sql").is_file())
            self.assertTrue(got.data["verify"]["rollback"]["executed"])
            del plan

    def test_apply_failure_message_keeps_the_verify_reason(self):
        """回滚负载不能把「为什么校验失败」吃掉：编排要靠这句话分岔。"""
        res = plan_for(site="test", directions=[22])
        plan = res.data["plan_obj"]
        failed = mw.ImportResult(False, mw.ImportCode.VERIFY, "写后校验不一致：blob_sha",
                                 data={"checks": {"blob_sha": False}})
        with unittest.mock.patch.object(mw, "_run_sql", return_value=(True, "", "")), \
                unittest.mock.patch.object(cf, "_verify", return_value=failed):
            got = cf.apply_plan(COPY_DB, plan)
        self.assertIn("blob_sha", got.message)
        self.assertIn("已自动回滚", got.message)
        self.assertEqual(got.data["verify_message"], failed.message)
        self.assertFalse(got.data["checks"]["blob_sha"])


class TestSiteNameResolutionHexFamily(unittest.TestCase):
    """批次B 同族：cfd 的站点按名解析必须走 hex。

    实测（2026-11-06，控制台 CP=936）：样例链 cfd 步 `站点不存在: ExcelP0样例站`；
    同一语句在 CP=65001 下「碰巧」成功——中文名直写 N'...' 经 sqlcmd 的 GBK stdin
    通道会被改写，能不能查到取决于共享控制台代码页，不能作为正确性依据。
    """

    @staticmethod
    def _hex_of(text):
        return "CONVERT(nvarchar(max), 0x%s)" % text.encode("utf-16-le").hex().upper()

    def test_chinese_site_selector_uses_hex_and_no_id_branch(self):
        captured: list[str] = []

        def fake(db, sql):
            captured.append(sql)
            return []

        with unittest.mock.patch.object(mw, "_query_rows", side_effect=fake):
            site, res = cf._site_and_case(COPY_DB, "样例站")
        self.assertIsNone(site)
        sites_sql = next(s for s in captured if "FROM dbo.Sites" in s)
        self.assertIn("Name=" + self._hex_of("样例站"), sites_sql)
        # 非 ASCII 选择器不带 Id 分支（N'中文' 会被改写甚至吞引号炸批次）
        self.assertNotIn(" OR Id=", sites_sql)

    def test_guid_selector_keeps_plain_n_literal_shape(self):
        captured: list[str] = []

        def fake(db, sql):
            captured.append(sql)
            return []

        with unittest.mock.patch.object(mw, "_query_rows", side_effect=fake):
            cf._site_and_case(COPY_DB, SITE_ID)
        sites_sql = next(s for s in captured if "FROM dbo.Sites" in s)
        # ASCII（GUID）选择器：计划形状与批次B 之前逐字节一致
        self.assertIn("Name=N'%s' OR Id=N'%s'" % (SITE_ID, SITE_ID), sites_sql)
        self.assertNotIn("CONVERT(nvarchar", sites_sql)


if __name__ == "__main__":
    unittest.main()
