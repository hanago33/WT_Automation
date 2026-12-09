# encoding: utf-8
"""WT Automation 商业级批量资料管理与单步发算工作台（PySide6）。

提供两大核心入口：
1. `BatchToolsWorkbenchQt`（4 页签商业工作台）：
   - 地理信息批量入库（地形 DEM / 粗糙度 GeoTIFF）
   - 风机机型批量入库（`.wtg`）
   - 气象数据批量入库（支持独立 `.tim` 多选/扫描，也支持一键读取项目目录测风塔）
   - 离线批量导出（支持从 Vault/库扫描可用综合清单并多选导出）
2. `SendComputeDialogQt`（单步发算工作台）：
   - 补齐「分步执行」中 `send-cfd` / `send-synthesis` 的数据层发算能力，
     复用 `mup_send_host.cfd_preflight` / `wra_preflight` / `run_send_batch`。

安全与风格约束：
- 严格沿用 `wt_theme_qt` Slate 浅色现代设计语言，不引入除 PySide6 外的新依赖；
- 所有写入均遵守「默认副本库、主库须勾选允许并逐字输入库名确认」红线；
- 批量执行均在后台线程跑，通过队列 + QTimer 刷新表格状态与进度条，不阻塞 UI。
"""
from __future__ import annotations

import os
import queue
import threading
from pathlib import Path
from typing import Any, Callable, Optional

from mup_weather_files import weather_file_kind
import wt_theme_qt as _qt_theme

try:
    from PySide6.QtCore import Qt, QTimer
    from PySide6.QtGui import QColor, QFont, QKeySequence, QShortcut
    from PySide6.QtWidgets import (
        QAbstractItemView,
        QCheckBox,
        QComboBox,
        QDialog,
        QFileDialog,
        QFrame,
        QHBoxLayout,
        QHeaderView,
        QLabel,
        QLineEdit,
        QMessageBox,
        QPlainTextEdit,
        QProgressBar,
        QPushButton,
        QTabWidget,
        QTableWidget,
        QTableWidgetItem,
        QVBoxLayout,
        QWidget,
    )
    _HAS_PYSIDE6 = True
except Exception:  # pragma: no cover - 无 PySide6 环境
    _HAS_PYSIDE6 = False
    QDialog = object  # type: ignore[assignment,misc]


def is_qt_available() -> bool:
    return _HAS_PYSIDE6 and _qt_theme.is_qt_available()


# ── 纯 Python 文件探测与批量执行逻辑（不依赖 Qt，便于单测） ─────────────────
def scan_directory_files(folder: str | Path, extensions: tuple[str, ...]) -> list[Path]:
    """递归扫描目录下指定扩展名的文件并按路径排序去重。"""
    root = Path(folder)
    if not root.is_dir():
        return []
    exts = {e.lower() if e.startswith(".") else f".{e.lower()}" for e in extensions}
    found: list[Path] = []
    seen: set[str] = set()
    for dirpath, _dirnames, filenames in os.walk(root):
        for name in sorted(filenames):
            p = Path(dirpath) / name
            if p.suffix.lower() in exts:
                key = str(p.resolve()).lower()
                if key not in seen:
                    seen.add(key)
                    found.append(p)
    found.sort(key=lambda item: str(item).lower())
    return found


def is_weather_tim_candidate(path: str | Path) -> bool:
    """气象时序候选：判据归 mup_weather_files（与文件夹扫描器/向导解析同一口径）。"""
    return weather_file_kind(Path(path).name) in ("tim", "mast-txt")


def probe_gis_item(file_path: str | Path, nature: str = "terrain") -> dict[str, Any]:
    """解析单个地形/粗糙度 GeoTIFF，生成工作台表格行数据。"""
    p = Path(file_path)
    row = {
        "checked": True,
        "path": str(p),
        "filename": p.name,
        "nature": "roughness" if nature == "roughness" else "terrain",
        "title": p.stem,
        "epsg": 0,
        "size_text": "",
        "status": "待检查",
        "ok": False,
    }
    try:
        import mup_terrain_import as mti
        parsed = mti.parse_geotiff(p)
        if not parsed.ok:
            row["status"] = f"解析失败：{parsed.message}"
            return row
        meta = parsed.data["meta_obj"]
        epsg, epsg_note = mti.infer_tif_epsg(meta)
        row["epsg"] = int(epsg or 0)
        row["size_text"] = f"{meta.width}×{meta.height}"
        if row["epsg"] > 0:
            row["status"] = "就绪"
            row["ok"] = True
        else:
            row["status"] = f"缺 EPSG（请手动填写）：{epsg_note}"
            row["ok"] = True  # 允许用户补填 EPSG 后入库
    except Exception as exc:  # noqa: BLE001
        row["status"] = f"异常：{exc}"
    return row


def probe_wtg_item(file_path: str | Path) -> dict[str, Any]:
    """解析单个 .wtg 风机文件，生成工作台表格行数据。"""
    p = Path(file_path)
    row = {
        "checked": True,
        "path": str(p),
        "filename": p.name,
        "name": p.stem,
        "model": p.stem,
        "version_name": "V1.0",
        "detail_text": "",
        "status": "待检查",
        "ok": False,
    }
    try:
        import mup_turbine_import as mtbi
        parsed = mtbi.parse_wtg(p)
        if not parsed.ok:
            row["status"] = f"解析失败：{parsed.message}"
            return row
        meta = parsed.data["wtg_meta"]
        prefix = mtbi.description_prefix(meta.get("description") or "") or p.stem
        row["name"] = prefix
        row["model"] = prefix
        # 优先从文件名提取版本号（若有）
        try:
            import wt_project_workdir_parser as wp
            _, ver = wp.parse_wtg_filename_info(p.name) if hasattr(wp, "parse_wtg_filename_info") else ("", "")
            if ver:
                row["version_name"] = ver
        except Exception:  # noqa: BLE001
            pass
        hub = meta.get("hub_height")
        pts = len(meta.get("power_rows") or [])
        hub_text = f"轮毂 {hub:g}m" if hub else "轮毂未知"
        row["detail_text"] = f"{hub_text} · 功率曲线 {pts} 点"
        row["status"] = "就绪"
        row["ok"] = True
    except Exception as exc:  # noqa: BLE001
        row["status"] = f"异常：{exc}"
    return row


def probe_weather_tim_item(file_path: str | Path) -> dict[str, Any]:
    """解析单个独立 .tim 测风塔文件（不依赖项目目录）。"""
    p = Path(file_path)
    row = {
        "checked": True,
        "name": p.stem,
        "lon": "",
        "lat": "",
        "elev": "0",
        "height": "",
        "tim_path": str(p),
        "ti_path": "",
        "tisd_path": "",
        "config_path": "",
        "tim_kind": "text",
        "source_text": p.name,
        "status": "待检查",
        "ok": False,
    }
    try:
        import mup_tim_convert as timc
        import wt_project_workdir_parser as wp
        internal = timc.is_internal_tim(p)
        row["tim_kind"] = "internal" if internal else "text"
        hdr = wp.parse_tim_header(str(p))
        cfg, _cands = wp.find_mast_config_xml(str(p.parent), row["name"])
        h_val, h_note = weather_measure_height(p, cfg)
        row["config_path"] = cfg
        row["lon"] = str(hdr.get("longitude") or "").strip()
        row["lat"] = str(hdr.get("latitude") or "").strip()
        row["elev"] = str(hdr.get("elevation") or "0").strip()
        row["height"] = f"{float(h_val):g}" if h_val is not None else ""
        missing = []
        if not row["lon"] or not row["lat"]:
            missing.append("经纬度")
        if h_val is None:
            missing.append("测量高度")
        if missing:
            row["status"] = f"缺{'/'.join(missing)}（请补填）"
        else:
            row["status"] = ("就绪（内部 tim）" if internal
                             else "就绪（Windographer 文本，执行时自动转换）")
        row["ok"] = True
        source_text = p.name + (" · 内部 tim" if internal else " · 文本待转换")
        if h_val is not None and h_note:
            source_text = f"{source_text} · {h_note}"
        row["source_text"] = source_text
    except Exception as exc:  # noqa: BLE001
        row["status"] = f"解析异常：{exc}"
    return row


def weather_measure_height(tim_path: str | Path, config_xml: str = "") -> tuple[Optional[float], str]:
    """测风塔气象测量高度裁决（唯一口径）。

    返回 (height, note)：
      · 可读文本 tim → 取表头风速通道高度（owner: wt_project_workdir_parser.tim_measurement_height）；
      · 内部 .tim（无文本表头）→ 取按塔配置 XML 的激活列高度（owner:
        mup_weather_import.heights_from_config_xml）；多高度时取最低并写明；
      · 都没有 → (None, 原因)，调用方必须 fail-closed，**不得拿轮毂高顶替**。
    note 为空串表示无需提示；非空串是给用户看的说明（多高度/来源）。
    """
    if not str(tim_path or "").strip():
        return (None, "缺源文件")
    import mup_tim_convert as timc
    import mup_weather_import as mw
    import wt_project_workdir_parser as wp

    if timc.is_internal_tim(tim_path):
        heights: list[float] = []
        xml_err = ""
        if config_xml:
            try:
                heights = sorted(float(h) for h in (mw.heights_from_config_xml(config_xml) or []))
            except Exception as exc:  # noqa: BLE001
                heights = []
                xml_err = str(getattr(exc, "message", "") or exc).strip()
        if heights:
            if len(heights) > 1:
                all_h = "、".join(f"{h:g}" for h in heights)
                return (heights[0], f"多高度配置，取最低 {heights[0]:g} m（全部：{all_h}）")
            return (heights[0], "")
        if xml_err:
            return (None, f"缺测量高度：按塔配置 XML 解析失败（{xml_err}）")
        return (None, "缺测量高度：内部 tim 无文本表头，且没有可用的按塔配置 XML")

    h = wp.tim_measurement_height(str(tim_path))
    if h is not None:
        return (float(h), "")
    return (None, "缺测量高度：tim 表头没有可识别的风速通道高度")


def probe_weather_from_workdir(work_dir: str | Path,
                               project_params: Optional[dict] = None) -> list[dict[str, Any]]:
    """从标准项目目录解析所有测风塔条目。"""
    import mup_tim_convert as timc
    import wt_project_workdir_parser as wp
    entries = wp.parse_all_masts(str(work_dir), project_params=project_params or {}) or []
    rows: list[dict[str, Any]] = []
    for ent in entries:
        rc = (ent or {}).get("runtime_config") or {}
        mast = str(rc.get("mastName") or rc.get("selectedMast") or "").strip() or "mast"
        tim = str(rc.get("mastImportFilePath") or "").strip()
        ti = str(rc.get("tiFilePath") or "").strip()
        tisd = str(rc.get("tisFilePath") or "").strip()
        cfg = wp.config_xml_from_rc(rc)

        has_src = bool(tim or ti or tisd)
        if tim:
            h_val, h_note = weather_measure_height(tim, cfg)
        else:
            h_val, h_note = (None, "缺源文件")

        src_parts = [os.path.basename(x) for x in (tim, ti, tisd) if x]
        source_text = " + ".join(src_parts) or "无文件"
        if h_val is not None and h_note:
            source_text = f"{source_text} · {h_note}"

        if not has_src:
            status = "缺源文件"
            ok = False
        elif h_val is None:
            status = "缺测量高度（请补填）"
            ok = True
        elif tim and timc.is_internal_tim(tim):
            status = "就绪（内部 tim）"
            ok = True
        elif tim:
            status = "就绪（Windographer 文本，执行时自动转换）"
            ok = True
        else:
            status = "就绪"
            ok = True

        rows.append({
            "checked": True,
            "name": mast,
            "lon": str(rc.get("longitude") or "").strip(),
            "lat": str(rc.get("latitude") or "").strip(),
            "elev": str(rc.get("elevation") or "0").strip(),
            "height": f"{float(h_val):g}" if h_val is not None else "",
            "tim_path": tim,
            "ti_path": ti,
            "tisd_path": tisd,
            "config_path": cfg,
            "source_text": source_text,
            "status": status,
            "ok": ok,
        })
    return rows


def execute_gis_batch(items: list[dict[str, Any]], *, db: str, vault_root: str,
                      apply: bool, allow_prod: bool, on_existing: str,
                      out_root: str | Path,
                      progress_cb: Optional[Callable[[int, dict], None]] = None,
                      cancel_flag: Optional[threading.Event] = None) -> list[dict[str, Any]]:
    """逐条执行地形/粗糙度批量入库，返回每条结果字典。"""
    import mup_roughness_import as mri
    import mup_terrain_import as mti

    results: list[dict[str, Any]] = []
    out_base = Path(out_root)
    for idx, item in enumerate(items):
        if cancel_flag is not None and cancel_flag.is_set():
            break
        title = str(item.get("title") or "").strip() or Path(item["path"]).stem
        nature = str(item.get("nature") or "terrain")
        epsg = int(item.get("epsg") or 0)
        item_out = out_base / f"{idx + 1:02d}_{nature}_{title}"
        try:
            if epsg <= 0:
                res_dict = {"index": idx, "ok": False, "message": "EPSG 必须为正整数"}
            elif nature == "roughness":
                spec = mri.RegisterSpec(
                    file_path=Path(item["path"]), title=title, target_epsg=epsg)
                res = mri.run_register(
                    spec, db, apply=apply, allow_prod=allow_prod,
                    out_dir=item_out, vault_root=vault_root or None,
                    on_existing=on_existing)
                res_dict = {"index": idx, "ok": bool(res.ok), "message": res.message, "code": res.code}
            else:
                spec = mti.TerrainSpec(terrain_name=title)
                res = mti.run(
                    spec, Path(item["path"]), db, apply=apply, allow_prod=allow_prod,
                    out_dir=item_out, vault_root=vault_root or None,
                    target_epsg=epsg, on_existing=on_existing)
                res_dict = {"index": idx, "ok": bool(res.ok), "message": res.message, "code": res.code}
        except Exception as exc:  # noqa: BLE001
            res_dict = {"index": idx, "ok": False, "message": str(exc)}
        results.append(res_dict)
        if progress_cb is not None:
            progress_cb(idx, res_dict)
    return results


def execute_turbine_batch(items: list[dict[str, Any]], *, db: str, apply: bool,
                          allow_prod: bool, on_existing: str, out_root: str | Path,
                          progress_cb: Optional[Callable[[int, dict], None]] = None,
                          cancel_flag: Optional[threading.Event] = None) -> list[dict[str, Any]]:
    """逐条执行风机机型（.wtg）批量入库。"""
    import mup_turbine_import as mtbi

    results: list[dict[str, Any]] = []
    out_base = Path(out_root)
    for idx, item in enumerate(items):
        if cancel_flag is not None and cancel_flag.is_set():
            break
        name = str(item.get("name") or "").strip()
        model = str(item.get("model") or "").strip()
        ver = str(item.get("version_name") or "").strip() or "V1.0"
        item_out = out_base / f"{idx + 1:02d}_wtg_{name or 'turbine'}"
        try:
            if not name:
                res_dict = {"index": idx, "ok": False, "message": "风机类型名称不能为空"}
            else:
                spec = mtbi.TurbineSpec(
                    name=name, version_name=ver, turbine_model=model)
                res = mtbi.run(
                    spec, Path(item["path"]), db, apply=apply,
                    allow_prod=allow_prod, out_dir=item_out,
                    on_existing=on_existing)
                res_dict = {"index": idx, "ok": bool(res.ok), "message": res.message, "code": res.code}
        except Exception as exc:  # noqa: BLE001
            res_dict = {"index": idx, "ok": False, "message": str(exc)}
        results.append(res_dict)
        if progress_cb is not None:
            progress_cb(idx, res_dict)
    return results


def _current_login() -> str:
    return os.environ.get("MUP_OWNER_LOGIN", "").strip()


def _weather_skip_decision(db: str, name: str, on_existing: str):
    """返回 (skip_result | None, note_text)。skip_result 非空则不调写者。"""
    if on_existing not in ("skip", "replace"):
        return None, ""
    import mup_weather_import as mw
    probe = mw.probe_existing_target(db, name)
    if not probe.get("checked"):
        return {"ok": False, "code": mw.ImportCode.DB_GUARD,
                "message": "同名预检失败：" + (probe.get("reason") or "unknown")}, ""
    if not probe.get("exists"):
        return None, ""
    if probe.get("duplicate"):
        return {"ok": False, "code": mw.ImportCode.CONFLICT,
                "message": "同名气象对象不唯一，无法沿用：" + (probe.get("reason") or "")}, ""
    if not probe.get("skip_ok"):
        return {"ok": False, "code": mw.ImportCode.CONFLICT,
                "message": "既有气象对象不能直接沿用：" + (probe.get("reason") or "")}, ""
    note = "沿用既有气象对象（Id={}，归属 {}）；OwnerId 未变更".format(
        probe.get("id"), probe.get("owner_login") or probe.get("owner_id") or "?")
    if on_existing == "replace":
        note += "；气象对象不支持删除重建，覆盖请求按「沿用」处理"
    owner_login = str(probe.get("owner_login") or "")
    if owner_login and owner_login != _current_login():
        note += "；当前登录账号与归属不同，GUI 里可能看不到该对象（可在 MUP 改归属，或改用项目构建的「跳过并接管」）"
    return {"ok": True, "code": mw.ImportCode.SKIPPED, "message": note}, note


def execute_weather_batch(items: list[dict[str, Any]], *, db: str, vault_root: str,
                          apply: bool, allow_prod: bool, on_existing: str,
                          out_root: str | Path,
                          progress_cb: Optional[Callable[[int, dict], None]] = None,
                          cancel_flag: Optional[threading.Event] = None) -> list[dict[str, Any]]:
    """逐条执行气象数据批量入库。"""
    import mup_tim_convert as timc
    import mup_weather_import as mw
    import wt_project_workdir_parser as wp

    results: list[dict[str, Any]] = []
    out_base = Path(out_root)
    for idx, item in enumerate(items):
        if cancel_flag is not None and cancel_flag.is_set():
            break
        name = str(item.get("name") or "").strip()
        item_out = out_base / f"{idx + 1:02d}_weather_{name or 'mast'}"
        try:
            skip_res, _note = _weather_skip_decision(db, name, on_existing)
            if skip_res is not None:
                results.append({"index": idx, **skip_res})
                if progress_cb is not None:
                    progress_cb(idx, results[-1])
                continue
            lon_text = str(item.get("lon") or "").strip()
            lat_text = str(item.get("lat") or "").strip()
            elev_text = str(item.get("elev") or "").strip()
            height_text = str(item.get("height") or "").strip()
            bad_msg = "缺经纬度（请在表格里补填）"
            try:
                if not lon_text or not lat_text:
                    raise ValueError(bad_msg)
                lon = float(lon_text)
                lat = float(lat_text)
                bad_msg = "海拔不是有效数值（请在表格里补填）"
                elev = float(elev_text) if elev_text else 0.0
                bad_msg = "测量高度不是有效数值（请在表格里补填）"
                height: Optional[float] = float(height_text) if height_text else None
            except ValueError:
                res_dict = {"index": idx, "ok": False, "code": mw.ImportCode.INPUT,
                            "message": bad_msg}
                results.append(res_dict)
                if progress_cb is not None:
                    progress_cb(idx, res_dict)
                continue
            path = Path(item["tim_path"]) if item.get("tim_path") else None
            ti = Path(item["ti_path"]) if item.get("ti_path") else None
            tisd = Path(item["tisd_path"]) if item.get("tisd_path") else None
            cfg = str(item.get("config_path") or "").strip()
            if not cfg and path is not None:
                # 兼容：没有经过预览行构造的调用方（手工构造的行、旧测试）。
                # 这不是第二条口径——只是把「行里没有裁决结果」退回到同级目录这一最小范围。
                cfg, _cands = wp.find_mast_config_xml(str(path.parent), name)
            if cfg and not os.path.isfile(cfg):
                res_dict = {"index": idx, "ok": False, "code": mw.ImportCode.INPUT,
                            "message": "按塔配置 XML 已不存在：" + cfg}
                results.append(res_dict)
                if progress_cb is not None:
                    progress_cb(idx, res_dict)
                continue
            note = ""
            if path is not None and not timc.is_internal_tim(path):
                try:
                    conv = timc.convert(str(path), None, config_xml=cfg or None, dry_run=True)
                except timc.ConvertError as exc:
                    res_dict = {"index": idx, "ok": False, "code": mw.ImportCode.INPUT,
                                "message": "文本转换预检失败: " + exc.message}
                    results.append(res_dict)
                    if progress_cb is not None:
                        progress_cb(idx, res_dict)
                    continue
                heights = sorted(float(h) for h in (conv.get("heights") or []))
                if not heights:
                    res_dict = {"index": idx, "ok": False, "code": mw.ImportCode.INPUT,
                                "message": "文本里没有识别到任何测量高度组"}
                    results.append(res_dict)
                    if progress_cb is not None:
                        progress_cb(idx, res_dict)
                    continue
                if height is not None and height not in heights:
                    note = "；按表头高度组 {} 写入（表格里的 {} 已被表头覆盖）".format(
                        "、".join("%g" % h for h in heights), "%g" % height)
                spec = mw.MastSpec(name=name, latitude=lat, longitude=lon,
                                   elevation=elev, height=heights[0],
                                   extra_heights=heights[1:])
                files = mw.SourceFiles(ti=ti, tisd=tisd)          # 不给 tim
                res = mw.run(spec, files, db, apply=apply, allow_prod=allow_prod,
                             out_dir=item_out, vault_root=vault_root or None,
                             mast_txt=str(path), config_xml=cfg or None)
            else:
                if height is None and path is not None and cfg:
                    h_val, h_note = weather_measure_height(path, cfg)
                    if h_val is not None:
                        height = h_val
                        if h_note:
                            note = f"；{h_note}"
                if height is None:
                    res_dict = {"index": idx, "ok": False, "code": mw.ImportCode.INPUT,
                                "message": "缺测量高度：内部 .tim 没有文本表头，请在表格里补填高度"
                                           "或提供按塔配置 XML"}
                    results.append(res_dict)
                    if progress_cb is not None:
                        progress_cb(idx, res_dict)
                    continue
                spec = mw.MastSpec(name=name, latitude=lat, longitude=lon,
                                   elevation=elev, height=height)
                files = mw.SourceFiles(tim=path, ti=ti, tisd=tisd)
                res = mw.run(spec, files, db, apply=apply, allow_prod=allow_prod,
                             out_dir=item_out, vault_root=vault_root or None,
                             config_xml=cfg or None)
            res_dict = {"index": idx, "ok": bool(res.ok),
                        "message": (res.message or "") + note, "code": res.code}
        except Exception as exc:  # noqa: BLE001
            res_dict = {"index": idx, "ok": False, "message": str(exc)}
        results.append(res_dict)
        if progress_cb is not None:
            progress_cb(idx, res_dict)
    return results


def execute_export_batch(items: list[dict[str, Any]], *, out_root: str | Path,
                         vault_root: str, overwrite: bool = False,
                         progress_cb: Optional[Callable[[int, dict], None]] = None,
                         cancel_flag: Optional[threading.Event] = None) -> list[dict[str, Any]]:
    """逐条执行离线批量导出（对每个选中的 CaseGUID 下所有可用综合导出交付物）。"""
    import mup_offline_export as moe

    results: list[dict[str, Any]] = []
    out_base = Path(out_root)

    # 前缀是产物文件名的共同前缀：先整批校验，避免前几行已写盘、后面才发现非法。
    resolved_prefixes: list[str] = []
    invalid_map: dict[int, dict[str, Any]] = {}
    seen: dict[str, int] = {}
    for idx, item in enumerate(items):
        case_guid = str(item.get("case_guid") or "").strip()
        raw_prefix = item.get("prefix")
        if raw_prefix is None or raw_prefix == "":
            prefix = str(case_guid or f"case_{idx + 1}").strip()
        else:
            prefix = str(raw_prefix)
        resolved_prefixes.append(prefix)

        err = moe.output_prefix_error(prefix)
        key = prefix.casefold()
        if err is None and key in seen:
            err = "导出前缀与本批第 {} 行重复（产物会互相覆盖）".format(seen[key] + 1)
        if err is not None:
            invalid_map[idx] = {
                "index": idx,
                "ok": False,
                "code": "prefix_invalid",
                "message": "导出前缀不可用：" + err,
            }
            continue
        seen[key] = idx

    if invalid_map:
        for idx in range(len(items)):
            res_dict = invalid_map.get(idx) or {
                "index": idx,
                "ok": False,
                "code": "batch_aborted",
                "message": "同批存在非法或重复前缀，未执行导出",
            }
            results.append(res_dict)
            if progress_cb is not None:
                progress_cb(idx, res_dict)
        return results

    for idx, item in enumerate(items):
        if cancel_flag is not None and cancel_flag.is_set():
            break
        case_guid = str(item.get("case_guid") or "").strip()
        prefix = resolved_prefixes[idx]
        syn_list = list(item.get("syntheses") or [])
        only_basic = str(item.get("products_mode") or "all") == "basic"
        case_out = out_base / prefix
        try:
            exported = 0
            for syn in syn_list:
                moe.export_case(
                    case_out,
                    case=case_guid,
                    synthesis=int(syn),
                    name=prefix,
                    include_excel=True,
                    include_iec=True,
                    include_frequency=not only_basic,
                    include_turbulence=not only_basic,
                    include_production=not only_basic,
                    overwrite=overwrite,
                    vault=vault_root or None,
                )
                exported += 1
            res_dict = {
                "index": idx,
                "ok": exported > 0,
                "message": f"已导出 {exported} 份综合 → {case_out}" if exported else "无可用综合",
            }
        except Exception as exc:  # noqa: BLE001
            res_dict = {"index": idx, "ok": False, "message": str(exc)}
        results.append(res_dict)
        if progress_cb is not None:
            progress_cb(idx, res_dict)
    return results


# ── Qt 通用辅助 ───────────────────────────────────────────────────────────────
def _set_status_cell(table: QTableWidget, row: int, col: int, text: str, tone: str = "muted") -> None:
    item = table.item(row, col)
    if item is None:
        item = QTableWidgetItem()
        item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
        table.setItem(row, col, item)
    item.setText(text)
    colors = {
        "ok": "#047857",
        "warn": "#b45309",
        "error": "#dc2626",
        "running": "#1d4ed8",
        "muted": "#64748b",
    }
    item.setForeground(QColor(colors.get(tone, "#334155")))


def _make_check_item(checked: bool = True) -> QTableWidgetItem:
    item = QTableWidgetItem()
    item.setFlags(Qt.ItemFlag.ItemIsUserCheckable | Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable)
    item.setCheckState(Qt.CheckState.Checked if checked else Qt.CheckState.Unchecked)
    return item


def _configure_table(table: QTableWidget, headers: list[str], stretch_col: int) -> None:
    table.setColumnCount(len(headers))
    table.setHorizontalHeaderLabels(headers)
    table.setAlternatingRowColors(True)
    table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
    table.verticalHeader().setVisible(False)
    table.verticalHeader().setDefaultSectionSize(30)
    hdr = table.horizontalHeader()
    hdr.setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
    hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.Fixed)
    table.setColumnWidth(0, 42)
    hdr.setSectionResizeMode(stretch_col, QHeaderView.ResizeMode.Stretch)


# ── 商业级 4 页签批量工具工作台 ──────────────────────────────────────────────
class BatchToolsWorkbenchQt(QDialog):
    """商业级批量资料入库与离线导出工作台（PySide6，4 批处理页签统一上下文）。"""

    TAB_GIS = 0
    TAB_TURBINE = 1
    TAB_WEATHER = 2
    TAB_EXPORT = 3

    def __init__(self, parent, *,
                 initial_tab: int = 0,
                 initial_gis_nature: str = "terrain",
                 default_db: str = "",
                 db_candidates: Optional[list[str]] = None,
                 default_vault: str = "",
                 vault_candidates: Optional[list[str]] = None,
                 work_dir: str = "",
                 project_params: Optional[dict] = None,
                 db_checker: Optional[Callable[[str, bool], dict]] = None,
                 prod_checker: Optional[Callable[[str], bool]] = None,
                 prod_confirmer: Optional[Callable[[str], bool]] = None,
                 vault_suggester: Optional[Callable[[str], str]] = None,
                 theme: Optional[dict] = None) -> None:
        _qt_theme.ensure_qapplication()
        super().__init__(_qt_theme.qt_parent_or_none(parent))
        self.theme = dict(theme or {})
        self.work_dir = str(work_dir or "").strip()
        self.project_params = dict(project_params or {})
        self._db_checker = db_checker
        self._prod_checker = prod_checker
        self._prod_confirmer = prod_confirmer
        self._vault_suggester = vault_suggester
        self._initial_gis_nature = initial_gis_nature

        self._running = False
        self._cancel_event = threading.Event()
        self._event_q: queue.Queue = queue.Queue()
        self._timer = QTimer(self)
        self._timer.timeout.connect(self._drain_events)
        self._db_check_q: queue.Queue = queue.Queue()
        self._db_check_timer = QTimer(self)
        self._db_check_timer.setInterval(100)
        self._db_check_timer.timeout.connect(self._drain_db_check)
        self._scanning_vault = False
        self._scan_q: queue.Queue = queue.Queue()
        self._scan_timer = QTimer(self)
        self._scan_timer.setInterval(50)
        self._scan_timer.timeout.connect(self._drain_scan_queue)

        self._gis_rows: list[dict[str, Any]] = []
        self._wtg_rows: list[dict[str, Any]] = []
        self._weather_rows: list[dict[str, Any]] = []
        self._export_rows: list[dict[str, Any]] = []

        self.setWindowTitle("📦 MUP 批量资料入库与离线导出工作台")
        self.resize(1120, 740)
        self.setMinimumSize(900, 580)
        self.setStyleSheet(_qt_theme.build_light_dialog_stylesheet(self.theme))

        root = QVBoxLayout(self)
        root.setContentsMargins(16, 14, 16, 14)
        root.setSpacing(10)

        # 顶部标题与共享目标上下文卡
        root.addWidget(self._build_context_card(
            default_db, db_candidates or [], default_vault, vault_candidates))

        # 4 个专注批处理页签
        self._tabs = QTabWidget(self)
        self._tabs.addTab(self._build_gis_tab(), "🗺️ 地理信息批量入库")
        self._tabs.addTab(self._build_turbine_tab(), "🌬️ 风机机型批量入库")
        self._tabs.addTab(self._build_weather_tab(), "🌤️ 气象数据批量入库")
        self._tabs.addTab(self._build_export_tab(), "📤 离线批量导出")
        self._tabs.setCurrentIndex(max(0, min(3, int(initial_tab))))
        root.addWidget(self._tabs, 1)

        # 底部执行状态条
        root.addLayout(self._build_footer())

        QShortcut(QKeySequence(Qt.Key.Key_Escape), self, activated=self._on_close_clicked)

    def _resolve_vault_candidates(
        self,
        default_db: str,
        default_vault: str,
        passed_candidates: Optional[list[str]],
    ) -> list[str]:
        """收集并去重目标 Vault 下拉候选（同源 wt_wizard_defaults.vault_candidates）。"""
        raw: list[str] = []
        if default_vault:
            raw.append(default_vault)
        if self._vault_suggester is not None and default_db:
            try:
                suggested = str(self._vault_suggester(default_db.strip()) or "").strip()
                if suggested:
                    raw.append(suggested)
            except Exception:  # noqa: BLE001
                pass
        if passed_candidates is not None:
            raw.extend(passed_candidates)
        else:
            try:
                import mup_paths
                import mup_profiles
                import wt_wizard_defaults as wdd

                profiles = mup_profiles.effective_profiles()
                active = mup_profiles.active_profile()
                prod_root = str(mup_paths.production_vault_root() or "").strip()
                rows = wdd.vault_candidates(profiles, active, prod_root, "")
                raw.extend(str((r or {}).get("value") or "").strip() for r in rows)
            except Exception:  # noqa: BLE001
                pass
        seen: list[str] = []
        for item in raw:
            text = str(item or "").strip()
            if text and text not in seen:
                seen.append(text)
        return seen

    # ── 上下文卡片 ──
    def _build_context_card(
        self,
        default_db: str,
        candidates: list[str],
        default_vault: str,
        vault_candidates: Optional[list[str]] = None,
    ) -> QFrame:
        card = QFrame(self)
        card.setProperty("role", "card")
        lay = QVBoxLayout(card)
        lay.setContentsMargins(14, 10, 14, 10)
        lay.setSpacing(8)

        row1 = QHBoxLayout()
        row1.setSpacing(8)
        lbl_db = QLabel("目标库：", card)
        lbl_db.setProperty("role", "fieldLabel")
        row1.addWidget(lbl_db)

        self._db_combo = QComboBox(card)
        self._db_combo.setEditable(True)
        self._db_combo.setMinimumWidth(260)
        seen = []
        for item in [default_db, *candidates]:
            t = str(item or "").strip()
            if t and t not in seen:
                seen.append(t)
        self._db_combo.addItems(seen)
        if default_db:
            self._db_combo.setCurrentText(default_db)
        self._db_combo.currentTextChanged.connect(self._on_db_changed)
        row1.addWidget(self._db_combo)

        btn_chk = QPushButton("检查库", card)
        btn_chk.clicked.connect(self._check_db)
        self._btn_chk = btn_chk
        row1.addWidget(btn_chk)

        self._db_status_lbl = QLabel("未检查", card)
        self._db_status_lbl.setProperty("role", "muted")
        row1.addWidget(self._db_status_lbl)
        row1.addStretch(1)

        self._allow_prod_cb = QCheckBox("允许写入主库", card)
        self._allow_prod_cb.setStyleSheet("color: #dc2626; font-weight: 700;")
        row1.addWidget(self._allow_prod_cb)

        self._apply_cb = QCheckBox("真正写库 (Apply)", card)
        self._apply_cb.setChecked(True)
        self._apply_cb.setToolTip("取消勾选则为试运行：仅校验并生成 plan.json/sql，不写数据库和 Vault。")
        row1.addWidget(self._apply_cb)

        lbl_pol = QLabel("同名处置：", card)
        lbl_pol.setProperty("role", "fieldLabel")
        row1.addWidget(lbl_pol)
        self._policy_combo = QComboBox(card)
        self._policy_combo.addItem("报错停止 (fail)", "fail")
        self._policy_combo.addItem("跳过已有 (skip)", "skip")
        self._policy_combo.addItem("覆盖刷新 (replace)", "replace")
        row1.addWidget(self._policy_combo)
        lay.addLayout(row1)

        row2 = QHBoxLayout()
        row2.setSpacing(8)
        lbl_v = QLabel("目标 Vault：", card)
        lbl_v.setProperty("role", "fieldLabel")
        row2.addWidget(lbl_v)
        self._vault_combo = QComboBox(card)
        self._vault_combo.setEditable(True)
        self._vault_combo.setMinimumWidth(260)
        if self._vault_combo.lineEdit() is not None:
            self._vault_combo.lineEdit().setPlaceholderText(
                "地形/气象/导出共用 Vault（本地路径或 ftp://…）")
        vault_items = self._resolve_vault_candidates(
            default_db, default_vault, vault_candidates)
        if vault_items:
            self._vault_combo.addItems(vault_items)
        if default_vault:
            self._vault_combo.setCurrentText(default_vault)
        else:
            self._vault_combo.setCurrentIndex(-1)
            self._vault_combo.clearEditText()
        row2.addWidget(self._vault_combo, 1)
        btn_v = QPushButton("浏览…", card)
        btn_v.clicked.connect(self._pick_vault)
        row2.addWidget(btn_v)

        lbl_out = QLabel("产物目录：", card)
        lbl_out.setProperty("role", "fieldLabel")
        row2.addWidget(lbl_out)
        default_out = os.path.join(self.work_dir, "04-WT输出", "batch_tools") if self.work_dir else os.path.abspath("batch_tools_out")
        self._out_edit = QLineEdit(default_out, card)
        row2.addWidget(self._out_edit, 1)
        btn_o = QPushButton("浏览…", card)
        btn_o.clicked.connect(self._pick_out_dir)
        row2.addWidget(btn_o)
        lay.addLayout(row2)
        return card

    def _on_db_changed(self, text: str) -> None:
        self._db_status_lbl.setText("未检查")
        if self._vault_suggester is not None:
            try:
                suggested = str(self._vault_suggester(text.strip()) or "").strip()
                if suggested:
                    if self._vault_combo.findText(suggested) == -1:
                        self._vault_combo.addItem(suggested)
                    if not self._vault_combo.currentText().strip():
                        self._vault_combo.setCurrentText(suggested)
            except Exception:  # noqa: BLE001
                pass

    def _check_db(self) -> None:
        db = self._db_combo.currentText().strip()
        if not db:
            self._db_status_lbl.setText("请先填写库名")
            return
        if self._db_checker is None:
            self._db_status_lbl.setText("当前环境未注入库检查器")
            return
        allow = bool(self._allow_prod_cb.isChecked())
        self._btn_chk.setEnabled(False)
        self._db_status_lbl.setText("检查中…")

        def _worker():
            try:
                health = self._db_checker(db, allow)
                self._db_check_q.put((db, health, ""))
            except Exception as exc:  # noqa: BLE001
                self._db_check_q.put((db, None, str(exc)))

        threading.Thread(target=_worker, daemon=True).start()
        self._db_check_timer.start()

    def _drain_db_check(self) -> None:
        try:
            db, health, err = self._db_check_q.get_nowait()
        except queue.Empty:
            return
        self._db_check_timer.stop()
        self._btn_chk.setEnabled(True)
        if db != self._db_combo.currentText().strip():
            # 过期结果（用户已改库名）：丢弃，不写状态
            return
        if err:
            self._db_status_lbl.setText("检查失败：{}".format(err))
            return
        msg = str((health or {}).get("message") or (health or {}).get("state") or "未知")
        self._db_status_lbl.setText(msg)

    def _pick_vault(self) -> None:
        cur = self._vault_combo.currentText().strip()
        initial = cur if cur and os.path.isdir(cur) else ""
        if not initial:
            try:
                import mup_paths
                root = str(mup_paths.data_root() or "").strip()
                if root and os.path.isdir(root):
                    initial = root
            except Exception:  # noqa: BLE001
                initial = ""
        chosen = QFileDialog.getExistingDirectory(
            self,
            "选择目标 Vault 目录",
            initial,
            QFileDialog.Option.DontUseNativeDialog,
        )
        if chosen:
            self._vault_combo.setCurrentText(chosen)

    def _pick_out_dir(self) -> None:
        chosen = QFileDialog.getExistingDirectory(self, "选择产物/输出目录", self._out_edit.text().strip())
        if chosen:
            self._out_edit.setText(chosen)

    # ── Tab 1: 地理信息批量入库 ──
    def _build_gis_tab(self) -> QWidget:
        tab = QWidget()
        lay = QVBoxLayout(tab)
        lay.setContentsMargins(12, 10, 12, 10)
        lay.setSpacing(8)

        bar = QHBoxLayout()
        btn_add = QPushButton("+ 添加 .tif 文件…", tab)
        btn_add.setProperty("role", "primary")
        btn_add.clicked.connect(self._gis_add_files)
        bar.addWidget(btn_add)

        btn_dir = QPushButton("📂 扫描文件夹…", tab)
        btn_dir.clicked.connect(self._gis_scan_dir)
        bar.addWidget(btn_dir)

        btn_t = QPushButton("全部设为地形", tab)
        btn_t.clicked.connect(lambda: self._gis_set_all_nature("terrain"))
        bar.addWidget(btn_t)

        btn_r = QPushButton("全部设为粗糙度", tab)
        btn_r.clicked.connect(lambda: self._gis_set_all_nature("roughness"))
        bar.addWidget(btn_r)

        btn_clr = QPushButton("清空列表", tab)
        btn_clr.clicked.connect(self._gis_clear)
        bar.addWidget(btn_clr)
        bar.addStretch(1)
        lay.addLayout(bar)

        self._gis_table = QTableWidget(tab)
        _configure_table(self._gis_table, ["选", "类型", "文件名", "入库标题 (可编辑)", "EPSG (可编辑)", "尺寸", "状态"], 6)
        self._gis_table.setColumnWidth(1, 90)
        self._gis_table.setColumnWidth(2, 180)
        self._gis_table.setColumnWidth(3, 210)
        self._gis_table.setColumnWidth(4, 95)
        self._gis_table.setColumnWidth(5, 110)
        lay.addWidget(self._gis_table, 1)
        return tab

    def add_gis_files(self, paths: list[str | Path], nature: Optional[str] = None) -> None:
        nat = nature or self._initial_gis_nature
        existing = {r["path"].lower() for r in self._gis_rows}
        for p in paths:
            sp = str(p)
            if sp.lower() in existing:
                continue
            existing.add(sp.lower())
            self._gis_rows.append(probe_gis_item(sp, nature=nat))
        self._refresh_gis_table()

    def _refresh_gis_table(self) -> None:
        t = self._gis_table
        t.setUpdatesEnabled(False)
        try:
            t.setRowCount(len(self._gis_rows))
            for r, row in enumerate(self._gis_rows):
                t.setItem(r, 0, _make_check_item(row["checked"]))
                cb = QComboBox(t)
                cb.addItem("地形", "terrain")
                cb.addItem("粗糙度", "roughness")
                cb.setCurrentIndex(1 if row["nature"] == "roughness" else 0)
                cb.currentIndexChanged.connect(lambda idx, rr=r, combo=cb: self._gis_on_nature(rr, combo))
                t.setCellWidget(r, 1, cb)
                fn = QTableWidgetItem(row["filename"])
                fn.setFlags(fn.flags() & ~Qt.ItemFlag.ItemIsEditable)
                t.setItem(r, 2, fn)
                t.setItem(r, 3, QTableWidgetItem(row["title"]))
                t.setItem(r, 4, QTableWidgetItem(str(row["epsg"] or "")))
                sz = QTableWidgetItem(row["size_text"])
                sz.setFlags(sz.flags() & ~Qt.ItemFlag.ItemIsEditable)
                t.setItem(r, 5, sz)
                tone = "ok" if row["status"] == "就绪" else ("warn" if row["ok"] else "error")
                _set_status_cell(t, r, 6, row["status"], tone)
        finally:
            t.setUpdatesEnabled(True)

    def _gis_on_nature(self, row_idx: int, combo: QComboBox) -> None:
        if 0 <= row_idx < len(self._gis_rows):
            self._gis_rows[row_idx]["nature"] = combo.currentData()

    def _gis_set_all_nature(self, nature: str) -> None:
        for row in self._gis_rows:
            row["nature"] = nature
        self._refresh_gis_table()

    def _gis_add_files(self) -> None:
        files, _ = QFileDialog.getOpenFileNames(
            self, "选择地形/粗糙度 GeoTIFF（可多选）", self.work_dir, "GeoTIFF (*.tif *.tiff)")
        if files:
            self.add_gis_files(files)

    def _gis_scan_dir(self) -> None:
        folder = QFileDialog.getExistingDirectory(self, "扫描目录中的 GeoTIFF", self.work_dir)
        if folder:
            self.add_gis_files(scan_directory_files(folder, (".tif", ".tiff")))

    def _gis_clear(self) -> None:
        self._gis_rows.clear()
        self._refresh_gis_table()

    # ── Tab 2: 风机机型批量入库 ──
    def _build_turbine_tab(self) -> QWidget:
        tab = QWidget()
        lay = QVBoxLayout(tab)
        lay.setContentsMargins(12, 10, 12, 10)
        lay.setSpacing(8)

        bar = QHBoxLayout()
        btn_add = QPushButton("+ 添加 .wtg 文件…", tab)
        btn_add.setProperty("role", "primary")
        btn_add.clicked.connect(self._wtg_add_files)
        bar.addWidget(btn_add)

        btn_dir = QPushButton("📂 扫描文件夹…", tab)
        btn_dir.clicked.connect(self._wtg_scan_dir)
        bar.addWidget(btn_dir)

        btn_clr = QPushButton("清空列表", tab)
        btn_clr.clicked.connect(self._wtg_clear)
        bar.addWidget(btn_clr)
        bar.addStretch(1)
        lay.addLayout(bar)

        self._wtg_table = QTableWidget(tab)
        _configure_table(self._wtg_table, ["选", "文件名", "风机类型名称 (可编辑)", "型号 (可编辑)", "曲线版本 (可编辑)", "详情", "状态"], 6)
        self._wtg_table.setColumnWidth(1, 180)
        self._wtg_table.setColumnWidth(2, 190)
        self._wtg_table.setColumnWidth(3, 150)
        self._wtg_table.setColumnWidth(4, 120)
        self._wtg_table.setColumnWidth(5, 160)
        lay.addWidget(self._wtg_table, 1)
        return tab

    def add_wtg_files(self, paths: list[str | Path]) -> None:
        existing = {r["path"].lower() for r in self._wtg_rows}
        for p in paths:
            sp = str(p)
            if sp.lower() in existing:
                continue
            existing.add(sp.lower())
            self._wtg_rows.append(probe_wtg_item(sp))
        self._refresh_wtg_table()

    def _refresh_wtg_table(self) -> None:
        t = self._wtg_table
        t.setUpdatesEnabled(False)
        try:
            t.setRowCount(len(self._wtg_rows))
            for r, row in enumerate(self._wtg_rows):
                t.setItem(r, 0, _make_check_item(row["checked"]))
                fn = QTableWidgetItem(row["filename"])
                fn.setFlags(fn.flags() & ~Qt.ItemFlag.ItemIsEditable)
                t.setItem(r, 1, fn)
                t.setItem(r, 2, QTableWidgetItem(row["name"]))
                t.setItem(r, 3, QTableWidgetItem(row["model"]))
                t.setItem(r, 4, QTableWidgetItem(row["version_name"]))
                dt = QTableWidgetItem(row["detail_text"])
                dt.setFlags(dt.flags() & ~Qt.ItemFlag.ItemIsEditable)
                t.setItem(r, 5, dt)
                _set_status_cell(t, r, 6, row["status"], "ok" if row["ok"] else "error")
        finally:
            t.setUpdatesEnabled(True)

    def _wtg_add_files(self) -> None:
        files, _ = QFileDialog.getOpenFileNames(
            self, "选择风机 .wtg 文件（可多选）", self.work_dir, "Windographer 风机 (*.wtg)")
        if files:
            self.add_wtg_files(files)

    def _wtg_scan_dir(self) -> None:
        folder = QFileDialog.getExistingDirectory(self, "扫描目录中的 .wtg", self.work_dir)
        if folder:
            self.add_wtg_files(scan_directory_files(folder, (".wtg",)))

    def _wtg_clear(self) -> None:
        self._wtg_rows.clear()
        self._refresh_wtg_table()

    # ── Tab 3: 气象数据批量入库 ──
    def _build_weather_tab(self) -> QWidget:
        tab = QWidget()
        lay = QVBoxLayout(tab)
        lay.setContentsMargins(12, 10, 12, 10)
        lay.setSpacing(8)

        bar = QHBoxLayout()
        btn_add = QPushButton("+ 添加 .tim 文件…", tab)
        btn_add.setProperty("role", "primary")
        btn_add.clicked.connect(self._weather_add_files)
        bar.addWidget(btn_add)

        btn_dir = QPushButton("📂 扫描文件夹 .tim…", tab)
        btn_dir.clicked.connect(self._weather_scan_dir)
        bar.addWidget(btn_dir)

        btn_proj = QPushButton("📥 从项目目录读取测风塔", tab)
        btn_proj.clicked.connect(self._weather_from_project)
        bar.addWidget(btn_proj)

        btn_clr = QPushButton("清空列表", tab)
        btn_clr.clicked.connect(self._weather_clear)
        bar.addWidget(btn_clr)
        bar.addStretch(1)
        lay.addLayout(bar)

        hint_lbl = QLabel("同名处置：跳过 = 沿用既有对象（不写库）；覆盖对气象不支持，按沿用处理。", tab)
        hint_lbl.setProperty("role", "muted")
        lay.addWidget(hint_lbl)

        self._weather_table = QTableWidget(tab)
        _configure_table(self._weather_table, ["选", "气象名称 (可编辑)", "经度", "纬度", "海拔(m)", "高度(m)", "源文件", "状态"], 7)
        self._weather_table.setColumnWidth(1, 160)
        self._weather_table.setColumnWidth(2, 95)
        self._weather_table.setColumnWidth(3, 95)
        self._weather_table.setColumnWidth(4, 75)
        self._weather_table.setColumnWidth(5, 75)
        self._weather_table.setColumnWidth(6, 200)
        lay.addWidget(self._weather_table, 1)
        return tab

    def add_weather_files(self, paths: list[str | Path]) -> None:
        existing = {r["tim_path"].lower() for r in self._weather_rows if r.get("tim_path")}
        skipped: list[str] = []
        for p in paths:
            if not is_weather_tim_candidate(p):
                skipped.append(Path(p).name)
                continue
            sp = str(p)
            if sp.lower() in existing:
                continue
            existing.add(sp.lower())
            self._weather_rows.append(probe_weather_tim_item(sp))
        self._refresh_weather_table()
        if skipped:
            shown = "、".join(skipped[:8]) + ("…" if len(skipped) > 8 else "")
            QMessageBox.information(
                self, "已忽略非气象时序文件",
                "以下 {} 个文件不是测风塔时序（.tim 或 *-tim.txt），已跳过：\n{}".format(
                    len(skipped), shown))

    def _weather_from_project(self) -> None:
        wdir = self.work_dir or QFileDialog.getExistingDirectory(self, "选择项目工作目录")
        if not wdir:
            return
        rows = probe_weather_from_workdir(wdir, self.project_params)
        if not rows:
            QMessageBox.information(self, "气象批量导入", "未在该目录下解析到测风塔记录。")
            return
        self._weather_rows.extend(rows)
        self._refresh_weather_table()

    def _refresh_weather_table(self) -> None:
        t = self._weather_table
        t.setUpdatesEnabled(False)
        try:
            t.setRowCount(len(self._weather_rows))
            for r, row in enumerate(self._weather_rows):
                t.setItem(r, 0, _make_check_item(row["checked"]))
                t.setItem(r, 1, QTableWidgetItem(row["name"]))
                t.setItem(r, 2, QTableWidgetItem(row["lon"]))
                t.setItem(r, 3, QTableWidgetItem(row["lat"]))
                t.setItem(r, 4, QTableWidgetItem(row["elev"]))
                t.setItem(r, 5, QTableWidgetItem(row["height"]))
                src = QTableWidgetItem(row["source_text"])
                src.setFlags(src.flags() & ~Qt.ItemFlag.ItemIsEditable)
                t.setItem(r, 6, src)
                tone = "ok" if row["status"].startswith("就绪") else ("warn" if row["ok"] else "error")
                _set_status_cell(t, r, 7, row["status"], tone)
        finally:
            t.setUpdatesEnabled(True)

    def _weather_add_files(self) -> None:
        files, _ = QFileDialog.getOpenFileNames(
            self, "选择测风塔 .tim 文件（可多选）", self.work_dir, "Windographer TIM (*.tim *.txt)")
        if files:
            self.add_weather_files(files)

    def _weather_scan_dir(self) -> None:
        folder = QFileDialog.getExistingDirectory(self, "扫描目录中的 .tim", self.work_dir)
        if folder:
            self.add_weather_files(
                [p for p in scan_directory_files(folder, (".tim", ".txt"))
                 if is_weather_tim_candidate(p)])

    def _weather_clear(self) -> None:
        self._weather_rows.clear()
        self._refresh_weather_table()

    # ── Tab 4: 离线批量导出 ──
    def _build_export_tab(self) -> QWidget:
        tab = QWidget()
        lay = QVBoxLayout(tab)
        lay.setContentsMargins(12, 10, 12, 10)
        lay.setSpacing(8)

        bar = QHBoxLayout()
        btn_scan = QPushButton("🔄 扫描 Vault 可导出综合清单", tab)
        btn_scan.setProperty("role", "primary")
        btn_scan.clicked.connect(self._export_scan_vault)
        self._btn_export_scan = btn_scan
        bar.addWidget(btn_scan)

        btn_sel_all = QPushButton("全选", tab)
        btn_sel_all.clicked.connect(lambda: self._export_set_checked(True))
        bar.addWidget(btn_sel_all)

        btn_sel_none = QPushButton("取消全选", tab)
        btn_sel_none.clicked.connect(lambda: self._export_set_checked(False))
        bar.addWidget(btn_sel_none)

        self._export_overwrite_cb = QCheckBox("同名产物直接覆盖（确认旧交付物可弃）", tab)
        self._export_overwrite_cb.setToolTip(
            "不勾选时，目标目录已有同名产物会报冲突并跳过，不覆盖任何旧文件。")
        bar.addWidget(self._export_overwrite_cb)

        bar.addStretch(1)
        lay.addLayout(bar)

        self._export_table = QTableWidget(tab)
        _configure_table(self._export_table, ["选", "CaseGUID", "可用综合序号", "导出前缀名 (可编辑)", "产物范围", "状态"], 5)
        self._export_table.setColumnWidth(1, 270)
        self._export_table.setColumnWidth(2, 130)
        self._export_table.setColumnWidth(3, 190)
        self._export_table.setColumnWidth(4, 150)
        lay.addWidget(self._export_table, 1)
        return tab

    def _export_scan_vault(self) -> None:
        if self._scanning_vault:
            return
        vault = self._vault_combo.currentText().strip()
        self._scanning_vault = True
        self._btn_export_scan.setEnabled(False)
        self._summary_lbl.setText("正在扫描 Vault…")

        def _worker() -> None:
            try:
                import mup_offline_export as moe
                import mup_vault_export as mve
                v_root = vault or str(mve.resolve_vault_root())
                cases = moe.list_vault_cases(v_root)
                self._scan_q.put(("ok", cases))
            except Exception as exc:  # noqa: BLE001
                self._scan_q.put(("err", str(exc)))

        threading.Thread(target=_worker, daemon=True).start()
        if not self._scan_timer.isActive():
            self._scan_timer.start()

    def _drain_scan_queue(self) -> None:
        while True:
            try:
                kind, payload = self._scan_q.get_nowait()
            except queue.Empty:
                break
            self._scanning_vault = False
            self._btn_export_scan.setEnabled(True)
            if kind == "err":
                self._summary_lbl.setText(f"扫描 Vault 失败：{payload}")
                QMessageBox.critical(self, "扫描失败", f"读取 Vault 综合清单失败：\n{payload}")
            else:
                cases = payload or []
                self._export_rows = []
                for idx, c in enumerate(cases):
                    syns = sorted(c.get("syntheses") or [])
                    guid = str(c.get("case") or "")
                    self._export_rows.append({
                        "checked": False,
                        "case_guid": guid,
                        "syntheses": syns,
                        "prefix": f"export_{idx + 1:02d}_{guid[:8]}",
                        "products_mode": "all",
                        "status": "待导出",
                    })
                self._refresh_export_table()
                self._summary_lbl.setText(f"Vault 扫描完成：共 {len(self._export_rows)} 个可导出 Case")
        if not self._scanning_vault and self._scan_timer.isActive():
            self._scan_timer.stop()

    def _refresh_export_table(self) -> None:
        t = self._export_table
        t.setUpdatesEnabled(False)
        try:
            t.setRowCount(len(self._export_rows))
            for r, row in enumerate(self._export_rows):
                t.setItem(r, 0, _make_check_item(row["checked"]))
                cg = QTableWidgetItem(row["case_guid"])
                cg.setFlags(cg.flags() & ~Qt.ItemFlag.ItemIsEditable)
                t.setItem(r, 1, cg)
                syns = QTableWidgetItem(", ".join(str(s) for s in row["syntheses"]))
                syns.setFlags(syns.flags() & ~Qt.ItemFlag.ItemIsEditable)
                t.setItem(r, 2, syns)
                t.setItem(r, 3, QTableWidgetItem(row["prefix"]))
                cb = QComboBox(t)
                cb.addItem("全套五件套", "all")
                cb.addItem("仅总表+IEC", "basic")
                cb.currentIndexChanged.connect(lambda _i, rr=r, box=cb: self._export_on_mode(rr, box))
                t.setCellWidget(r, 4, cb)
                _set_status_cell(t, r, 5, row["status"], "muted")
        finally:
            t.setUpdatesEnabled(True)

    def _export_on_mode(self, row_idx: int, box: QComboBox) -> None:
        if 0 <= row_idx < len(self._export_rows):
            self._export_rows[row_idx]["products_mode"] = box.currentData()

    def _export_set_checked(self, val: bool) -> None:
        for r, row in enumerate(self._export_rows):
            row["checked"] = val
            item = self._export_table.item(r, 0)
            if item is not None:
                item.setCheckState(Qt.CheckState.Checked if val else Qt.CheckState.Unchecked)

    # ── 底部执行区与后台调度 ──
    def _build_footer(self) -> QHBoxLayout:
        lay = QHBoxLayout()
        lay.setSpacing(10)

        self._progress = QProgressBar(self)
        self._progress.setMinimumWidth(220)
        self._progress.setValue(0)
        lay.addWidget(self._progress)

        self._summary_lbl = QLabel("就绪：添加文件或扫描清单后点击执行。", self)
        self._summary_lbl.setProperty("role", "muted")
        lay.addWidget(self._summary_lbl, 1)

        self._btn_stop = QPushButton("⏹ 停止", self)
        self._btn_stop.setEnabled(False)
        self._btn_stop.clicked.connect(self._on_stop)
        lay.addWidget(self._btn_stop)

        self._btn_run = QPushButton("▶ 执行当前页签批量任务", self)
        self._btn_run.setProperty("role", "primary")
        self._btn_run.clicked.connect(self._on_run)
        lay.addWidget(self._btn_run)

        btn_close = QPushButton("关闭", self)
        btn_close.clicked.connect(self._on_close_clicked)
        lay.addWidget(btn_close)
        return lay

    def _sync_edits_from_table(self, tab_idx: int) -> None:
        if tab_idx == self.TAB_GIS:
            for r, row in enumerate(self._gis_rows):
                c0 = self._gis_table.item(r, 0)
                row["checked"] = c0.checkState() == Qt.CheckState.Checked if c0 else True
                c3 = self._gis_table.item(r, 3)
                row["title"] = c3.text().strip() if c3 else row["title"]
                c4 = self._gis_table.item(r, 4)
                try:
                    row["epsg"] = int(float(c4.text().strip())) if (c4 and c4.text().strip()) else 0
                except ValueError:
                    row["epsg"] = 0
        elif tab_idx == self.TAB_TURBINE:
            for r, row in enumerate(self._wtg_rows):
                c0 = self._wtg_table.item(r, 0)
                row["checked"] = c0.checkState() == Qt.CheckState.Checked if c0 else True
                c2 = self._wtg_table.item(r, 2)
                row["name"] = c2.text().strip() if c2 else row["name"]
                c3 = self._wtg_table.item(r, 3)
                row["model"] = c3.text().strip() if c3 else row["model"]
                c4 = self._wtg_table.item(r, 4)
                row["version_name"] = c4.text().strip() if c4 else row["version_name"]
        elif tab_idx == self.TAB_WEATHER:
            for r, row in enumerate(self._weather_rows):
                c0 = self._weather_table.item(r, 0)
                row["checked"] = c0.checkState() == Qt.CheckState.Checked if c0 else True
                for col_i, key in ((1, "name"), (2, "lon"), (3, "lat"), (4, "elev"), (5, "height")):
                    cell = self._weather_table.item(r, col_i)
                    if cell is not None:
                        row[key] = cell.text().strip()
        elif tab_idx == self.TAB_EXPORT:
            for r, row in enumerate(self._export_rows):
                c0 = self._export_table.item(r, 0)
                row["checked"] = c0.checkState() == Qt.CheckState.Checked if c0 else False
                c3 = self._export_table.item(r, 3)
                if c3 is not None:
                    row["prefix"] = c3.text().strip()

    def _on_run(self) -> None:
        if self._running:
            return
        tab_idx = self._tabs.currentIndex()
        self._sync_edits_from_table(tab_idx)

        db = self._db_combo.currentText().strip()
        vault = self._vault_combo.currentText().strip()
        out_root = self._out_edit.text().strip() or os.path.abspath("batch_tools_out")
        apply_flag = bool(self._apply_cb.isChecked())
        allow_prod = bool(self._allow_prod_cb.isChecked())
        on_existing = str(self._policy_combo.currentData() or "fail")
        export_overwrite = bool(self._export_overwrite_cb.isChecked())

        rows_map = {
            self.TAB_GIS: (self._gis_rows, self._gis_table, 6),
            self.TAB_TURBINE: (self._wtg_rows, self._wtg_table, 6),
            self.TAB_WEATHER: (self._weather_rows, self._weather_table, 7),
            self.TAB_EXPORT: (self._export_rows, self._export_table, 5),
        }
        all_rows, table, status_col = rows_map[tab_idx]
        selected = [(i, row) for i, row in enumerate(all_rows) if row.get("checked")]
        if not selected:
            QMessageBox.information(self, "提示", "请先勾选至少一条要执行的记录。")
            return

        if tab_idx != self.TAB_EXPORT:
            if not db:
                QMessageBox.warning(self, "缺少目标库", "请先在顶部填写目标库名。")
                return
            is_prod = bool(self._prod_checker(db)) if self._prod_checker else False
            if apply_flag and is_prod:
                if not allow_prod:
                    QMessageBox.critical(
                        self, "拒绝写入主库",
                        f"目标库 {db} 为生产主库，默认只读。\n请勾选「允许写入主库」后再执行，或改用副本库。")
                    return
                if self._prod_confirmer is not None and not self._prod_confirmer(db):
                    self._summary_lbl.setText("已取消写入主库。")
                    return

        self._running = True
        self._cancel_event.clear()
        self._btn_run.setEnabled(False)
        self._btn_stop.setEnabled(True)
        self._progress.setMaximum(len(selected))
        self._progress.setValue(0)
        if tab_idx == self.TAB_EXPORT:
            self._summary_lbl.setText(
                "导出中（{}）…".format("覆盖同名产物" if export_overwrite
                                       else "遇到同名产物将报冲突"))
        else:
            self._summary_lbl.setText(f"正在处理 0 / {len(selected)} 项…")

        for orig_idx, _ in selected:
            _set_status_cell(table, orig_idx, status_col, "排队中…", "running")

        def _worker():
            payload_items = [row for _, row in selected]

            def _on_item(pos: int, res_dict: dict):
                orig_idx = selected[pos][0]
                self._event_q.put(("item", tab_idx, status_col, orig_idx, pos + 1, len(selected), res_dict))

            try:
                if tab_idx == self.TAB_GIS:
                    execute_gis_batch(
                        payload_items, db=db, vault_root=vault, apply=apply_flag,
                        allow_prod=allow_prod, on_existing=on_existing,
                        out_root=out_root, progress_cb=_on_item,
                        cancel_flag=self._cancel_event)
                elif tab_idx == self.TAB_TURBINE:
                    execute_turbine_batch(
                        payload_items, db=db, apply=apply_flag,
                        allow_prod=allow_prod, on_existing=on_existing,
                        out_root=out_root, progress_cb=_on_item,
                        cancel_flag=self._cancel_event)
                elif tab_idx == self.TAB_WEATHER:
                    execute_weather_batch(
                        payload_items, db=db, vault_root=vault, apply=apply_flag,
                        allow_prod=allow_prod, on_existing=on_existing,
                        out_root=out_root, progress_cb=_on_item,
                        cancel_flag=self._cancel_event)
                else:
                    execute_export_batch(
                        payload_items, out_root=out_root, vault_root=vault,
                        overwrite=export_overwrite,
                        progress_cb=_on_item,
                        cancel_flag=self._cancel_event)
            except Exception as exc:  # noqa: BLE001
                self._event_q.put(("fatal", str(exc)))
            finally:
                self._event_q.put(("done", tab_idx, len(selected)))

        self._timer.start(80)
        threading.Thread(target=_worker, daemon=True).start()

    def _drain_events(self) -> None:
        tables = {
            self.TAB_GIS: self._gis_table,
            self.TAB_TURBINE: self._wtg_table,
            self.TAB_WEATHER: self._weather_table,
            self.TAB_EXPORT: self._export_table,
        }
        while True:
            try:
                ev = self._event_q.get_nowait()
            except queue.Empty:
                break
            kind = ev[0]
            if kind == "item":
                _, tab_idx, status_col, orig_idx, done_n, total_n, res_dict = ev
                tbl = tables[tab_idx]
                ok = bool(res_dict.get("ok"))
                code = str(res_dict.get("code") or "")
                tone = "muted" if code == "skipped" else ("ok" if ok else "error")
                msg = str(res_dict.get("message") or ("完成" if ok else "失败"))
                _set_status_cell(tbl, orig_idx, status_col, msg, tone)
                self._progress.setValue(done_n)
                self._summary_lbl.setText(f"已完成 {done_n} / {total_n} 项")
            elif kind == "fatal":
                self._summary_lbl.setText(f"批量任务异常：{ev[1]}")
            elif kind == "done":
                self._timer.stop()
                self._running = False
                self._btn_run.setEnabled(True)
                self._btn_stop.setEnabled(False)
                if self._cancel_event.is_set():
                    self._summary_lbl.setText("批量任务已按请求停止。")

    def _on_stop(self) -> None:
        self._cancel_event.set()
        self._btn_stop.setEnabled(False)
        self._summary_lbl.setText("正在停止（当前条目完成后停止）…")

    def _on_close_clicked(self) -> None:
        if self._running:
            QMessageBox.information(self, "正在运行", "批量任务正在运行，请先点「停止」或等待完成。")
            return
        self.accept()

    def closeEvent(self, event) -> None:
        """运行中不许直接销毁：后台线程仍在往控件写状态。"""
        if self._running:
            QMessageBox.information(
                self, "正在运行", "批量任务正在运行，请先点「停止」或等待完成。")
            event.ignore()
            return
        event.accept()


# ── 单步 CFD / 综合发送弹窗（PySide6） ────────────────────────────────────────
class SendComputeDialogQt(QDialog):
    """分步执行单步发算对话框（支持 CFD 与 综合计算，复用 mup_send_host）。"""

    def __init__(self, parent, *, kind: str = "cfd",
                 default_db: str = "",
                 db_candidates: Optional[list[str]] = None,
                 default_site: str = "",
                 login_name: str = "",
                 prod_checker: Optional[Callable[[str], bool]] = None,
                 prod_confirmer: Optional[Callable[[str], bool]] = None,
                 theme: Optional[dict] = None) -> None:
        _qt_theme.ensure_qapplication()
        super().__init__(_qt_theme.qt_parent_or_none(parent))
        self.kind = "wra" if kind == "wra" else "cfd"
        self._login_name = login_name or os.environ.get("USERNAME", "") or "admin"
        self._prod_checker = prod_checker
        self._prod_confirmer = prod_confirmer
        self._running = False
        self._closing = False
        self._cancel_event = threading.Event()
        self._event_q: queue.Queue = queue.Queue()
        self._timer = QTimer(self)
        self._timer.timeout.connect(self._drain_events)
        self._subjects: list[str] = []

        label_title = "🚀 单步发送 CFD 计算" if self.kind == "cfd" else "🚀 单步发送综合计算"
        self.setWindowTitle(label_title)
        self.resize(860, 600)
        self.setMinimumSize(720, 480)
        self.setStyleSheet(_qt_theme.build_light_dialog_stylesheet(theme))

        root = QVBoxLayout(self)
        root.setContentsMargins(16, 14, 16, 14)
        root.setSpacing(10)

        top = QFrame(self)
        top.setProperty("role", "card")
        top_lay = QVBoxLayout(top)
        top_lay.setContentsMargins(14, 10, 14, 10)
        top_lay.setSpacing(8)

        r1 = QHBoxLayout()
        r1.addWidget(QLabel("目标库：", top))
        self._db_combo = QComboBox(top)
        self._db_combo.setEditable(True)
        self._db_combo.setMinimumWidth(220)
        seen = []
        for item in [default_db, *(db_candidates or [])]:
            t = str(item or "").strip()
            if t and t not in seen:
                seen.append(t)
        self._db_combo.addItems(seen)
        if default_db:
            self._db_combo.setCurrentText(default_db)
        r1.addWidget(self._db_combo)

        r1.addWidget(QLabel("站点/工况：", top))
        self._case_combo = QComboBox(top)
        self._case_combo.setEditable(True)
        self._case_combo.setMinimumWidth(210)
        self._case_edit = self._case_combo.lineEdit()
        self._case_edit.setText(default_site)
        self._case_edit.setPlaceholderText("站点名或工况名（或点右侧列出）")
        r1.addWidget(self._case_combo, 1)

        btn_list_cases = QPushButton("↻ 列出工况", top)
        btn_list_cases.clicked.connect(self._on_load_cases)
        self._btn_list_cases = btn_list_cases
        r1.addWidget(btn_list_cases)

        btn_probe = QPushButton("🔍 预检待算对象", top)
        btn_probe.setProperty("role", "primary")
        btn_probe.clicked.connect(self._on_probe)
        self._btn_probe = btn_probe
        r1.addWidget(btn_probe)
        top_lay.addLayout(r1)

        r2 = QHBoxLayout()
        self._apply_cb = QCheckBox("真正提交集群计算 (Apply；取消则为仅预检演练)", top)
        self._apply_cb.setChecked(False)
        r2.addWidget(self._apply_cb)
        r2.addStretch(1)
        self._hint_lbl = QLabel("提示：已有计算结果的对象会被自动跳过；WRA 会先验证 CFD 已完成。", top)
        self._hint_lbl.setProperty("role", "muted")
        r2.addWidget(self._hint_lbl)
        top_lay.addLayout(r2)
        root.addWidget(top)

        self._table = QTableWidget(self)
        _configure_table(self._table, ["选", "对象 ID / 名称", "预检状态", "说明"], 3)
        self._table.setColumnWidth(1, 220)
        self._table.setColumnWidth(2, 130)
        root.addWidget(self._table, 1)

        self._log_box = QPlainTextEdit(self)
        self._log_box.setReadOnly(True)
        self._log_box.setFixedHeight(120)
        self._log_box.setFont(QFont("Consolas", 9))
        root.addWidget(self._log_box)

        foot = QHBoxLayout()
        self._status_lbl = QLabel("请点击「预检待算对象」查询库内状态。", self)
        self._status_lbl.setProperty("role", "muted")
        foot.addWidget(self._status_lbl, 1)

        self._btn_send = QPushButton("▶ 执行发送", self)
        self._btn_send.setProperty("role", "primary")
        self._btn_send.clicked.connect(self._on_send)
        foot.addWidget(self._btn_send)

        btn_close = QPushButton("关闭", self)
        btn_close.clicked.connect(self._on_close)
        foot.addWidget(btn_close)
        root.addLayout(foot)

    def _on_load_cases(self) -> None:
        db = self._db_combo.currentText().strip()
        if not db:
            QMessageBox.information(self, "提示", "请先填写目标库。")
            return
        self._btn_list_cases.setEnabled(False)
        self._status_lbl.setText("正在列出工况…")

        def _worker():
            try:
                import mup_project_readback as mpr
                res = mpr.read_project_tree(db)
                names: list[str] = []
                for site in (res.data or {}).get("sites") or []:
                    sname = str(site.get("name") or "").strip()
                    cases = site.get("cases") or []
                    for c in cases:
                        cname = str(c.get("name") or "").strip()
                        if cname and cname not in names:
                            names.append(cname)
                    if not cases and sname and sname not in names:
                        names.append(sname)
                self._event_q.put(("cases", names, db))
            except Exception as exc:  # noqa: BLE001
                self._event_q.put(("cases_err", str(exc)))

        self._timer.start(100)
        threading.Thread(target=_worker, daemon=True).start()

    def _query_case_subjects(self, db: str, case_name: str) -> list[dict[str, Any]]:
        import mup_send_host as msh
        import mup_environment_library as mel

        lit = msh.mw._sql_text(case_name)
        id_lit = msh.mw._sql_literal(case_name)
        if self.kind == "cfd":
            sql = (
                "SELECT CAST(co.Id AS nvarchar(36)), {desc}, CAST(cs.Id AS nvarchar(36)), "
                "{cname}, {sname}, ISNULL(CAST(cfd.Direction AS varchar(16)),''), "
                "ISNULL(CAST(cfd.Stability AS varchar(16)),'') "
                "FROM dbo.ComputationObject co "
                "INNER JOIN dbo.CFD cfd ON cfd.Id = co.CFD_Id "
                "INNER JOIN dbo.Cases cs ON cs.Id = co.Parent_Id "
                "INNER JOIN dbo.Sites s ON s.Id = cs.Parent_Id "
                "WHERE co.Discriminator = 'DASCFDObject' "
                "AND (s.Name = {lit} OR cs.Name = {lit} OR cs.Id = {id_lit}) "
                "ORDER BY cs.Name, cfd.Direction, co.Id;"
            ).format(
                desc=mel.sql_text_expr("cfd.Description"),
                cname=mel.sql_text_expr("cs.Name"),
                sname=mel.sql_text_expr("s.Name"),
                lit=lit,
                id_lit=id_lit,
            )
            rows = msh.mw._query_rows(db, sql) or []
            out = []
            for r in rows:
                r = list(r) + [""] * (7 - len(r))
                if str(r[0]).strip():
                    label = str(r[1]).strip() or f"CFD Dir={r[5]}° Stab={r[6]}"
                    out.append({
                        "id": str(r[0]).strip(),
                        "name": label,
                        "case_id": str(r[2]).strip(),
                        "case_name": str(r[3]).strip(),
                        "site_name": str(r[4]).strip(),
                    })
            return out

        sql = (
            "SELECT CAST(w.Id AS nvarchar(36)), {wname}, CAST(cs.Id AS nvarchar(36)), "
            "{cname}, {sname}, ISNULL(CAST(w.SynthesisNumber AS varchar(16)),'') "
            "FROM dbo.WRAAnalysis w "
            "INNER JOIN dbo.ComputationObject co ON co.Id = w.ComputationObject_Id "
            "INNER JOIN dbo.Cases cs ON cs.Id = co.Parent_Id "
            "INNER JOIN dbo.Sites s ON s.Id = cs.Parent_Id "
            "WHERE (s.Name = {lit} OR cs.Name = {lit} OR cs.Id = {id_lit}) "
            "ORDER BY cs.Name, w.SynthesisNumber, w.Name;"
        ).format(
            wname=mel.sql_text_expr("w.Name"),
            cname=mel.sql_text_expr("cs.Name"),
            sname=mel.sql_text_expr("s.Name"),
            lit=lit,
            id_lit=id_lit,
        )
        rows = msh.mw._query_rows(db, sql) or []
        out = []
        for r in rows:
            r = list(r) + [""] * (6 - len(r))
            if str(r[0]).strip():
                label = str(r[1]).strip() or f"综合#{r[5]}"
                out.append({
                    "id": str(r[0]).strip(),
                    "name": label,
                    "case_id": str(r[2]).strip(),
                    "case_name": str(r[3]).strip(),
                    "site_name": str(r[4]).strip(),
                })
        return out

    def _format_preflight_summary(self, pre: dict[str, Any]) -> tuple[bool, bool, str]:
        ok = bool(pre.get("ok"))
        skip = bool(pre.get("alreadyHasResults"))
        failed = [c for c in (pre.get("checks") or []) if not c.get("ok")]
        warnings = [str(w) for w in (pre.get("warnings") or []) if str(w).strip()]
        if skip:
            msg = "已有计算结果，按红线自动跳过"
        elif ok:
            msg = "所有预检通过（可发送）"
        elif failed:
            msg = "；".join(
                f"{c.get('name')}: {c.get('detail') or c.get('value') or '未通过'}"
                for c in failed[:3]
            )
        else:
            msg = "；".join(warnings[:2]) or "预检未通过"
        if ok and warnings:
            msg += f"（提示: {warnings[0]}）"
        return ok, skip, msg

    def _on_probe(self) -> None:
        db = self._db_combo.currentText().strip()
        case_name = self._case_edit.text().strip()
        if not db or not case_name:
            QMessageBox.information(self, "提示", "请先填写目标库与站点/工况名。")
            return
        self._btn_probe.setEnabled(False)
        self._status_lbl.setText("预检中…")

        def _worker():
            try:
                import mup_send_host as msh
                objs = self._query_case_subjects(db, case_name)
                subjects: list[tuple[str, str, str, bool, bool, str]] = []
                for obj in objs:
                    sid = obj["id"]
                    name = obj["name"]
                    case_token = obj.get("case_id") or obj.get("case_name") or case_name
                    if self.kind == "cfd":
                        pre = msh.cfd_preflight(msh.mw._query_rows, db, case_token, sid, apply=False)
                    else:
                        pre = msh.wra_preflight(msh.mw._query_rows, db, case_token, sid, apply=False, wait_once=True)
                    ok, skip, msg = self._format_preflight_summary(pre)
                    subjects.append((sid, name, case_token, ok, skip, msg))
                self._event_q.put(("probe", subjects, objs, db))
            except Exception as exc:  # noqa: BLE001
                self._event_q.put(("probe_err", str(exc)))

        self._timer.start(100)
        threading.Thread(target=_worker, daemon=True).start()

    def _apply_probe_rows(self, subjects: list[tuple], objs: list[dict[str, Any]]) -> None:
        self._table.setRowCount(len(subjects))
        self._subjects = []
        for r, (sid, name, case_token, ok, skip, msg) in enumerate(subjects):
            obj = objs[r] if r < len(objs) else {}
            obj_case_name = str(obj.get("case_name") or "").strip()
            can_send = bool(ok) and not skip
            self._table.setItem(r, 0, _make_check_item(can_send))
            case_prefix = f"[{obj_case_name}] " if obj_case_name else ""
            it_name = QTableWidgetItem(f"{case_prefix}{name} ({sid[:8]})")
            it_name.setFlags(it_name.flags() & ~Qt.ItemFlag.ItemIsEditable)
            self._table.setItem(r, 1, it_name)
            if skip:
                _set_status_cell(self._table, r, 2, "已有结果(跳过)", "muted")
            elif ok:
                _set_status_cell(self._table, r, 2, "可发送", "ok")
            else:
                _set_status_cell(self._table, r, 2, "阻塞", "error")
            it_msg = QTableWidgetItem(msg)
            it_msg.setFlags(it_msg.flags() & ~Qt.ItemFlag.ItemIsEditable)
            self._table.setItem(r, 3, it_msg)
            self._subjects.append({"id": sid, "case_id": case_token, "case_name": obj_case_name or case_token})

    def _on_send(self) -> None:
        if self._running:
            return
        db = self._db_combo.currentText().strip()
        case_name = self._case_edit.text().strip()
        chosen_rows: list[dict[str, str]] = []
        for r in range(self._table.rowCount()):
            c0 = self._table.item(r, 0)
            if c0 is not None and c0.checkState() == Qt.CheckState.Checked and r < len(self._subjects):
                item = self._subjects[r]
                if isinstance(item, dict):
                    chosen_rows.append(item)
                else:
                    chosen_rows.append({"id": str(item), "case_id": case_name, "case_name": case_name})
        if not chosen_rows:
            QMessageBox.information(self, "提示", "请先预检并勾选至少一个可发送对象。")
            return
        case_tokens = {row["case_id"] for row in chosen_rows if row.get("case_id")}
        if len(case_tokens) > 1:
            QMessageBox.warning(self, "跨工况限制", "每次批量发送只能选择同一工况（Case）下的对象，请分开勾发。")
            return
        resolved_case = next(iter(case_tokens), case_name)
        chosen = [row["id"] for row in chosen_rows]

        apply_flag = bool(self._apply_cb.isChecked())
        if apply_flag and self._prod_checker and self._prod_checker(db):
            if self._prod_confirmer and not self._prod_confirmer(db):
                return

        self._running = True
        self._btn_send.setEnabled(False)
        self._status_lbl.setText("正在执行发送宿主…")

        def _worker():
            try:
                import mup_send_host as msh
                mode = msh.MODE_APPLY if apply_flag else msh.MODE_DRY_RUN
                res = msh.run_send_batch(
                    self.kind, db=db, case=resolved_case, subjects=chosen,
                    login=self._login_name, mode=mode,
                    on_event=lambda ev: self._event_q.put(("ev", ev)),
                    cancel_check=self._cancel_event.is_set,
                )
                self._event_q.put(("done", res))
            except Exception as exc:  # noqa: BLE001
                self._event_q.put(("err", str(exc)))

        self._timer.start(100)
        threading.Thread(target=_worker, daemon=True).start()

    def _stop_timer_if_idle(self) -> None:
        if (not self._running
                and self._btn_list_cases.isEnabled()
                and self._btn_probe.isEnabled()):
            self._timer.stop()

    def _drain_events(self) -> None:
        while True:
            try:
                ev = self._event_q.get_nowait()
            except queue.Empty:
                break
            if ev[0] == "ev":
                payload = ev[1]
                if isinstance(payload, dict):
                    line = " | ".join(f"{k}={v}" for k, v in payload.items() if v not in (None, ""))
                else:
                    line = str(payload)
                self._log_box.appendPlainText(line)
            elif ev[0] == "cases":
                _, names, db = ev
                self._btn_list_cases.setEnabled(True)
                self._stop_timer_if_idle()
                cur = self._case_edit.text().strip()
                self._case_combo.clear()
                self._case_combo.addItems(names)
                if cur:
                    self._case_edit.setText(cur)
                elif names:
                    self._case_combo.setCurrentIndex(0)
                self._status_lbl.setText(f"已从 {db} 列出 {len(names)} 个可选工况/站点。")
            elif ev[0] == "cases_err":
                self._btn_list_cases.setEnabled(True)
                self._stop_timer_if_idle()
                self._status_lbl.setText(f"列出工况失败：{ev[1]}")
                QMessageBox.warning(self, "列出工况失败", str(ev[1]))
            elif ev[0] == "probe":
                _, subjects, objs, _db = ev
                self._btn_probe.setEnabled(True)
                self._stop_timer_if_idle()
                self._apply_probe_rows(subjects, objs)
                self._status_lbl.setText(f"共找到 {len(subjects)} 个对象。")
            elif ev[0] == "probe_err":
                self._btn_probe.setEnabled(True)
                self._stop_timer_if_idle()
                self._status_lbl.setText(f"预检失败：{ev[1]}")
                QMessageBox.critical(self, "预检失败", str(ev[1]))
            elif ev[0] == "err":
                self._running = False
                self._btn_send.setEnabled(True)
                self._stop_timer_if_idle()
                self._status_lbl.setText(f"发送失败：{ev[1]}")
            elif ev[0] == "done":
                self._running = False
                self._btn_send.setEnabled(True)
                self._stop_timer_if_idle()
                res = ev[1]
                ok = bool(res.get("ok")) if isinstance(res, dict) else False
                msg = str(res.get("reason") or res.get("message") or ("完成" if ok else "失败")) if isinstance(res, dict) else str(res)
                self._status_lbl.setText(f"发送结束：{msg}")

    def _request_close(self) -> None:
        """运行中关窗的统一门：先问，再置 cancel，最后 accept。"""
        if getattr(self, "_closing", False):
            return
        if self._running:
            answer = QMessageBox.question(
                self, "发送进行中",
                "发送仍在进行。关闭窗口会请求停止宿主；已提交的 HPC 作业可能仍在集群运行。\n继续关闭？",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No)
            if answer != QMessageBox.StandardButton.Yes:
                return
            self._cancel_event.set()
        self._closing = True
        self.accept()

    def reject(self) -> None:
        self._request_close()

    def closeEvent(self, event) -> None:
        if getattr(self, "_closing", False):
            event.accept()
            return
        self._request_close()
        event.ignore()

    def _on_close(self) -> None:
        self._request_close()


def open_batch_tools_workbench_qt(parent, **kwargs) -> BatchToolsWorkbenchQt:
    dlg = BatchToolsWorkbenchQt(parent, **kwargs)
    dlg.exec()
    return dlg


def open_send_compute_qt(parent, **kwargs) -> SendComputeDialogQt:
    dlg = SendComputeDialogQt(parent, **kwargs)
    dlg.exec()
    return dlg
