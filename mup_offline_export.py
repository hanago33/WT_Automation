# encoding: utf-8
"""离线导出：从 MUP Vault 的 ``.wrp`` 直接产出交付文件，不启动 MUP、不点 GUI。

产出五件套（文件名与 MUP 基准命名一致，供下游程序按原路径解析）::

    {name}_WRA{n}_Frequency_Matrix.txt                  风频矩阵（16 方向 x 59 仓）
    {name}_WRA{n}_TurbulenceIntensityTotal_Matrix.txt   湍流矩阵（4 块 x 17 列 x 59 仓）
    {name}_WRA{n}_Production_Matrix.txt                 发电量矩阵（IL 复刻布局）
    {name}_S{n}.xlsx                                    综合总表（平均 + 16 方向）
    {name}_S{n}_IEC.xlsx                                IEC 总结

三份 txt 采用 MUP 原样字节格式：UTF-8 BOM + LF；频率与湍流矩阵已对真实金样逐字节相等。
工作簿的 sheet 名、行列位置、单元格类型与 MUP 导出相同（金样本身无样式，故数据等效即格式等效）。

除五件套外写 ``{name}_offline_manifest.json``：源 ``.wrp`` 与每个产物的 sha256 / 大小 /
门禁结论，便于交付核对与复现。

红线：只读 Vault 与 LocalDB，不写 Vault，不调用 MUP，不触 HASP/licence，不跑 HPC。

服务器库（FTP vault）场景：文件字节不在 SQL Server 里，先用
``mup_result_fetch.py`` 的宿主 fetch 模式把 ``.wrp`` Save 到本地，再对本模块
``--wrp <本地路径>`` 解析；本模块不负责远端下载。

用法::

    python mup_offline_export.py --case <CaseGUID或站点名> --synthesis 2 --out-dir 04-WT输出
    python mup_offline_export.py --wrp <x.wrp> --name "DEMO (1)" --synthesis 2 --out-dir out \
        --context ctx.json
    python mup_result_fetch.py --db MUPDB --wra <WRAAnalysis.Id> --out D:\\out ^
        --wrp-only --parse --name "站点名"
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import tempfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Sequence

import mup_excel_export_p1 as excel
import mup_file_journal
import mup_matrix_expander as expander

__all__ = [
    "OfflineExportError",
    "OfflineExportResult",
    "build_output_names",
    "output_prefix_error",
    "output_roles_for_products",
    "products_for_output_roles",
    "default_products_for_synthesis",
    "is_case_guid",
    "db_reader_case_query",
    "resolve_case_prefix",
    "list_vault_cases",
    "discover_wrm_for_case",
    "run_flow",
    "export_case",
    "main",
    "write_mup_text",
    "sha256_file",
]

MUP_TEXT_ENCODING = "utf-8-sig"  # MUP 写出带 BOM
MANIFEST_SUFFIX = "_offline_manifest.json"
PRODUCTION_KIND = "with_wake"


class OfflineExportError(Exception):
    """离线导出无法安全完成（缺源、格式漂移、目标已存在等）。"""


# --------------------------------------------------------------------------
# 输出命名（与 MUP 基准命名一致）
# --------------------------------------------------------------------------


def build_output_names(name: str, synthesis: int) -> dict[str, str]:
    """返回五件套 + manifest 的文件名，规则与 MUP 导出对照。"""

    token = f"WRA{synthesis}"
    return {
        "frequency": f"{name}_{token}_Frequency_Matrix.txt",
        "turbulence": f"{name}_{token}_TurbulenceIntensityTotal_Matrix.txt",
        "production": f"{name}_{token}_Production_Matrix.txt",
        "synthesis": f"{name}_S{synthesis}.xlsx",
        "iec": f"{name}_S{synthesis}_IEC.xlsx",
        "manifest": f"{name}{MANIFEST_SUFFIX}",
    }


_WINDOWS_INVALID_NAME_CHARS = '<>:"/\\|?*'


def output_prefix_error(name: str) -> str | None:
    """输出文件名前缀的静态校验（Windows 口径）；返回 None = 可用。

    产物名永远是 ``<prefix>_WRA<n>_...`` / ``<prefix>_S<n>.xlsx``：尾部点/空格和
    保留设备名不会落到文件名末尾，真正会在写盘那一刻炸的是路径分隔符、盘符和
    Windows 非法字符。校验放在命名 owner 这里，工作簿校验与执行通道共用同一判据。
    """
    text = str(name or "")
    if not text:
        return "输出文件名前缀为空"
    bad = sorted({ch for ch in text
                  if ch in _WINDOWS_INVALID_NAME_CHARS or ord(ch) < 32})
    if bad:
        return "含 Windows 文件名非法字符 {}（每个产物名都以它为前缀）".format(
            "、".join(repr(ch) for ch in bad))
    if text != text.strip():
        return "首尾有空白（导出文件名会带不可见空格）"
    return None


PRODUCT_ROLES = ("excel", "iec", "frequency", "turbulence", "production")
_PRODUCT_TO_OUTPUT = {
    "excel": "synthesis", "iec": "iec", "frequency": "frequency",
    "turbulence": "turbulence", "production": "production",
}
_OUTPUT_TO_PRODUCT = {output: product for product, output in _PRODUCT_TO_OUTPUT.items()}


def default_products_for_synthesis(synthesis: int | str) -> list[str]:
    """综合号 → 默认导出产物（用户 2026-12-01 口径）。

    综合1（m1，无绘图）: Excel总表 + IEC总结 + 湍流强度矩阵 + 风频矩阵；
    综合2/3（m4/m10）: 只要 Excel总表 + IEC总结；综合4 Mapping 不默认导出。
    """
    try:
        number = int(synthesis)
    except (TypeError, ValueError):
        number = 0
    if number == 1:
        return ["excel", "iec", "turbulence", "frequency"]
    return ["excel", "iec"]


def output_roles_for_products(products: Sequence[str] | None,
                              synthesis: int | str | None = None) -> list[str]:
    """产物角色 → build_output_names 的输出 role 列表（manifest 永远最后）。"""
    chosen = list(products) if products else default_products_for_synthesis(synthesis or 0)
    keys = []
    for product in chosen:
        key = str(product).strip().lower()
        if key not in _PRODUCT_TO_OUTPUT:
            raise OfflineExportError(
                "未知导出产物 {!r}；允许 {}".format(product, ", ".join(PRODUCT_ROLES)))
        keys.append(key)
    # IEC 总结由 Excel 总表同一轮生成（export_case 里 include_iec 嵌在 include_excel
    # 分支下）：只勾 iec 不勾 excel 会让产物集合静默少一件，按调用错误拒绝。
    if "iec" in keys and "excel" not in keys:
        raise OfflineExportError(
            "IEC 总结依赖 Excel 总表：products 必须同时包含 excel")
    seen = []
    for key in keys:
        role = _PRODUCT_TO_OUTPUT[key]
        if role not in seen:
            seen.append(role)
    if not seen:
        raise OfflineExportError("no output products selected")
    return seen


def products_for_output_roles(roles: Sequence[str]) -> list[str]:
    """输出角色（``result.files``/manifest 的键）→ 产物角色（``products`` 列口径）。

    导出时某件产物可能按数据面事实被跳过（例如综合没算 IEC 时的 ``iec``），回执与
    写后探针必须按**实际落盘**的产物核对，不能仍按请求清单要求那件文件。输出角色
    ``manifest`` 不是产物，忽略；顺序固定为 ``PRODUCT_ROLES``，便于对账。
    """
    seen = set()
    for role in roles:
        product = _OUTPUT_TO_PRODUCT.get(str(role).strip().lower())
        if product is not None:
            seen.add(product)
    return [product for product in PRODUCT_ROLES if product in seen]


# --------------------------------------------------------------------------
# 原子写：MUP 文本格式（BOM + LF）
# --------------------------------------------------------------------------


def _encode_mup_text(text: str) -> bytes:
    """MUP 文本载荷编码：UTF-8 BOM + 原样换行（写盘与 journal digest 共用同一份字节）。"""
    return (text.encode("utf-8") if text.startswith("\ufeff")
            else ("\ufeff" + text).encode("utf-8"))


def write_mup_text(path: str | Path, text: str) -> Path:
    """按 MUP 原样格式落盘：UTF-8 BOM、LF 换行、临时文件 + 原子替换。"""

    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = _encode_mup_text(text)
    if b"\r\n" in payload:
        raise OfflineExportError(f"{target}: payload must use LF line endings")
    handle, tmp = tempfile.mkstemp(prefix=".mup_offline_", dir=str(target.parent))
    try:
        with os.fdopen(handle, "wb") as fh:
            fh.write(payload)
        os.replace(tmp, target)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return target


def sha256_file(path: str | Path, chunk: int = 1 << 20) -> str:
    """文件字节流的 SHA-256（公开面：文件面探针等外部消费方按此调用，不依赖私有名）。"""
    digest = hashlib.sha256()
    with Path(path).open("rb") as fh:
        while True:
            block = fh.read(chunk)
            if not block:
                break
            digest.update(block)
    return digest.hexdigest()


# 旧内部名保留为别名：tests/test_mup_offline_export.py 等既有消费方按 _sha256 引用。
_sha256 = sha256_file


def _sweep_partial_export(out_dir: Path, preexisting: set[Path]) -> tuple[list[str], list[str]]:
    """导出中途失败的回删（P3-7）：只删本次新建的文件，既有文件一律不碰。

    「本次新建」= 失败时在场、但写盘前快照（preexisting）里没有的文件。excel 构表
    半途崩可能留下没进 written 清单的残件（如已 save 的综合簿），所以按目录快照对账
    而不是只回删 written。返回 (removed, kept)；kept 非空 = 有残件删不掉（占用/权限），
    调用方必须把它带进错误消息，不得静默。
    """
    removed: list[str] = []
    kept: list[str] = []
    try:
        current = sorted(out_dir.iterdir())
    except OSError:
        return removed, kept
    for path in current:
        if path in preexisting or not path.is_file():
            continue
        try:
            path.unlink()
            removed.append(path.name)
        except OSError:
            kept.append(path.name)
    return removed, kept


# --------------------------------------------------------------------------
# 结果模型
# --------------------------------------------------------------------------


@dataclass
class OfflineExportResult:
    case: str
    synthesis: int
    name: str
    source_wrp: Path
    output_dir: Path
    files: dict[str, Path]
    manifest_path: Path
    gate: dict[str, Any]
    labels: list[str]
    warnings: list[str]
    skipped_products: list[str] = field(default_factory=list)
    surfer_cloudmap: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        payload = {
            "case": self.case,
            "synthesis": self.synthesis,
            "name": self.name,
            "source_wrp": str(self.source_wrp),
            "output_dir": str(self.output_dir),
            "files": {key: str(value) for key, value in self.files.items()},
            "manifest": str(self.manifest_path),
            "gate": self.gate,
            "labels": self.labels,
            "warnings": self.warnings,
            "skipped_products": list(self.skipped_products),
        }
        if self.surfer_cloudmap:
            payload["surfer_cloudmap"] = self.surfer_cloudmap
        return payload


# --------------------------------------------------------------------------
# 主流程
# --------------------------------------------------------------------------


def export_case(
    out_dir: str | Path,
    *,
    case: str | None = None,
    synthesis: int | None = None,
    wrp_path: str | Path | None = None,
    name: str | None = None,
    context: excel.ExportContext | str | Path | None = None,
    sent_at: Any = None,
    labels: Sequence[str] | None = None,
    production_kind: str = PRODUCTION_KIND,
    include_excel: bool = True,
    include_iec: bool = True,
    include_frequency: bool = True,
    include_turbulence: bool = True,
    include_production: bool = True,
    overwrite: bool = False,
    vault: str | Path | None = None,
    file_journal: Any = None,
    journal_root: str | Path | None = None,
    surfer_wrm_path: str | Path | None = None,
    include_surfer: bool = False,
    include_cloudmap: bool = False,
    cloudmap_field: str = "Vmoy",
    cloudmap_project_dir: str | Path | None = None,
    mapping_label: str | None = None,
) -> OfflineExportResult:
    """把一份 ``.wrp`` 导出为 MUP 基准格式的五件套并写 manifest。

    ``file_journal``（P0-4）：可选 FileJournal 实例或路径。给了就**每次写盘前**先记录
    （三份 .txt、两份 .xlsx、manifest 共 6 条），供 Excel 编排器按 journal 撤销本次
    导出；记录失败即抛错、目标文件一个都不写（fail-closed）。
    ``journal_root``：journal 的越界护栏根（缺省 = 本 case 的导出目录 out_dir）。
    """
    # IEC 总结与 Excel 总表由同一轮生成（下面的 include_excel 分支）：只开 iec
    # 不开 excel 会让产物集合静默少一件，或退化成「没有任何产物」的英文错误。
    # 这是调用边界事实，独立于 CLI 的 products 解析，任何 API 调用方都受同一守卫。
    if include_iec and not include_excel:
        raise OfflineExportError(
            "IEC 总结依赖 Excel 总表：include_iec 必须与 include_excel 同时启用"
            "（或 products 同时包含 excel 与 iec）")

    journal = mup_file_journal.as_journal(file_journal)

    if wrp_path is None:
        if case is None:
            raise OfflineExportError("provide either wrp_path or case")
        wrp_path = expander.discover_wrp(case=case, synthesis=synthesis, vault=vault)
    source = Path(wrp_path)
    if not source.is_file():
        raise OfflineExportError(f"{source}: .wrp does not exist")

    if synthesis is None:
        synthesis = _synthesis_from_name(source.name)
    if name is None:
        name = _derive_name(case, source)

    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    names = build_output_names(name, synthesis)
    # 2026-12-01：按综合角色裁剪产物（用户口径：综合1 = Excel总表 + IEC + 湍流 +
    # 风频；综合2/3 = Excel总表 + IEC）。默认全开，保持既有五件套调用方不变。
    wanted = set()
    if include_frequency:
        wanted.add("frequency")
    if include_turbulence:
        wanted.add("turbulence")
    if include_production:
        wanted.add("production")
    if include_excel:
        wanted.add("synthesis")
        if include_iec:
            wanted.add("iec")
    if not wanted:
        raise OfflineExportError("no output products selected")
    if not overwrite:
        # P3-8（2026-11-08 复审）：冲突集必须含 manifest 本身——此前只查五件套，而
        # manifest 最后写、无任何闸门，仅有旧 manifest 的输出目录会被新导出静默覆盖。
        # iec 推迟到读到 WRP 的 IEC 版本后再查（可能整件跳过，旧 IEC 文件就不算冲突）。
        existing = [str(out / names[key])
                    for key in [*sorted(wanted), "manifest"]
                    if key != "iec" and (out / names[key]).exists()]
        if existing:
            raise OfflineExportError(
                "refusing to overwrite existing outputs (pass overwrite=True): "
                + ", ".join(existing[:3])
            )

    wrp = expander.open_wrp(source)
    warnings: list[str] = []
    requested = sorted(wanted)
    skipped: list[str] = []
    if "iec" in wanted:
        # 2026-12-02：综合按 --compute-iec 0 建时 WRP 的 DataSense 10=0，IEC 没有
        # 计算结果；请求 iec 时构表闸门会抛冲突并把整步（含已生成的其他产物）回删。
        # 只跳过这一件、在 warnings 里说清楚，其余产物照常交付。
        # 读不到版本（无风机/无该字段）不当 0：留给构表与既有闸门按原语义判定。
        try:
            iec_norm = excel.wrp_iec_norm(wrp)
        except Exception:  # noqa: BLE001 — 「读不到版本」不得当成 0：留给构表/闸门按原语义判定
            iec_norm = None
        if iec_norm == 0:
            wanted.discard("iec")
            skipped.append("iec")
            warnings.append(
                "请求了 IEC 总结，但该 .wrp 的 DataSense 10（IEC 版本）=0：综合是按 "
                "--compute-iec 0 建的，IEC 没有计算结果。本次已跳过 IEC 工作簿，其余"
                "产物照常导出；要 IEC 总结请把综合改成 --compute-iec 1 重算后再导。")

    targets = {key: out / names[key] for key in wanted}
    if not overwrite and "iec" in wanted and targets["iec"].exists():
        raise OfflineExportError(
            "refusing to overwrite existing outputs (pass overwrite=True): "
            + str(targets["iec"])
        )

    report = expander.verify_artifact(
        source,
        case=case if case and _looks_like_guid(case) else None,
        synthesis=synthesis,
        sent_at=sent_at,
    )
    gate_dict = report.to_dict()
    if not report.identity_ok:
        raise OfflineExportError(
            "identity gate failed: " + "; ".join(
                reason for reason in report.reasons if reason.startswith("identity")
            )
        )
    if not report.format_ok:
        raise OfflineExportError(
            "format gate failed: " + "; ".join(
                reason for reason in report.reasons if reason.startswith("format")
            )
        )
    if report.freshness_checked and not report.freshness_ok:
        raise OfflineExportError(
            "freshness gate failed: " + "; ".join(
                reason for reason in report.reasons if reason.startswith("freshness")
            )
        )

    turbine_labels = list(labels) if labels else wrp.wind_turbine_labels()
    if not turbine_labels:
        raise OfflineExportError(f"{source}: no wind-turbine labels to export")
    # MUP writes blocks in natural label order (W1, W2, ...), not WRP storage order.
    render_labels = list(labels) if labels else None

    if not report.freshness_checked:
        warnings.append("freshness gate not evaluated (no sent_at supplied)")

    written: dict[str, Path] = {}
    journal_root_path = Path(journal_root) if journal_root is not None else out

    def _record(target: Path, payload: bytes) -> None:
        """写盘前记录；journal 写失败直接抛错，调用方因而写不到目标。"""
        if journal is None:
            return
        journal.record_write(target, owner="offline_export", root=journal_root_path,
                             digest=mup_file_journal.sha256_bytes(payload))

    def _write_text(role: str, text: str) -> Path:
        target = targets[role]
        _record(target, _encode_mup_text(text))
        return write_mup_text(target, text)

    # P3-7（2026-11-08 复审）：导出中途失败此前会留下「半套」产物，重跑 overwrite=false
    # 会被同名文件拒、要人工清目录。写盘前先快照输出目录，失败回删的「本次新建」判据
    # =「失败时在场、快照里没有」——只删这批；既有文件（含 overwrite=True 被覆盖的）
    # 一律不碰，被覆盖者的内容已是本次完整产物，删了反而抹掉回退线索。
    try:
        preexisting = set(out.iterdir())
    except OSError:
        preexisting = set()

    try:
        if "frequency" in wanted:
            frequency = wrp.render_gui_text(render_labels)
            written["frequency"] = _write_text("frequency", frequency)

        if "turbulence" in wanted:
            turbulence = wrp.render_turbulence_gui_text(render_labels)
            written["turbulence"] = _write_text("turbulence", turbulence)

        if "production" in wanted:
            production = wrp.render_production_gui_text(render_labels, kind=production_kind)
            written["production"] = _write_text("production", production)

        context_missing: list[str] = []
        if include_excel:
            ctx = _resolve_context(context, synthesis=synthesis, name=name, source=source)
            context_missing = list(getattr(ctx, "missing", []) or [])
            # 先落到同目录暂存夹再按需搬回：既支持只留 Excel 总表（不留 IEC），
            # 也让 journal 能「先记录 digest 再落盘」。
            with tempfile.TemporaryDirectory(prefix=".mup_offline_stage_",
                                             dir=str(out)) as stage:
                paths = excel.export_case(wrp, ctx, stage, f"{name}_S{synthesis}",
                                          include_iec=("iec" in wanted))
                for role in ("synthesis", "iec"):
                    if role not in wanted:
                        continue
                    staged = Path(paths[role])
                    target = out / staged.name
                    if journal is not None:
                        _record(target, staged.read_bytes())
                    os.replace(staged, target)
                    written[role] = target

        surfer_cloudmap_info: dict[str, Any] = {}
        if include_surfer or include_cloudmap or surfer_wrm_path is not None:
            surfer_cloudmap_info = _run_surfer_and_cloudmap_degraded(
                out=out,
                source_wrp=source,
                case=case,
                synthesis=synthesis,
                name=name,
                vault=vault,
                surfer_wrm_path=surfer_wrm_path,
                include_surfer=bool(include_surfer or surfer_wrm_path is not None),
                include_cloudmap=bool(include_cloudmap or surfer_wrm_path is not None),
                cloudmap_field=cloudmap_field,
                cloudmap_project_dir=cloudmap_project_dir,
                mapping_label=mapping_label,
                overwrite=overwrite,
                written=written,
                warnings=warnings,
                record_fn=_record,
            )

        manifest = {
            "generator": "mup_offline_export",
            "manifest_version": 1,
            "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "case": case,
            "synthesis": synthesis,
            "name": name,
            "production_kind": production_kind,
            "products": sorted(wanted),
            # requested/as-shipped 两套清单分开记：products 永远是本次实际交付的
            # 输出角色（既有消费方口径不变）；requested 保留调用方原始请求，
            # skipped 用 products 列口径命名被数据面事实跳过的产物（当前只有 iec）。
            "requested_products": products_for_output_roles(requested),
            "skipped_products": products_for_output_roles(skipped),
            "product_flags": {
                "excel": bool(include_excel),
                "iec": "iec" in wanted,
                "frequency": bool(include_frequency),
                "turbulence": bool(include_turbulence),
                "production": bool(include_production),
            },
            "source": {
                "path": str(source),
                "size": source.stat().st_size,
                "mtime": source.stat().st_mtime,
                "sha256": sha256_file(source),
            },
            "gate": gate_dict,
            "context_missing": context_missing,
            "labels": ([str(item) for item in render_labels] if render_labels else sorted(turbine_labels, key=expander._natural_key)),
            "outputs": [
                {
                    "role": role,
                    "path": str(path),
                    "name": path.name,
                    "size": path.stat().st_size,
                    "sha256": sha256_file(path),
                }
                for role, path in written.items()
            ],
            "warnings": warnings,
        }
        if surfer_cloudmap_info:
            manifest["surfer_cloudmap"] = surfer_cloudmap_info
        manifest_path = out / names["manifest"]
        manifest_text = json.dumps(manifest, ensure_ascii=False, indent=2) + "\n"
        manifest_payload = manifest_text.encode("utf-8")
        _record(manifest_path, manifest_payload)
        # 按 journal 记录的同一份字节落盘（write_text 在 Windows 会做 CRLF 转换，digest 对不上）
        manifest_path.write_bytes(manifest_payload)
        written["manifest"] = manifest_path
    except Exception as exc:  # noqa: BLE001 — 任何中途失败都先回删本次新建的半套产物再上抛
        removed, kept = _sweep_partial_export(out, preexisting)
        note = "已回删本次新建产物：{}".format("、".join(removed)) if removed \
            else "本次没有新建产物可回删"
        if kept:
            note += "；以下文件回删失败、需人工清理：{}".format("、".join(kept))
        raise OfflineExportError(
            "导出中断（{}）；{}；输出目录 {}".format(exc, note, out)) from exc

    return OfflineExportResult(
        case=case or source.name,
        synthesis=synthesis,
        name=name,
        source_wrp=source,
        output_dir=out,
        files=written,
        manifest_path=manifest_path,
        gate=gate_dict,
        labels=turbine_labels,
        warnings=warnings,
        skipped_products=products_for_output_roles(skipped),
        surfer_cloudmap=surfer_cloudmap_info,
    )


def discover_wrm_for_case(
    *,
    case: str | None,
    synthesis: int,
    vault: str | Path | None = None,
    source_wrp: str | Path | None = None,
) -> Path | None:
    """公开包装：按 Case/综合号在 .wrp 同目录或 Vault SYNTHESIS_FILES 发现 .wrm。"""
    if source_wrp is not None:
        wrp_arg = Path(source_wrp)
    elif vault:
        wrp_arg = Path(vault) / "SYNTHESIS_FILES" / "_placeholder.wrp"
    else:
        wrp_arg = Path("_placeholder.wrp")
    return _discover_wrm_for_case(
        source_wrp=wrp_arg,
        case=case,
        synthesis=int(synthesis),
        vault=vault,
    )


def _discover_wrm_for_case(
    *,
    source_wrp: Path,
    case: str | None,
    synthesis: int,
    vault: str | Path | None,
) -> Path | None:
    """尝试在 .wrp 同目录或 Vault SYNTHESIS_FILES 查找对应综合的 .wrm 文件。"""
    import re
    search_dirs: list[Path] = [source_wrp.parent]
    try:
        import mup_vault_export
        v_dir = mup_vault_export.vault_dir(vault, "SYNTHESIS_FILES")
        if v_dir:
            search_dirs.append(Path(v_dir))
    except Exception:
        pass
    case_prefix = str(case or "").strip()
    if not _looks_like_guid(case_prefix):
        m = re.match(r"^([0-9a-fA-F-]{36})_", source_wrp.name)
        if m:
            case_prefix = m.group(1)
    pat = re.compile(
        rf"^{re.escape(case_prefix)}_.*_{int(synthesis)}\.wrm$" if case_prefix
        else rf".*_{int(synthesis)}\.wrm$",
        re.IGNORECASE,
    )
    for d in search_dirs:
        if not d.is_dir():
            continue
        for entry in sorted(d.iterdir()):
            if entry.is_file() and pat.match(entry.name):
                return entry
    return None


def _run_surfer_and_cloudmap_degraded(
    *,
    out: Path,
    source_wrp: Path,
    case: str | None,
    synthesis: int,
    name: str,
    vault: str | Path | None,
    surfer_wrm_path: str | Path | None,
    include_surfer: bool,
    include_cloudmap: bool,
    cloudmap_field: str,
    cloudmap_project_dir: str | Path | None,
    mapping_label: str | None,
    overwrite: bool,
    written: dict[str, Path],
    warnings: list[str],
    record_fn: Callable[[Path, bytes], None],
) -> dict[str, Any]:
    """执行 Surfer .dat 导出与云图 PNG 渲染；任何异常只降级记账，绝不阻断其余交付物。"""
    info: dict[str, Any] = {
        "ok": False,
        "wrm_path": str(surfer_wrm_path) if surfer_wrm_path else "",
        "dat": None,
        "png": None,
        "error": "",
    }
    try:
        wrm_p = Path(surfer_wrm_path) if surfer_wrm_path else _discover_wrm_for_case(
            source_wrp=source_wrp, case=case, synthesis=synthesis, vault=vault,
        )
        if wrm_p is None or not wrm_p.is_file():
            if surfer_wrm_path:
                msg = f"未找到指定的 .wrm 文件（{surfer_wrm_path}），已降级跳过 Surfer .dat 与云图渲染"
            else:
                msg = f"未找到综合 {synthesis} 对应的 .wrm 文件，已降级跳过 Surfer .dat 与云图渲染"
            info["error"] = msg
            warnings.append(msg)
            return info
        info["wrm_path"] = str(wrm_p)

        import mup_surfer_export as surfer
        with tempfile.TemporaryDirectory(prefix=".mup_surfer_stage_", dir=str(out)) as stage:
            dat_res = surfer.export_surfer_dat(
                wrm_p,
                stage,
                site_name=name,
                synthesis=synthesis,
                mapping_label=mapping_label,
                overwrite=True,
            )
            staged_dat = Path(dat_res["dat_path"])
            target_dat = out / staged_dat.name
            if target_dat.exists() and not overwrite:
                raise surfer.SurferExportError(f"目标 Surfer 文件已存在且未允许覆盖: {target_dat}")
            dat_bytes = staged_dat.read_bytes()
            record_fn(target_dat, dat_bytes)
            os.replace(staged_dat, target_dat)

        written["surfer"] = target_dat
        info["dat"] = {
            "ok": True,
            "path": str(target_dat),
            "name": target_dat.name,
            "size": target_dat.stat().st_size,
            "sha256": sha256_file(target_dat),
            "row_count": dat_res["row_count"],
            "columns": dat_res["columns"],
        }

        if include_cloudmap:
            import mup_cloudmap_render as cloudmap
            png_name = f"{target_dat.stem}_{cloudmap_field}.png"
            target_png = out / png_name
            if target_png.exists() and not overwrite:
                raise cloudmap.CloudmapRenderError(f"目标云图 PNG 已存在且未允许覆盖: {target_png}")
            with tempfile.TemporaryDirectory(prefix=".mup_png_stage_", dir=str(out)) as stage:
                staged_png = Path(stage) / png_name
                render_res = cloudmap.render_cloudmap_png(
                    target_dat,
                    staged_png,
                    project_dir=cloudmap_project_dir,
                    wrp_path=source_wrp,
                    field=cloudmap_field,
                    title=f"{name} - {cloudmap_field}",
                )
                png_bytes = staged_png.read_bytes()
                record_fn(target_png, png_bytes)
                os.replace(staged_png, target_png)
            written["cloudmap"] = target_png
            info["png"] = {
                "ok": True,
                "path": str(target_png),
                "name": target_png.name,
                "size": target_png.stat().st_size,
                "sha256": sha256_file(target_png),
                "field": render_res["field"],
                "turbines_count": render_res["turbines_count"],
                "masts_count": render_res["masts_count"],
            }
        info["ok"] = True
        return info
    except Exception as exc:  # noqa: BLE001 — 明确降级，不阻断其它交付物
        info["ok"] = False
        info["error"] = f"{type(exc).__name__}: {exc}"
        warnings.append(f"Surfer/云图产物降级失败（不阻断其它交付物）: {info['error']}")
        return info


# --------------------------------------------------------------------------
# 辅助
# --------------------------------------------------------------------------


def run_flow(flow_path: str | Path, **kwargs: Any) -> OfflineExportResult:
    """Execute the declarative offline step flow (``flow_definition_离线导出计算结果.json``).

    The flow lists one step per delivered artifact; every enabled step must produce
    its ``stepParams.role`` or the run fails closed.
    """

    path = Path(flow_path)
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise OfflineExportError(f"cannot read flow {path}: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise OfflineExportError(f"{path}: invalid JSON ({exc})") from exc
    if not isinstance(payload, dict):
        raise OfflineExportError(f"{path}: flow definition must be an object")
    runtime = payload.get("runtimeConfig") or {}
    if str(runtime.get("mode") or "").strip().lower() != "offline":
        raise OfflineExportError(
            f"{path}: runtimeConfig.mode must be 'offline' for the offline runner"
        )

    steps = [
        step
        for step in payload.get("steps") or []
        if isinstance(step, dict) and step.get("enabled", True)
    ]
    if not steps:
        raise OfflineExportError(f"{path}: flow has no enabled steps")

    roles: list[str] = []
    for step in steps:
        params = step.get("stepParams") or {}
        role = str(params.get("role") or "").strip()
        if role and role != "source":
            roles.append(role)

    result = export_case(**kwargs)
    missing = [role for role in roles if role not in result.files]
    if missing:
        raise OfflineExportError(
            f"{path}: steps did not produce {sorted(set(missing))}"
        )
    return result


def is_case_guid(text: str) -> bool:
    """True when *text* is a 36-character Case GUID (Vault 产物前缀)."""

    return _looks_like_guid(text)


def _looks_like_guid(text: str) -> bool:
    import re

    return bool(re.fullmatch(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}", str(text).strip()))


def _synthesis_from_name(filename: str) -> int:
    import re

    match = re.search(r"_synthesis_(\d+)\.wrp$", filename, flags=re.IGNORECASE)
    if not match:
        raise OfflineExportError(
            f"{filename}: cannot derive synthesis number from the .wrp name; pass synthesis"
        )
    return int(match.group(1))


def list_vault_cases(vault_root: str | Path | None = None) -> list[dict[str, Any]]:
    """列出 Vault 里所有带综合产物的 Case（按最近修改倒序）。

    返回 ``[{case, syntheses, wrp_count, size, latest_mtime, path}]``；
    只读目录，不查库、不碰 MUP。
    """

    import re

    import mup_vault_export

    root = Path(vault_root) if vault_root else Path(mup_vault_export.resolve_vault_root())
    synthesis_dir = root / "SYNTHESIS_FILES"
    cases: dict[str, dict[str, Any]] = {}
    try:
        entries = list(synthesis_dir.iterdir())
    except OSError as exc:
        raise OfflineExportError(f"cannot scan {synthesis_dir}: {exc}") from exc

    for entry in entries:
        match = re.match(
            r"^(?P<case>[0-9a-fA-F-]{36})_synthesis_(?P<n>\d+)\.wrp$",
            entry.name,
            flags=re.IGNORECASE,
        )
        if not match:
            continue
        case = match.group("case").lower()
        try:
            stat = entry.stat()
        except OSError:
            continue
        item = cases.setdefault(
            case,
            {"case": case, "syntheses": [], "wrp_count": 0, "size": 0,
             "latest_mtime": 0.0, "path": str(entry.parent)},
        )
        item["syntheses"].append(int(match.group("n")))
        item["wrp_count"] += 1
        item["size"] += stat.st_size
        item["latest_mtime"] = max(item["latest_mtime"], stat.st_mtime)

    result = sorted(cases.values(), key=lambda item: item["latest_mtime"], reverse=True)
    for item in result:
        item["syntheses"].sort()
    return result


def db_reader_case_query(db: str, reader: Callable[[str, str], list],
                         diagnostics: dict | None = None):
    """用**目标库**的只读通道构造「站点名 → Case 行」查询（与建站同库）。

    为什么需要它（内网 2026-12-02）：全链把站点/Case 写进 ``--db`` 指定的库
    （内网是生产 ``MUPDB``），导出步却用 ``mup_sql`` 的 LocalDB 环境变量解析身份，
    于是「库里明明有、导出说查无此 Case」。身份解析必须与本链的写库同源。

    ``reader(db, sql) -> rows`` 就是编排器已注入的只读查询（``mup_context_db``），
    这里只负责拼 SQL 与把行翻成 ``{"id", "name"}``。返回的查询函数签名与
    ``mup_vault_export.resolve_site_case_id(db_query_fn=...)`` 一致。

    SQL 里的名称字面量走 ``mup_weather_import._sql_text``（非 ASCII 用 UTF-16LE
    hex）：sqlcmd stdin 按控制台代码页解释，直写 ``N'中文'`` 会被改写而永远查不到
    （与站点点位解析同一根因）。查询失败只写 diagnostics 并返回空列表，让身份链
    继续走 Vault 启发式回退——这与 ``_default_db_query_cases`` 的失败语义一致。

    ``diagnostics``（可选，调用方持有）：身份链在 mup_case_identity 分支里不会把
    diagnostics 传进来，失败原因若不落到调用方的字典就会丢；传入后 ``db_error``
    始终写进这个共享字典，调用方能把「连不上库」与「库里确实没有」分开报给用户。
    """
    import mup_weather_import as mw

    label = str(db or "").strip()
    sink = diagnostics if diagnostics is not None else {}

    def _remember(diag, key, value):
        diag[key] = value
        sink[key] = value

    def _query(site_name, case_name=None, diagnostics=None):
        diag = diagnostics if diagnostics is not None else {}
        text = str(site_name or "").strip()
        if not text or any(ord(ch) < 32 or ord(ch) == 127 for ch in text):
            _remember(diag, "db_error",
                      "INVALID_SITE_NAME: name contains control characters")
            return []
        sql = ("SELECT c.Id, c.Name FROM dbo.Cases c "
               "JOIN dbo.Sites s ON c.Parent_Id = s.Id "
               "WHERE s.Name = " + mw._sql_text(text))
        if case_name not in (None, ""):
            sql += " AND c.Name = " + mw._sql_text(str(case_name))
        sql += " ORDER BY c.Name ASC, c.Id ASC;"
        try:
            rows = reader(db, sql)
        except Exception as exc:  # noqa: BLE001 — 失败原因进 diagnostics，不静默零匹配
            _remember(diag, "db_error", "%s: %s" % (type(exc).__name__, exc))
            return []
        cases = []
        for row in rows or []:
            if len(row) < 2:
                continue
            cid = str(row[0] or "").strip()
            if _looks_like_guid(cid):
                cases.append({"id": cid, "name": str(row[1] or "").strip()})
        _remember(diag, "db_cases_found", len(cases))
        if label:
            _remember(diag, "db_target", label)
        return cases

    return _query


def resolve_case_prefix(
    site: str,
    vault_root: str | Path | None = None,
    allow_unique_fallback: bool = False,
    db_query_fn=None,
    case_name: str | None = None,
) -> tuple[str, str]:
    """站点名 → Vault Case GUID，返回 ``(guid, 说明)``；解析不到时 guid 为空。

    工程目录名常带 MUP 复制后缀（``DEMO (1)``），库里只有 ``DEMO``，
    因此按二级回退：原名 → 去掉 ``(n)`` 后缀。

    ``db_query_fn`` 是身份查询通道：不给时沿用 ``mup_vault_export`` 的 LocalDB
    默认实现（离线/单独使用）；全链导出传 ``db_reader_case_query(db, reader)``，
    让身份解析与本链的写库同源（内网 2026-12-02 修复：生产库里有的 Case 被
    LocalDB 查询判成「查无」）。查询失败的诊断由调用方经 ``db_reader_case_query``
    的共享 diagnostics 字典取回并自行补进说明。

    ``allow_unique_fallback=True`` 时才接受"Vault 里只有一个 Case"的兜底；
    默认关闭，避免在只开了一个项目时把别的项目当成目标悄悄导出。
    """

    import re

    import mup_vault_export

    text = str(site or "").strip()
    if not text:
        return "", "empty site name"
    if _looks_like_guid(text):
        return text, "already a CaseGUID"

    for candidate in (text, re.sub(r"\s*[(（]\d+[)）]\s*$", "", text)):
        if not candidate:
            continue
        diagnostics: dict[str, Any] = {}
        try:
            prefix = mup_vault_export.resolve_site_case_id(
                candidate, vault_root, diagnostics=diagnostics,
                db_query_fn=db_query_fn, case_name=case_name,
            )
        except Exception as exc:  # noqa: BLE001 — 解析失败按未命中处理
            prefix = ""
            diagnostics["reason"] = str(exc)
        if prefix and _looks_like_guid(prefix):
            return prefix, f"resolved from {candidate!r}"

    if not allow_unique_fallback:
        if db_query_fn is not None:
            return "", f"no case matched {text!r} in the target database"
        return "", f"no LocalDB case matched {text!r}"

    cases = list_vault_cases(vault_root)
    if len(cases) == 1:
        return cases[0]["case"], f"unique CaseGUID in Vault ({cases[0]['case']})"
    if not cases:
        return "", "no synthesis .wrp in Vault"
    return "", "ambiguous: {} cases in Vault, pick one explicitly".format(len(cases))


def _derive_name(case: str | None, source: Path) -> str:
    """默认输出名前缀：优先用 context/case 的可读名，退回 CaseGUID。"""

    if case:
        text = str(case).strip()
        if not _looks_like_guid(text):
            return text
        return text
    return source.name.split("_synthesis_", 1)[0]


def _resolve_context(
    context: excel.ExportContext | str | Path | None,
    *,
    synthesis: int,
    name: str,
    source: Path,
) -> excel.ExportContext:
    if isinstance(context, excel.ExportContext):
        ctx = context
    else:
        ctx = excel.ExportContext.load(context)
    if ctx.synthesis is None:
        ctx.synthesis = synthesis
    if not ctx.case_name:
        ctx.case_name = name
    return ctx


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Export MUP synthesis results offline in MUP's baseline format.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--case", help="CaseGUID or site label used to discover the .wrp")
    parser.add_argument("--synthesis", type=int, help="synthesis number (e.g. 2)")
    parser.add_argument("--wrp", help="explicit .wrp path (skips discovery)")
    parser.add_argument("--vault", help="vault root override")
    parser.add_argument("--out-dir", help="output directory (required unless --list-cases)")
    parser.add_argument("--name", help="output name prefix (default: case label or CaseGUID)")
    parser.add_argument("--context", help="export context JSON (metadata for the workbooks)")
    parser.add_argument("--sent-at", help="send timestamp for the freshness gate (ISO-8601 or epoch)")
    parser.add_argument("--label", action="append", help="limit export to these labels (repeatable)")
    parser.add_argument(
        "--production-kind",
        default=PRODUCTION_KIND,
        choices=sorted(expander.PRODUCTION_KINDS),
        help="production matrix data origin",
    )
    parser.add_argument("--skip-excel", action="store_true", help="only write the three .txt files")
    parser.add_argument(
        "--products", default=None,
        help="comma-separated product roles to write: excel,iec,frequency,turbulence,"
             "production (default: all five)")
    parser.add_argument("--overwrite", action="store_true", help="allow replacing existing outputs")
    parser.add_argument(
        "--list-cases",
        action="store_true",
        help="list synthesis cases present in the Vault and exit (identity check)",
    )
    parser.add_argument("--json", action="store_true", help="print the result as JSON")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    if args.list_cases:
        try:
            cases = list_vault_cases(args.vault)
        except OfflineExportError as exc:
            print(f"[FAIL] {exc}", file=sys.stderr)
            return 2
        if not cases:
            print("(no synthesis .wrp found in the Vault)")
            return 1
        for index, item in enumerate(cases, start=1):
            stamp = datetime.fromtimestamp(item["latest_mtime"]).strftime("%Y-%m-%d %H:%M")
            print("{}. {}  syntheses={}  wrp={}  size={}  modified={}".format(
                index, item["case"], item["syntheses"], item["wrp_count"],
                item["size"], stamp))
        return 0

    if not args.out_dir:
        parser.error("--out-dir is required unless --list-cases is used")
    if not args.wrp and not args.case:
        parser.error("one of --wrp or --case is required")

    try:
        roles = None
        if args.products is not None:
            products = [part.strip().lower() for part in args.products.split(",")
                        if part.strip()]
            if not products:
                parser.error("--products 不能为空")
            # 与工作簿路径共用同一判据（未知产物 / iec 依赖 excel）；不在 CLI
            # 另维护一份规则，也不再让 iec 在缺 excel 时被静默丢弃。
            try:
                roles = output_roles_for_products(products, args.synthesis)
            except OfflineExportError as exc:
                parser.error("--products 非法：" + str(exc))
            if args.skip_excel and ("synthesis" in roles or "iec" in roles):
                parser.error("--skip-excel 与 --products 中的 excel/iec 冲突")
        include_excel = (not args.skip_excel) and (roles is None or "synthesis" in roles)
        result = export_case(
            args.out_dir,
            case=args.case,
            synthesis=args.synthesis,
            wrp_path=args.wrp,
            name=args.name,
            context=args.context,
            sent_at=args.sent_at,
            labels=args.label,
            production_kind=args.production_kind,
            include_excel=include_excel,
            include_iec=(roles is None or "iec" in roles) and include_excel,
            include_frequency=roles is None or "frequency" in roles,
            include_turbulence=roles is None or "turbulence" in roles,
            include_production=roles is None or "production" in roles,
            overwrite=args.overwrite,
            vault=args.vault,
        )
    except (OfflineExportError, expander.MatrixExpandError, excel.ExportError) as exc:
        print(f"[FAIL] {exc}", file=sys.stderr)
        return 2
    except OSError as exc:
        print(f"[FAIL] {exc}", file=sys.stderr)
        return 2

    if args.json:
        print(json.dumps(result.to_dict(), ensure_ascii=False, indent=2))
        return 0

    print(f"source : {result.source_wrp}")
    print(f"case   : {result.case}  synthesis={result.synthesis}  labels={len(result.labels)}")
    for role, path in result.files.items():
        print(f"  {role:11s} {path.name}  ({path.stat().st_size} bytes)")
    print(f"manifest: {result.manifest_path}")
    for warning in result.warnings:
        print(f"[WARN] {warning}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
