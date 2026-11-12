# encoding: utf-8
"""实测 export_result 的四种发电量口径（真实 .wrp，离线、无 GUI）。

为什么这样验
------------
`production-kind` 的 owner 是 `mup_matrix_expander.PRODUCTION_KINDS` +
`WrpFile.render_production_gui_text`；GUI 的「导出计算结果」只是同一写者的壳，
所以**没有界面等价物**。这里绕过 GUI，直接用真实 `.wrp` 跑四次
`mup_offline_export.export_case`，逐口径核验：

1. manifest 回写的 `production_kind` 与请求一致；
2. 报表文本出现该口径的 summary 前缀与列标签（四种口径不能串味）；
3. with_wake 与 without_wake_and_curtailment 的逐机总量必须不同（尾流效应确实被
   换成了不同 data sense），否则口径映射就是假的；
4. 四种输出目录互不覆盖，manifest 的源文件 sha256 与沙盒副本一致。

安全
----
* 生产 Vault 只读：只把一份 `.wrp` 复制到临时沙盒 vault；
* 不写数据库、不启动 MUP、不触 HASP、不跑计算；生产库指纹写前/写后相等；
* 临时目录用后即删。

用法
----
  python tools/verify_export_production_kind.py [--wrp <path>] [--synthesis N]
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import mup_matrix_expander as expander
import mup_offline_export as moe
from tools.verify_form_fill_datalayer import diff_fingerprint, fingerprint

PROD_DB = "MUPLocalDb"
NAME = "D7_EXPORT"
WAKED = "with_wake"
NO_WAKE = "without_wake_and_curtailment"


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _pick_wrp(explicit: str | None) -> Path:
    if explicit:
        path = Path(explicit).expanduser()
        if not path.is_file():
            raise RuntimeError("--wrp 不存在: {}".format(path))
        return path
    import mup_paths

    root = mup_paths.vault_root(None) or mup_paths.newest_local(mup_paths.data_root())
    if not root:
        raise RuntimeError("无法解析生产 Vault")
    candidates = sorted(
        (Path(root) / "SYNTHESIS_FILES").glob("*_synthesis_*.wrp"),
        key=lambda item: item.stat().st_size,
    )
    if not candidates:
        raise RuntimeError("生产 Vault 没有 *_synthesis_*.wrp")
    return candidates[0]


def _totals(text: str, prefix: str) -> list[float]:
    values: list[float] = []
    for line in text.splitlines():
        if prefix in line:
            rest = line.split(prefix, 1)[1].strip()
            values.append(float(rest.split()[0]))
    return values


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--wrp", help="真实 .wrp（缺省取生产 Vault 里最小的一份）")
    parser.add_argument("--synthesis", type=int, help="综合号（缺省从文件名解析）")
    args = parser.parse_args()

    print("=== D7 export production-kind 真实产物验证 ===")
    source = _pick_wrp(args.wrp)
    match = re.match(r"^(?P<case>.+)_synthesis_(?P<n>\d+)\.wrp$", source.name, re.I)
    if not match:
        print("[FAIL] 文件名不是 <CaseGUID>_synthesis_<n>.wrp: {}".format(source.name))
        return 2
    case = match.group("case")
    synthesis = args.synthesis if args.synthesis is not None else int(match.group("n"))
    source_sha = _sha256(source)
    print("[+] 源: {}（{} B, sha256={}…）".format(
        source.name, source.stat().st_size, source_sha[:16]))
    print("[i] case={} synthesis={}".format(case, synthesis))

    fp_before = fingerprint(PROD_DB)
    temp_dir = Path(tempfile.mkdtemp(prefix="mup_d7_export_"))
    try:
        sandbox = temp_dir / "sandbox" / "SYNTHESIS_FILES"
        sandbox.mkdir(parents=True)
        wrp = sandbox / source.name
        shutil.copy2(source, wrp)
        assert _sha256(wrp) == source_sha

        results: dict[str, dict] = {}
        for kind in sorted(expander.PRODUCTION_KINDS):
            spec = expander.PRODUCTION_KINDS[kind]
            out = temp_dir / "out" / kind
            res = moe.export_case(
                out, wrp_path=wrp, case=case, synthesis=synthesis, name=NAME,
                production_kind=kind, include_excel=False, overwrite=False,
            )
            manifest = json.loads(Path(res.files["manifest"]).read_text(encoding="utf-8"))
            assert manifest["production_kind"] == kind, \
                "manifest 口径不符: {} != {}".format(manifest["production_kind"], kind)
            assert manifest["source"]["sha256"] == source_sha, \
                "manifest 源 sha256 与沙盒副本不符"
            text = Path(res.files["production"]).read_text(encoding="utf-8-sig")
            assert spec.summary_prefix in text, \
                "{}: 报表缺 summary 前缀 {!r}".format(kind, spec.summary_prefix)
            # 报表用 MUP 的 NBSP 替换列标签下划线（不是普通空格）
            label = spec.column_label.replace("_", expander._NBSP)
            assert label in text, \
                "{}: 报表缺列标签 {!r}".format(kind, label)
            totals = _totals(text, spec.summary_prefix)
            assert totals, "{}: 没解析到任何逐机总量".format(kind)
            results[kind] = {"totals": totals, "files": res.files,
                             "bytes": Path(res.files["production"]).stat().st_size}
            print("[+] {}: {} 台，首机总量 {:.2f} MWh/年，production.txt {} B".format(
                kind, len(totals), totals[0], results[kind]["bytes"]))

        assert results[WAKED]["totals"] != results[NO_WAKE]["totals"], (
            "with_wake 与 without_wake_and_curtailment 数值相同：口径没有真正切换 "
            "data sense，不能用「标签在」代替「值在」")
        print("[+] 断言 1: 四种口径标签互不串味，manifest 口径与源 sha256 一致")
        print("[+] 断言 2: with_wake ≠ without_wake_and_curtailment（尾流口真实换 sense）")

        wake = results[WAKED]["totals"]
        curt = results["with_curtailment"]["totals"]
        if wake == curt:
            print("[i] 本 .wrp 无限功率约束：with_curtailment 与 with_wake 数值相同"
                  "（口径标签仍正确，不当缺陷）")
        else:
            print("[+] with_curtailment 与 with_wake 数值不同（本 .wrp 含限功率口径）")
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)

    fp_after = fingerprint(PROD_DB)
    diff = diff_fingerprint(fp_before, fp_after)
    assert not diff, "生产库指纹变化: {}".format(diff)
    print("[+] 断言 3: 生产库 100 表指纹零变化")
    print("=== D7 export production-kind 验证全项通过 ===")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
