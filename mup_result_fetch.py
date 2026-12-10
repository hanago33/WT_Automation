# encoding: utf-8
"""MUP 综合结果文件下载与离线解析 —— 服务器库 + FTP vault 路径。

目的
----
外网本地库里 ``Files.Path`` 直接指向本机磁盘，导出器读路径即可。内网是服务器
库：``Files`` 只有元数据，真实字节在 FTP vault。宿主用 ``MTDFileObject.Resolve(vault)``
（旧版对象回退 ``Save(vault)``）把字节拉到 MUP 本地缓存，之后 ``OpenRead()`` 才能读。
``Save`` 先查 ``NeedsUpload``，冷缓存时可能返回 true 却不下载（2026-11-23 本机观测）。
本模块补上这条链路：

    ① 只读查 ``WRAnalysisResultFiles`` × ``Files``（元数据：Path/Size/Hash/RemoteStatus）
    ② 组装 ``MUP_SEND_FETCH_*`` 环境变量，拉起 ``MupSendHost.exe`` 的
       ``MUP_SEND_KIND=fetch`` 模式（宿主只读：vault → 本地缓存 → 指定目录）
    ③ 逐文件复核：存在、大小 = 库 ``Size``、MD5 = 库 ``Hash``（16 字节）
    ④ 可选 ``--parse``：对下载到本地的 ``.wrp`` 调用 ``mup_offline_export``，
       产出综合/湍流/发电量三份 txt + 综合/IEC 两份 xlsx + manifest

口径
----
  · 本模块不执行任何显式写库 SQL；宿主 fetch 模式不建计算对象、不登录 HPC、
    不 Add、不提交任何作业。``MTDFileObject.Resolve``/``Save`` 是 MUP 框架实现，
    其内部是否顺带更新 ``Files`` 元数据（如缓存/RemoteStatus）未单独观测。
  · 输出目录、宿主日志、事件 JSONL 都由调用方指定；manifest 里不落连接串/
    vault userinfo/口令。
  · 下载后复核失败即 fail-closed，不进入解析；部分成功也会在 receipt 里逐文件
    记录，但整体退出码非 0。
  · 哈希按仓库已验证口径：``Files.Hash`` = 内容的 16 字节 MD5（不是 SHA256）。
    库哈希缺失/形状不识别时记 ``hashStatus=unavailable``，不伪造通过。

用法
----
    # 只下载该综合的全部结果文件
    py -3.11 mup_result_fetch.py --db MUPDB --wra <WRAAnalysis.Id> --out D:\\out\\S1

    # 只取 .wrp，并直接导出五件套
    py -3.11 mup_result_fetch.py --db MUPDB --wra <id> --out D:\\out\\S1 \\
        --wrp-only --parse --name "晨风庄河港" --overwrite

    # 指定 FileId（必须属于该综合的结果集合）
    py -3.11 mup_result_fetch.py --db MUPDB --wra <id> --out D:\\out \\
        --file-id e4b46570-...
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

import mup_assets
import mup_compute_wait
import mup_send_host as msh
import mup_sql
import mup_weather_import as mw

__all__ = [
    "RECEIPT_SCHEMA",
    "EXIT_OK",
    "EXIT_RUNTIME",
    "EXIT_CONFIG",
    "EXIT_TIMEOUT",
    "ResultFile",
    "resolve_wra",
    "list_result_files",
    "fetch_results",
    "main",
]

RECEIPT_SCHEMA = "mup-result-fetch/1"

EXIT_OK = 0
EXIT_RUNTIME = 1
EXIT_CONFIG = 2
EXIT_TIMEOUT = 7

# Files.Hash 是 16 字节 MD5；28/32/40/64 等长度的记录不是本口径，不猜。
_MD5_HEX_LEN = 32


class ResultFile:
    """``WRAnalysisResultFiles`` × ``Files`` 的一行（只读元数据）。"""

    __slots__ = ("file_id", "display_name", "remote_path", "size",
                 "remote_status", "hash_hex")

    def __init__(self, file_id, display_name, remote_path, size,
                 remote_status, hash_hex):
        self.file_id = str(file_id or "").strip()
        self.display_name = str(display_name or "").strip()
        self.remote_path = str(remote_path or "").strip()
        self.size = size
        self.remote_status = remote_status
        self.hash_hex = str(hash_hex or "").strip().lower()

    def to_dict(self):
        return {
            "fileId": self.file_id,
            "displayName": self.display_name,
            "remotePath": self.remote_path,
            "expectedSize": self.size,
            "remoteStatus": self.remote_status,
            "hash": self.hash_hex,
        }


def _default_query(db, sql):
    """读通道：委托 mup_weather_import._query_rows（底层 mup_sql.run_sql）。"""
    return mw._query_rows(db, sql)


def _chk(name, ok, detail=""):
    return {"name": name, "ok": bool(ok), "detail": str(detail or "")}


def _parse_int(text, default=-1):
    try:
        return int(str(text).strip())
    except (TypeError, ValueError):
        return default


def resolve_wra(query, db, case, synthesis):
    """CaseGUID（或站点名）+ 综合号 → ``WRAAnalysis.Id``（只读 SELECT）。

    与 ``mup_context_db.build_context`` 的身份链同一个 join，但只取 Id：导出编排
    在拿到 CaseGUID 后只需要结果文件 owner，不构建整份 ExportContext。
    字面量走 ``mup_compute_wait._text``（ASCII → N'...'，非 ASCII → UTF-16LE
    hex），与站点写者同口径，不依赖读通道补 N 前缀。找不到返回 ``""``。
    """
    case_text = str(case or "").strip()
    if not case_text:
        return ""
    number = _parse_int(synthesis, None)
    if number is None:
        return ""
    sql = (
        "SELECT TOP 1 w.Id "
        "FROM dbo.WRAAnalysis w "
        "JOIN dbo.ComputationObject co ON co.Id = w.ComputationObject_Id "
        "JOIN dbo.Cases c ON c.Id = co.Parent_Id "
        "JOIN dbo.Sites s ON s.Id = c.Parent_Id "
        "WHERE w.SynthesisNumber = {} AND (c.Id = {} OR s.Name = {}) "
        "ORDER BY w.Id;".format(
            number, mup_compute_wait._text(case_text),
            mup_compute_wait._text(case_text))
    )
    rows = query(db, sql)
    if not rows or not rows[0]:
        return ""
    return str(rows[0][0] or "").strip()


def list_result_files(query, db, wra):
    """只读查询综合的结果文件元数据（``WRAnalysisResultFiles`` × ``Files``）。

    ``WRAnalysisResultFiles`` 的真实列：``WRId``、``FileId``（内网 20261123
    装箱清单/回滚脚本与路线 B 规划均已按此拼写核对）。返回 ``[ResultFile]``。
    """
    sql = (
        "SELECT rf.FileId, ISNULL(f.DisplayName,''), ISNULL(f.Path,''), "
        "ISNULL(f.Size,-1), ISNULL(f.RemoteStatus,-1), "
        "CASE WHEN f.Hash IS NULL THEN '' "
        "ELSE CONVERT(varchar(64), f.Hash, 2) END "
        "FROM dbo.WRAnalysisResultFiles rf "
        "JOIN dbo.Files f ON f.Id = rf.FileId "
        "WHERE rf.WRId = {} "
        "ORDER BY f.DisplayName, f.Id;".format(mup_compute_wait._lit(wra))
    )
    rows = query(db, sql)
    files = []
    for row in rows:
        if len(row) < 6:
            raise RuntimeError(
                "WRAnalysisResultFiles 查询返回的列数不足（{}）: {}".format(len(row), row))
        files.append(ResultFile(
            file_id=row[0], display_name=row[1], remote_path=row[2],
            size=_parse_int(row[3]), remote_status=_parse_int(row[4]),
            hash_hex=row[5]))
    return files


def _site_info(query, db, wra):
    """综合所属站点/综合号（仅用于文件名与审阅；失败只降级为 warning）。"""
    try:
        rows = query(db, (
            "SELECT ISNULL(a.SynthesisNumber,-1), ISNULL(a.Name,''), "
            "ISNULL(s.Id,''), ISNULL(s.Name,'') "
            "FROM dbo.WRAAnalysis a "
            "JOIN dbo.ComputationObject co ON co.Id = a.ComputationObject_Id "
            "JOIN dbo.Cases c ON c.Id = co.Parent_Id "
            "JOIN dbo.Sites s ON s.Id = c.Parent_Id "
            "WHERE a.Id = {};".format(mup_compute_wait._lit(wra))))
    except Exception as exc:  # noqa: BLE001 —— 展示信息拿不到不影响下载
        return {"synthesis": None, "site": {"id": "", "name": ""}}, str(exc)
    if not rows:
        return {"synthesis": None, "site": {"id": "", "name": ""}}, ""
    row = rows[0]
    return {
        "synthesis": _parse_int(row[0], None),
        "name": str(row[1] or "").strip(),
        "site": {"id": str(row[2] or "").strip(),
                 "name": str(row[3] or "").strip()},
    }, ""


def _safe_token(text, fallback):
    """文件名安全 token：保留中文，替换 Windows 非法字符与尾部空格/点。"""
    raw = str(text or "").strip()
    if not raw:
        return fallback
    cleaned = "".join(
        "_" if (ord(ch) < 32 or ch in '<>:"/\\|?*') else ch for ch in raw)
    cleaned = cleaned.strip().rstrip(".")
    if not cleaned:
        return fallback
    return cleaned


def _sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _md5(path):
    h = hashlib.md5()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _fresh_temp_path(prefix, suffix):
    fd, path = tempfile.mkstemp(prefix=prefix, suffix=suffix)
    os.close(fd)
    return path


def _truncate(path, warnings):
    """重建本次运行的日志/事件文件，避免上一轮 result 混入本次证据。"""
    try:
        with open(path, "w", encoding="utf-8"):
            pass
    except OSError as exc:
        warnings.append("无法清空 {}（{}）；宿主日志/事件可能包含旧内容".format(
            path, exc))


def _inside(path, root):
    """路径必须是 root 的后代（宿主事件回传的 path 复核）。"""
    try:
        resolved = Path(path).resolve()
        return resolved == Path(root).resolve() or \
            Path(root).resolve() in resolved.parents
    except (OSError, ValueError):
        return False


def _select(files, file_ids, wrp_only, wrm_only=False):
    """按调用方选择缩小集合；显式 FileId 必须属于结果集合。"""
    by_id = {item.file_id.lower(): item for item in files}
    if file_ids:
        missing = [fid for fid in file_ids if fid.lower() not in by_id]
        if missing:
            raise ValueError(
                "以下 FileId 不属于该综合的结果集合：{}".format(", ".join(missing)))
        selected = [by_id[fid.lower()] for fid in file_ids]
    else:
        selected = list(files)
    if wrp_only and wrm_only:
        raise ValueError("--wrp-only 与 --wrm-only 不能同时指定")
    if wrp_only:
        selected = [item for item in selected
                    if item.display_name.lower().endswith(".wrp")
                    or item.remote_path.lower().endswith(".wrp")]
    elif wrm_only:
        selected = [item for item in selected
                    if item.display_name.lower().endswith(".wrm")
                    or item.remote_path.lower().endswith(".wrm")]
    return selected


def _build_parser():
    p = argparse.ArgumentParser(
        description="下载 MUP 服务器库的综合结果文件（vault→本地）并可选离线解析")
    p.add_argument("--db", required=True, help="目标数据库名（如 MUPDB）")
    p.add_argument("--wra", required=True, help="综合 Id（WRAAnalysis.Id）")
    p.add_argument("--out", required=True, help="下载目录（必须显式指定）")
    p.add_argument("--file-id", action="append", default=[],
                   help="只下载指定 FileId（可重复；必须属于该综合的结果集合）")
    p.add_argument("--wrp-only", action="store_true",
                   help="只下载 .wrp（解析五件套只需要它）")
    p.add_argument("--wrm-only", action="store_true",
                   help="只下载 .wrm（Surfer 导出与云图渲染需要它）")
    p.add_argument("--parse", action="store_true",
                   help="对下载到的 .wrp 调用 mup_offline_export 产出五件套")
    p.add_argument("--parse-out", default=None,
                   help="解析产物目录（缺省 = 下载目录；多份 wrp 时自动按 S<n> 分子目录）")
    p.add_argument("--name", default=None,
                   help="解析产物文件名前缀（缺省取站点名，再退综合名）")
    p.add_argument("--synthesis", type=int, default=None,
                   help="综合号（缺省从 .wrp 文件名解析；多份 wrp 时必须缺省）")
    p.add_argument("--overwrite", action="store_true",
                   help="允许覆盖已存在的下载文件/解析产物")
    p.add_argument("--no-verify-hash", action="store_true",
                   help="库 Hash 与下载内容不一致时只记 warning（默认 fail-closed）")
    p.add_argument("--transport", choices=("auto", "host", "ftp"), default="auto",
                   help="下载通道：auto=先宿主、失败后 FTP 直连（默认）；host=只用宿主；"
                        "ftp=只用 Python FTP（内网宿主 Resolve 报 550 时用）")
    p.add_argument("--no-excel", action="store_true",
                   help="解析时不生成两份 xlsx")
    p.add_argument("--host-exe", default=None,
                   help="宿主可执行路径（默认 {}）".format(msh.DEFAULT_HOST_EXE))
    p.add_argument("--timeout-sec", type=float, default=600.0,
                   help="宿主进程预算（秒，默认 600）")
    p.add_argument("--mup-dir", default=None, help="MUP 安装目录（缺省自动探测）")
    p.add_argument("--settings", default=None,
                   help="MUP 设置文件（缺省 <mup-dir>/{}）".format(msh.HOST_SETTINGS_FILE))
    p.add_argument("--log", default=None, help="宿主日志路径（缺省 <out>/fetch_host.log）")
    p.add_argument("--events", default=None,
                   help="宿主事件 JSONL 路径（缺省系统临时文件；实际路径见 receipt 的 host.eventsPath）")
    p.add_argument("--receipt", default=None, help="把 receipt JSON 写到该路径")
    p.add_argument("--json", action="store_true", help="stdout 只输出 receipt JSON")
    return p


def fetch_results(wra, *, db, out_dir, file_ids=None, wrp_only=False,
                  wrm_only=False, parse=False, parse_out=None, name=None,
                  synthesis=None, overwrite=False, verify_hash=True,
                  include_excel=True, query=None, host_cmd=None, host_exe=None,
                  env_extra=None, vault_uri=None, timeout_sec=600.0,
                  mup_dir=None, settings=None, log_path=None, events_path=None,
                  transport="auto"):
    """下载（可选解析）一个综合的结果文件；返回脱敏 receipt dict。

    ``host_cmd`` 只供测试注入假宿主；生产必须用 ``host_exe``（argv 只有 exe 本身，
    凭据只经环境变量）。
    """
    wra = str(wra or "").strip()
    if not wra:
        raise ValueError("wra 不能为空")
    if not str(db or "").strip():
        raise ValueError("db 不能为空")
    if not out_dir:
        raise ValueError("out_dir 必须显式指定")
    if isinstance(file_ids, str):
        file_ids = [file_ids]
    elif file_ids:
        file_ids = [str(fid).strip() for fid in file_ids if str(fid).strip()]
    query = query if query is not None else _default_query

    out = Path(out_dir)
    base_env = dict(os.environ)
    base_env.update(env_extra or {})
    warnings = []
    secrets = []

    receipt = {
        "schema": RECEIPT_SCHEMA,
        "ok": False,
        # 所有提前返回（元数据缺失、选择为空、宿主不可用……）都必须带着
        # 可用的退出码返回；初始值就是配置/前置条件失败，不是 None。
        "exitCode": EXIT_CONFIG,
        "reason": "config_error",
        "db": str(db),
        "wra": wra,
        "site": {"id": "", "name": ""},
        "synthesis": synthesis,
        "outDir": str(out),
        "parseOutDir": None,
        "checks": [],
        "files": [],
        "host": {"exe": None, "logPath": None, "eventsPath": None,
                 "startedAt": None, "endedAt": None, "elapsedSec": None},
        "parse": None,
        "warnings": warnings,
        "redacted": True,
    }

    # ---- 1. 只读元数据 ----
    try:
        files = list_result_files(query, db, wra)
    except Exception as exc:  # noqa: BLE001
        receipt["checks"].append(_chk("result_files_found", False, str(exc)))
        warnings.append("结果文件元数据查询失败: {}".format(
            msh.redact_text(str(exc), secrets)))
        return msh.redact_value(receipt, secrets)
    receipt["checks"].append(_chk(
        "result_files_found", bool(files),
        "{} 个结果文件".format(len(files))))
    if not files:
        warnings.append(
            "该综合在 WRAnalysisResultFiles 里没有结果文件行；先确认计算已完成"
            "（WROutputs.ExecutionStatus=2）或换 --wra")
        return msh.redact_value(receipt, secrets)

    info, info_error = _site_info(query, db, wra)
    if info_error:
        warnings.append("站点/综合号查询失败（不影响下载）: {}".format(info_error))
    receipt["site"] = info.get("site") or {"id": "", "name": ""}
    if receipt["synthesis"] is None:
        receipt["synthesis"] = info.get("synthesis")

    # ---- 2. 选择 + 活跃性预检 ----
    try:
        selected = _select(files, file_ids, wrp_only, wrm_only=wrm_only)
    except ValueError as exc:
        receipt["checks"].append(_chk("selection", False, str(exc)))
        warnings.append(str(exc))
        return msh.redact_value(receipt, secrets)
    receipt["checks"].append(_chk(
        "selection", bool(selected), "{} 个文件".format(len(selected))))
    if not selected:
        warnings.append("选择条件过滤后没有文件（--wrp-only / --file-id）")
        return msh.redact_value(receipt, secrets)

    unavailable = [item for item in selected if item.remote_status != 0]
    receipt["checks"].append(_chk(
        "files_alive", not unavailable,
        "; ".join("{} status={}".format(item.file_id, item.remote_status)
                  for item in unavailable) if unavailable
        else "{} 个文件 RemoteStatus=Alive(0)".format(len(selected))))
    if unavailable:
        warnings.append(
            "以下文件的 vault 状态不是 Alive(0)，拒绝只下载其中一部分；"
            "先确认产物完整性或改选 FileId")
        return msh.redact_value(receipt, secrets)

    transport = str(transport or "auto").strip().lower()
    if transport not in ("auto", "host", "ftp"):
        raise ValueError("transport 只能是 auto/host/ftp")
    host_needed = transport != "ftp"

    # ---- 3. 宿主/连接配置预检 ----
    host_exe = str(host_exe) if host_exe else msh.default_host_exe()
    receipt["host"]["exe"] = str(host_cmd[0] if host_cmd else host_exe)
    cmd = list(host_cmd) if host_cmd else [host_exe]
    host_ready = True if (host_cmd or not host_needed) else Path(host_exe).is_file()
    receipt["checks"].append(_chk(
        "host_available", host_ready,
        "transport=ftp，跳过宿主" if not host_needed else
        ("" if host_ready else
         "宿主可执行不存在: {}（先运行 tools/mup_host/build_host.bat，"
         "或用 --host-exe 指定）".format(host_exe))))
    if transport == "auto" and not host_ready:
        warnings.append("宿主可执行不存在，本次改走 Python FTP 直连下载")
        host_needed = False

    try:
        db_conn, conn_secrets = msh.resolve_db_conn(db, base_env)
        secrets.extend(conn_secrets)
        receipt["checks"].append(_chk("db_conn", True, "已组装（值不落盘）"))
    except Exception as exc:  # noqa: BLE001
        db_conn = ""
        receipt["checks"].append(_chk("db_conn", False, str(exc)))

    resolved_vault = vault_uri or msh.resolve_vault_uri(base_env)
    receipt["checks"].append(_chk(
        "vault_configured", bool(resolved_vault),
        msh.redact_text(resolved_vault, secrets) if resolved_vault
        else "MUP_SEND_VAULT_URI / MUP_VAULT_URI 未设置"))
    if not resolved_vault or (host_needed and not (host_ready and db_conn)):
        return msh.redact_value(receipt, secrets)

    try:
        out.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        receipt["checks"].append(_chk("out_dir", False, str(exc)))
        warnings.append("输出目录创建失败: {}".format(exc))
        return msh.redact_value(receipt, secrets)
    receipt["checks"].append(_chk("out_dir", True, str(out)))

    log_path = str(log_path) if log_path else str(out / "fetch_host.log")
    events_path = str(events_path) if events_path else \
        _fresh_temp_path("mup_result_fetch_", ".jsonl")
    resolved_mup_dir = (mup_dir or msh._first_env(
        base_env, ("MUP_SEND_MUP_DIR", "MUP_INSTALL_DIR"))
        or mup_assets.install_dir() or mup_assets.MUP_DEFAULT_DIR)
    resolved_settings = (settings or msh._first_env(
        base_env, ("MUP_SETTINGS", "MUP_SEND_SETTINGS"))
        or os.path.join(resolved_mup_dir, msh.HOST_SETTINGS_FILE))

    # 每次 fetch 重建日志与事件，避免显式复用同一路径时上一轮 result/fetch
    # 事件混入本次 receipt。
    _truncate(log_path, warnings)
    _truncate(events_path, warnings)

    import mup_ftp_vault
    from urllib.parse import unquote, urlsplit

    try:
        vault_parts = urlsplit(resolved_vault)
        vault_scheme = (vault_parts.scheme or "").lower()
    except ValueError:
        vault_parts = None
        vault_scheme = ""

    # 两个分支都要定义：本地 vault 不走 FTP，宿主同样收不到用户名/口令。
    ftp_password = ""
    vault_username = ""
    user_source = ""

    if vault_scheme == "file":
        # 本地 vault 不走 FTP：环境里残留的口令文件与本次下载无关，不能拿它拦截
        # 本地/离线验收。
        receipt["checks"].append(_chk(
            "ftp_auth", True, "本地 vault（file://），无需 FTP 口令"))
    else:
        # 判断口令来源（基于 pop 前的 base_env）
        if base_env.get("MUP_FTP_PW"):
            auth_source = "MUP_FTP_PW 内联"
        elif base_env.get("MUP_FTP_PW_FILE"):
            auth_source = "MUP_FTP_PW_FILE 首行 ({})".format(
                base_env.get("MUP_FTP_PW_FILE"))
        else:
            auth_source = "匿名/空口令"

        # 早期拒绝内嵌口令的 URI：宿主同样拒绝（避免把口令塞进
        # MUP_SEND_VAULT_URI 的环境变量再让它死在子进程里）。
        embedded_pw = (vault_parts.password if vault_parts else "") or ""
        raw_user = unquote((vault_parts.username if vault_parts else "") or "")
        if embedded_pw or ":" in raw_user:
            detail = ("vault URI 内嵌口令不被接受；口令只能经 MUP_FTP_PW / "
                      "MUP_FTP_PW_FILE 提供，URI 只写用户名")
            receipt["checks"].append(_chk("ftp_auth", False, detail))
            warnings.append(detail)
            return msh.redact_value(receipt, secrets)

        try:
            ftp_password = mup_ftp_vault.resolve_password(base_env)
        except mup_ftp_vault.FtpVaultConfigError as exc:
            receipt["checks"].append(_chk("ftp_auth", False, str(exc)))
            warnings.append("FTP 口令配置错误: {}".format(exc))
            return msh.redact_value(receipt, secrets)

        if not ftp_password:
            # 调用方也可以直接按宿主契约给 MUP_SEND_FTP_PASSWORD；没有
            # MUP_FTP_PW/_FILE 时尊重它，别在 build_host_env 里又清掉。
            ftp_password = str(base_env.get("MUP_SEND_FTP_PASSWORD") or "")
            if ftp_password:
                auth_source = "MUP_SEND_FTP_PASSWORD 显式"

        if ftp_password:
            secrets.append(ftp_password)

        vault_username = raw_user
        user_source = "vault URI" if vault_username else ""
        if not vault_username:
            # MUP 原生配置的 vault URI 只有 protocol://host[:port]（IL:
            # MTDRemoteFileVaultConfiguration::BuildVault 先拼 URI，再单独
            # new NetworkCredential(USER, PASSWORD)）。URI 没带用户名时认
            # MUP_FTP_USER，别把 MUP 形状的配置判死。
            vault_username = str(base_env.get("MUP_FTP_USER") or "").strip()
            if vault_username:
                user_source = "MUP_FTP_USER"
        if ftp_password and not vault_username:
            # 点名真实来源：可能来自 MUP_FTP_PW / _FILE，也可能是调用方直接给的
            # MUP_SEND_FTP_PASSWORD；只写前者会把排障引到没配置的变量上。
            detail = ("口令来源 {}，但没有 FTP 用户名；"
                      "请在连接配置的 vault URI 里写 ftp://<user>@<host>:21，"
                      "或设 MUP_FTP_USER。".format(auth_source))
            receipt["checks"].append(_chk("ftp_user", False, detail))
            warnings.append(detail)
            return msh.redact_value(receipt, secrets)

        receipt["checks"].append(_chk("ftp_auth", True, auth_source))
        if vault_username:
            receipt["checks"].append(_chk(
                "ftp_user", True, "用户: {}（来源: {}）".format(
                    vault_username, user_source)))

    # fetch 不需要 HPC 凭据：即使调用方环境里有，也不交给子进程。
    # 也不把 MUP_FTP_PW / MUP_FTP_PW_FILE 交给子进程（宿主只收 MUP_SEND_FTP_PASSWORD）。
    for key in ("MUP_HPC_PW", "MUP_HPC_PW_FILE", "MUP_SB_CONN",
                "MUP_SEND_CONN", "MUP_SQL_USER", "MUP_SQL_PASSWORD_FILE",
                "SQLCMDPASSWORD", "MUP_FTP_PW", "MUP_FTP_PW_FILE", "MUP_FTP_USER"):
        base_env.pop(key, None)
    host_env = None
    if host_needed:
        host_env = msh.build_host_env(
            base_env, kind="fetch", db_conn=db_conn, case_id="", subject_id="",
            login="", mode=msh.MODE_APPLY, vault_uri=resolved_vault,
            hpc_url="", hpc_login="", hpc_password="", timeout_min=1.0,
            poll_seconds=1.0, events_path=events_path, log_path=log_path,
            mup_dir=resolved_mup_dir, settings=resolved_settings,
            ftp_password=ftp_password, ftp_user=vault_username)
        host_env["MUP_SEND_FETCH_FILES"] = ";".join(item.file_id for item in selected)
        host_env["MUP_SEND_FETCH_OUT"] = str(out.resolve())
        if overwrite:
            host_env["MUP_SEND_FETCH_OVERWRITE"] = "1"
        else:
            host_env.pop("MUP_SEND_FETCH_OVERWRITE", None)

    # ---- 4. 拉起宿主（只读 fetch 模式） ----
    receipt["host"].update(logPath=log_path, eventsPath=events_path,
                           startedAt=_utcnow_iso())
    started = time.monotonic()
    # fetch 没有宿主内部的轮询超时，调用方的 --timeout-sec 就是真实进程预算。
    budget = max(0.1, float(timeout_sec))
    if host_needed:
        try:
            exit_code, timed_out = msh._spawn_host(cmd, host_env, log_path, budget)
        except OSError as exc:
            receipt["host"].update(endedAt=_utcnow_iso(),
                                   elapsedSec=round(time.monotonic() - started, 1))
            receipt["checks"].append(_chk("host_start", False, str(exc)))
            warnings.append("宿主启动失败: {}".format(exc))
            return msh.redact_value(receipt, secrets)
    else:
        exit_code, timed_out = 0, False
        receipt["checks"].append(_chk("host_start", True, "transport=ftp，未拉起宿主"))
    receipt["host"].update(endedAt=_utcnow_iso(),
                           elapsedSec=round(time.monotonic() - started, 1))

    events, ev_warnings = msh.parse_events_file(events_path)
    warnings.extend(ev_warnings)
    fetch_events = {}
    for event in events:
        if isinstance(event, dict) and event.get("event") == "fetch":
            fid = str(event.get("id") or "").strip()
            if fid:
                fetch_events[fid.lower()] = event
    result_event = msh.extract_result(events)
    receipt["host"]["resultEvent"] = result_event

    # ---- 4b. FTP 直连兜底（B1：宿主 Resolve 对真实存在的 .wrp 报 550） ----
    def _host_fetch_ok(item):
        event = fetch_events.get(item.file_id.lower())
        return bool(event) and not event.get("error")

    missing_events = not all(_host_fetch_ok(item) for item in selected)
    need_fallback = (transport == "ftp"
                     or (transport == "auto" and (exit_code != 0 or missing_events)))
    fallback_resolved = 0
    deadline = started + budget
    if need_fallback:
        # 宿主已经用完自己的预算时，兜底不能再拿一份无限预算重来；总 deadline
        # 从宿主拉起时算起，FTP 每步都按剩余时间收口。
        remaining = deadline - time.monotonic()
        receipt["host"]["hostOriginalExitCode"] = exit_code
        receipt["host"]["hostTimedOut"] = bool(timed_out)
        if remaining <= 0 and timed_out:
            warnings.append(
                "宿主已超出进程预算（{:.0f}s），不再启动 FTP 兜底".format(budget))
        elif vault_scheme == "file":
            warnings.append("vault 是本地 file://，不支持 FTP 直连兜底")
        elif not ftp_password:
            warnings.append("FTP 口令为空，无法走 FTP 直连兜底")
        else:
            import mup_ftp_vault as mfv
            fallback_ok = True
            try:
                target = mfv.parse_vault_uri(resolved_vault)
                remaining = max(1.0, deadline - time.monotonic())
                with mfv.FtpVault(target, ftp_password,
                                  timeout=min(30.0, remaining)) as vault:
                    for item in selected:
                        if _host_fetch_ok(item):
                            continue
                        if time.monotonic() > deadline:
                            fallback_ok = False
                            warnings.append(
                                "FTP 直连兜底超出总预算（{:.0f}s），停止下载剩余文件"
                                .format(budget))
                            break
                        rel = item.remote_path
                        name = Path(str(rel).replace("\\", "/")).name or item.file_id
                        dest = out / name
                        try:
                            if dest.is_file() and not overwrite:
                                same = (item.size < 0
                                        or dest.stat().st_size == item.size)
                                if not same:
                                    raise mfv.FtpVaultMismatch(
                                        "本地已存在同名文件且大小与库不一致: {}".format(dest))
                            else:
                                vault.download(rel, dest)
                        except (mfv.FtpVaultError, OSError) as exc:
                            fallback_ok = False
                            warnings.append(
                                "{} 的 FTP 直连下载失败: {}".format(item.file_id, exc))
                            continue
                        fallback_resolved += 1
                        fetch_events[item.file_id.lower()] = {
                            "event": "fetch", "id": item.file_id,
                            "path": str(dest), "transport": "ftp"}
            except Exception as exc:  # noqa: BLE001
                fallback_ok = False
                warnings.append("FTP 直连下载不可用: {}".format(
                    msh.redact_text(str(exc), secrets)))
            receipt["checks"].append(_chk(
                "ftp_fallback", fallback_ok,
                "{} 个文件改走 FTP 直连（补齐/确认 {} 个）".format(
                    sum(1 for e in fetch_events.values()
                        if e.get("transport") == "ftp"),
                    fallback_resolved)))
            if fallback_ok and fallback_resolved > 0:
                if exit_code != 0 or missing_events:
                    warnings.append(
                        "宿主 fetch 未完整成功，已改用 Python FTP 直连补齐/确认 "
                        "{} 个文件（仍按库 Size/Hash 复核）".format(fallback_resolved))
                exit_code, timed_out = 0, False
            elif fallback_ok and (exit_code != 0 or missing_events):
                # 一个文件都没处理：不能把宿主的失败改写成成功。
                warnings.append(
                    "FTP 兜底没有补齐任何文件，宿主失败结论保留"
                    "（exitCode={}，timedOut={}）".format(exit_code, bool(timed_out)))

    if timed_out:
        receipt["checks"].append(_chk("host_exit", False, "timeout"))
        receipt["exitCode"] = EXIT_TIMEOUT
        receipt["reason"] = "timeout"
        warnings.append(
            "宿主超进程预算（{:.0f}s），已终止".format(budget))
        return msh.redact_value(receipt, secrets)

    receipt["checks"].append(_chk(
        "host_exit", exit_code == 0, "exitCode={}".format(exit_code)))
    if exit_code != 0:
        # 宿主契约：2 = 配置/输入校验失败，7 = 超时，其余 = 运行/下载失败。
        if exit_code == 2:
            receipt["exitCode"] = EXIT_CONFIG
            receipt["reason"] = "config_error"
        elif exit_code == 7:
            receipt["exitCode"] = EXIT_TIMEOUT
            receipt["reason"] = "timeout"
        else:
            receipt["exitCode"] = EXIT_RUNTIME
            receipt["reason"] = "fetch_failed"
        warnings.append(
            "宿主未成功完成 fetch（exitCode={}）；见 {}".format(exit_code, log_path))

    # ---- 5. 逐文件复核 ----
    file_records = []
    verify_ok = True
    for item in selected:
        event = fetch_events.get(item.file_id.lower())
        record = item.to_dict()
        record.update({
            "localPath": None,
            "localSize": -1,
            "md5": "",
            "sha256": "",
            "sizeStatus": "unavailable",
            "hashStatus": "unavailable",
            "status": "failed",
            "error": "",
        })
        if event is None:
            record["error"] = "宿主没有回传该文件的 fetch 事件"
            verify_ok = False
            file_records.append(record)
            continue
        if event.get("error"):
            record["error"] = str(event.get("error"))
            verify_ok = False
            file_records.append(record)
            continue
        local_path = str(event.get("path") or "").strip()
        record["localPath"] = local_path or None
        try:
            exists = bool(local_path) and Path(local_path).is_file()
        except (OSError, ValueError):
            exists = False
        if not exists:
            record["error"] = "宿主回传的本地文件不存在: {}".format(local_path or "(空)")
            verify_ok = False
            file_records.append(record)
            continue
        if not _inside(local_path, out):
            record["error"] = "宿主回传的路径不在下载目录内: {}".format(local_path)
            verify_ok = False
            file_records.append(record)
            continue

        try:
            local_size = Path(local_path).stat().st_size
        except (OSError, ValueError) as exc:
            record["error"] = "读取本地文件大小失败: {}".format(exc)
            verify_ok = False
            file_records.append(record)
            continue
        record["localSize"] = local_size
        if item.size >= 0:
            if local_size != item.size:
                record["error"] = "大小不一致：本地 {}，库 {}".format(
                    local_size, item.size)
                verify_ok = False
                file_records.append(record)
                continue
            record["sizeStatus"] = "match"
        else:
            warnings.append(
                "{} 的库 Size 缺失（-1），跳过大小核对".format(item.file_id))

        try:
            record["md5"] = _md5(local_path)
            record["sha256"] = _sha256(local_path)
        except (OSError, ValueError) as exc:
            record["error"] = "读取本地文件哈希失败: {}".format(exc)
            verify_ok = False
            file_records.append(record)
            continue
        hash_shape_ok = (len(item.hash_hex) == _MD5_HEX_LEN
                         and all(ch in "0123456789abcdef"
                                 for ch in item.hash_hex))
        if hash_shape_ok:
            if record["md5"] == item.hash_hex:
                record["hashStatus"] = "match"
            elif verify_hash:
                record["hashStatus"] = "mismatch"
                record["error"] = (
                    "MD5 与库 Files.Hash 不一致：本地 {}，库 {}".format(
                        record["md5"], item.hash_hex))
                verify_ok = False
                file_records.append(record)
                continue
            else:
                record["hashStatus"] = "mismatch"
                warnings.append(
                    "{} 的 MD5 与库不一致（--no-verify-hash 已降级为 warning）".format(
                        item.file_id))
        elif item.hash_hex:
            record["hashStatus"] = "unavailable"
            warnings.append(
                "{} 的库 Hash 不是 16 字节 MD5（长度 {}，仅接受 32 个十六进制"
                "字符），跳过哈希核对".format(
                    item.file_id, len(item.hash_hex)))
        else:
            warnings.append(
                "{} 的库 Hash 为空，跳过哈希核对".format(item.file_id))
        record["status"] = "ok"
        file_records.append(record)

    receipt["files"] = file_records
    ok_count = sum(1 for r in file_records if r["status"] == "ok")
    unverified = sum(
        1 for r in file_records
        if r["status"] == "ok"
        and (r["sizeStatus"] == "unavailable"
             or r["hashStatus"] == "unavailable"))
    verify_detail = "{} / {} 个文件通过已执行的大小/哈希复核".format(
        ok_count, len(file_records))
    if unverified:
        verify_detail += "；{} 个有未核对项（库 Size/Hash 缺失，见 warnings）".format(
            unverified)
    receipt["checks"].append(_chk("files_verified", verify_ok, verify_detail))
    if not verify_ok:
        # 宿主已经给了失败分类（配置/超时/下载失败）时保留它；只有宿主
        # exitCode=0 但文件复核不过，才归为 verify_failed。
        if exit_code == 0:
            receipt["exitCode"] = EXIT_RUNTIME
            receipt["reason"] = "verify_failed"
        return msh.redact_value(receipt, secrets)

    if exit_code != 0:
        # 宿主说失败但文件都复核通过（例如某个无关文件失败）——仍不解析。
        return msh.redact_value(receipt, secrets)

    # ---- 6. 可选离线解析 ----
    if parse:
        ok_files = [r for r in file_records if r["status"] == "ok"]
        wrps = [r for r in ok_files
                if str(r["localPath"]).lower().endswith(".wrp")]
        receipt["checks"].append(_chk(
            "parse_source_found", bool(wrps),
            "{} 个 .wrp".format(len(wrps))))
        if not wrps:
            receipt["exitCode"] = EXIT_RUNTIME
            receipt["reason"] = "parse_failed"
            warnings.append(
                "下载成功但没有 .wrp 可解析；去掉 --parse 或确认综合结果已回写")
            return msh.redact_value(receipt, secrets)

        if synthesis is not None and len(wrps) > 1:
            receipt["checks"].append(_chk(
                "parse_synthesis", False,
                "多份 .wrp 时不能用 --synthesis 覆盖，必须从文件名解析"))
            receipt["exitCode"] = EXIT_CONFIG
            receipt["reason"] = "config_error"
            return msh.redact_value(receipt, secrets)

        try:
            import mup_offline_export as offline
        except Exception as exc:  # noqa: BLE001
            receipt["checks"].append(_chk("parse_import", False, str(exc)))
            receipt["exitCode"] = EXIT_RUNTIME
            receipt["reason"] = "parse_failed"
            warnings.append("无法导入离线导出器: {}".format(exc))
            return msh.redact_value(receipt, secrets)

        parse_base = Path(parse_out) if parse_out else out
        parse_name = _safe_token(
            name or info.get("site", {}).get("name") or info.get("name"),
            _safe_token(wra[:8], "synthesis"))
        parsed = []
        parse_ok = True
        for record in wrps:
            source = Path(record["localPath"])
            number = synthesis
            if number is None:
                match = re.search(r"_synthesis_(\d+)\.wrp$", source.name,
                                  flags=re.IGNORECASE)
                if match:
                    number = int(match.group(1))
            if number is None:
                parse_ok = False
                parsed.append({
                    "source": str(source),
                    "ok": False,
                    "error": "无法从文件名解析综合号；请用 --synthesis",
                })
                continue
            target = parse_base if len(wrps) == 1 else parse_base / "S{}".format(number)
            try:
                result = offline.export_case(
                    target, wrp_path=source, synthesis=number,
                    name=parse_name, include_excel=include_excel,
                    overwrite=overwrite)
            except Exception as exc:  # noqa: BLE001
                parse_ok = False
                parsed.append({
                    "source": str(source),
                    "synthesis": number,
                    "outDir": str(target),
                    "ok": False,
                    "error": str(exc),
                })
                warnings.append("离线解析失败（{}）: {}".format(source.name, exc))
                continue
            payload = result.to_dict()
            payload["ok"] = True
            payload["outputs"] = []
            for role, path in sorted(result.files.items()):
                try:
                    output = {
                        "role": role,
                        "path": str(path),
                        "size": Path(path).stat().st_size,
                        "sha256": _sha256(path),
                    }
                except (OSError, ValueError) as exc:
                    parse_ok = False
                    output = {"role": role, "path": str(path),
                              "error": "读取解析产物失败: {}".format(exc)}
                    warnings.append(
                        "解析产物读取失败（{}）: {}".format(role, exc))
                payload["outputs"].append(output)
            parsed.append(payload)

        receipt["parse"] = {
            "outDir": str(parse_base),
            "name": parse_name,
            "items": parsed,
            "ok": parse_ok,
        }
        receipt["checks"].append(_chk("parse_ok", parse_ok))
        if not parse_ok:
            receipt["exitCode"] = EXIT_RUNTIME
            receipt["reason"] = "parse_failed"
            return msh.redact_value(receipt, secrets)
        receipt["parseOutDir"] = str(parse_base)

    receipt["ok"] = True
    receipt["exitCode"] = EXIT_OK
    receipt["reason"] = "success"
    return msh.redact_value(receipt, secrets)


def _utcnow_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _print_report(receipt, as_json):
    if as_json:
        print(json.dumps(receipt, ensure_ascii=False, indent=2))
        return
    print("schema : {}".format(receipt["schema"]))
    print("ok     : {}  exitCode={}  reason={}".format(
        receipt["ok"], receipt["exitCode"], receipt["reason"]))
    site = receipt.get("site") or {}
    print("wra    : {}  site={}  synthesis={}".format(
        receipt["wra"], site.get("name") or site.get("id") or "?",
        receipt.get("synthesis")))
    print("out    : {}".format(receipt["outDir"]))
    for check in receipt["checks"]:
        print("  [{}] {:<22} {}".format(
            "OK" if check["ok"] else "FAIL", check["name"], check["detail"]))
    if receipt["files"]:
        print("files  :")
        for item in receipt["files"]:
            print("  {}  {}  {}B  hash={}  {}".format(
                item["status"], item["displayName"] or item["fileId"],
                item["localSize"], item["hashStatus"], item["error"]))
    if receipt.get("parse"):
        print("parse  : ok={}  dir={}".format(
            receipt["parse"]["ok"], receipt["parse"]["outDir"]))
    for warning in receipt["warnings"]:
        print("warning: {}".format(warning))


def main(argv=None):
    args = _build_parser().parse_args(argv)
    receipt = fetch_results(
        args.wra, db=args.db, out_dir=args.out, file_ids=args.file_id,
        wrp_only=args.wrp_only, wrm_only=args.wrm_only, parse=args.parse,
        parse_out=args.parse_out,
        name=args.name, synthesis=args.synthesis, overwrite=args.overwrite,
        verify_hash=not args.no_verify_hash, include_excel=not args.no_excel,
        host_exe=args.host_exe, timeout_sec=args.timeout_sec,
        mup_dir=args.mup_dir, settings=args.settings, log_path=args.log,
        events_path=args.events, transport=args.transport)
    _print_report(receipt, bool(args.json))
    if args.receipt:
        try:
            path = Path(args.receipt)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(
                json.dumps(receipt, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8")
        except OSError as exc:
            print("receipt 写入失败: {}（{}）".format(args.receipt, exc),
                  file=sys.stderr)
        else:
            print("receipt 已写入: {}".format(path),
                  file=sys.stderr if args.json else sys.stdout)
    return receipt["exitCode"]


if __name__ == "__main__":
    sys.exit(main())
