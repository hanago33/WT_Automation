# encoding: utf-8
"""综合4（Mapping）后台产物流水线：等待终态 → 取 .wrm → 导出 Surfer .dat → 渲染云图 PNG。

定位
----
项目构建链导出完综合 1–3 后立即成功退出，不等待综合 4 Mapping。本模块作为独立
后台进程（``DETACHED_PROCESS | CREATE_NO_WINDOW``）接力完成综合 4 的交付产物：

    1. 等待综合 4 达到 DB 终态（``mup_compute_wait.run_wait``；给了 ``--wrm-path`` 跳过）；
    2. 取源 ``.wrm``（本地 vault 走 ``mup_offline_export.discover_wrm_for_case``；
       服务器库 FTP vault 走 ``mup_result_fetch.resolve_wra`` + ``fetch_results(wrm_only=True)``）；
    3. 导出 Surfer ``.dat``（``mup_surfer_export.export_surfer_dat``，暂存目录原子替换）；
    4. 渲染云图 ``<dat>_<field>.png``（``mup_cloudmap_render.render_cloudmap_png``）；
    5. 每阶段原子更新 ``receipt.json`` 并追加文本日志（不写口令）。

退出码（CLI）：0 完成（done）；1 失败（failed）；2 参数错误。
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Optional

__all__ = [
    "RECEIPT_SCHEMA",
    "EXIT_OK",
    "EXIT_FAILED",
    "EXIT_CONFIG",
    "DEFAULT_TIMEOUT_MIN",
    "DEFAULT_POLL_SECONDS",
    "MIN_POLL_SECONDS",
    "run_pipeline",
    "spawn",
    "main",
]

RECEIPT_SCHEMA = "mup_s4_surfer_pipeline/1"

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_CONFIG = 2

DEFAULT_TIMEOUT_MIN = 240.0
DEFAULT_POLL_SECONDS = 30.0
MIN_POLL_SECONDS = 5.0
DEFAULT_PNG_WIDTH = 2800
DEFAULT_PNG_HEIGHT = 2160
DEFAULT_PNG_DPI = 300


def _utcnow_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _redact(text: Any) -> str:
    raw = str(text or "")
    try:
        import mup_send_host as msh
        return msh.redact_text(raw)
    except Exception:  # noqa: BLE001
        return raw


def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    body = (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(prefix=".s4_receipt_", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(body)
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _append_stage_log(log_path: Optional[Path], stage: str, message: str) -> None:
    if log_path is None:
        return
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        line = "[{}] [{}] {}\n".format(_utcnow_iso(), stage, _redact(message))
        with open(log_path, "a", encoding="utf-8") as fh:
            fh.write(line)
    except OSError:
        pass


def _cfg_value(cfg: Any, key: str, default: Any = None) -> Any:
    if isinstance(cfg, Mapping):
        return cfg.get(key, default)
    return getattr(cfg, key, default)


def _pick_server_wrm(files: list[dict[str, Any]], synthesis: int) -> Optional[Path]:
    suffix = "_{}.wrm".format(int(synthesis)).lower()
    candidates: list[tuple[float, Path]] = []
    for item in files or []:
        if not isinstance(item, Mapping):
            continue
        local = str(item.get("localPath") or "").strip()
        if not local or not local.lower().endswith(suffix):
            continue
        p = Path(local)
        if p.is_file():
            try:
                mtime = p.stat().st_mtime
            except OSError:
                mtime = 0.0
            candidates.append((mtime, p))
    if not candidates:
        return None
    candidates.sort(key=lambda pair: pair[0], reverse=True)
    return candidates[0][1]


def run_pipeline(cfg: Any = None, **kwargs: Any) -> dict[str, Any]:
    """执行综合 4 后台产物流水线：等待 → 取源 → 导出 .dat → 渲染 PNG，返回 receipt。"""
    merged: dict[str, Any] = {}
    if cfg is not None:
        if isinstance(cfg, Mapping):
            merged.update(cfg)
        else:
            merged.update(vars(cfg))
    merged.update(kwargs)

    db = str(merged.get("db") or "").strip()
    case = str(merged.get("case") or "").strip()
    synthesis_raw = merged.get("synthesis", 4)
    try:
        synthesis = int(4 if synthesis_raw is None else synthesis_raw)
    except (TypeError, ValueError):
        synthesis = 4
    synthesis_id = str(merged.get("synthesis_id") or "").strip()
    name = str(merged.get("name") or "").strip()
    output_dir_raw = str(merged.get("output_dir") or "").strip()
    project_dir_raw = str(merged.get("project_dir") or "").strip()
    vault = str(merged.get("vault") or "").strip() or None
    server_result = bool(merged.get("server_result", False))
    wrm_path_raw = str(merged.get("wrm_path") or "").strip()
    wait_timeout_min = float(merged.get("wait_timeout_min", DEFAULT_TIMEOUT_MIN) or DEFAULT_TIMEOUT_MIN)
    poll_seconds = max(MIN_POLL_SECONDS, float(merged.get("poll_seconds", DEFAULT_POLL_SECONDS) or DEFAULT_POLL_SECONDS))
    cloudmap_field = str(merged.get("cloudmap_field") or "Vmoy").strip() or "Vmoy"
    png_width = int(merged["png_width"]) if merged.get("png_width") is not None else DEFAULT_PNG_WIDTH
    png_height = int(merged["png_height"]) if merged.get("png_height") is not None else DEFAULT_PNG_HEIGHT
    png_dpi = int(merged["png_dpi"]) if merged.get("png_dpi") is not None else DEFAULT_PNG_DPI
    overwrite = bool(merged.get("overwrite", True))
    receipt_raw = str(merged.get("receipt") or "").strip()
    log_raw = str(merged.get("log") or "").strip()

    # 测试可注入替身
    wait_runner: Optional[Callable[..., dict[str, Any]]] = merged.get("wait_runner")
    fetch_runner: Optional[Callable[..., dict[str, Any]]] = merged.get("fetch_runner")
    resolve_wra_fn: Optional[Callable[..., str]] = merged.get("resolve_wra_fn")
    discover_wrm_fn: Optional[Callable[..., Optional[Path]]] = merged.get("discover_wrm_fn")
    query_fn: Optional[Callable[..., Any]] = merged.get("query_fn")
    retry_delay_override = merged.get("retry_delay_seconds")

    receipt_path = Path(receipt_raw) if receipt_raw else None
    log_path = Path(log_raw) if log_raw else None

    started_at = _utcnow_iso()
    warnings: list[str] = []
    receipt: dict[str, Any] = {
        "schema": RECEIPT_SCHEMA,
        "ok": False,
        "status": "waiting" if not wrm_path_raw else "fetching",
        "stage": "waiting" if not wrm_path_raw else "fetching",
        "synthesis": synthesis,
        "synthesisId": synthesis_id,
        "name": name,
        "wrm": "",
        "dat": "",
        "png": "",
        "datBytes": 0,
        "pngBytes": 0,
        "pngWidth": png_width,
        "pngHeight": png_height,
        "pngDpi": png_dpi,
        "startedAt": started_at,
        "finishedAt": "",
        "warnings": warnings,
        "error": "",
    }

    def _save_receipt() -> None:
        if receipt_path is None:
            return
        try:
            _atomic_write_json(receipt_path, receipt)
        except OSError:
            pass

    def _fail(stage: str, err_msg: str) -> dict[str, Any]:
        safe_err = _redact(err_msg)
        receipt["ok"] = False
        receipt["status"] = "failed"
        receipt["stage"] = stage
        receipt["error"] = safe_err
        receipt["finishedAt"] = _utcnow_iso()
        _append_stage_log(log_path, stage, "FAILED: {}".format(safe_err))
        _save_receipt()
        return receipt

    if not output_dir_raw:
        return _fail("fetching", "ValueError: 必须指定 --output-dir")

    out_dir = Path(output_dir_raw)
    try:
        out_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return _fail("fetching", "{}: 无法创建输出目录 {}: {}".format(type(exc).__name__, out_dir, exc))

    project_dir = Path(project_dir_raw) if project_dir_raw else out_dir.parent

    started_mono = time.monotonic()
    timeout_seconds = max(0.0, wait_timeout_min) * 60.0
    deadline_mono = started_mono + timeout_seconds

    resolved_case = case

    # ---- 1. 等待综合终态（未给 --wrm-path 时） ----
    if not wrm_path_raw:
        if not db or not case:
            return _fail("waiting", "ValueError: 未给 --wrm-path 时必须提供 --db 与 --case")
        receipt["status"] = "waiting"
        receipt["stage"] = "waiting"
        _append_stage_log(
            log_path, "waiting",
            "开始等待综合 {} 终态（db={}, case={}, timeout_min={:g}, poll={}s）".format(
                synthesis, db, case, wait_timeout_min, poll_seconds))
        _save_receipt()
        try:
            if wait_runner is None:
                import mup_compute_wait
                frame = mup_compute_wait.run_wait(
                    db=db,
                    kind="synthesis",
                    case_token=case,
                    synthesis=synthesis,
                    timeout_seconds=timeout_seconds,
                    poll_seconds=poll_seconds,
                )
            else:
                frame = wait_runner(
                    db=db,
                    kind="synthesis",
                    case_token=case,
                    synthesis=synthesis,
                    timeout_seconds=timeout_seconds,
                    poll_seconds=poll_seconds,
                )
        except Exception as exc:  # noqa: BLE001
            return _fail("waiting", "{}: {}".format(type(exc).__name__, exc))

        if not isinstance(frame, Mapping) or not frame.get("ok"):
            reason = (frame or {}).get("reason") if isinstance(frame, Mapping) else ""
            status_val = (frame or {}).get("status") if isinstance(frame, Mapping) else ""
            return _fail("waiting", str(reason or status_val or "综合计算等待未通过"))

        if frame.get("caseId"):
            resolved_case = str(frame["caseId"]).strip() or resolved_case
        _append_stage_log(log_path, "waiting", "综合 {} 已到达终态: {}".format(
            synthesis, frame.get("reason") or "completed"))

    # ---- 2. 取源 (.wrm) ----
    receipt["status"] = "fetching"
    receipt["stage"] = "fetching"
    _save_receipt()

    wrm_p: Optional[Path] = None
    if wrm_path_raw:
        candidate = Path(wrm_path_raw)
        if not candidate.is_file() or candidate.suffix.lower() != ".wrm":
            return _fail(
                "fetching",
                "FileNotFoundError: 指定的 .wrm 文件不存在或后缀非 .wrm: {}".format(candidate),
            )
        wrm_p = candidate
        _append_stage_log(log_path, "fetching", "使用显式 --wrm-path: {}".format(wrm_p))
    elif server_result:
        _append_stage_log(log_path, "fetching", "服务器库取源（wrm_only=True）")
        try:
            import mup_result_fetch
            q_fn = query_fn if query_fn is not None else mup_result_fetch._default_query
            res_wra_fn = resolve_wra_fn if resolve_wra_fn is not None else mup_result_fetch.resolve_wra
            wra = res_wra_fn(q_fn, db, resolved_case, synthesis)
            if not wra:
                return _fail(
                    "fetching",
                    "LookupError: 无法解析综合 {} 的 WRAAnalysis.Id（case={}）".format(
                        synthesis, resolved_case),
                )
            fetch_base = receipt_path.parent if receipt_path is not None else out_dir
            fetch_out = fetch_base / "_server_fetch" / "s4"
            if fetch_runner is not None:
                fetch_receipt = fetch_runner(
                    wra, db=db, out_dir=fetch_out, wrm_only=True,
                    overwrite=True, synthesis=synthesis,
                )
            else:
                fetch_receipt = mup_result_fetch.fetch_results(
                    wra, db=db, out_dir=fetch_out, wrm_only=True,
                    overwrite=True, synthesis=synthesis,
                )
        except Exception as exc:  # noqa: BLE001
            return _fail("fetching", "{}: {}".format(type(exc).__name__, exc))

        if not isinstance(fetch_receipt, Mapping) or not fetch_receipt.get("ok"):
            warn_text = "；".join(str(w) for w in ((fetch_receipt or {}).get("warnings") or [])[:3])
            reason = str((fetch_receipt or {}).get("reason") or "")
            return _fail(
                "fetching",
                "服务器结果取源失败：{}".format(warn_text or reason or "未知原因"),
            )
        wrm_p = _pick_server_wrm(list(fetch_receipt.get("files") or []), synthesis)
        if wrm_p is None:
            return _fail(
                "fetching",
                "FileNotFoundError: 服务器取源返回成功，但未找到 *_{}.wrm 文件".format(synthesis),
            )
        _append_stage_log(log_path, "fetching", "服务器取源命中: {}".format(wrm_p))
    else:
        _append_stage_log(log_path, "fetching", "本地 vault 发现 .wrm（vault={}）".format(vault or "默认"))
        try:
            import mup_offline_export
            disc_fn = discover_wrm_fn if discover_wrm_fn is not None else mup_offline_export.discover_wrm_for_case
            wrm_p = disc_fn(case=resolved_case, synthesis=synthesis, vault=vault)
            if wrm_p is None or not Path(wrm_p).is_file():
                remaining = deadline_mono - time.monotonic()
                if remaining > 0:
                    if retry_delay_override is not None:
                        delay = min(float(retry_delay_override), remaining)
                    else:
                        delay = min(min(poll_seconds, 15.0), remaining)
                    if delay > 0:
                        time.sleep(delay)
                    wrm_p = disc_fn(case=resolved_case, synthesis=synthesis, vault=vault)
        except Exception as exc:  # noqa: BLE001
            return _fail("fetching", "{}: {}".format(type(exc).__name__, exc))

        if wrm_p is None or not Path(wrm_p).is_file():
            return _fail(
                "fetching",
                "综合{} 结果文件尚未出现：case={}（vault={}）".format(
                    synthesis, resolved_case, vault or "默认"),
            )
        wrm_p = Path(wrm_p)
        _append_stage_log(log_path, "fetching", "本地 vault 命中: {}".format(wrm_p))

    receipt["wrm"] = str(wrm_p)
    _save_receipt()

    # ---- 3. 导出 Surfer .dat（staged 原子写入） ----
    receipt["status"] = "exporting"
    receipt["stage"] = "exporting"
    _save_receipt()

    try:
        import mup_surfer_export as surfer
        with tempfile.TemporaryDirectory(prefix=".mup_s4_surfer_stage_", dir=str(out_dir)) as stage_dir:
            dat_res = surfer.export_surfer_dat(
                wrm_p,
                stage_dir,
                site_name=name or None,
                synthesis=synthesis,
                overwrite=True,
            )
            staged_dat = Path(dat_res["dat_path"])
            target_dat = out_dir / staged_dat.name
            existed_dat = target_dat.exists()
            if existed_dat and not overwrite:
                raise surfer.SurferExportError(
                    "目标 Surfer 文件已存在且未允许覆盖: {}".format(target_dat))
            os.replace(staged_dat, target_dat)
            if existed_dat:
                warnings.append("已覆盖既有 Surfer 文件: {}".format(target_dat.name))
        dat_bytes = int(target_dat.stat().st_size)
        receipt["dat"] = str(target_dat)
        receipt["datBytes"] = dat_bytes
        _append_stage_log(log_path, "exporting", "已生成 {}（{} bytes）".format(target_dat.name, dat_bytes))
        _save_receipt()
    except Exception as exc:  # noqa: BLE001
        return _fail("exporting", "{}: {}".format(type(exc).__name__, exc))

    # ---- 4. 渲染云图 PNG（staged 原子写入） ----
    receipt["status"] = "rendering"
    receipt["stage"] = "rendering"
    _save_receipt()

    try:
        import mup_cloudmap_render as cloudmap
        png_name = "{}_{}.png".format(target_dat.stem, cloudmap_field)
        target_png = out_dir / png_name
        existed_png = target_png.exists()
        if existed_png and not overwrite:
            raise cloudmap.CloudmapRenderError(
                "目标云图 PNG 已存在且未允许覆盖: {}".format(target_png))
        with tempfile.TemporaryDirectory(prefix=".mup_s4_png_stage_", dir=str(out_dir)) as stage_dir:
            staged_png = Path(stage_dir) / png_name
            render_title = "{} - {}".format(
                name, cloudmap.field_display_name(cloudmap_field)) if name else None
            cloudmap.render_cloudmap_png(
                target_dat,
                staged_png,
                project_dir=project_dir,
                field=cloudmap_field,
                title=render_title,
                width=png_width,
                height=png_height,
                dpi=png_dpi,
                zoned=True,
                show_header=False,
                show_stats=False,
            )
            os.replace(staged_png, target_png)
        if existed_png:
            warnings.append("已覆盖既有云图 PNG: {}".format(target_png.name))
        png_bytes = int(target_png.stat().st_size)
        receipt["png"] = str(target_png)
        receipt["pngBytes"] = png_bytes
        receipt["pngWidth"] = png_width
        receipt["pngHeight"] = png_height
        receipt["pngDpi"] = png_dpi
        _append_stage_log(
            log_path,
            "rendering",
            "已渲染 {}（字段 {} / {}；{}x{} @ {} DPI，{} bytes）".format(
                target_png.name,
                cloudmap.field_display_name(cloudmap_field), cloudmap_field,
                png_width, png_height, png_dpi, png_bytes,
            ),
        )
    except Exception as exc:  # noqa: BLE001
        # .dat 已落盘并记入 receipt，不因渲染失败而删掉 .dat
        return _fail("rendering", "{}: {}".format(type(exc).__name__, exc))

    # ---- 5. 完成 ----
    receipt["ok"] = True
    receipt["status"] = "done"
    receipt["stage"] = "done"
    receipt["finishedAt"] = _utcnow_iso()
    _append_stage_log(log_path, "done", "全部完成: {} / {}".format(target_dat.name, target_png.name))
    _save_receipt()
    return receipt


def spawn(
    *,
    db: Optional[str] = None,
    case: Optional[str] = None,
    synthesis: Optional[int] = 4,
    synthesis_id: Optional[str] = None,
    name: Optional[str] = None,
    output_dir: Optional[str | Path] = None,
    project_dir: Optional[str | Path] = None,
    vault: Optional[str | Path] = None,
    server_result: bool = False,
    wrm_path: Optional[str | Path] = None,
    wait_timeout_min: Optional[float] = None,
    poll_seconds: Optional[float] = None,
    cloudmap_field: Optional[str] = None,
    png_width: Optional[int] = None,
    png_height: Optional[int] = None,
    png_dpi: Optional[int] = None,
    overwrite: Optional[bool] = None,
    receipt: Optional[str | Path] = None,
    log: Optional[str | Path] = None,
    json_output: bool = False,
    popen: Optional[Callable[..., Any]] = None,
    python_executable: Optional[str] = None,
    env_extra: Optional[Mapping[str, str]] = None,
) -> dict[str, Any]:
    """拉起独立后台流水线进程，立即返回记录；拉起失败抛 OSError（不得吞）。"""
    script = str(Path(__file__).resolve())
    cmd: list[str] = [str(python_executable or sys.executable), script]

    def _add_opt(flag: str, value: Any) -> None:
        if value is None:
            return
        text = str(value).strip()
        if not text:
            return
        cmd.extend([flag, text])

    _add_opt("--db", db)
    _add_opt("--case", case)
    if synthesis is not None:
        cmd.extend(["--synthesis", str(int(synthesis))])
    _add_opt("--synthesis-id", synthesis_id)
    _add_opt("--name", name)
    _add_opt("--output-dir", output_dir)
    _add_opt("--project-dir", project_dir)
    _add_opt("--vault", vault)
    if server_result:
        cmd.append("--server-result")
    _add_opt("--wrm-path", wrm_path)
    if wait_timeout_min is not None:
        cmd.extend(["--wait-timeout-min", "{:g}".format(float(wait_timeout_min))])
    if poll_seconds is not None:
        cmd.extend(["--poll-seconds", "{:g}".format(float(poll_seconds))])
    _add_opt("--cloudmap-field", cloudmap_field)
    if png_width is not None:
        cmd.extend(["--png-width", str(int(png_width))])
    if png_height is not None:
        cmd.extend(["--png-height", str(int(png_height))])
    if png_dpi is not None:
        cmd.extend(["--png-dpi", str(int(png_dpi))])
    if overwrite is True:
        cmd.append("--overwrite")
    elif overwrite is False:
        cmd.append("--no-overwrite")
    _add_opt("--receipt", receipt)
    _add_opt("--log", log)
    if json_output:
        cmd.append("--json")

    log_str = str(log).strip() if log else ""
    receipt_str = str(receipt).strip() if receipt else ""
    if receipt_str:
        Path(receipt_str).parent.mkdir(parents=True, exist_ok=True)
    if log_str:
        Path(log_str).parent.mkdir(parents=True, exist_ok=True)

    env = dict(os.environ)
    if env_extra:
        env.update(env_extra)

    flags = 0
    if os.name == "nt":
        flags = (
            getattr(subprocess, "CREATE_NO_WINDOW", 0)
            | getattr(subprocess, "DETACHED_PROCESS", 0)
        )

    popen_fn = popen if popen is not None else subprocess.Popen
    started_at = _utcnow_iso()
    script_dir = str(Path(__file__).resolve().parent)

    if log_str:
        with open(log_str, "ab") as log_handle:
            proc = popen_fn(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=log_handle,
                stderr=subprocess.STDOUT,
                close_fds=True,
                env=env,
                cwd=script_dir,
                creationflags=flags,
            )
    else:
        proc = popen_fn(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.STDOUT,
            close_fds=True,
            env=env,
            cwd=script_dir,
            creationflags=flags,
        )

    return {
        "pid": int(proc.pid),
        "log": log_str,
        "receipt": receipt_str,
        "outputDir": str(output_dir or ""),
        "synthesis": int(synthesis) if synthesis is not None else 4,
        "synthesisId": str(synthesis_id or ""),
        "name": str(name or ""),
        "startedAt": started_at,
    }


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="综合4（Mapping）后台产物流水线：等待终态 → 取 .wrm → 导出 .dat → 渲染 PNG。",
    )
    parser.add_argument("--db", default="", help="目标数据库名（等待综合终态用）")
    parser.add_argument("--case", default="", help="Case GUID 或站点名")
    parser.add_argument("--synthesis", type=int, default=4, help="综合号（默认 4）")
    parser.add_argument("--synthesis-id", default="", help="WRAAnalysis.Id / ComputationObject.Id（可空，仅记账）")
    parser.add_argument("--name", default="", help="站点/工程名（.dat 文件名前缀）")
    parser.add_argument("--output-dir", required=True, help=".dat/.png 落盘目录（交付目录）")
    parser.add_argument("--project-dir", default="", help="点位来源目录（缺省 = output-dir 的父目录）")
    parser.add_argument("--vault", default="", help="副本/本地 vault 根目录（可空）")
    parser.add_argument("--server-result", action="store_true", help="结果字节只在服务器 FTP vault：走 mup_result_fetch")
    parser.add_argument("--wrm-path", default="", help="显式 .wrm 路径（跳过等待与发现）")
    parser.add_argument("--wait-timeout-min", type=float, default=DEFAULT_TIMEOUT_MIN, help="等待综合终态超时（分钟，默认 240）")
    parser.add_argument("--poll-seconds", type=float, default=DEFAULT_POLL_SECONDS, help="轮询间隔秒（默认 30，最小 5）")
    parser.add_argument("--cloudmap-field", default="Vmoy", help="云图渲染字段（默认 Vmoy）")
    parser.add_argument("--png-width", type=int, default=DEFAULT_PNG_WIDTH, help=f"云图 PNG 宽度像素（默认 {DEFAULT_PNG_WIDTH}）")
    parser.add_argument("--png-height", type=int, default=DEFAULT_PNG_HEIGHT, help=f"云图 PNG 高度像素（默认 {DEFAULT_PNG_HEIGHT}）")
    parser.add_argument("--png-dpi", type=int, default=DEFAULT_PNG_DPI, help=f"云图 PNG DPI（默认 {DEFAULT_PNG_DPI}）")
    parser.add_argument("--overwrite", dest="overwrite", action="store_true", default=True, help="覆盖已存在的 .dat/.png（默认 True）")
    parser.add_argument("--no-overwrite", dest="overwrite", action="store_false", help="禁止覆盖已存在的 .dat/.png")
    parser.add_argument("--receipt", required=True, help="receipt.json 路径")
    parser.add_argument("--log", required=True, help="append 文本日志路径")
    parser.add_argument("--json", dest="json_output", action="store_true", help="结束时把 receipt 打印到 stdout")
    return parser


def main(argv: Optional[list[str]] = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    if not str(args.wrm_path or "").strip() and (
        not str(args.db or "").strip() or not str(args.case or "").strip()
    ):
        parser.error("未提供 --wrm-path 时，必须同时提供 --db 与 --case")

    receipt = run_pipeline(args)
    if args.json_output:
        print(json.dumps(receipt, ensure_ascii=False, indent=2), flush=True)
    return EXIT_OK if receipt.get("ok") else EXIT_FAILED


if __name__ == "__main__":
    sys.exit(main())
