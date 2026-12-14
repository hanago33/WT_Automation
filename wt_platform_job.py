# encoding: utf-8
"""平台信号作业适配层：平台 API 下载输入 → 本地全链 → 上传 101-106 → 解析/保存机型。

本模块把《平台自动化执行实现》v2.0 的步骤 3–7 接到既有
``wt_intranet_job.run_job`` 上：

    平台流程完成信号（由 wt_intranet_server 接收）
        → 4.2 文件清单 + 4.3/4.4 下载 50/51/18/55 到 00-原始输入/平台文件/
        → 4.5 订正测风数据任务（全部测风塔、两种方法）
        → 4.6 湍流矩阵任务（逐塔，复制为 <塔>-TI.txt / <塔>-TISD.txt）
        → 既有原始输入预检 / 03-WT输入构建 / 全链 / 6 件交付物
        → 4.7 上传 101-106（同分类已有文件先 4.8 删除）
        → 4.9 解析机型 → 4.10 默认保存全部机型

安全：
    · BASE_URL / X-API-Key 只在执行机本地自动模式配置里，不写作业体；
    · 日志/报告只记相对路径与接口状态，不记密钥与签名 URL query。
"""

from __future__ import annotations

import os
import shutil
from pathlib import Path
from typing import Any, Callable, Optional

import wt_intranet_job as job

# 平台可下载分类（固定顺序）
PLATFORM_DOWNLOAD_CATEGORIES = (50, 51, 18, 55)

# 本地交付物 role → 平台上传 filePathId / 说明
PLATFORM_UPLOAD_MAP = (
    (101, "synthesis_1_summary", "WT计算数据表（综合1总表）"),
    (102, "synthesis_1_iec", "IEC疲劳载荷湍流表（m=1）"),
    (103, "synthesis_2_iec", "IEC疲劳载荷湍流表（m=4）"),
    (104, "synthesis_3_iec", "IEC疲劳载荷湍流表（m=10）"),
    (105, "synthesis_1_frequency", "风频矩阵"),
    (106, "synthesis_1_turbulence", "湍流矩阵"),
)
PLATFORM_REQUIRED_UPLOADS = (101, 102, 105, 106)

DEFAULT_PLATFORM_TASK_TIMEOUT_MIN = 30.0
DEFAULT_PLATFORM_TASK_POLL_SECONDS = 2.0
DEFAULT_PLATFORM_DOWNLOAD_TIMEOUT_SECONDS = 1800.0


class PlatformJobError(job.IntranetJobError):
    """平台适配层错误（内部统一转为 JobFailure/JobBlocked）。"""


def _project_identity(spec: job.JobSpec) -> tuple[str, str]:
    platform = dict(spec.platform or {})
    project_id = str(platform.get("projectId") or "").strip()
    version = str(platform.get("projectVersion") or "").strip()
    if not project_id or not version:
        raise job.JobFailure(
            job.STAGE_FETCHING_INPUT,
            "平台作业缺少 projectId/projectVersion",
            "平台流程完成信号必须包含 projectId 与 projectVersion")
    return project_id, version


def _client_from_config(config: dict, stage: str, client=None):
    if client is not None:
        return client
    import wt_platform_client as platform_client
    base_url = str(config.get("platform_base_url") or "").strip()
    api_key = str(config.get("platform_api_key") or "").strip()
    if not base_url or not api_key:
        raise job.JobFailure(
            stage, "平台接口配置缺失",
            "请在自动模式设置中填写平台 API 基址与 X-API-Key")
    try:
        return platform_client.PlatformClient(
            base_url, api_key,
            timeout=float(config.get("platform_timeout_seconds")
                          or platform_client.DEFAULT_TIMEOUT),
            download_timeout=float(
                config.get("platform_download_timeout_seconds")
                or DEFAULT_PLATFORM_DOWNLOAD_TIMEOUT_SECONDS),
            poll_interval=float(
                config.get("platform_task_poll_seconds")
                if config.get("platform_task_poll_seconds") is not None
                else DEFAULT_PLATFORM_TASK_POLL_SECONDS),
        )
    except ValueError as exc:
        raise job.JobFailure(stage, "平台接口配置无效", str(exc)) from exc


def _check_cancel(cancel_check: Optional[Callable[[], bool]]) -> None:
    if cancel_check is not None and cancel_check():
        raise job.JobCanceled("作业已被取消")


def _status(status_cb, stage: str, message: str) -> None:
    if status_cb is None:
        return
    try:
        status_cb(stage, message)
    except TypeError:
        status_cb(stage, message, None, None)


def _relative(path: Path, root: Path) -> str:
    try:
        return os.path.relpath(str(path), str(root)).replace("\\", "/")
    except ValueError:
        return path.name


def _collect_extracted(root: Path, raw_root: Path, source: str) -> list[dict]:
    files = []
    if not root.is_dir():
        return files
    for path in sorted(root.rglob("*")):
        if path.is_file():
            files.append({
                "name": _relative(path, raw_root),
                "relativePath": _relative(path, root),
                "size": path.stat().st_size,
                "source": source,
            })
    return files


def _tower_tokens_from_raw(raw_root: Path) -> list[str]:
    """订正任务未回传 towerNos 时，从已下载坐标表兜底推断塔名。"""
    try:
        import wt_input_package_builder as builder
        inventory = builder.scan_raw_input(str(raw_root))
        names = []
        for path in inventory.cft_files:
            for row in builder.parse_coordinate_file(path):
                if row.name and row.name not in names:
                    names.append(row.name)
        return names
    except Exception:  # noqa: BLE001 —— 兜底失败就不做矩阵任务
        return []


def fetch_platform_inputs(paths: job.JobPaths, spec: job.JobSpec, config: dict,
                          status_cb=None, cancel_check=None, client=None) -> dict:
    """下载平台输入与可选订正/矩阵数据到 ``package_dir/00-原始输入``。"""
    import wt_platform_client as pc

    project_id, version = _project_identity(spec)
    client = _client_from_config(config, job.STAGE_FETCHING_INPUT, client)
    raw_root = paths.package_dir / "00-原始输入"
    if paths.package_dir.exists():
        shutil.rmtree(paths.package_dir)
    raw_root.mkdir(parents=True, exist_ok=True)

    report: dict[str, Any] = {
        "projectId": project_id,
        "projectVersion": version,
        "categories": [],
        "files": [],
        "tasks": {"correctedSeries": None, "matrix": []},
        "warnings": [],
    }
    _check_cancel(cancel_check)
    _status(status_cb, job.STAGE_FETCHING_INPUT,
            "读取平台文件清单（50/51/18/55）")
    try:
        listing = client.list_files(
            project_id, version, PLATFORM_DOWNLOAD_CATEGORIES)
    except pc.PlatformNotFound as exc:
        raise job.JobFailure(
            job.STAGE_FETCHING_INPUT, "平台项目或版本不存在", str(exc)) from exc
    except pc.PlatformError as exc:
        raise job.JobFailure(
            job.STAGE_FETCHING_INPUT, "读取平台文件清单失败", str(exc)) from exc
    job.write_json_atomic(paths.logs / "platform_file_list.json", listing)

    by_id: dict[int, dict] = {}
    for category in listing.get("categories") or []:
        if not isinstance(category, dict):
            continue
        try:
            fid = int(category.get("filePathId"))
        except (TypeError, ValueError):
            continue
        by_id[fid] = category

    for fid in PLATFORM_DOWNLOAD_CATEGORIES:
        _check_cancel(cancel_check)
        category = by_id.get(fid) or {}
        files_meta = category.get("files") \
            if isinstance(category.get("files"), list) else []
        try:
            count = int(category.get("count") if category.get("count")
                        is not None else len(files_meta))
        except (TypeError, ValueError):
            count = len(files_meta)
        if count <= 0 or not files_meta:
            report["categories"].append({
                "filePathId": fid, "skipped": True,
                "reason": "文件清单无文件",
            })
            continue
        name = str(category.get("filePathName") or fid)
        target_dir = raw_root / "平台文件" / "{}_{}".format(
            fid, job._safe_name(name, str(fid), 40))
        _status(status_cb, job.STAGE_FETCHING_INPUT,
                "下载平台文件分类 {}：{}（{} 个文件）".format(
                    fid, name, len(files_meta)))
        try:
            result = client.download_category(
                project_id, version, fid, target_dir, known_files=files_meta)
        except pc.PlatformNotFound:
            report["categories"].append({
                "filePathId": fid, "skipped": True,
                "reason": "平台返回 404（分类无文件）",
            })
            continue
        except pc.PlatformError as exc:
            raise job.JobFailure(
                job.STAGE_FETCHING_INPUT,
                "下载平台文件分类 {} 失败".format(fid), str(exc)) from exc
        if result.get("skipped"):
            report["categories"].append({
                "filePathId": fid, "skipped": True,
                "reason": "平台返回 404（分类无文件）",
            })
            continue
        recorded = []
        for item in result.get("files") or []:
            rel_name = str(item.get("fileName") or "")
            candidate = target_dir / Path(rel_name.replace("\\", "/"))
            entry = {
                "name": _relative(candidate, raw_root),
                "size": int(item.get("size") or 0),
                "source": str(item.get("source") or ""),
            }
            recorded.append(entry)
            report["files"].append(entry)
        report["categories"].append({
            "filePathId": fid,
            "status": int(result.get("status") or 200),
            "kind": result.get("kind") or "files",
            "files": recorded,
        })

    # 4.5 订正后测风塔数据（全部测风塔、两种方法）→ 4.6 湍流矩阵
    tower_nos: list[str] = []
    if bool(config.get("platform_fetch_corrected", True)):
        _check_cancel(cancel_check)
        _status(status_cb, job.STAGE_FETCHING_INPUT,
                "提交平台订正测风数据任务（全部测风塔、两种方法）")
        collected_towers: list[str] = []

        def _on_corrected_progress(data: dict) -> None:
            nonlocal collected_towers
            towers = data.get("towerNos")
            if isinstance(towers, list):
                cleaned = [str(item).strip() for item in towers
                           if str(item).strip()]
                if cleaned:
                    collected_towers = cleaned
            state = str(data.get("status") or "")
            progress = data.get("progress")
            suffix = " {}%".format(progress) if progress is not None else ""
            _status(status_cb, job.STAGE_FETCHING_INPUT,
                    "等待平台订正测风数据任务：{}{}".format(state, suffix))

        try:
            submitted = client.submit_corrected_series(
                project_id, version, tower_nos=[], methods=[])
            task_id = str(submitted.get("taskId") or "").strip()
            if not task_id:
                raise pc.PlatformError("提交订正任务未返回 taskId")
            report["tasks"]["correctedSeries"] = {
                "taskId": task_id, "status": submitted.get("status") or "pending"}
            final = client.wait_task(
                lambda: client.get_corrected_series_task(
                    project_id, version, task_id),
                timeout_s=float(
                    config.get("platform_task_timeout_min")
                    or DEFAULT_PLATFORM_TASK_TIMEOUT_MIN) * 60.0,
                poll_interval=float(
                    config.get("platform_task_poll_seconds")
                    if config.get("platform_task_poll_seconds") is not None
                    else DEFAULT_PLATFORM_TASK_POLL_SECONDS),
                on_progress=_on_corrected_progress,
                cancel_check=cancel_check)
            towers = final.get("towerNos") \
                if isinstance(final.get("towerNos"), list) else []
            tower_nos = [str(item).strip() for item in towers
                         if str(item).strip()] or list(collected_towers)
            _check_cancel(cancel_check)
            zip_path = paths.logs / "platform" / "corrected_series.zip"
            client.download_corrected_series(
                project_id, version, task_id, zip_path)
            target_dir = raw_root / "平台文件" / "订正测风数据"
            if target_dir.exists():
                shutil.rmtree(target_dir)
            extraction = job.safe_extract_zip(zip_path, target_dir)
            extracted = _collect_extracted(
                target_dir, raw_root, "corrected-series")
            report["files"].extend(extracted)
            report["tasks"]["correctedSeries"].update({
                "status": "done",
                "towerNos": tower_nos,
                "archive": _relative(zip_path, paths.root),
                "extracted": int(extraction.get("files") or 0),
            })
        except job.JobCanceled:
            raise
        except pc.PlatformCanceled as exc:
            raise job.JobCanceled("作业已被取消") from exc
        except pc.PlatformNotFound as exc:
            message = "平台订正测风数据接口返回 404：{}".format(exc)
            report["warnings"].append(message)
            if isinstance(report["tasks"].get("correctedSeries"), dict):
                report["tasks"]["correctedSeries"]["status"] = "not_found"
        except pc.PlatformTaskFailed as exc:
            raise job.JobFailure(
                job.STAGE_FETCHING_INPUT, "平台订正测风数据任务失败",
                str(exc)) from exc
        except pc.PlatformTimeout as exc:
            raise job.JobFailure(
                job.STAGE_FETCHING_INPUT, "等待平台订正测风数据任务超时",
                str(exc)) from exc
        except pc.PlatformError as exc:
            raise job.JobFailure(
                job.STAGE_FETCHING_INPUT, "获取平台订正测风数据失败",
                str(exc)) from exc
        except job.IntranetJobError as exc:
            raise job.JobFailure(
                job.STAGE_FETCHING_INPUT, "解压平台订正测风数据失败",
                str(exc)) from exc
    else:
        report["warnings"].append("配置跳过平台订正测风数据任务")

    if not tower_nos:
        tower_nos = _tower_tokens_from_raw(raw_root)

    if bool(config.get("platform_fetch_matrix", True)):
        if not tower_nos:
            report["warnings"].append(
                "未获得测风塔编号，跳过平台湍流矩阵任务")
        else:
            for tower_no in tower_nos:
                _check_cancel(cancel_check)
                _status(status_cb, job.STAGE_FETCHING_INPUT,
                        "提交平台湍流矩阵任务：{}".format(tower_no))
                entry = {"towerNo": tower_no, "status": "pending"}
                report["tasks"]["matrix"].append(entry)
                try:
                    submitted = client.submit_matrix_task(
                        project_id, version, tower_no)
                    task_id = str(submitted.get("taskId") or "").strip()
                    if not task_id:
                        raise pc.PlatformError("提交矩阵任务未返回 taskId")
                    entry["taskId"] = task_id

                    def _on_matrix_progress(data: dict, _tower=tower_no) -> None:
                        state = str(data.get("status") or "")
                        progress = data.get("progress")
                        suffix = " {}%".format(progress) \
                            if progress is not None else ""
                        _status(status_cb, job.STAGE_FETCHING_INPUT,
                                "等待平台湍流矩阵任务（{}）：{}{}".format(
                                    _tower, state, suffix))

                    final = client.wait_task(
                        lambda tid=task_id: client.get_matrix_task(
                            project_id, version, tid),
                        timeout_s=float(
                            config.get("platform_task_timeout_min")
                            or DEFAULT_PLATFORM_TASK_TIMEOUT_MIN) * 60.0,
                        poll_interval=float(
                            config.get("platform_task_poll_seconds")
                            if config.get("platform_task_poll_seconds")
                            is not None
                            else DEFAULT_PLATFORM_TASK_POLL_SECONDS),
                        on_progress=_on_matrix_progress,
                        cancel_check=cancel_check)
                    del final
                    safe_token = job._safe_name(tower_no, "tower", 40)
                    zip_path = paths.logs / "platform" / "matrix_{}.zip".format(
                        safe_token)
                    client.download_matrix_task(
                        project_id, version, task_id, zip_path)
                    target_dir = (
                        raw_root / "平台文件" / "湍流矩阵" / safe_token)
                    if target_dir.exists():
                        shutil.rmtree(target_dir)
                    job.safe_extract_zip(zip_path, target_dir)
                    # 原始 intensity/relative_sd/manifest 原样保留，规范 TI/TISD
                    # 文件名由 wt_platform_weather 统一生成（按原始文件名前缀）。
                    extracted = _collect_extracted(
                        target_dir, raw_root, "matrix")
                    report["files"].extend(extracted)
                    entry.update({
                        "status": "done",
                        "archive": _relative(zip_path, paths.root),
                        "extracted": len(extracted),
                    })
                except job.JobCanceled:
                    raise
                except pc.PlatformCanceled as exc:
                    raise job.JobCanceled("作业已被取消") from exc
                except (pc.PlatformNotFound, pc.PlatformConflict) as exc:
                    message = "平台湍流矩阵任务 {} 不可用：{}".format(
                        tower_no, exc)
                    report["warnings"].append(message)
                    entry.update({"status": "skipped", "reason": str(exc)})
                    continue
                except pc.PlatformTaskFailed as exc:
                    raise job.JobFailure(
                        job.STAGE_FETCHING_INPUT,
                        "平台湍流矩阵任务失败（{}）".format(tower_no),
                        str(exc)) from exc
                except pc.PlatformTimeout as exc:
                    raise job.JobFailure(
                        job.STAGE_FETCHING_INPUT,
                        "等待平台湍流矩阵任务超时（{}）".format(tower_no),
                        str(exc)) from exc
                except pc.PlatformError as exc:
                    raise job.JobFailure(
                        job.STAGE_FETCHING_INPUT,
                        "获取平台湍流矩阵失败（{}）".format(tower_no),
                        str(exc)) from exc
                except job.IntranetJobError as exc:
                    raise job.JobFailure(
                        job.STAGE_FETCHING_INPUT,
                        "解压平台湍流矩阵失败（{}）".format(tower_no),
                        str(exc)) from exc
    else:
        report["warnings"].append("配置跳过平台湍流矩阵任务")

    # 平台气象原始数据 → 规范 tim / TI / TISD（00-原始输入/平台解析/气象数据）
    report["weather"] = {"matched": False}
    try:
        import wt_platform_weather as platform_weather
        weather_report = platform_weather.prepare_platform_weather(raw_root)
    except Exception as exc:  # noqa: BLE001
        raise job.JobFailure(
            job.STAGE_FETCHING_INPUT, "解析平台气象数据失败", str(exc)) from exc
    if isinstance(weather_report, dict) and weather_report.get("matched"):
        job.write_json_atomic(
            paths.logs / "platform_weather_report.json", weather_report)
        report["weather"] = {
            "matched": True,
            "towers": weather_report.get("towers") or [],
            "timCount": len(weather_report.get("timFiles") or []),
            "tiCount": len(weather_report.get("tiFiles") or []),
            "tisdCount": len(weather_report.get("tisdFiles") or []),
            "outputDir": weather_report.get("outputDir") or "",
            "warnings": weather_report.get("warnings") or [],
            "errors": weather_report.get("errors") or [],
        }
        _status(status_cb, job.STAGE_FETCHING_INPUT,
                "平台气象解析完成：tim {} / TI {} / TISD {}".format(
                    report["weather"]["timCount"],
                    report["weather"]["tiCount"],
                    report["weather"]["tisdCount"]))
        if report["weather"]["errors"]:
            raise job.JobFailure(
                job.STAGE_FETCHING_INPUT, "平台气象数据解析失败",
                "；".join(str(item) for item in
                         report["weather"]["errors"][:8]))

    job.write_json_atomic(paths.logs / "platform_input_report.json", report)
    return report


def upload_platform_outputs(paths: job.JobPaths, spec: job.JobSpec, config: dict,
                            deliverables: list[dict], status_cb=None,
                            cancel_check=None, client=None) -> dict:
    """上传 101-106（先删同分类旧文件）→ 解析机型 → 默认保存全部机型。"""
    import wt_platform_client as pc

    project_id, version = _project_identity(spec)
    client = _client_from_config(config, job.STAGE_UPLOADING, client)
    by_role = {
        str(item.get("role") or ""): item
        for item in (deliverables or []) if isinstance(item, dict)
    }
    report: dict[str, Any] = {
        "projectId": project_id,
        "projectVersion": version,
        "files": [],
        "analyze": {},
        "save": {},
    }

    # 先完整校验六件交付物都在，避免上传到一半才发现缺件。
    planned = []
    missing_roles = []
    for fid, role, label in PLATFORM_UPLOAD_MAP:
        item = by_role.get(role)
        if not item:
            missing_roles.append("{}（{}）".format(label, role))
            continue
        canonical = str(item.get("canonical") or "").strip()
        source = paths.delivery_dir / canonical if canonical else Path("")
        if not source.is_file():
            fallback = str(item.get("source") or "")
            source = Path(fallback) if fallback else Path("")
        if not source.is_file():
            missing_roles.append("{}（文件缺失：{}）".format(
                label, canonical or role))
            continue
        planned.append((fid, role, label, canonical or source.name, source))
    if missing_roles:
        raise job.JobFailure(
            job.STAGE_UPLOADING, "缺少平台上传产物",
            "；".join(missing_roles))

    _check_cancel(cancel_check)
    _status(status_cb, job.STAGE_UPLOADING,
            "查询平台已有 WT 文件（101-106）")
    ids = [entry[0] for entry in PLATFORM_UPLOAD_MAP]
    existing: dict[int, list[str]] = {}
    try:
        listing = client.list_files(project_id, version, ids)
    except pc.PlatformNotFound as exc:
        raise job.JobFailure(
            job.STAGE_UPLOADING, "平台项目或版本不存在", str(exc)) from exc
    except pc.PlatformError as exc:
        raise job.JobFailure(
            job.STAGE_UPLOADING, "查询平台已有文件失败", str(exc)) from exc
    for category in listing.get("categories") or []:
        if not isinstance(category, dict):
            continue
        try:
            fid = int(category.get("filePathId"))
        except (TypeError, ValueError):
            continue
        file_ids = []
        for item in category.get("files") or []:
            if isinstance(item, dict) and item.get("fileId"):
                file_ids.append(str(item.get("fileId")))
        existing[fid] = file_ids

    uploaded: set[int] = set()
    for fid, role, label, upload_name, source in planned:
        _check_cancel(cancel_check)
        for old_id in existing.get(fid, []):
            _check_cancel(cancel_check)
            _status(status_cb, job.STAGE_UPLOADING,
                    "删除平台分类 {} 旧文件：{}".format(fid, old_id))
            try:
                client.delete_file(project_id, version, old_id)
            except pc.PlatformError as exc:
                raise job.JobFailure(
                    job.STAGE_UPLOADING, "删除平台旧文件失败",
                    "filePathId={} fileId={}：{}".format(
                        fid, old_id, exc)) from exc
        _check_cancel(cancel_check)
        _status(status_cb, job.STAGE_UPLOADING,
                "上传平台文件 {}：{}".format(fid, label))
        try:
            data = client.upload_file(
                project_id, version, fid, source,
                file_name=upload_name)
        except pc.PlatformError as exc:
            raise job.JobFailure(
                job.STAGE_UPLOADING, "上传平台文件失败",
                "filePathId={}（{}）：{}".format(
                    fid, label, exc)) from exc
        uploaded.add(fid)
        report["files"].append({
            "filePathId": fid,
            "role": role,
            "label": label,
            "fileId": str(data.get("fileId") or ""),
            "fileName": str(data.get("fileName") or upload_name),
            "size": int(data.get("size") or source.stat().st_size),
        })

    missing = sorted(set(PLATFORM_REQUIRED_UPLOADS) - uploaded)
    if missing:
        raise job.JobFailure(
            job.STAGE_UPLOADING, "平台必传文件未全部上传",
            "缺少 filePathId：{}".format("、".join(str(x) for x in missing)))

    _check_cancel(cancel_check)
    _status(status_cb, job.STAGE_UPLOADING, "调用平台解析机型接口")
    try:
        models = client.analyze_models(project_id, version)
    except pc.PlatformConflict as exc:
        raise job.JobFailure(
            job.STAGE_UPLOADING, "平台解析机型前置条件未满足",
            str(exc)) from exc
    except pc.PlatformError as exc:
        raise job.JobFailure(
            job.STAGE_UPLOADING, "平台解析机型失败", str(exc)) from exc
    normalized = [item for item in (models or []) if isinstance(item, dict)]
    report["analyze"] = {
        "count": len(normalized),
        "models": normalized,
    }
    job.write_json_atomic(paths.logs / "platform_upload_report.json", report)

    _check_cancel(cancel_check)
    _status(status_cb, job.STAGE_UPLOADING,
            "调用平台保存机型接口（默认全部，共 {} 个）".format(len(normalized)))
    try:
        client.save_models(project_id, version)
    except pc.PlatformError as exc:
        raise job.JobFailure(
            job.STAGE_UPLOADING, "平台保存机型失败", str(exc)) from exc
    report["save"] = {"mode": "all", "count": len(normalized),
                      "savedAt": job.now_iso()}
    job.write_json_atomic(paths.logs / "platform_upload_report.json", report)
    return report
