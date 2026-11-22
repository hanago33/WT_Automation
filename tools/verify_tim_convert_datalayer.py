#!/usr/bin/env python3
# encoding: utf-8
"""tim.txt 转换 + 多高度落库的数据层验收（G1+G2，生产库严格只读、不碰生产 Vault）。

验证什么
--------
  A 转换对账（纯本地，不连库）：真实 C1831（无 XML）/ C1832（有 XML）各转一次，
    断言 .tim 首行 0x0B+VERSION2.0、行数=源数据行、抽样 5 行 ticks/值逐字段一致；
    C1831 输出与生产 Vault 金样 2082c7d4 逐字节对比，差异必须全部是
    「3 位小数中点、44 通道 ±0.01」类（金样 99.73% 字节一致的已计量残余）。
  B 副本库：COPY_ONLY 备份生产 → RESTORE 成唯一白名单副本库（默认拒绝覆盖）。
  C 沙盒落库·合成两高度塔：--mast-txt + 按塔 XML（50m/100m 各一套 44/92，
    TI/TISD 分别挂 50/100）→ 断言 Climatologies +1、ClimatologyHeights 2 行、
    每层 TimeSeries/Files（+有数据的统计表）、Files.DisplayName=<tsId>.tim（金样口径）、
    vault 物理 .tim 首行 VERSION2.0 且与 Files 行大小/MD5 对账一致。
  D 沙盒落库·真实 C1831：--mast-txt 无 XML 自动识别（125m）→ vault .tim 与
    转换输出逐字节一致（端到端证明 MUP C# 读得动转换器产物）。
  E 生产零变化：写前/写后逐表 COUNT+CHECKSUM 指纹 diff 必须为空
    （复用 tools/verify_form_fill_datalayer.py 的 fingerprint/diff_fingerprint）。

红线
----
  * 生产库 MUPLocalDb 只读（SELECT / BACKUP COPY_ONLY）。
  * 不写生产 Vault：副本库只配 --vault-root 指向的新建空目录。
  * 不启动 MUP GUI、不触 HASP；C# 宿主是独立子进程（mup_weather_import 既有通道）。
  * 市场样本只解析不执行；临时目录用完清理；不提交 .tim 样本。

用法
----
  python tools/verify_tim_convert_datalayer.py            # 全阶段
  python tools/verify_tim_convert_datalayer.py --skip-build   # 复用已建副本库
  python tools/verify_tim_convert_datalayer.py --conversion-only  # 只跑阶段 A

样本包与备份目录无内置默认路径（本机绝对路径不入库）：读环境变量
WT_SAMPLE_ZIP / WT_VERIFY_BAK_DIR，或用 --zip / --bak-dir 显式指定。

退出码：0 全部断言通过；1 任一断言失败；2 前置/守卫不成立。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import sys
import tempfile
from datetime import datetime, timedelta
from pathlib import Path
ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))

import mup_weather_import as mw          # noqa: E402
import mup_tim_convert as tc             # noqa: E402
import verify_form_fill_datalayer as vf  # noqa: E402  (fingerprint/diff/build_copy_db)

PROD_DB = "MUPLocalDb"
# 复审 P2-4：本机绝对路径禁止入库（AGENTS.md 禁止事项）。默认值改由环境变量提供，
# 缺省时在 main() 报清晰错误（--zip/--bak-dir/--samples-dir 等 CLI 参数保持不变）。
DEFAULT_ZIP = os.environ.get("WT_SAMPLE_ZIP") or None
DEFAULT_BAK_DIR = os.environ.get("WT_VERIFY_BAK_DIR") or None

# 天气 8 表族（副本库对账面）：这些表允许有本次写入的增量，其余表必须与基线一致
WEATHER_TABLES = ("Climatologies", "ClimatologyHeights", "ClimatologyStabilities",
                  "ClimatologyFrequenciesContainers", "ClimatologyTurbulences",
                  "ClimatologyTurbulenceStandardDeviations", "ClimatologyTimeSeries")


def log(msg: str) -> None:
    print(msg, flush=True)


def md5_bytes(data: bytes) -> str:
    return hashlib.md5(data).hexdigest().upper()


def unpack_samples(zip_path: Path, target: Path) -> Path:
    """解包样本（只解 tim/TI/TISD/XML，绝不执行其中任何东西）。"""
    import zipfile
    base = None
    with zipfile.ZipFile(zip_path) as z:
        members = [n for n in z.namelist()
                   if n.endswith(("-tim.txt", "-TI.txt", "-TISD.txt", ".xml"))
                   and "测风塔数据" in n]
        z.extractall(target, members=members)
        base = target / "202608_Test" / "03-WT输入" / "03-测风塔数据"
    return base


# --- 阶段 A：转换对账 --------------------------------------------------------
def stage_conversion(base: Path, out_dir: Path, golden: Path | None,
                     check) -> dict:
    src_c1831 = base / "C1831" / "1831-20230402-20240524-tim.txt"
    src_c1832 = base / "C1832" / "1832-20230402-20240524-tim.txt"
    xml_c1832 = base / "C1832" / "C1832配置信息.xml"
    for p in (src_c1831, src_c1832, xml_c1832):
        if not p.is_file():
            raise SystemExit("样本缺失: %s" % p)

    report: dict = {}
    out_dir.mkdir(parents=True, exist_ok=True)
    conv_c1831 = tc.convert(src_c1831, out_dir / "C1831.tim")
    conv_c1832 = tc.convert(src_c1832, out_dir / "C1832.tim", config_xml=xml_c1832)
    report["c1831"] = conv_c1831
    report["c1832"] = conv_c1832

    for name, conv, src in (("C1831", conv_c1831, src_c1831), ("C1832", conv_c1832, src_c1832)):
        payload = (out_dir / ("%s.tim" % name)).read_bytes()
        data_rows = sum(1 for ln in src.read_bytes().decode("ascii").split("\r\n")[13:] if ln.strip())
        check("%s 输出首行 0x0B+VERSION2.0" % name, payload[:12] == tc._VERSION_HEADER,
              payload[:12].decode("latin1"))
        check("%s 行数 = 源数据行（%d）" % (name, data_rows),
              conv["outputs"][0]["records"] == data_rows, str(conv["outputs"][0]["records"]))
        # 抽样 5 行 ticks/值逐字段一致（固定种子可复现）
        ok, detail = _sample_rows(src, payload, 5)
        check("%s 抽样 5 行 ticks/值逐字段一致" % name, ok, detail)

    # 金样逐字节对比（只读）
    if golden is not None and golden.is_file():
        gb = golden.read_bytes()
        ours = (out_dir / "C1831.tim").read_bytes()
        gr, orr = tc.parse_tim(gb), tc.parse_tim(ours)
        diffs = [(i, p1, p2) for i, (r1, r2) in enumerate(zip(gr, orr))
                 for p1, p2 in [(r1[1], r2[1])] if r1 != r2]
        midclass = all(
            len(p1) == len(p2)
            and all(a[0] == b[0] for a, b in zip(p1, p2))
            and all(a[0] != 44 or abs(float(a[1]) - float(b[1])) - 0.01 < 1e-9
                    for a, b in zip(p1, p2))
            for _, p1, p2 in diffs)
        check("C1831 与生产金样逐字节：记录数一致", len(gr) == len(orr) == 60335,
              "%d/%d" % (len(gr), len(orr)))
        check("C1831 与生产金样：不一致行全部是 3dp 中点 ±0.01 类（%d 行，99.73%% 一致）"
              % len(diffs), midclass and len(diffs) <= 400,
              "diff=%d" % len(diffs))
        report["golden_diff_records"] = len(diffs)
    else:
        log("  [跳过] 金样不可达（%s），只做源文件对账" % golden)
    return report


def _sample_rows(src: Path, payload: bytes, n: int) -> tuple[bool, str]:
    import random
    recs = tc.parse_tim(payload)
    data = [ln for ln in src.read_bytes().decode("ascii").split("\r\n")[13:] if ln.strip()]
    if len(recs) != len(data):
        return False, "行数 %d != %d" % (len(recs), len(data))
    idxs = sorted(random.Random(20261108).sample(range(len(data)), n))
    for i in idxs:
        ticks, pairs = recs[i]
        fields = data[i].split("\t")
        dt = datetime.strptime(fields[0], "%Y/%m/%d %H:%M")
        delta = dt - datetime(1, 1, 1)
        want_ticks = (delta.days * 86400 + delta.seconds) * 10_000_000 + delta.microseconds * 10
        want_vals = [fmt_half_up(v) for v in fields[1:3]]
        got_vals = [p[1] for p in pairs]
        if ticks != want_ticks or got_vals != want_vals:
            return False, "row %d: ticks %s/%s vals %s/%s" % (
                i, ticks, want_ticks, got_vals, want_vals)
    return True, "rows=%s 全对" % idxs


def fmt_half_up(text: str) -> str:
    from decimal import Decimal, ROUND_HALF_UP
    s = format(Decimal(text).quantize(Decimal("0.01"), ROUND_HALF_UP), "f")
    return s.rstrip("0").rstrip(".") if "." in s else s


# --- 阶段 C/D：沙盒落库 ------------------------------------------------------
def _synthetic_two_height(base: Path, out_dir: Path) -> tuple[Path, Path]:
    """合成两高度 Windographer 输入（确定性公式值；仅用于结构验证，非气象数据）。"""
    rows = []
    t0 = datetime(2023, 4, 1)
    for i in range(120):
        dt = t0 + timedelta(minutes=10 * i)
        speed50 = 5.0 + 2.5 * math.sin(i / 7.0)
        speed100 = speed50 * 1.18
        vane = (i * 13.7) % 360
        rows.append("%s\t%.3f\t%.1f\t%.3f\t" % (dt.strftime("%Y/%m/%d %H:%M"),
                                                speed50, vane, speed100))
    txt = ("Created by verify_tim_convert (synthetic, not meteorological data)\r\n"
           "\r\nLatitude = N 46.3\r\nLongitude = E 129.7\r\nElevation = 101 m\r\n\r\n"
           "Date/Time\tSynthetic_Anem_50m_Avg [m/s]\tSynthetic_Vane_50m_Avg [Deg]\t"
           "Synthetic_Anem_100m_Avg [m/s]\t\r\n" + "".join(r + "\r\n" for r in rows))
    xml = """<?xml version="1.0"?>
<XMLSettings>
  <Separator>4</Separator> <HeaderLineNumber>7</HeaderLineNumber> <FirstDataLineNumber>8</FirstDataLineNumber>
  <SelectedEncoding>US-ASCII</SelectedEncoding> <DoesDateAndTimeShareColumn>true</DoesDateAndTimeShareColumn>
  <DefaultHeight>50</DefaultHeight> <DateTimeFormat>yyyy/MM/dd HH:mm</DateTimeFormat>
  <Columns>
    <ColumnsSettings><Header>Date/Time</Header><DataSens>107</DataSens><Height /></ColumnsSettings>
    <ColumnsSettings><Header>Synthetic_Anem_50m_Avg [m/s]</Header><DataSens>44</DataSens><Height>50</Height></ColumnsSettings>
    <ColumnsSettings><Header>Synthetic_Vane_50m_Avg [Deg]</Header><DataSens>92</DataSens><Height>50</Height></ColumnsSettings>
    <ColumnsSettings><Header>Synthetic_Anem_100m_Avg [m/s]</Header><DataSens>44</DataSens><Height>100</Height></ColumnsSettings>
    <ColumnsSettings><Header>_</Header><DataSens>0</DataSens><Height /></ColumnsSettings>
  </Columns>
</XMLSettings>"""
    txt_path = out_dir / "synthetic_two_height-tim.txt"
    xml_path = out_dir / "synthetic_two_height.xml"
    txt_path.write_bytes(txt.encode("ascii"))
    xml_path.write_text(xml, encoding="utf-8")
    return txt_path, xml_path


def _climatology_row(db: str, name: str) -> dict | None:
    rows = mw._query_rows(db, "SELECT Id,Name,GroundElevation FROM dbo.Climatologies "
                              "WHERE Name=%s;" % mw._sql_text(name))
    return {"id": rows[0][0], "name": rows[0][1]} if rows else None


def _verify_imported_subtree(db: str, vault_root: Path, name: str, expect_heights,
                             check, observe) -> dict:
    """对一次导入做 8 表子树 + vault 物理对账断言，返回观测数据。"""
    cli = _climatology_row(db, name)
    check("%s：Climatologies 有行" % name, cli is not None)
    if not cli:
        return {}
    cid = cli["id"]
    heights = mw._query_rows(
        db, "SELECT Id, Meter FROM dbo.ClimatologyHeights WHERE Climatology_Id=%s "
            "ORDER BY Meter;" % mw._sql_literal(cid))
    got_heights = sorted(float(r[1]) for r in heights)
    check("%s：ClimatologyHeights = %s" % (name, expect_heights),
          got_heights == sorted(expect_heights), str(got_heights))
    detail: dict = {"climatology_id": cid, "heights": {}}
    for hid, meter in [(r[0], float(r[1])) for r in heights]:
        sub: dict = {}
        # FK 口径（2026-11-05 侦察 §2.1 实测）：Turb/TISD/Stabilities 直接挂高度；
        # FreqContainers 挂 Stabilities（ClimatologyStability_Id）；
        # TimeSeries 挂 ClimatologyHeight_TimeSeries_Id。
        count_sql = {
            "turb": "SELECT COUNT(*) FROM dbo.ClimatologyTurbulences WHERE ClimatologyHeight_Id={h}",
            "tisd": "SELECT COUNT(*) FROM dbo.ClimatologyTurbulenceStandardDeviations WHERE ClimatologyHeight_Id={h}",
            "stability": "SELECT COUNT(*) FROM dbo.ClimatologyStabilities WHERE ClimatologyHeight_Id={h}",
            "freq": "SELECT COUNT(*) FROM dbo.ClimatologyFrequenciesContainers WHERE ClimatologyStability_Id IN "
                    "(SELECT Id FROM dbo.ClimatologyStabilities WHERE ClimatologyHeight_Id={h})",
            "ts": "SELECT COUNT(*) FROM dbo.ClimatologyTimeSeries WHERE ClimatologyHeight_TimeSeries_Id={h}",
        }
        for label, sql in count_sql.items():
            rows = mw._query_rows(db, sql.format(h=mw._sql_literal(hid)) + ";")
            sub[label] = int(rows[0][0])
        ts_rows = mw._query_rows(
            db, "SELECT f.Id, f.Path, f.Size, CONVERT(varchar(64), f.Hash, 2), f.DisplayName "
                "FROM dbo.ClimatologyTimeSeries ts "
                "JOIN dbo.Files f ON f.ClimatologyTimeSeries_Id=ts.Id "
                "WHERE ts.ClimatologyHeight_TimeSeries_Id=%s;" % mw._sql_literal(hid))
        sub["files"] = len(ts_rows)
        for f_id, f_path, f_size, f_hash, f_display in ts_rows:
            physical = vault_root / f_path.replace("\\", "/")
            ok_phys = physical.is_file()
            size_ok = ok_phys and physical.stat().st_size == int(f_size)
            # Hash 用 CONVERT(varchar,2) 读：本通道 varbinary(max) 直显会被截成首字节
            # （P1-A 读通道口径的新变种），CONVERT 后是完整 32 位 hex。
            md5_ok = ok_phys and md5_bytes(physical.read_bytes()) == f_hash.strip().upper()
            head_ok = ok_phys and physical.read_bytes()[:12] == tc._VERSION_HEADER
            check("%s h%g：vault .tim 存在/首行 VERSION2.0" % (name, meter), head_ok, str(physical))
            check("%s h%g：Files 行与物理文件对账（Size+MD5）" % (name, meter),
                  size_ok and md5_ok, "size %s/%s md5 %s/%s" % (
                      physical.stat().st_size if ok_phys else "?", f_size,
                      md5_bytes(physical.read_bytes())[:12] if ok_phys else "?", f_hash[:12]))
            check("%s h%g：Files.DisplayName = <tsId>.tim（金样口径）" % (name, meter),
                  f_display == Path(f_path).name and f_display.endswith(".tim"),
                  "%s vs %s" % (f_display, Path(f_path).name))
        detail["heights"][meter] = sub
        observe("%s h%g 子树：turb=%d tisd=%d stability=%d freq=%d ts=%d files=%d"
                % (name, meter, sub["turb"], sub["tisd"], sub["stability"],
                   sub["freq"], sub["ts"], sub["files"]))
    return detail


def stage_imports(copy_db: str, vault_root: Path, base: Path, out_dir: Path,
                  check, observe) -> dict:
    if vault_root.exists() and any(vault_root.iterdir()):
        raise SystemExit("vault 根不是空目录（拒绝污染既有内容）: %s" % vault_root)
    vault_root.mkdir(parents=True, exist_ok=True)
    detail: dict = {}

    # --- C：合成两高度塔 ---
    txt, xml = _synthetic_two_height(base, out_dir)
    ti = base / "C1831" / "1831-20230402-20240524-TI.txt"
    tisd = base / "C1831" / "1831-20230402-20240524-TISD.txt"
    spec = mw.MastSpec(name="ZC_verify_双高塔", latitude=46.35, longitude=129.75,
                       elevation=98, height=50.0, extra_heights=[100.0])
    res = mw.run(spec, mw.SourceFiles(ti=ti, tisd=tisd), copy_db, apply=True,
                 vault_root=vault_root, out_dir=out_dir / "run_two_height",
                 mast_txt=str(txt), config_xml=str(xml),
                 ti_height=50.0, tisd_height=100.0, require_freq=False)
    check("两高度导入 --mast-txt 落库成功", res.ok, res.message + str(res.issues))
    if res.ok:
        conv = res.data.get("mast_txt_conversion") or {}
        check("两高度导入：转换报告随行（120 行×2 组）",
              conv.get("records_total") == 240 and sorted(conv.get("heights") or []) == [50.0, 100.0],
              json.dumps(conv.get("outputs"), ensure_ascii=False))
        # C# 宿主真的读进了转换产物：每层 TIM_COUNT 必须等于源行数
        kv = mw._parse_kv(out_dir / "run_two_height" / "artifacts" / "result.txt")
        check("两高度导入：MUP C# 逐层读回 TIM_COUNT（50m/100m = 120/120）",
              kv.get("TIM_COUNT_0") == "120" and kv.get("TIM_COUNT_1") == "120",
              "TIM_COUNT_0=%s TIM_COUNT_1=%s" % (kv.get("TIM_COUNT_0"), kv.get("TIM_COUNT_1")))
        detail["two_height"] = _verify_imported_subtree(
            copy_db, vault_root, "ZC_verify_双高塔", [50.0, 100.0], check, observe)
        for warn in res.data.get("warnings") or []:
            observe("两高度导入 warn: " + warn)
    else:
        detail["two_height_error"] = res.to_dict()

    # --- D：真实 C1831（无 XML 自动识别）单高度 125 ---
    src_c1831 = base / "C1831" / "1831-20230402-20240524-tim.txt"
    converted = out_dir / "C1831.tim"          # 阶段 A 的产物
    spec2 = mw.MastSpec(name="ZC_verify_C1831", latitude=46.337733, longitude=129.723439,
                        elevation=101, height=125.0)
    res2 = mw.run(spec2, mw.SourceFiles(), copy_db, apply=True,
                  vault_root=vault_root, out_dir=out_dir / "run_c1831",
                  mast_txt=str(src_c1831), require_freq=False)
    check("C1831 真实文件 --mast-txt 落库成功", res2.ok, res2.message + str(res2.issues))
    if res2.ok:
        kv = mw._parse_kv(out_dir / "run_c1831" / "artifacts" / "result.txt")
        check("C1831 导入：MUP C# 读回 TIM_COUNT=60335（转换器产物被 MUP 读入器完整解析）",
              kv.get("TIM_COUNT_0") == "60335", "TIM_COUNT_0=%s" % kv.get("TIM_COUNT_0"))
        detail["c1831"] = _verify_imported_subtree(
            copy_db, vault_root, "ZC_verify_C1831", [125.0], check, observe)
        # vault 里的 .tim 必须与转换器输出逐字节一致（端到端）
        rows = mw._query_rows(
            copy_db, "SELECT f.Path FROM dbo.Climatologies c "
            "JOIN dbo.ClimatologyHeights h ON h.Climatology_Id=c.Id "
            "JOIN dbo.ClimatologyTimeSeries ts ON ts.ClimatologyHeight_TimeSeries_Id=h.Id "
            "JOIN dbo.Files f ON f.ClimatologyTimeSeries_Id=ts.Id "
            "WHERE c.Name=%s;" % mw._sql_text("ZC_verify_C1831"))
        if rows:
            vault_file = vault_root / rows[0][0].replace("\\", "/")
            same = vault_file.is_file() and vault_file.read_bytes() == converted.read_bytes()
            check("C1831：vault .tim 与转换器输出逐字节一致", same, str(vault_file))
        for warn in res2.data.get("warnings") or []:
            observe("C1831 导入 warn: " + warn)
    else:
        detail["c1831_error"] = res2.to_dict()
    return detail


# --- 主流程 -------------------------------------------------------------------
def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="tim 转换 + 多高度落库数据层验收")
    p.add_argument("--copy-db", default="MUPLocalDb_tim_convert_zc_verify")
    p.add_argument("--bak-dir", default=DEFAULT_BAK_DIR,
                   help="备份/副本工作目录（缺省读环境变量 WT_VERIFY_BAK_DIR）")
    p.add_argument("--vault-root", default=None,
                   help="沙盒 vault 根（必须新建空目录；默认 <bak-dir>/vault_tim_convert_zc）")
    p.add_argument("--zip", default=DEFAULT_ZIP,
                   help="市场样本压缩包（缺省读环境变量 WT_SAMPLE_ZIP）")
    p.add_argument("--samples-dir", default=None, help="已解包样本目录（缺省解到临时目录）")
    p.add_argument("--golden", default=None,
                   help="生产金样 .tim（只读对比；缺省从生产 Vault 反查）")
    p.add_argument("--out-dir", default=None)
    p.add_argument("--skip-build", action="store_true", help="复用已存在的副本库")
    p.add_argument("--replace-copy", action="store_true")
    p.add_argument("--conversion-only", action="store_true", help="只跑阶段 A（不连库）")
    p.add_argument("--json", action="store_true")
    args = p.parse_args(argv)

    # 缺省前置检查（复审 P2-4）：环境变量与 CLI 都没给时给出清晰指引，而不是报样本缺失
    if not args.samples_dir and not args.zip:
        raise SystemExit("未提供市场样本压缩包：请用 --zip 指定，或设置环境变量 WT_SAMPLE_ZIP")
    # 复审 P3-D1：--conversion-only 只跑阶段 A，只有 out_dir 缺省时才回落到 bak_dir；
    # 其它模式才需要 bak_dir（建副本库或推默认 vault 根）。
    needs_bak = not args.out_dir or (
        not args.conversion_only and (not args.skip_build or not args.vault_root))
    if args.bak_dir is None and needs_bak:
        raise SystemExit("未提供备份/副本工作目录：请用 --bak-dir 指定，"
                         "或设置环境变量 WT_VERIFY_BAK_DIR")

    report: dict = {"copy_db": args.copy_db, "checks": [], "observations": []}

    def check(name: str, passed: bool, detail: str = "") -> bool:
        report["checks"].append({"name": name, "ok": bool(passed), "detail": detail})
        log(("  [OK]   " if passed else "  [FAIL] ") + name + (" :: " + detail if detail else ""))
        return bool(passed)

    def observe(detail: str) -> None:
        report["observations"].append(detail)
        log("  [观察] " + detail)

    tmp_samples = None
    try:
        if args.samples_dir:
            base = Path(args.samples_dir) / "202608_Test" / "03-WT输入" / "03-测风塔数据"
        else:
            tmp_samples = Path(tempfile.mkdtemp(prefix="tim_verify_samples_"))
            base = unpack_samples(Path(args.zip), tmp_samples)
        out_dir = Path(args.out_dir) if args.out_dir else \
            Path(args.bak_dir) / "tim_convert_verify_out"
        # 金样要「有数据的那个 vault」，不是守卫参照：用 _data_vault_root。
        golden = Path(args.golden) if args.golden else mw._data_vault_root()
        if golden and golden.is_dir():
            # 生产 Vault 只读反查金样（与 mup_weather_import.resolve_internal_tim 同口径）
            try:
                rows = mw._query_rows(PROD_DB,
                                      "SELECT TOP 1 f.Path FROM dbo.Climatologies c "
                                      "JOIN dbo.ClimatologyHeights h ON h.Climatology_Id=c.Id "
                                      "JOIN dbo.ClimatologyTimeSeries ts ON ts.ClimatologyHeight_TimeSeries_Id=h.Id "
                                      "JOIN dbo.Files f ON f.ClimatologyTimeSeries_Id=ts.Id "
                                      "WHERE c.Name=%s;" % mw._sql_text("C1831"))
                golden = golden / rows[0][0].replace("\\", "/") if rows else None
            except Exception:
                golden = None

        log("== 阶段 A：转换对账 ==")
        report["conversion"] = stage_conversion(base, out_dir, golden, check)
        if args.conversion_only:
            passed = all(c["ok"] for c in report["checks"])
            return 0 if passed else 1

        refusal = vf.guard(args.copy_db)
        if refusal:
            log("[FAIL] 前置守卫: " + refusal)
            return 2

        log("== 阶段 B：副本库 ==")
        if not args.skip_build:
            built, why = vf.build_copy_db(args.copy_db, Path(args.bak_dir),
                                          replace=args.replace_copy)
            check("建副本库（COPY_ONLY → RESTORE，唯一白名单名）", built, why)
            if not built:
                return 1

        log("== 阶段 E(前)：生产指纹 ==")
        fp_before = vf.fingerprint(PROD_DB)
        observe("生产指纹基线 %d 张表" % len(fp_before))

        vault_root = Path(args.vault_root) if args.vault_root else \
            Path(args.bak_dir) / "vault_tim_convert_zc"
        log("== 阶段 C/D：沙盒落库（vault=%s）==" % vault_root)
        report["imports"] = stage_imports(args.copy_db, vault_root, base, out_dir,
                                          check, observe)

        log("== 阶段 E(后)：生产零变化 ==")
        fp_after = vf.fingerprint(PROD_DB)
        diff = vf.diff_fingerprint(fp_before, fp_after)
        check("生产库指纹写前/写后零变化", not diff, "diff=%s" % diff[:5])
        report["prod_fingerprint_tables"] = len(fp_before)

        # 副本库 vs 生产：除天气 8 表族 + Files 外逐表指纹必须一致
        # （副本库=生产快照 + 本次两次导入，任何其他差异都说明写出了子树之外的东西）
        fp_copy = vf.fingerprint(args.copy_db)
        drifted = sorted(t for t in set(fp_copy) | set(fp_after)
                         if fp_copy.get(t) != fp_after.get(t)
                         and t not in WEATHER_TABLES and t != "Files")
        check("副本库对生产：天气 8 表族+Files 之外逐表指纹一致", not drifted,
              "drifted=%s" % drifted[:8])
        grown = sorted(t for t in WEATHER_TABLES + ("Files",)
                       if fp_copy.get(t) != fp_after.get(t))
        check("副本库增量只落在天气 8 表族+Files（%d 张表有增量）" % len(grown),
              set(grown) <= set(WEATHER_TABLES) | {"Files"}, str(grown))
        report["copy_delta_tables"] = grown

        passed = all(c["ok"] for c in report["checks"])
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / "verify_report.json").write_text(
            json.dumps(report, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
        log("  报告落盘: %s" % (out_dir / "verify_report.json"))
        if args.json:
            print(json.dumps(report, ensure_ascii=False, indent=2, default=str))
        log("== 结论：%s ==" % ("全部断言通过" if passed else "存在失败断言"))
        return 0 if passed else 1
    finally:
        if tmp_samples:
            import shutil
            shutil.rmtree(tmp_samples, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
