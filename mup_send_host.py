# encoding: utf-8
"""MUP 发送宿主 Python 封装 —— CFD 重算 / 综合发送的预检、装配与调用层。

定位
----
  · 真正的装配/提交由 C# 宿主 ``tools/mup_host/bin/MupSendHost.exe``（源码在
    ``tools/mup_host/``，随仓库提交、用 ``build_host.bat`` 编译）完成；本模块只做
    三件事：**只读预检 → 组装环境变量 → 拉起宿主并解析事件**。
  · 发布包只带 ``MupSendHost.cs``：exe 缺失或比源码旧时，发送前自动用
    ``build_host.bat``（系统自带 .NET 4.0 csc）重编一次，避免拿旧宿主跑新契约。
  · 默认 ``--dry-run`` 只跑预检（全 SELECT、不调宿主）；``--nosubmit`` 调宿主但
    ``MUP_SEND_NOSUBMIT=1``（只装配/注册，不提交）；显式 ``--apply`` 才真发，
    不能由任何配置文件默认打开。

模式与退出码
------------
  CLI 退出码 = receipt 的 ``exitCode``：预检/配置失败恒为 2；调宿主时透传宿主
  退出码（超时被杀记 7）。

  作业优先级：``priority``（CLI ``--priority`` / 环境 ``MUP_SEND_PRIORITY``）取
  MUP ``TaskPriority`` 的五个枚举名 ``VERYLOW/LOW/MEDIUM/HIGH/CRITICAL``，
  缺省 ``MEDIUM``。宿主以前把枚举值写死成 0（=``VERYLOW``），所以自动化发的
  CFD 一直是最低档；现在按选择传进 ``Start(bool, TaskPriority)``。

  宿主契约退出码（固定）：0 成功；1 装配/运行异常；2 配置/输入校验失败；
  3 Add 返回 null；4 Add 抛异常；5 NOSUBMIT 完成；6 DIAG 完成；7 超时；
  8 终态失败/取消。``reason`` 映射见 ``REASON_BY_EXIT``；本地预检失败用
  ``preflight_failed``（Python 侧补充值，宿主不会产生）。

事件契约
--------
  宿主经 ``MUP_SEND_EVENTS``（JSONL）输出 ``EVT {json}`` 行；Python 只依赖
  ``event``/``ok``/``status``/``finalStatus``/``hpcJobId``/``elapsedSec``/
  ``reason``/``exitCode`` 字段，最后一条 ``result`` 为准。事件与进程退出码
  不一致时**以退出码为准**并写 warning。

红线
----
  · 口令绝不进 argv / 日志 / receipt 明文：HPC 口令只从 ``MUP_HPC_PW`` 或
    ``MUP_HPC_PW_FILE``（首行）读；SQL 连接串按 ``mup_sql`` 约定组装
    （``MUP_SQL_USER`` + ``MUP_SQL_PASSWORD_FILE`` → ``Integrated Security``
    或 ``User ID/Password``），全程只经环境变量传给宿主；FTP 口令 ``MUP_FTP_PW`` /
    ``MUP_FTP_PW_FILE`` 由调用方解析后经 ``MUP_SEND_FTP_PASSWORD`` 交给宿主
    （不进 argv）。所有输出统一脱敏
    （``Password=``、URI userinfo、已知口令字面量）。
  · ``--apply`` 红线（10d）：CFD 已有结果（``CFDResultFiles`` 行数 > 0）拒绝
    重发；综合已有结果（``WROutputs.ExecutionStatus=2``，**不用**
    ``PostCFDOutputs.ExecutionStatus``）拒绝重发。
  · CFD 复位残留：无结果（``CFDResultFiles=0``）但有 ``CFDInputFiles`` 关联行
    ⇒ 判定为“只清了 Outputs、没清输入关联”，拒绝重发（内网 2026-11-23 作业
    59157 前的 EF Attach 重复主键根因）。
  · WRA 气象装配形状（内网 2026-11-23 `WRClimatologies` NRE 教训）：参考配置必须
    是元素级配置（``Element_Id`` 非空）且在链接集合里；每个元素级配置必须有同元素
    同 ``ComputationId`` 的 ``WRAAnalysisComputationPointConfidenceMethod`` 行；
    每个链接配置必须有 ``Climatology_Id``；``SelectedHeight`` 必须精确命中其气象的
    ``ClimatologyHeights.Meter``（1e-6）；``UseTurbulence=1`` 时该高度必须有 TI/TISD
    行（外网样本库均满足）。
  · WRA 发送前必须等 CFD 算完（``mup_compute_wait``，DB 状态面），未
    ``completed``/``completed_with_gaps`` 一律 fail-closed，绝不调用宿主。
  · ``--db`` 允许任何库名（发送不写业务对象），命中 ``mup_sql.prod_db_names``
    时打印醒目警告；真正的业务对象写守卫仍由其他写者负责。
  · 预检全只读 SELECT；本模块不写库。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

import mup_assets
import mup_compute_wait
import mup_direction_grid
import mup_sql
import mup_vault_names
import mup_weather_import as mw

__all__ = [
    "RECEIPT_SCHEMA",
    "KIND_CFD",
    "KIND_WRA",
    "MODE_DRY_RUN",
    "MODE_NOSUBMIT",
    "MODE_APPLY",
    "DEFAULT_HOST_EXE",
    "DEFAULT_TIMEOUT_MIN",
    "DEFAULT_POLL_SECONDS",
    "DEFAULT_SEND_PRIORITY",
    "PRIORITY_LEVELS",
    "normalize_priority",
    "PROCESS_GRACE_SECONDS",
    "REASON_BY_EXIT",
    "REASON_PREFLIGHT_FAILED",
    "OK_EXITS",
    "REDACTED",
    "redact_text",
    "redact_value",
    "parse_events_file",
    "extract_result",
    "resolve_db_conn",
    "resolve_vault_uri",
    "resolve_hpc_password",
    "build_host_env",
    "cfd_preflight",
    "wra_preflight",
    "run_send",
    "run_send_batch",
    "spawn_detached",
    "main",
]

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------
RECEIPT_SCHEMA = "mup-send-receipt/1"

KIND_CFD = "cfd"
KIND_WRA = "wra"

MODE_DRY_RUN = "dry-run"
MODE_NOSUBMIT = "nosubmit"
MODE_APPLY = "apply"

DEFAULT_HOST_EXE = "tools/mup_host/bin/MupSendHost.exe"
HOST_SETTINGS_FILE = "PROD_MUPSmartClient.ini"

DEFAULT_TIMEOUT_MIN = 240.0
DEFAULT_POLL_SECONDS = 20.0

# 计算作业优先级：MUP 1.10.1 的 MeteodynTasks.Schedulers.TaskPriority 枚举，
# 数值经 .NET 反射只读确认（VERYLOW=0/LOW=1/MEDIUM=2/HIGH=3/CRITICAL=4）。
# C# 宿主此前固定 Enum.ToObject(...,0)，所以自动化发出的作业一直是最低优先级；
# 现在由这里显式选择，缺省用 MUP 的中档（MEDIUM），与「最低」区分开。
PRIORITY_LEVELS = ("VERYLOW", "LOW", "MEDIUM", "HIGH", "CRITICAL")
DEFAULT_SEND_PRIORITY = "MEDIUM"


def normalize_priority(value) -> str:
    """优先级名 → 枚举名；空值回缺省。非法值 fail-closed（不静默降到最低）。"""
    text = str(value or "").strip().upper().replace(" ", "").replace("-", "")
    if not text:
        return DEFAULT_SEND_PRIORITY
    aliases = {
        "VERYLOW": "VERYLOW", "最低": "VERYLOW", "很低": "VERYLOW",
        "LOW": "LOW", "低": "LOW",
        "MEDIUM": "MEDIUM", "NORMAL": "MEDIUM", "中": "MEDIUM", "中等": "MEDIUM",
        "HIGH": "HIGH", "高": "HIGH",
        "CRITICAL": "CRITICAL", "紧急": "CRITICAL", "最高": "CRITICAL",
    }
    resolved = aliases.get(text)
    if resolved is None:
        raise ValueError("计算作业优先级只能是 {}（收到 {!r}）".format(
            "/".join(PRIORITY_LEVELS), value))
    return resolved


# 进程级兜底 = 宿主 timeout + 10 分钟：宿主自己有 MUP_SEND_TIMEOUT_MIN 闸门，
# Python 只防宿主卡死不退出。
PROCESS_GRACE_SECONDS = 600.0

DEFAULT_HPC_TEMPLATE = "MTDJobs"
DEFAULT_HPC_VERSION = "HPC_2019"
DEFAULT_HPC_API_MODE = "MICROSOFT"

REASON_PREFLIGHT_FAILED = "preflight_failed"
REASON_BY_EXIT = {
    0: "success",
    1: "host_error",
    2: "config_error",
    3: "no_controller",
    4: "add_threw",
    5: "nosubmit",
    6: "diag",
    7: "timeout",
    8: "terminal_failure",
}
# 0/5/6 都是"按请求完成"（真发成功 / NOSUBMIT 完成 / DIAG 完成）。
OK_EXITS = (0, 5, 6)

REDACTED = "***"
DISC_CFD_OBJECT = mup_compute_wait.DISC_CFD_OBJECT
DISC_CURTAILMENT = "MTDCurtailmentConstraint"
DISC_LARGEPARK_FILE = "MTDWRAAnalysisLargeParkFile"

_RE_PASSWORD = re.compile(r"(?i)\b(password|pwd)\s*=\s*[^;\n]+")
# 任意 userinfo（带不带内嵌口令都算）：与 C# 宿主 Redact.UserInfoRx 同口径。
_RE_URI_USERINFO = re.compile(r"(?i)\b([a-z][a-z0-9+.\-]*://)[^/@\s]+@")
# 字面量口令替换的最小长度：更短的口令全串替换会误伤普通文本，只能依赖
# Password=/userinfo 形态规则兜底。
_MIN_SECRET_LITERAL = 4


class SendInputError(ValueError):
    """预检内的身份解析失败（case / subject 找不到或不唯一）。"""


# ---------------------------------------------------------------------------
# 脱敏
# ---------------------------------------------------------------------------
def redact_text(text, secrets=()):
    """把 ``Password=``、URI userinfo 与已知口令字面量替换成 ``***``。

    ``secrets`` 是调用方收集到的真实口令值（HPC 口令、SQL 口令）；长度
    ``>= _MIN_SECRET_LITERAL`` 才做字面量替换（过短的全串替换会误伤普通文本）。
    """
    out = str(text or "")
    out = _RE_PASSWORD.sub(lambda m: m.group(1) + "=" + REDACTED, out)
    out = _RE_URI_USERINFO.sub(lambda m: m.group(1) + REDACTED + "@", out)
    for secret in secrets or ():
        if secret and len(str(secret)) >= _MIN_SECRET_LITERAL:
            out = out.replace(str(secret), REDACTED)
    return out


def redact_value(value, secrets=()):
    """递归脱敏：dict/list/tuple/str 逐值过 ``redact_text``，其余原样。"""
    if isinstance(value, str):
        return redact_text(value, secrets)
    if isinstance(value, dict):
        return {k: redact_value(v, secrets) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [redact_value(v, secrets) for v in value]
    return value


def _chk(name, ok, value="", detail=""):
    return {"name": name, "ok": bool(ok), "value": str(value), "detail": str(detail or "")}


# ---------------------------------------------------------------------------
# 读通道（只读 SELECT）
# ---------------------------------------------------------------------------
def _default_query(db, sql):
    """读通道：委托 mup_weather_import._query_rows（底层 = mup_sql.run_sql，
    尊重 MUP_SQL_BACKEND=dotnet）。与 mup_compute_wait._default_query 同口径。"""
    return mw._query_rows(db, sql)


def _case_name(query, db, case_id):
    """Case 名称（receipt 审阅用，纯外观）；查询失败只降级为空串。"""
    try:
        rows = query(db, "SELECT ISNULL(Name,'') FROM dbo.Cases WHERE Id={};".format(
            mup_compute_wait._lit(case_id)))
        return str(rows[0][0]).strip() if rows else ""
    except Exception:  # noqa: BLE001 —— 名称拿不到不影响判定
        return ""


# ---------------------------------------------------------------------------
# 凭据 / 连接串 / 配置解析（全部从 env 读取，值不进 argv）
# ---------------------------------------------------------------------------
def _first_env(env, names):
    """按序取第一个非空环境变量值（URL/登录名等普通配置，可安全 strip）。"""
    for name in names:
        raw = env.get(name)
        if raw is not None and raw.strip() != "":
            return raw.strip()
    return ""


def _env_flag(env, name):
    """环境里的布尔开关（1/true/yes/on/是）；未设置/其它值 = False。"""
    value = str((env or {}).get(name) or "").strip().lower()
    return value in ("1", "true", "yes", "on", "是")


def resolve_db_conn(db, env=None):
    """MUP_SEND_DB_CONN 的来源（固定优先级）：

    1. ``MUP_SEND_CONN``（显式整串覆盖，原样透传）；
    2. ``MUP_SB_CONN``（同上，次选）；
    3. 按 ``mup_sql`` 现有约定组装：``mup_sql.sql_server()`` + ``--db`` +
       认证段（``MUP_SQL_USER`` + ``MUP_SQL_PASSWORD_FILE`` → User ID/Password，
       口令文件用 ``mup_sql`` 的 fail-closed 读取；未设 → Integrated Security=True）。

    返回 ``(连接串, secret 值列表)``；口令只出现在连接串内（交给宿主环境变量），
    绝不进 argv，输出侧由 ``redact_text`` 统一脱敏。凭据配置非法直接抛
    RuntimeError（fail-closed，不吞）。
    """
    env = os.environ if env is None else env
    override = _first_env(env, ("MUP_SEND_CONN", "MUP_SB_CONN"))
    if override:
        return override, []
    conn = "Server={};Database={};".format(mup_sql.sql_server(), str(db or "").strip())
    user = _first_env(env, ("MUP_SQL_USER",))
    pwd_file = _first_env(env, ("MUP_SQL_PASSWORD_FILE",))
    if bool(user) != bool(pwd_file):
        # 与 mup_sql._get_auth_config 同一条 fail-closed 语义。
        raise RuntimeError(
            "MUP_SQL_USER 与 MUP_SQL_PASSWORD_FILE 必须成对设置"
            + ("" if user else "（当前只设了口令文件）"))
    if user:
        password = mup_sql._read_password_from_file(pwd_file)
        conn += "User ID={};Password={};".format(user, password)
        return conn, [password] if password else []
    conn += "Integrated Security=True;"
    return conn, []


def resolve_vault_uri(env=None):
    """vault URI：``MUP_SEND_VAULT_URI`` 优先，其次 ``MUP_VAULT_URI``。"""
    return _first_env(os.environ if env is None else env,
                      ("MUP_SEND_VAULT_URI", "MUP_VAULT_URI"))


def _read_password_file(path):
    """口令文件首行读取；与 mup_sql._read_password_from_file 同口径（fail-closed）。"""
    return mup_sql._read_password_from_file(str(path))


def resolve_hpc_password(env=None):
    """HPC 口令：``MUP_HPC_PW`` 内联优先，其次 ``MUP_HPC_PW_FILE`` 首行。

    都未设置返回空串（由调用方判定缺失）。口令值不做 strip（口令可能含空白），
    只用于"是否为空"判断。
    """
    env = os.environ if env is None else env
    inline = env.get("MUP_HPC_PW")
    if inline:
        return inline
    path = _first_env(env, ("MUP_HPC_PW_FILE",))
    if path:
        return _read_password_file(path)
    return ""


def _num_text(value):
    # 兼容扫描器要求显式 float 守卫（tests/test_python311_compat.py）。
    f = float(value)
    return str(int(f)) if float(f).is_integer() else repr(f)


def build_host_env(base_env, *, kind, db_conn, case_id, subject_id, login, mode,
                   vault_uri, hpc_url, hpc_login, hpc_password,
                   timeout_min, poll_seconds, events_path, log_path,
                   mup_dir=None, settings=None, insecure_tls=False,
                   subject_ids=None, ftp_password=None, ftp_user=None,
                   priority=DEFAULT_SEND_PRIORITY):
    """按 C# 宿主契约注入 MUP_SEND_* 环境变量（os.environ 副本 + 覆盖）。

    口令只经本函数写进环境变量副本；调用方必须把 ``Popen`` 的 argv 限制为
    ``[host_exe]``（测试注入的假宿主除外），保证口令不进 argv。

    ``subject_ids`` 非空时写 ``MUP_SEND_SUBJECTS``（';' 分隔）并**不写**
    ``MUP_SEND_SUBJECT``：批量通路（含单对象）只用复数变量。旧宿主不认识批量变量
    会直接报"缺少 MUP_SEND_SUBJECT"，从而 fail closed，而不是悄悄只发第一个对象。
    """
    env = dict(base_env)
    env["MUP_SEND_KIND"] = kind
    env["MUP_SEND_DB_CONN"] = db_conn
    env["MUP_SEND_CASE"] = str(case_id)
    ids = [str(item) for item in (subject_ids or []) if str(item or "").strip()]
    if ids:
        env["MUP_SEND_SUBJECTS"] = ";".join(ids)
        env.pop("MUP_SEND_SUBJECT", None)
    else:
        env.pop("MUP_SEND_SUBJECTS", None)
        env["MUP_SEND_SUBJECT"] = str(subject_id)
    env["MUP_SEND_LOGIN"] = str(login or "")
    env["MUP_SEND_MUP_DIR"] = str(mup_dir or "")
    env["MUP_SEND_SETTINGS"] = str(settings or "")
    env["MUP_SEND_VAULT_URI"] = str(vault_uri or "")
    env["MUP_SEND_HPC_URL"] = str(hpc_url or "")
    env["MUP_SEND_HPC_LOGIN"] = str(hpc_login or "")
    env["MUP_SEND_HPC_PASSWORD"] = str(hpc_password or "")
    env.setdefault("MUP_SEND_HPC_TEMPLATE", DEFAULT_HPC_TEMPLATE)
    env.setdefault("MUP_SEND_HPC_VERSION", DEFAULT_HPC_VERSION)
    env.setdefault("MUP_SEND_HPC_API_MODE", DEFAULT_HPC_API_MODE)
    env["MUP_SEND_TIMEOUT_MIN"] = _num_text(timeout_min)
    env["MUP_SEND_POLL_SEC"] = _num_text(poll_seconds)
    env["MUP_SEND_PRIORITY"] = normalize_priority(priority)
    env["MUP_SEND_EVENTS"] = str(events_path or "")
    env["MUP_SEND_LOG"] = str(log_path or "")
    if mode == MODE_NOSUBMIT:
        env["MUP_SEND_NOSUBMIT"] = "1"
    else:
        env.pop("MUP_SEND_NOSUBMIT", None)
    if insecure_tls:
        env["MUP_SEND_INSECURE_TLS"] = "1"
    else:
        env.pop("MUP_SEND_INSECURE_TLS", None)
    if ftp_password:
        env["MUP_SEND_FTP_PASSWORD"] = str(ftp_password)
    else:
        env.pop("MUP_SEND_FTP_PASSWORD", None)
    if ftp_user:
        # MUP 原生 vault 配置的 URI 只有 protocol://host[:port]（IL:
        # MTDRemoteFileVaultConfiguration::BuildVault），用户名与口令分开给；
        # URI 没带 user@ 时宿主靠这个变量补用户名。
        env["MUP_SEND_FTP_USER"] = str(ftp_user)
    else:
        env.pop("MUP_SEND_FTP_USER", None)
    return env


def default_host_exe():
    """默认宿主路径（仓库内相对位置，随仓库分发）。"""
    return str(Path(__file__).resolve().parent / DEFAULT_HOST_EXE)


_HOST_SRC = Path(__file__).resolve().parent / "tools" / "mup_host" / "MupSendHost.cs"
_HOST_BUILD_BAT = Path(__file__).resolve().parent / "tools" / "mup_host" / "build_host.bat"


def _ensure_host_exe(exe, src, build_bat, runner=None):
    """exe 缺失或比源码旧时用 ``build_host.bat`` 重编，返回构建记录。

    发布包只带 ``MupSendHost.cs``（不带 exe）；内网应用本包后 .cs 的 mtime
    比旧 exe 新，这里自动重编，否则会拿旧宿主跑新契约（老宿主不认识
    ``MUP_SEND_SUBJECTS``，整批发送会以「缺少对象」失败——正是这个缺陷的
    运行期表现）。编译用系统自带 .NET 4.0 csc，无需 SDK。

    返回 ``{"exe", "rebuilt", "reason"}``；编译失败抛 ``RuntimeError``（带编译器输出）。
    """
    exe = Path(exe)
    src = Path(src)
    build_bat = Path(build_bat)
    if not src.is_file() or not build_bat.is_file():
        return {"exe": str(exe), "rebuilt": False, "reason": "source_missing"}
    if exe.is_file() and exe.stat().st_mtime >= src.stat().st_mtime:
        return {"exe": str(exe), "rebuilt": False, "reason": "up_to_date"}
    if os.name != "nt":
        return {"exe": str(exe), "rebuilt": False, "reason": "non_windows"}
    run = runner or (lambda cmd: subprocess.run(
        cmd, cwd=str(build_bat.parent), text=True, errors="replace",
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT))
    proc = run(["cmd", "/c", str(build_bat)])
    output = (getattr(proc, "stdout", "") or "").strip()
    if getattr(proc, "returncode", 1) != 0 or not exe.is_file():
        raise RuntimeError("宿主编译失败（{}）：{}".format(
            build_bat, (output or "无编译器输出")[-800:]))
    return {"exe": str(exe), "rebuilt": True, "reason": "source_newer"}


def ensure_host_exe(host_exe=None):
    """确保宿主 exe 与 ``MupSendHost.cs`` 同版；显式自定义路径只检查不重编。"""
    resolved = str(host_exe or default_host_exe())
    if host_exe and Path(resolved).resolve() != Path(default_host_exe()).resolve():
        return {"exe": resolved, "rebuilt": False, "reason": "custom_path"}
    return _ensure_host_exe(resolved, _HOST_SRC, _HOST_BUILD_BAT)


def probe_hpc_tls(hpc_url, timeout=10.0):
    """只读探测 HPC 集群 https 证书是否被本机信任（真发前的闸门）。

    内网 HPC 常用自签证书：宿主的 .NET 客户端默认拒绝，提交会在 HPC 侧
    抛「远端证书无效/未能为 SSL/TLS 安全通道建立信任关系」，结果是高程父
    作业直接 Failed、整批 16 个 CFD 一个都没提交（2026-11-27 内网实况）。
    这里在 ``Add`` 之前用本机信任库探一次，把这种确定会全灭的提交挡下来。

    Python 与 .NET Framework 都读 Windows 证书库，结论一致；探测本身失败
    （网络/握手问题）返回 ``trusted=None`` 表示**无法判定**，不拦。
    """
    from urllib.parse import urlparse
    url = str(hpc_url or "").strip()
    parsed = urlparse(url)
    if parsed.scheme.lower() != "https":
        return {"applicable": False, "trusted": None, "detail": "非 https 地址"}
    host = parsed.hostname or ""
    if not host:
        return {"applicable": True, "trusted": None, "detail": "URL 里没有主机名"}
    port = parsed.port or 443
    import socket
    import ssl
    context = ssl.create_default_context()
    try:
        with socket.create_connection((host, port), timeout=timeout) as sock:
            with context.wrap_socket(sock, server_hostname=host):
                return {"applicable": True, "trusted": True, "detail": "证书被本机信任"}
    except ssl.SSLCertVerificationError as exc:
        detail = getattr(exc, "verify_message", "") or str(exc)
        return {"applicable": True, "trusted": False, "detail": detail}
    except (OSError, ValueError, ssl.SSLError) as exc:
        return {"applicable": True, "trusted": None,
                "detail": "探测未完成：{}: {}".format(type(exc).__name__, exc)}


def _tls_gate(receipt, warnings, hpc_url, insecure_tls, probe=None):
    """真发前的 TLS 闸门：确定证书不受信就 fail closed，一个对象都不提交。"""
    if insecure_tls:
        receipt["host"]["tls"] = {"applicable": True, "trusted": None,
                                  "skipped": True, "detail": "已跳过 TLS 校验"}
        return None
    probe = probe or probe_hpc_tls
    result = probe(hpc_url)
    receipt["host"]["tls"] = dict(result)
    if result.get("trusted") is False:
        detail = str(result.get("detail") or "证书无效")
        reason = ("HPC 集群证书不被本机信任（{}）：提交作业会被 TLS 拒绝，"
                  "本次没有向集群提交任何作业。内网自签证书请在「连接配置」勾选"
                  "『跳过 TLS 校验（仅内网自签证书）』（等价 MUP_SEND_INSECURE_TLS=1）"
                  "后重试").format(detail)
        receipt["exitCode"] = 2
        receipt["reason"] = "tls_untrusted"
        warnings.append(reason)
        return reason
    if result.get("applicable") and result.get("trusted") is None:
        warnings.append("HPC TLS 证书探测未完成（{}）；继续以宿主结果为准".format(
            result.get("detail") or "未知原因"))
    return None


_ERROR_HINTS = ("证书", "SSL", "TLS", "异常", "Exception", "Unauthorized", "denied",
                "拒绝", "fail", "ERROR", "错误", "失败", "超时", "timeout")


def _host_error_excerpt(log_path, limit=3):
    """从宿主日志尾部挑出最能说明失败原因的行（TLS 异常/启动失败等）。"""
    if not log_path:
        return []
    try:
        with open(log_path, "r", encoding="utf-8", errors="replace") as f:
            lines = [ln.strip() for ln in f][-400:]
    except OSError:
        return []
    picked = [ln for ln in lines if ln and any(
        hint.lower() in ln.lower() for hint in _ERROR_HINTS)]
    return picked[-limit:]


def _attach_host_errors(receipt):
    """失败时把宿主日志里的错误行挂到 receipt（向导/报告直接转述）。"""
    excerpt = _host_error_excerpt((receipt.get("host") or {}).get("logPath"))
    if excerpt:
        receipt["host"]["errors"] = excerpt
        receipt["warnings"].append("宿主日志错误: {}".format("；".join(excerpt)))
    return excerpt


def _prepare_host_cmd(host_cmd, host_exe, receipt, warnings):
    """确定要拉起的宿主命令行；失败时把原因写进 receipt 并返回 ``(None, 原因)``。"""
    if host_cmd:
        return list(host_cmd), None
    try:
        build = ensure_host_exe(host_exe)
    except RuntimeError as exc:
        receipt["exitCode"] = 2
        receipt["reason"] = "host_build_failed"
        warnings.append(str(exc))
        return None, str(exc)
    receipt["host"]["exe"] = build["exe"]
    receipt["host"]["build"] = {"rebuilt": bool(build["rebuilt"]), "reason": build["reason"]}
    if build["rebuilt"]:
        warnings.append("宿主 exe 比源码旧或缺失，已用 tools/mup_host/build_host.bat 重编：{}"
                        .format(build["exe"]))
    if not Path(build["exe"]).is_file():
        reason = ("宿主可执行: {}（找不到 exe，且无法用 tools/mup_host/build_host.bat 编译；"
                  "详见 warnings）".format(build["exe"]))
        receipt["exitCode"] = 2
        receipt["reason"] = "config_error"
        warnings.append(reason)
        return None, reason
    return [build["exe"]], None


# ---------------------------------------------------------------------------
# CFD 预检（全只读）
# ---------------------------------------------------------------------------
def cfd_preflight(query, db, case_token, subject_token, apply,
                  allow_residual_inputs=False):
    """CFD 重算发送前置：subject 必须是本 Case 的 DASCFDObject、DataContainer
    存在、CFDOutputs 恰 1 行；``--apply`` 时 ``CFDResultFiles`` 必须为 0
    （红线 10d）；无结果但有 ``CFDInputFiles`` 关联行 ⇒ 复位残留，拒绝重发。
    返回 frame：

    ``{"ok", "checks", "warnings", "case", "subject", "alreadyHasResults"}``

    ``allow_residual_inputs``（重发模式，2026-12-08）：失败重发只针对库面证明
    ``failed`` 的对象。失败收尾时 MUP 自己的 ``ExecutionEndedCallback`` 会清理
    结果文件，但可能留下 ``CFDInputFiles`` 关联行；上一轮同一宿主进程里手工复位
    后重发会 EF Attach 重复主键（内网待办A 59157 前），而**新宿主进程** Add 会
    重新走 ``DASController.PrepareCFD`` → ``TryCleanFiles``（IL 实测：清理
    ComputationObject.Files 并删盘文件）后再执行。因此重发模式把该残留降级为
    告警而不是拦下；结果文件（红线 10d）照旧拒绝。
    """
    checks = []
    warnings = []
    case_info = {"id": None, "name": ""}
    subject_info = {"analysisId": None, "compId": None, "name": "",
                    "synthesisNumber": None, "direction": None, "stability": None}
    already = None
    case_id = None
    try:
        case_id = mup_compute_wait.resolve_case_id(query, db, case_token)
        checks.append(_chk("case_resolve", True, case_id))
    except Exception as exc:  # noqa: BLE001 —— 解析失败即止，后续检查没有意义
        checks.append(_chk("case_resolve", False, "", str(exc)))

    if case_id:
        case_info["id"] = case_id
        case_info["name"] = _case_name(query, db, case_id)
        token = str(subject_token or "").strip()
        if mup_vault_names.is_guid(token):
            try:
                # 注意列名：dbo.ComputationObject 没有 Name 列（实库 INFORMATION_SCHEMA
                # 实测，2026-11-22），对象说明用 dbo.CFD.Description。
                rows = query(db, (
                    "SELECT ISNULL(CONVERT(nvarchar(36), co.Id),''), "
                    "ISNULL(CONVERT(nvarchar(4000), cfd.Description),''), "
                    "ISNULL(CONVERT(nvarchar(20), cfd.Direction),''), "
                    "ISNULL(CONVERT(nvarchar(20), cfd.Stability),''), "
                    "ISNULL(CONVERT(nvarchar(36), co.CFD_Id),'') "
                    "FROM dbo.ComputationObject co JOIN dbo.CFD cfd ON cfd.Id=co.CFD_Id "
                    "WHERE co.Parent_Id={case} AND co.Discriminator={disc} AND co.Id={subject};"
                ).format(case=mup_compute_wait._lit(case_id),
                         disc=mup_compute_wait._lit(DISC_CFD_OBJECT),
                         subject=mup_compute_wait._lit(token)))
            except Exception as exc:  # noqa: BLE001
                checks.append(_chk("subject_resolve", False, token,
                                   "读库失败: {}".format(exc)))
                rows = []
            if len(rows) == 1:
                row = rows[0]
                comp_id, name, direction, stability, cfd_id = (
                    str(row[i]).strip() for i in range(5))
                checks.append(_chk("subject_resolve", True, comp_id))
                subject_info.update(compId=comp_id or None, name=name,
                                    direction=_int_or_none(direction),
                                    stability=_int_or_none(stability))
                # 3. ComputationObject.CFD_Id -> dbo.CFD.Id 必须存在（DataContainer）
                if cfd_id:
                    try:
                        cnt = query(db, "SELECT COUNT(*) FROM dbo.CFD WHERE Id={};".format(
                            mup_compute_wait._lit(cfd_id)))
                        checks.append(_chk("cfd_datacontainer",
                                           bool(cnt) and int(cnt[0][0]) == 1, cfd_id,
                                           "" if cnt and int(cnt[0][0]) == 1
                                           else "CFD DataContainer 行不存在"))
                    except Exception as exc:  # noqa: BLE001
                        checks.append(_chk("cfd_datacontainer", False, cfd_id,
                                           "读库失败: {}".format(exc)))
                    # 4/5. CFDOutputs 恰 1 行；CFDResultFiles 行数（apply 必须为 0）
                    try:
                        counts = query(db, (
                            "SELECT "
                            "(SELECT COUNT(*) FROM dbo.CFDOutputs WHERE CFD_Id={cfd}), "
                            "(SELECT COUNT(*) FROM dbo.CFDResultFiles WHERE CFDId={cfd});"
                        ).format(cfd=mup_compute_wait._lit(cfd_id)))
                        outputs = int(counts[0][0]) if counts else -1
                        files = int(counts[0][1]) if counts else -1
                        checks.append(_chk(
                            "cfd_outputs_row", outputs == 1, outputs,
                            "" if outputs == 1 else
                            "CFDOutputs 应恰 1 行（0 行=GUI 载入 NRE 形态，多行=归属不明）"))
                        already = files > 0
                        if apply and already:
                            checks.append(_chk(
                                "cfd_result_files", False, files,
                                "已有 {} 行结果（红线 10d：已有结果的 CFD 不允许重发）".format(files)))
                        else:
                            checks.append(_chk("cfd_result_files", True, files,
                                               "已有结果" if already else ""))
                    except Exception as exc:  # noqa: BLE001
                        checks.append(_chk("cfd_outputs_row", False, "",
                                           "读库失败: {}".format(exc)))
                    # 4b. CFDInputFiles 残留（内网待办A 根因，2026-11-23 作业 59157 前）：
                    # 复位只清 CFDOutputs 时输入文件关联行会留下；重发时框架写回同一批
                    # 输入文件 → EF Attach 重复主键。已有结果的 CFD 正常带输入行，不判。
                    if already is not None:
                        try:
                            ins = query(db, (
                                "SELECT COUNT(*) FROM dbo.CFDInputFiles WHERE CFDId={cfd};"
                            ).format(cfd=mup_compute_wait._lit(cfd_id)))
                            input_files = int(ins[0][0]) if ins else -1
                            residual = (not already) and input_files > 0
                            if residual and allow_residual_inputs:
                                warnings.append(
                                    "CFD {} 有 {} 行 CFDInputFiles 残留：重发模式允许继续；"
                                    "新宿主进程的 Add 会在 PrepareCFD 里清理文件关联"
                                    "（TryCleanFiles）后重新执行".format(
                                        str(subject_info.get("compId") or token),
                                        input_files))
                                checks.append(_chk(
                                    "cfd_input_files_residual", True, input_files,
                                    "重发模式：残留输入关联随 Add 的 TryCleanFiles 清理"))
                            else:
                                checks.append(_chk(
                                    "cfd_input_files_residual", not residual, input_files,
                                    ("存在 {} 行 CFDInputFiles 残留（输出已复位但输入关联未清）；"
                                     "重发会 EF Attach 重复主键（内网待办A 59157 前根因）。"
                                     "先按红线清理该 CFD 的输入文件关联行").format(input_files)
                                    if residual else ""))
                        except Exception as exc:  # noqa: BLE001
                            checks.append(_chk("cfd_input_files_residual", False, "",
                                               "读库失败: {}".format(exc)))
                else:
                    checks.append(_chk("cfd_datacontainer", False, "",
                                       "ComputationObject.CFD_Id 为空"))
            elif len(rows) == 0:
                checks.append(_chk(
                    "subject_resolve", False, token,
                    "本 Case 下找不到该 ComputationObject.Id（或不是 {}）".format(DISC_CFD_OBJECT)))
            else:
                checks.append(_chk("subject_resolve", False, token,
                                   "命中 {} 行，无法唯一定位".format(len(rows))))
        else:
            checks.append(_chk(
                "subject_resolve", False, token,
                "CFD 的 --subject 必须是 ComputationObject.Id（GUID）；"
                "方向等业务键不在本模块解析范围"))

    ok = bool(checks) and all(c["ok"] for c in checks)
    return {"ok": ok, "checks": checks, "warnings": warnings,
            "case": case_info, "subject": subject_info,
            "alreadyHasResults": already}


def _int_or_none(token):
    try:
        return int(str(token).strip())
    except (TypeError, ValueError):
        return None


# ---------------------------------------------------------------------------
# WRA（综合）预检（全只读）
# ---------------------------------------------------------------------------
def _wra_subject_where(subject_token):
    """--subject 的 WHERE 片段：Id（analysis/comp）或 Name（中文走 _sql_text）。"""
    text = str(subject_token or "").strip()
    clauses = []
    if mup_vault_names.is_guid(text):
        lit = mup_compute_wait._lit(text)
        clauses.append("a.Id={}".format(lit))
        clauses.append("a.ComputationObject_Id={}".format(lit))
    clauses.append("a.Name={}".format(mw._sql_text(text)))
    return " OR ".join(clauses)


def wra_preflight(query, db, case_token, subject_token, apply, waiter=None,
                  timeout_seconds=mup_compute_wait.DEFAULT_TIMEOUT_SECONDS,
                  poll_seconds=mup_compute_wait.DEFAULT_POLL_SECONDS,
                  allow_gaps=False, wait_once=False,
                  allow_failed_rerun=False):
    """综合发送前置：解析 case/subject → 只读检查（参数/CFD 链接/限功率/
    综合号/元素/气象装配/输出行）→ WROutputs 恰 1 行 + apply 结果为空
    → 等 CFD 算完（fail-closed）。

    ``wait_once=True``：CFD 等待只做一次快照盘点、不轮询。dry-run/nosubmit
    默认用它（不让只读检查卡住几小时）；apply 必须完整等待。

    ``allow_failed_rerun``（重发模式，2026-12-08）：MUP 的失败收尾把
    ``WROutputs.ExecutionStatus`` 写成 2 且 ``ErrorCode`` 非空（``ComputationFinish``
    IL：错误分支 set_ErrorCode + FinalStatus=6 + TryCleanFiles）。这既不是「已有
    结果」，也不能按普通 apply 语义放行。重发模式只在**库面证明失败且没有结果
    文件**（``WRAnalysisResultFiles`` 为 0）时放行；另有结果文件或 ErrorCode 为空
    的 status=2 仍按红线拒绝。

    返回 frame 同 ``cfd_preflight``，另含 ``cfdIds``（WRAAnalysis_CFDs 链接，
    即 ComputationObject.Id 身份，供等待器与 receipt）。
    """
    checks = []
    warnings = []
    case_info = {"id": None, "name": ""}
    subject_info = {"analysisId": None, "compId": None, "name": "",
                    "synthesisNumber": None, "direction": None, "stability": None}
    already = None
    failed_rerun = False
    cfd_ids = []
    case_id = None
    p_curt = "UNKNOWN"
    p_large = "UNKNOWN"

    def _fail(name, value="", detail=""):
        checks.append(_chk(name, False, value, detail))

    try:
        case_id = mup_compute_wait.resolve_case_id(query, db, case_token)
        checks.append(_chk("case_resolve", True, case_id))
    except Exception as exc:  # noqa: BLE001
        _fail("case_resolve", "", str(exc))

    analysis_id = None
    comp_id = None
    if case_id:
        case_info["id"] = case_id
        case_info["name"] = _case_name(query, db, case_id)
        try:
            rows = query(db, (
                "SELECT ISNULL(CONVERT(nvarchar(36), a.Id),''), ISNULL(a.Name,''), "
                "ISNULL(CONVERT(nvarchar(20), a.SynthesisNumber),''), "
                "ISNULL(CONVERT(nvarchar(36), a.ComputationObject_Id),'') "
                "FROM dbo.WRAAnalysis a JOIN dbo.ComputationObject co ON co.Id=a.ComputationObject_Id "
                "WHERE co.Parent_Id={case} AND ({where});"
            ).format(case=mup_compute_wait._lit(case_id),
                     where=_wra_subject_where(subject_token)))
        except Exception as exc:  # noqa: BLE001
            rows = []
            _fail("subject_resolve", subject_token or "", "读库失败: {}".format(exc))
        if len(rows) == 1:
            row = rows[0]
            analysis_id, name, number, comp_id = (str(row[i]).strip() for i in range(4))
            checks.append(_chk("subject_resolve", True, analysis_id))
            subject_info.update(analysisId=analysis_id or None, name=name,
                                synthesisNumber=_int_or_none(number),
                                compId=comp_id or None)
        elif len(rows) == 0:
            _fail("subject_resolve", subject_token or "",
                  "本 Case 下按 Id/ComputationObject_Id/Name 都找不到综合")
        else:
            _fail("subject_resolve", subject_token or "",
                  "命中 {} 个综合，无法唯一定位；请用综合 Id 精确指定".format(len(rows)))

    if analysis_id:
        lit_a = mup_compute_wait._lit(analysis_id)
        lit_case = mup_compute_wait._lit(case_id)
        # ---- 六条前置 ----
        # 1. 参数行恰 1 + 并行核数 + IEC 开关
        try:
            params = query(db, (
                "SELECT "
                "(SELECT COUNT(*) FROM dbo.WRAAnalysisParameters WHERE WRAAnalysis_Id={a}), "
                "COALESCE((SELECT CASE WHEN Global_ParallelCore IS NULL THEN 'NULL' "
                "ELSE CONVERT(nvarchar(20), Global_ParallelCore) END "
                "FROM dbo.WRAAnalysisParameters WHERE WRAAnalysis_Id={a}), 'NO_ROW'), "
                "COALESCE((SELECT CASE WHEN Global_ComputeIec IS NULL THEN 'NULL' "
                "ELSE CONVERT(nvarchar(4), Global_ComputeIec) END "
                "FROM dbo.WRAAnalysisParameters WHERE WRAAnalysis_Id={a}), 'NO_ROW'), "
                "COALESCE((SELECT CASE WHEN Global_ComputeCurtailment IS NULL THEN 'NULL' "
                "ELSE CONVERT(nvarchar(4), Global_ComputeCurtailment) END "
                "FROM dbo.WRAAnalysisParameters WHERE WRAAnalysis_Id={a}), 'NO_ROW'), "
                "COALESCE((SELECT CASE WHEN Wake_LargeParkComputation IS NULL THEN 'NULL' "
                "ELSE CONVERT(nvarchar(4), Wake_LargeParkComputation) END "
                "FROM dbo.WRAAnalysisParameters WHERE WRAAnalysis_Id={a}), 'NO_ROW'), "
                "COALESCE((SELECT CASE WHEN MatrixDimensions_DirectionStep IS NULL THEN 'NULL' "
                "ELSE CONVERT(nvarchar(40), MatrixDimensions_DirectionStep) END "
                "FROM dbo.WRAAnalysisParameters WHERE WRAAnalysis_Id={a}), 'NO_ROW'), "
                "COALESCE((SELECT CASE WHEN MatrixDimensions_DirectionMaxValue IS NULL THEN 'NULL' "
                "ELSE CONVERT(nvarchar(40), MatrixDimensions_DirectionMaxValue) END "
                "FROM dbo.WRAAnalysisParameters WHERE WRAAnalysis_Id={a}), 'NO_ROW');"
            ).format(a=lit_a))
            p = params[0] if params else ["0", "NO_ROW", "NO_ROW", "NO_ROW", "NO_ROW",
                                          "NO_ROW", "NO_ROW"]
            p_count, p_core, p_iec, p_curt, p_large, p_step, p_max = (
                str(p[i]).strip() for i in range(7))
            checks.append(_chk("params_row", p_count == "1", p_count,
                               "" if p_count == "1" else
                               "WRAAnalysisParameters 应恰 1 行"))
            core = _int_or_none(p_core)
            checks.append(_chk("parallel_core",
                               core is not None and core >= 1, p_core,
                               "" if core is not None and core >= 1 else
                               "Global_ParallelCore 必须 >= 1（缺行/NULL 也算失败）"))
            checks.append(_chk("compute_iec", p_iec in ("0", "1"), p_iec,
                               "" if p_iec in ("0", "1") else
                               "Global_ComputeIec 必须是 0/1 且非 NULL"))
            checks.append(_chk("compute_large_park", p_large in ("0", "1"), p_large,
                               "" if p_large in ("0", "1") else
                               "Wake_LargeParkComputation 必须是 0/1 且非 NULL"
                               "（本次发送是否启用大风场的唯一证据）"))
            # 方向网格（2026-12-03）：方向轴必须是完整 360° 圆盘、步长 1°；非 360/非 1
            # 会在集群计算时失败（缺 351–360° 段泛化成“发生一个或多个错误”，或
            # AddValuesAtY 的 y is not contained in the list），发送在这里先拦下。
            max_problem = mup_direction_grid.direction_max_problem(
                None if p_max == "NO_ROW" else p_max)
            checks.append(_chk("direction_max", max_problem is None, p_max,
                               max_problem or ""))
            step_problem = mup_direction_grid.direction_step_problem(
                None if p_step == "NO_ROW" else p_step)
            checks.append(_chk("direction_step", step_problem is None, p_step,
                               step_problem or ""))
        except Exception as exc:  # noqa: BLE001
            p_curt = "UNKNOWN"
            p_large = "UNKNOWN"
            _fail("params_row", "", "读库失败: {}".format(exc))
        # 2. CFD 链接数 > 0；每个 CFD_Id 命中本 Case 的 DASCFDObject 且 CFD_Id 非空（两跳）
        links_ok = False
        try:
            link_rows = query(db, (
                "SELECT ISNULL(CONVERT(nvarchar(36), l.CFD_Id),''), "
                "CASE WHEN co.Id IS NULL THEN 0 ELSE 1 END, "
                "ISNULL(co.Discriminator,''), "
                "CASE WHEN cfd.Id IS NULL THEN 0 ELSE 1 END "
                "FROM dbo.WRAAnalysis_CFDs l "
                "LEFT JOIN dbo.ComputationObject co "
                " ON co.Id=l.CFD_Id AND co.Parent_Id={case} AND co.Discriminator={disc} "
                "LEFT JOIN dbo.CFD cfd ON cfd.Id=co.CFD_Id "
                "WHERE l.WRAAnalysis_Id={a} ORDER BY l.CFD_Id;"
            ).format(case=lit_case, disc=mup_compute_wait._lit(DISC_CFD_OBJECT), a=lit_a))
            links_ok = len(link_rows) > 0
            bad = []
            for lr in link_rows:
                cid, in_case, disc, has_cfd = (str(lr[i]).strip() for i in range(4))
                if not cid:
                    bad.append("(CFD_Id 为空)")
                    continue
                cfd_ids.append(cid)
                if in_case != "1":
                    bad.append("{}: 不在本 Case 的 DASCFDObject 里".format(cid))
                elif disc != DISC_CFD_OBJECT:
                    bad.append("{}: Discriminator={}".format(cid, disc or "空"))
                elif has_cfd != "1":
                    bad.append("{}: CFD_Id 未指向 dbo.CFD 行".format(cid))
            checks.append(_chk(
                "cfd_links", links_ok and not bad, len(link_rows),
                "" if (links_ok and not bad) else
                ("CFD 链接数为 0" if not link_rows else "; ".join(bad[:5]))))
        except Exception as exc:  # noqa: BLE001
            _fail("cfd_links", "", "读库失败: {}".format(exc))
        # 3. 限功率：开关 1 时必须有 MTDCurtailmentConstraint 规则行；0 时无要求
        try:
            if p_curt == "1":
                rules = query(db, (
                    "SELECT COUNT(*) FROM dbo.CurtailmentConstraints "
                    "WHERE Discriminator={disc} AND WRAAnalysis_Id={a};"
                ).format(disc=mup_compute_wait._lit(DISC_CURTAILMENT), a=lit_a))
                n = int(rules[0][0]) if rules else 0
                checks.append(_chk("curtailment_rules", n > 0, n,
                                   "" if n > 0 else
                                   "Global_ComputeCurtailment=1 但无规则行"))
            elif p_curt == "0":
                checks.append(_chk("curtailment_rules", True, "0",
                                   "开关=0，无要求"))
            else:
                checks.append(_chk("curtailment_rules", False, p_curt,
                                   "开关值异常（{}），无法评估限功率前置".format(p_curt)))
        except Exception as exc:  # noqa: BLE001
            _fail("curtailment_rules", "", "读库失败: {}".format(exc))
        # 3b. 大风场：开关=1 时每个场区配置必须有 LargeParkThrustCurve_Id + Files
        # 多边形行（IL: ReadLargeParkFile 对 null 抛 ArgumentNullException，
        # CreateWRLargeParkModel 对 null 曲线直接 callvirt GetCurveValues）。
        # 不猜参数值：库面只能确证「有配置行 + 有曲线 + 有文件」，DMean/HMean/
        # IBL 的数值合法性仍归写者与 GUI（无数值上下限证据）。
        try:
            if p_large == "1":
                large = query(db, (
                    "SELECT "
                    "(SELECT COUNT(*) FROM dbo.WRAAnalysisLargeParkConfiguration "
                    " WHERE WRAAnalysis_Id={a}), "
                    "(SELECT COUNT(*) FROM dbo.WRAAnalysisLargeParkConfiguration "
                    " WHERE WRAAnalysis_Id={a} "
                    " AND LargeParkThrustCurve_Id IS NOT NULL "
                    " AND LTRIM(RTRIM(LargeParkThrustCurve_Id))<>''), "
                    "(SELECT COUNT(*) FROM dbo.Files f "
                    " JOIN dbo.WRAAnalysisLargeParkConfiguration lp "
                    " ON lp.Id=f.LargeParkFile_Id "
                    " WHERE lp.WRAAnalysis_Id={a} "
                    " AND f.Discriminator={disc});"
                ).format(a=lit_a, disc=mup_compute_wait._lit(DISC_LARGEPARK_FILE)))
                lp_count, lp_curve, lp_file = (
                    int(large[0][i] or 0) if large else 0 for i in range(3))
                checks.append(_chk(
                    "large_park_config", lp_count > 0, lp_count,
                    "" if lp_count > 0 else
                    "Wake_LargeParkComputation=1 但无 WRAAnalysisLargeParkConfiguration 行"))
                checks.append(_chk(
                    "large_park_thrust_curve", lp_count > 0 and lp_curve == lp_count,
                    lp_curve,
                    "" if lp_count > 0 and lp_curve == lp_count else
                    "有 {} / {} 个场区缺 LargeParkThrustCurve_Id；激活的场区必须全部有"
                    "代表性推力曲线".format(lp_count - lp_curve, lp_count)))
                checks.append(_chk(
                    "large_park_files", lp_count > 0 and lp_file > 0, lp_file,
                    "" if lp_count > 0 and lp_file > 0 else
                    "无 MTDWRAAnalysisLargeParkFile 多边形 Files 行（ReadLargeParkFile "
                    "对 null 抛 ArgumentNullException）"))
            elif p_large == "0":
                for name in ("large_park_config", "large_park_thrust_curve", "large_park_files"):
                    checks.append(_chk(name, True, "0", "开关=0，无要求"))
            else:
                for name in ("large_park_config", "large_park_thrust_curve", "large_park_files"):
                    checks.append(_chk(name, False, p_large,
                                       "开关值异常（{}），无法评估大风场前置".format(p_large)))
        except Exception as exc:  # noqa: BLE001
            _fail("large_park_config", "", "读库失败: {}".format(exc))
        # 4. 同 Case 内 SynthesisNumber 不重复（排除自身）
        if subject_info["synthesisNumber"] is None:
            _fail("synthesis_number_unique", "", "综合号缺失，无法查重")
        else:
            try:
                dup = query(db, (
                    "SELECT COUNT(*) FROM dbo.WRAAnalysis a "
                    "JOIN dbo.ComputationObject co ON co.Id=a.ComputationObject_Id "
                    "WHERE co.Parent_Id={case} AND a.SynthesisNumber={num} AND a.Id<>{a};"
                ).format(case=lit_case, num=int(subject_info["synthesisNumber"]),
                         a=lit_a))
                n = int(dup[0][0]) if dup else -1
                checks.append(_chk("synthesis_number_unique", n == 0, n,
                                   "" if n == 0 else
                                   "同 Case 内已有 {} 个同号综合".format(n)))
            except Exception as exc:  # noqa: BLE001
                _fail("synthesis_number_unique", "", "读库失败: {}".format(exc))
        # 5. WRAAnalysisElements 无悬空 Element_Id
        try:
            dangling = query(db, (
                "SELECT COUNT(*) FROM dbo.WRAAnalysisElements e "
                "LEFT JOIN dbo.Elements el ON el.Id=e.Element_Id "
                "WHERE e.WRAAnalysis_Id={a} AND e.Element_Id IS NOT NULL "
                "AND el.Id IS NULL;"
            ).format(a=lit_a))
            n = int(dangling[0][0]) if dangling else -1
            checks.append(_chk("elements_no_dangling", n == 0, n,
                               "" if n == 0 else "有 {} 个悬空 Element_Id".format(n)))
        except Exception as exc:  # noqa: BLE001
            _fail("elements_no_dangling", "", "读库失败: {}".format(exc))
        # 5b. 参考气象配置的形状：必须存在、必须是元素级（Element_Id 非空）、
        #     必须在链接集合里。外网真库 5/5（MUPLocalDb，2026-11-23 只读）全部满足；
        #     内网 59313 的失败对象是一条 Element_Id=NULL 的综合级参考行——
        #     块遍历 ClimatologyCollection 时该行没有元素/计算点绑定（待内网回传核实）。
        try:
            ref = query(db, (
                "SELECT "
                "(SELECT COUNT(*) FROM dbo.WRAAnalysisClimatologyConfiguration c "
                " WHERE c.Id=a.ReferenceClimatology_Id), "
                "(SELECT COUNT(*) FROM dbo.WRAAnalysisClimatologyConfiguration c "
                " WHERE c.Id=a.ReferenceClimatology_Id "
                " AND c.Element_Id IS NOT NULL AND LTRIM(RTRIM(c.Element_Id))<>''), "
                "(SELECT COUNT(*) FROM dbo.WRAAnalysis_ClimatologyConfiguration l "
                " WHERE l.WRAAnalysis_Id=a.Id "
                " AND l.WRAAnalysisClimatologyConfiguration_Id=a.ReferenceClimatology_Id) "
                "FROM dbo.WRAAnalysis a WHERE a.Id={a};"
            ).format(a=lit_a))
            ref_exists, ref_elem, ref_link = (
                int(ref[0][i]) if ref else -1 for i in range(3))
            checks.append(_chk(
                "synthesis_reference_config", ref_exists == 1, ref_exists,
                "" if ref_exists == 1 else
                "ReferenceClimatology_Id 解析不到唯一气象配置行"))
            checks.append(_chk(
                "synthesis_reference_element", ref_elem == 1, ref_elem,
                "" if ref_elem == 1 else
                "参考气象配置必须指向元素级配置（Element_Id 非空）；"
                "Element_Id=NULL 的综合级参考行在真库 0 例"))
            checks.append(_chk(
                "synthesis_reference_in_links", ref_link == 1, ref_link,
                "" if ref_link == 1 else
                "参考气象配置不在本综合的链接集合里（ReferenceClimatology_Id 不在 "
                "WRAAnalysis_ClimatologyConfiguration）"))
        except Exception as exc:  # noqa: BLE001
            _fail("synthesis_reference_config", "", "读库失败: {}".format(exc))
        # 5c. 链接集合的气象装配：链接行不得指向无元素的配置；每个元素级配置必须有
        #     同元素同 ComputationId 的 CPM 计算点行（外网真库 5/5 满足，2026-11-23 只读）。
        #     CPM = WRAAnalysisComputationPointConfidenceMethod，块
        #     CreateWRComputationPoints 按元素计算点装配。
        try:
            shape = query(db, (
                "SELECT "
                "(SELECT COUNT(*) FROM dbo.WRAAnalysis_ClimatologyConfiguration l "
                " JOIN dbo.WRAAnalysisClimatologyConfiguration c "
                " ON c.Id=l.WRAAnalysisClimatologyConfiguration_Id "
                " WHERE l.WRAAnalysis_Id=a.Id AND (c.Element_Id IS NULL "
                " OR LTRIM(RTRIM(c.Element_Id))='')), "
                "(SELECT COUNT(*) FROM dbo.WRAAnalysis_ClimatologyConfiguration l "
                " JOIN dbo.WRAAnalysisClimatologyConfiguration c "
                " ON c.Id=l.WRAAnalysisClimatologyConfiguration_Id "
                " WHERE l.WRAAnalysis_Id=a.Id AND c.Element_Id IS NOT NULL "
                " AND LTRIM(RTRIM(c.Element_Id))<>'' AND NOT EXISTS ("
                "  SELECT 1 FROM dbo.WRAAnalysisElements e "
                "  JOIN dbo.WRAAnalysisComputationPointConfidenceMethod m "
                "  ON m.WRAAnalysisElement_Id=e.Id "
                "  WHERE e.WRAAnalysis_Id=a.Id AND e.Element_Id=c.Element_Id "
                "  AND m.ComputationId=c.ComputationId)) "
                "FROM dbo.WRAAnalysis a WHERE a.Id={a};"
            ).format(a=lit_a))
            null_links, missing_cpm = (
                int(shape[0][i]) if shape else -1 for i in range(2))
            checks.append(_chk(
                "synthesis_climatology_links_element", null_links == 0, null_links,
                "" if null_links == 0 else
                "有 {} 行链接指向 Element_Id 为空的配置；块按集合遍历时该行没有"
                "元素/计算点绑定".format(null_links)))
            checks.append(_chk(
                "synthesis_climatology_cpm", missing_cpm == 0, missing_cpm,
                "" if missing_cpm == 0 else
                "有 {} 行元素级气象配置找不到同元素同 ComputationId 的 CPM 计算点行；"
                "CreateWRComputationPoints 按元素计算点装配（真库 0 例）".format(
                    missing_cpm)))
        except Exception as exc:  # noqa: BLE001
            _fail("synthesis_climatology_links_element", "", "读库失败: {}".format(exc))
        # 5d. 高度/湍流装配：每个链接配置必须有 Climatology_Id；SelectedHeight 必须
        #     精确命中其气象的 ClimatologyHeights.Meter（1e-6，与写者 height 成员校验
        #     一致）；UseTurbulence=1 时该高度必须有 TI/TISD 行（0.001，复用写者
        #     _has_ti_tisd 口径）。外网 36 个可读副本库共 193 行（含重复对象）全部
        #     命中高度；"=1 但无 TI/TISD" 0 例；本机 MUPLocalDb 5/5 亦命中。
        #     内网 2026-11-23 的失败对象参考行是 seed 探针盲设的 100m/True（气象名
        #     ..._120m），若 100m 不存在或无 TI/TISD，get_Item(SelectedHeight) 得
        #     null，随后取 HasTurbulence 即 NRE（【推导】，待内网 Step 0 核实）。
        try:
            shape3 = query(db, (
                "SELECT "
                "(SELECT COUNT(*) FROM dbo.WRAAnalysis_ClimatologyConfiguration l "
                " JOIN dbo.WRAAnalysisClimatologyConfiguration c "
                " ON c.Id=l.WRAAnalysisClimatologyConfiguration_Id "
                " WHERE l.WRAAnalysis_Id={a} AND c.Climatology_Id IS NULL) AS null_clim, "
                "(SELECT COUNT(*) FROM dbo.WRAAnalysis_ClimatologyConfiguration l "
                " JOIN dbo.WRAAnalysisClimatologyConfiguration c "
                " ON c.Id=l.WRAAnalysisClimatologyConfiguration_Id "
                " WHERE l.WRAAnalysis_Id={a} AND c.Climatology_Id IS NOT NULL "
                " AND NOT EXISTS ("
                "  SELECT 1 FROM dbo.ClimatologyHeights h "
                "  WHERE h.Climatology_Id=c.Climatology_Id "
                "  AND ABS(h.Meter-c.SelectedHeight)<0.000001)) AS bad_heights, "
                "(SELECT COUNT(*) FROM dbo.WRAAnalysis_ClimatologyConfiguration l "
                " JOIN dbo.WRAAnalysisClimatologyConfiguration c "
                " ON c.Id=l.WRAAnalysisClimatologyConfiguration_Id "
                " WHERE l.WRAAnalysis_Id={a} AND c.UseTurbulence=1 AND NOT EXISTS ("
                "  SELECT 1 FROM dbo.ClimatologyHeights h "
                "  WHERE h.Climatology_Id=c.Climatology_Id "
                "  AND ABS(h.Meter-c.SelectedHeight)<0.001 AND ("
                "   EXISTS (SELECT 1 FROM dbo.ClimatologyTurbulences t "
                "   WHERE t.ClimatologyHeight_Id=h.Id) OR "
                "   EXISTS (SELECT 1 FROM dbo.ClimatologyTurbulenceStandardDeviations d "
                "   WHERE d.ClimatologyHeight_Id=h.Id)))) AS missing_turb "
                "FROM dbo.WRAAnalysis a WHERE a.Id={a};"
            ).format(a=lit_a))
            null_clim, missing_height, missing_turb = (
                int(shape3[0][i]) if shape3 else -1 for i in range(3))
            checks.append(_chk(
                "synthesis_climatology_climatology_id", null_clim == 0, null_clim,
                "" if null_clim == 0 else
                "有 {} 行链接配置没有 Climatology_Id，无法装配高度".format(null_clim)))
            checks.append(_chk(
                "synthesis_height_matches_climatology", missing_height == 0,
                missing_height,
                "" if missing_height == 0 else
                "有 {} 行链接配置的 SelectedHeight 在所属气象的 ClimatologyHeights."
                "Meter 里找不到精确匹配（1e-6；外网样本综合全部命中）；块按 "
                "get_Item(SelectedHeight) 取高度，取不到会得到 null".format(
                    missing_height)))
            checks.append(_chk(
                "synthesis_turbulence_data", missing_turb == 0, missing_turb,
                "" if missing_turb == 0 else
                "有 {} 行链接配置 UseTurbulence=1，但其高度没有 TI/TISD 行"
                "（ClimatologyTurbulences / StandardDeviations；写者口径：无数据"
                "不应勾选湍流；样本库 0 例）".format(missing_turb)))
        except Exception as exc:  # noqa: BLE001
            _fail("synthesis_height_matches_climatology", "", "读库失败: {}".format(exc))
        # 6. 没有 IsFromPostCFD=1 的入口元素
        try:
            postcfd = query(db, (
                "SELECT COUNT(*) FROM dbo.WRAAnalysisElements e "
                "JOIN dbo.Elements el ON el.Id=e.Element_Id "
                "WHERE e.WRAAnalysis_Id={a} AND el.IsFromPostCFD=1;"
            ).format(a=lit_a))
            n = int(postcfd[0][0]) if postcfd else -1
            checks.append(_chk("no_postcfd_entry_elements", n == 0, n,
                               "" if n == 0 else
                               "有 {} 个 IsFromPostCFD=1 的入口元素".format(n)))
        except Exception as exc:  # noqa: BLE001
            _fail("no_postcfd_entry_elements", "", "读库失败: {}".format(exc))
        # ---- WROutputs 恰 1 行；apply 时综合结果为空 ----
        # 判据只用 WROutputs.ExecutionStatus（不用 PostCFDOutputs.ExecutionStatus）。
        # 重发模式还要两条只读事实：ErrorCode（失败收尾的非空标记）与
        # WRAnalysisResultFiles 行数（有结果文件就不许重发）。
        try:
            outs = query(db, (
                "SELECT "
                "(SELECT COUNT(*) FROM dbo.WROutputs WHERE WRAnalysis_Id={a}), "
                "ISNULL((SELECT CASE WHEN ExecutionStatus IS NULL THEN 'NULL' "
                "ELSE CONVERT(nvarchar(4), ExecutionStatus) END "
                "FROM dbo.WROutputs WHERE WRAnalysis_Id={a}), 'NO_ROW'), "
                "ISNULL((SELECT CASE WHEN NULLIF(LTRIM(RTRIM(ErrorCode)), '') IS NULL "
                "THEN '0' ELSE '1' END "
                "FROM dbo.WROutputs WHERE WRAnalysis_Id={a}), '0'), "
                "(SELECT COUNT(*) FROM dbo.WRAnalysisResultFiles WHERE WRId={a});"
            ).format(a=lit_a))
            o_count, o_status, o_error, o_files = (
                str(outs[0][i]).strip() for i in range(4)) if outs \
                else ("0", "NO_ROW", "0", "0")
            checks.append(_chk("wr_outputs_row", o_count == "1", o_count,
                               "" if o_count == "1" else
                               "WROutputs 应恰 1 行"))
            already = o_status == "2"
            error_flag = o_error == "1"
            try:
                files_count = int(o_files)
            except (TypeError, ValueError):
                files_count = -1
            failed_rerun = bool(allow_failed_rerun and already and error_flag
                                and files_count == 0)
            if apply and already and not failed_rerun:
                checks.append(_chk(
                    "synthesis_results_empty", False, o_status,
                    ("ExecutionStatus=2 且已有 {} 个结果文件，不允许重发（红线）".format(
                        files_count) if files_count != 0 else
                     "ExecutionStatus=2 且 ErrorCode 为空：视为已有结果，不允许重发"
                     "（确属失败请确认 ErrorCode 已写回；重发需要库面证明失败）")))
            elif failed_rerun:
                warnings.append(
                    "综合 {} 上次计算已失败（ExecutionStatus=2 且 ErrorCode 非空、"
                    "无结果文件）：重发模式允许重新发送".format(
                        subject_info.get("analysisId") or subject_token or ""))
                checks.append(_chk(
                    "synthesis_results_empty", True, o_status,
                    "重发模式：上次失败且无结果文件，允许重发"))
                # 失败重发不是「已有结果」：run_send_batch 不得把它归入 skipped。
                already = False
            else:
                checks.append(_chk("synthesis_results_empty", True, o_status,
                                   "已有结果" if already else ""))
        except Exception as exc:  # noqa: BLE001
            _fail("wr_outputs_row", "", "读库失败: {}".format(exc))
        # ---- 等 CFD 算完（全部前置过了才等；未完成 fail-closed，不调宿主）----
        if links_ok and cfd_ids and all(c["ok"] for c in checks):
            wait_kwargs = dict(db=db, kind=mup_compute_wait.KIND_CFD,
                               case_token=case_id, cfd_ids=cfd_ids,
                               timeout_seconds=float(timeout_seconds),
                               poll_seconds=float(poll_seconds),
                               allow_gaps=bool(allow_gaps),
                               once=bool(wait_once))
            if waiter is not None:
                try:
                    frame = waiter(**wait_kwargs)
                except Exception as exc:  # noqa: BLE001
                    frame = {"status": "error", "reason": "等待器异常: {}".format(exc)}
            else:
                # 默认等待器沿用注入的读通道（测试零真实库；生产 = mup_sql.run_sql）。
                try:
                    frame = mup_compute_wait.ComputeWaiter(query=query).wait(**wait_kwargs)
                except Exception as exc:  # noqa: BLE001
                    frame = {"status": "error", "reason": "等待器异常: {}".format(exc)}
            status = str(frame.get("status") or "")
            passed = status in ("completed", "completed_with_gaps")
            detail = "" if passed else str(frame.get("reason") or status)
            if wait_once and not passed and status not in (
                    "failed", "cancelled", "timeout", "error"):
                detail = (detail + "；" if detail else "") + \
                    "快照：dry-run/nosubmit 不等待；加 --wait-cfds 或 --apply 才轮询到全部完成"
            checks.append(_chk("cfd_wait", passed, status, detail))

    ok = bool(checks) and all(c["ok"] for c in checks)
    return {"ok": ok, "checks": checks, "warnings": warnings,
            "case": case_info, "subject": subject_info,
            "alreadyHasResults": already, "cfdIds": cfd_ids,
            "failedRerun": bool(failed_rerun),
            "enabled": {"curtailment": p_curt == "1",
                        "largePark": p_large == "1"}}


# ---------------------------------------------------------------------------
# 事件解析
# ---------------------------------------------------------------------------
def parse_events_file(path):
    """解析宿主 JSONL 事件文件：``EVT {json}``。

    返回 ``(events, warnings)``：非 EVT 行忽略；坏 JSON 行记 warning 并跳过
    （事件通道坏了不能反过来炸掉主流程）。
    """
    events = []
    warnings = []
    p = Path(path)
    if not p.is_file():
        warnings.append("事件文件不存在: {}".format(path))
        return events, warnings
    try:
        text = p.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        return [], ["事件文件读取失败: {}".format(exc)]
    for lineno, line in enumerate(text.splitlines(), start=1):
        line = line.strip()
        if not line:
            continue
        if not line.startswith("EVT "):
            continue
        try:
            obj = json.loads(line[4:])
        except ValueError as exc:
            warnings.append("第 {} 行事件不是合法 JSON（{}），已跳过".format(lineno, exc))
            continue
        if isinstance(obj, dict):
            events.append(obj)
        else:
            warnings.append("第 {} 行事件不是对象，已跳过".format(lineno))
    return events, warnings


def extract_result(events):
    """最后一条 ``result`` 事件；没有则 None。"""
    found = None
    for event in events:
        if isinstance(event, dict) and event.get("event") == "result":
            found = event
    return found


# ---------------------------------------------------------------------------
# 宿主调用
# ---------------------------------------------------------------------------
def _utcnow_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _spawn_host(cmd, env, log_path, timeout_sec, cancel_check=None, cancel_box=None):
    """拉起宿主：stdout/stderr 写日志文件（不全部读进内存）。

    返回 ``(exit_code, timed_out)``；超时先 terminate、再 kill 兜底，进程退出码
    不可信，调用方按 timed_out 定论。

    cancel_check（可选，用户「停止全链构建」）：等待期间每 0.5 秒轮询一次，命中
    即置 ``cancel_box["cancelled"] = True`` 并走同一条 terminate → kill 收尾路径，
    返回 ``(None, False)``——与超时 ``(None, True)`` 区分。缺省 None 时行为不变。
    """
    log_fh = open(log_path, "a", encoding="utf-8", errors="replace")
    try:
        proc = subprocess.Popen(
            list(cmd), stdout=log_fh, stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL, env=env,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    finally:
        log_fh.close()
    deadline = time.monotonic() + max(0.1, float(timeout_sec))
    cancelled = False
    timed_out = False
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            timed_out = True
            break
        if cancel_check is not None:
            try:
                if cancel_check():
                    cancelled = True
                    break
            except Exception:  # noqa: BLE001 —— 取消探针故障不得打断宿主等待
                pass
        try:
            exit_code = proc.wait(timeout=min(0.5, remaining))
            return exit_code, False
        except subprocess.TimeoutExpired:
            continue
    if cancelled and isinstance(cancel_box, dict):
        cancel_box["cancelled"] = True
    for sig in ("terminate", "kill"):
        try:
            getattr(proc, sig)()
            proc.wait(timeout=10)
            break
        except (OSError, subprocess.TimeoutExpired):
            continue
    return None, (False if cancelled else True)


def _fresh_temp_path(prefix, suffix):
    fd, path = tempfile.mkstemp(prefix=prefix, suffix=suffix)
    os.close(fd)
    return path


def run_send(kind, *, db, case, subject, login, mode=MODE_DRY_RUN,
             query=None, waiter=None, host_cmd=None, host_exe=None,
             env_extra=None, timeout_min=DEFAULT_TIMEOUT_MIN,
             poll_seconds=DEFAULT_POLL_SECONDS, allow_gaps=False,
             wait_cfds=None,
             process_grace_sec=PROCESS_GRACE_SECONDS, insecure_tls=False,
             mup_dir=None, settings=None, log_path=None, events_path=None,
             priority=DEFAULT_SEND_PRIORITY):
    """完整发送流程：预检 →（模式允许且预检过）装配环境 → 拉起宿主 → receipt。

    返回脱敏后的 receipt dict（键名固定，见模块 docstring）。本函数不写库、
    不打印（CLI 层负责输出与 receipt 落盘）。
    """
    if kind not in (KIND_CFD, KIND_WRA):
        raise ValueError("kind 必须是 {} / {}".format(KIND_CFD, KIND_WRA))
    if mode not in (MODE_DRY_RUN, MODE_NOSUBMIT, MODE_APPLY):
        raise ValueError("mode 必须是 dry-run / nosubmit / apply")
    priority_value = normalize_priority(priority)
    query = query if query is not None else _default_query
    warnings = []
    if mup_sql.is_prod_db(db):
        warnings.append(
            "目标库 {!r} 命中生产库名单（MUP_PROD_DBS）；发送是真实写操作，请再次确认".format(db))

    apply_mode = mode == MODE_APPLY
    if kind == KIND_CFD:
        pre = cfd_preflight(query, db, case, subject, apply=apply_mode)
    else:
        # dry-run/nosubmit 默认只快照盘点 CFD 状态，不阻塞；apply 必须完整等待。
        wait_once = False if apply_mode else (
            True if wait_cfds is None else not bool(wait_cfds))
        pre = wra_preflight(
            query, db, case, subject, apply=apply_mode, waiter=waiter,
            timeout_seconds=max(0.0, float(timeout_min)) * 60.0,
            poll_seconds=poll_seconds, allow_gaps=allow_gaps,
            wait_once=wait_once)
    warnings.extend(pre["warnings"])

    host_exe = str(host_exe) if host_exe else default_host_exe()
    receipt = {
        "schema": RECEIPT_SCHEMA,
        "kind": kind,
        "ok": False,
        "dispatched": False,
        "exitCode": None,
        "reason": REASON_PREFLIGHT_FAILED,
        "db": db,
        "case": pre["case"],
        "subject": pre["subject"],
        "preflight": {"ok": pre["ok"], "checks": pre["checks"],
                      "alreadyHasResults": pre.get("alreadyHasResults"),
                      "enabled": dict(pre.get("enabled") or {})},
        "host": {"exe": host_exe, "logPath": None, "eventsPath": None,
                 "startedAt": None, "endedAt": None, "elapsedSec": None},
        "jobs": {"elevation": None, "target": None},
        "events": [],
        "warnings": warnings,
        "priority": priority_value,
        "redacted": True,
    }
    secrets = []

    if mode == MODE_DRY_RUN:
        # 只读预检：报告本身是产物；预检失败按配置/输入校验失败给 2。
        receipt["exitCode"] = 0 if pre["ok"] else 2
        receipt["reason"] = "success" if pre["ok"] else REASON_PREFLIGHT_FAILED
        receipt["ok"] = bool(pre["ok"])
        return redact_value(receipt, secrets)
    if not pre["ok"]:
        # fail-closed：预检不过绝不调宿主。
        receipt["exitCode"] = 2
        receipt["reason"] = REASON_PREFLIGHT_FAILED
        return redact_value(receipt, secrets)

    # ---- 装配宿主环境 ----
    base_env = dict(os.environ)
    base_env.update(env_extra or {})
    if not insecure_tls and _env_flag(base_env, "MUP_SEND_INSECURE_TLS"):
        # 连接配置（mup_profiles.apply_profile）把「跳过 TLS 校验」写成
        # MUP_SEND_INSECURE_TLS=1。显式参数 False 时按环境默认生效——否则 GUI
        # 连接配置里的开关在整条发送链上等于没勾（2026-11-25 自查发现：
        # build_host_env 在参数为 False 时会 pop 掉继承来的变量）。
        insecure_tls = True
        warnings.append(
            "连接配置 MUP_SEND_INSECURE_TLS=1：本次发送跳过 TLS 证书校验"
            "（仅限内网自签证书；证书已受信任时请关闭该开关）")
    try:
        db_conn, conn_secrets = resolve_db_conn(db, base_env)
        secrets.extend(conn_secrets)
    except Exception as exc:  # noqa: BLE001
        receipt["exitCode"] = 2
        receipt["reason"] = "config_error"
        receipt["warnings"].append("连接串组装失败: {}".format(redact_text(str(exc), secrets)))
        return redact_value(receipt, secrets)
    vault_uri = resolve_vault_uri(base_env)
    hpc_url = _first_env(base_env, ("MUP_SEND_HPC_URL", "MUP_HPC_URL"))
    hpc_login = _first_env(base_env, ("MUP_SEND_HPC_LOGIN", "MUP_HPC_LOGIN"))
    hpc_password = resolve_hpc_password(base_env)
    if hpc_password:
        secrets.append(hpc_password)
    missing = [name for name, value in (
        ("MUP_SEND_VAULT_URI/MUP_VAULT_URI", vault_uri),
        ("MUP_SEND_HPC_URL/MUP_HPC_URL", hpc_url),
        ("MUP_SEND_HPC_LOGIN/MUP_HPC_LOGIN", hpc_login),
        ("MUP_HPC_PW/MUP_HPC_PW_FILE", hpc_password),
    ) if not value]
    if missing:
        receipt["exitCode"] = 2
        receipt["reason"] = "config_error"
        receipt["warnings"].append("缺少必填配置: {}".format("; ".join(missing)))
        return redact_value(receipt, secrets)
    if mode == MODE_APPLY and _tls_gate(receipt, warnings, hpc_url, insecure_tls):
        return redact_value(receipt, secrets)
    cmd, host_error = _prepare_host_cmd(host_cmd, host_exe, receipt, warnings)
    if host_error:
        return redact_value(receipt, secrets)

    log_path = log_path or os.path.join(
        tempfile.gettempdir(), "mup_send_host_{}.log".format(time.strftime("%Y%m%d_%H%M%S")))
    events_path = events_path or _fresh_temp_path("mup_send_host_", ".jsonl")
    resolved_mup_dir = (mup_dir or _first_env(base_env, ("MUP_SEND_MUP_DIR", "MUP_INSTALL_DIR"))
                        or mup_assets.install_dir() or mup_assets.MUP_DEFAULT_DIR)
    resolved_settings = settings or os.path.join(resolved_mup_dir, HOST_SETTINGS_FILE)
    host_env = build_host_env(
        base_env, kind=kind, db_conn=db_conn, case_id=pre["case"]["id"],
        subject_id=(pre["subject"].get("compId") or pre["subject"].get("analysisId") or ""),
        login=login, mode=mode, vault_uri=vault_uri, hpc_url=hpc_url,
        hpc_login=hpc_login, hpc_password=hpc_password,
        timeout_min=timeout_min, poll_seconds=poll_seconds,
        events_path=events_path, log_path=log_path,
        mup_dir=resolved_mup_dir, settings=resolved_settings,
        insecure_tls=insecure_tls, priority=priority_value)

    # ---- 拉起宿主 ----
    started = time.monotonic()
    started_at = _utcnow_iso()
    budget = max(0.1, float(timeout_min) * 60.0 + float(process_grace_sec))
    receipt["host"].update(logPath=log_path, eventsPath=events_path,
                           startedAt=started_at)
    try:
        exit_code, timed_out = _spawn_host(cmd, host_env, log_path, budget)
    except OSError as exc:
        ended_at = _utcnow_iso()
        receipt["host"].update(endedAt=ended_at,
                               elapsedSec=round(time.monotonic() - started, 1))
        receipt["exitCode"] = 1
        receipt["reason"] = "host_error"
        receipt["warnings"].append("宿主启动失败: {}".format(exc))
        return redact_value(receipt, secrets)
    receipt["dispatched"] = True   # 进程确实拉起：可能已 Add，按已派发处理（保守）
    ended_at = _utcnow_iso()
    elapsed = round(time.monotonic() - started, 1)
    receipt["host"].update(endedAt=ended_at, elapsedSec=elapsed)

    events, ev_warnings = parse_events_file(events_path)
    warnings.extend(ev_warnings)
    receipt["events"] = events
    if timed_out:
        receipt["exitCode"] = 7
        receipt["reason"] = "timeout"
        receipt["warnings"].append(
            "宿主超进程预算（{:.0f}s = timeout + 宽限 {:.0f}s），已终止".format(
                elapsed, float(process_grace_sec)))
    else:
        if exit_code not in REASON_BY_EXIT:
            warnings.append("宿主退出码 {} 不在契约 0-8 内，按装配/运行异常处理".format(exit_code))
        receipt["exitCode"] = int(exit_code)
        receipt["reason"] = REASON_BY_EXIT.get(exit_code, "host_error")

    # 事件与退出码不一致：以退出码为准并写 warning。
    exit_ok = receipt["exitCode"] in OK_EXITS
    result = extract_result(events)
    if result is not None:
        event_code = result.get("exitCode")
        try:
            event_code = int(event_code) if event_code is not None else None
        except (TypeError, ValueError):
            event_code = None
            warnings.append("result 事件 exitCode 不是整数: {!r}".format(result.get("exitCode")))
        if event_code is not None and event_code != receipt["exitCode"]:
            warnings.append(
                "result 事件 exitCode={} 与进程退出码 {} 不一致，以退出码为准".format(
                    event_code, receipt["exitCode"]))
        if bool(result.get("ok")) != exit_ok:
            warnings.append("result 事件 ok 与进程退出码判定不一致，以退出码为准")

    receipt["ok"] = exit_ok
    if not receipt["ok"]:
        _attach_host_errors(receipt)
    return redact_value(receipt, secrets)


# ---------------------------------------------------------------------------
# 批量发送（一个宿主进程，多对象）
# ---------------------------------------------------------------------------
def _read_new_events(path, offset):
    """读事件文件从 ``offset`` 起的新增行，返回 ``(events, new_offset)``。"""
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            fh.seek(offset)
            text = fh.read()
            new_offset = fh.tell()
    except OSError:
        return [], offset
    events = []
    for line in text.splitlines():
        line = line.strip()
        if not line.startswith("EVT "):
            continue
        try:
            obj = json.loads(line[4:])
        except ValueError:
            continue
        if isinstance(obj, dict):
            events.append(obj)
    return events, new_offset


def _spawn_host_with_progress(cmd, env, log_path, timeout_sec, events_path, on_event,
                              poll_seconds=1.0, cancel_check=None):
    """同 ``_spawn_host``，但在宿主运行期间把新事件逐个交给 ``on_event``。

    进度回调只用于展示：回调抛异常不能影响发送结果（进程与事件文件才是
    事实来源）。cancel_check 透传给 ``_spawn_host``（等待宿主期间可取消）。

    返回 ``(exit_code, timed_out, cancelled)``：cancelled=True 表示用户停止，
    此时 exit_code=None、timed_out=False（进程已被终止）。
    """
    holder = {"exit": None, "timed_out": False, "cancelled": False}
    box = {}

    def _run():
        holder["exit"], holder["timed_out"] = _spawn_host(
            cmd, env, log_path, timeout_sec,
            cancel_check=cancel_check, cancel_box=box)

    worker = threading.Thread(target=_run, daemon=True)
    worker.start()
    offset = 0
    while worker.is_alive():
        events, offset = _read_new_events(events_path, offset)
        for event in events:
            if on_event is None:
                break
            try:
                on_event(event)
            except Exception:  # noqa: BLE001 - 展示层故障不得影响发送
                pass
        worker.join(max(0.1, float(poll_seconds)))
    events, offset = _read_new_events(events_path, offset)
    if on_event is not None:
        for event in events:
            try:
                on_event(event)
            except Exception:  # noqa: BLE001
                pass
    holder["cancelled"] = bool(box.get("cancelled"))
    return holder["exit"], holder["timed_out"], holder["cancelled"]


def run_send_batch(kind, *, db, case, subjects, login, mode=MODE_APPLY,
                   query=None, waiter=None, host_cmd=None, host_exe=None,
                   env_extra=None, timeout_min=DEFAULT_TIMEOUT_MIN,
                   poll_seconds=DEFAULT_POLL_SECONDS, allow_gaps=False,
                   wait_cfds=None,
                   process_grace_sec=PROCESS_GRACE_SECONDS, insecure_tls=False,
                   mup_dir=None, settings=None, log_path=None, events_path=None,
                   on_event=None, cancel_check=None, priority=DEFAULT_SEND_PRIORITY,
                   retry_mode=False):
    """批量发送：逐个只读预检 → 一个宿主进程 → 每个对象恰好一次 ``Add``。

    与单个 ``run_send`` 的区别只在宿主调用方式：所有对象在同一进程里注册，
    由 MUP 自己的高程父对象统一提交（``DASController.PrepareCFDBase`` 的
    ``elevations[caseTopo]`` 语义），因此不能用 N 个独立进程串行发送。

    预检语义：
      * 已有结果文件的对象按红线 10d **跳过**（记入 ``skipped``，不报错）；
      * 其它预检失败（找不到对象、缺 CFDOutputs、CFD 没算完等）**整体失败**，
        一个 ``Add`` 都不做（fail closed）。
      * 全部对象都被跳过时返回 ``ok=True`` / ``reason="nothing_to_send"``。
    cancel_check（用户「停止全链构建」）：等待宿主期间轮询，命中即终止宿主进程；
    此时 receipt 记 ``cancelled=True`` / ``exitCode=None`` / ``reason="cancelled_by_user"``
    / ``ok=False``，但 ``dispatched`` 保持 True（进程确实拉起过）——已提交的 HPC
    作业可能仍在集群运行，调用方不得据此回滚。已产生的事件照常解析。
    ``retry_mode``（2026-12-08 失败重发）：只由链内兜底循环给出，且只传库面已证明
    ``failed`` 的对象。它放宽两处**预检**（CFDInputFiles 残留告警化；综合
    WROutputs=2+ErrorCode 非空且无结果文件时允许重发），不改变宿主 Add 语义，
    也不放宽红线 10d（有结果文件的对象仍拒绝）。
    """
    if kind not in (KIND_CFD, KIND_WRA):
        raise ValueError("kind 必须是 {} / {}".format(KIND_CFD, KIND_WRA))
    if mode not in (MODE_DRY_RUN, MODE_NOSUBMIT, MODE_APPLY):
        raise ValueError("mode 必须是 dry-run / nosubmit / apply")
    priority_value = normalize_priority(priority)
    tokens = []
    seen = set()
    for token in subjects or ():
        token = str(token or "").strip()
        if not token:
            continue
        key = token.lower()
        if key in seen:
            continue
        seen.add(key)
        tokens.append(token)
    if not tokens:
        raise ValueError("subjects 不能为空")

    query = query if query is not None else _default_query
    warnings = []
    if mup_sql.is_prod_db(db):
        warnings.append(
            "目标库 {!r} 命中生产库名单（MUP_PROD_DBS）；发送是真实写操作，请再次确认".format(db))

    apply_mode = mode == MODE_APPLY
    checks = []
    skipped = []
    send_tokens = []
    case_info = None
    for token in tokens:
        if kind == KIND_CFD:
            pre = cfd_preflight(query, db, case, token, apply=apply_mode,
                                allow_residual_inputs=bool(retry_mode))
        else:
            wait_once = False if apply_mode else (
                True if wait_cfds is None else not bool(wait_cfds))
            pre = wra_preflight(
                query, db, case, token, apply=apply_mode, waiter=waiter,
                timeout_seconds=max(0.0, float(timeout_min)) * 60.0,
                poll_seconds=poll_seconds, allow_gaps=allow_gaps,
                wait_once=wait_once,
                allow_failed_rerun=bool(retry_mode))
        warnings.extend(pre["warnings"])
        if case_info is None:
            case_info = pre["case"]
        checks.append({
            "subject": token,
            "ok": bool(pre["ok"]),
            "alreadyHasResults": bool(pre.get("alreadyHasResults")),
            "failedRerun": bool(pre.get("failedRerun")),
            "enabled": dict(pre.get("enabled") or {}),
            "checks": pre["checks"],
            "subjectInfo": pre.get("subject"),
        })
        if pre["ok"]:
            send_tokens.append(token)
        elif pre.get("alreadyHasResults"):
            # 红线 10d：已有结果的对象绝不重发。跳过是预期行为，不是错误。
            skipped.append({"subject": token, "reason": "already_has_results"})
        else:
            receipt = {
                "schema": RECEIPT_SCHEMA,
                "kind": kind,
                "ok": False,
                "exitCode": 2,
                "reason": REASON_PREFLIGHT_FAILED,
                "mode": mode,
                "db": db,
                "case": case_info,
                "requested": tokens,
                "sent": [],
                "skipped": skipped,
                "preflight": {"ok": False, "checks": checks},
                "host": {"exe": str(host_exe or default_host_exe()), "logPath": None,
                         "eventsPath": None, "startedAt": None, "endedAt": None,
                         "elapsedSec": None},
                "subjects": [],
                "elevation": None,
                "events": [],
                "warnings": warnings,
                "redacted": True,
                "priority": priority_value,
                "retryMode": bool(retry_mode),
            }
            return redact_value(receipt, [])

    receipt = {
        "schema": RECEIPT_SCHEMA,
        "kind": kind,
        "ok": False,
        "dispatched": False,
        "exitCode": None,
        "reason": None,
        "mode": mode,
        "db": db,
        "case": case_info,
        "requested": tokens,
        "sent": send_tokens,
        "skipped": skipped,
        "preflight": {"ok": True, "checks": checks},
        "host": {"exe": str(host_exe or default_host_exe()), "logPath": None,
                 "eventsPath": None, "startedAt": None, "endedAt": None,
                 "elapsedSec": None},
        "subjects": [],
        "elevation": None,
        "events": [],
        "warnings": warnings,
        "redacted": True,
        "priority": priority_value,
        "retryMode": bool(retry_mode),
    }

    if not send_tokens:
        receipt["ok"] = True
        receipt["exitCode"] = 0
        receipt["reason"] = "nothing_to_send"
        return redact_value(receipt, [])

    if mode == MODE_DRY_RUN:
        receipt["ok"] = True
        receipt["exitCode"] = 0
        receipt["reason"] = "success"
        return redact_value(receipt, [])

    # ---- 装配宿主环境（口令只进环境变量副本）----
    secrets = []
    base_env = dict(os.environ)
    base_env.update(env_extra or {})
    if not insecure_tls and _env_flag(base_env, "MUP_SEND_INSECURE_TLS"):
        insecure_tls = True
        warnings.append(
            "连接配置 MUP_SEND_INSECURE_TLS=1：本次发送跳过 TLS 证书校验"
            "（仅限内网自签证书；证书已受信任时请关闭该开关）")
    try:
        db_conn, conn_secrets = resolve_db_conn(db, base_env)
        secrets.extend(conn_secrets)
    except Exception as exc:  # noqa: BLE001
        receipt["exitCode"] = 2
        receipt["reason"] = "config_error"
        receipt["warnings"].append("连接串组装失败: {}".format(redact_text(str(exc), secrets)))
        return redact_value(receipt, secrets)
    vault_uri = resolve_vault_uri(base_env)
    hpc_url = _first_env(base_env, ("MUP_SEND_HPC_URL", "MUP_HPC_URL"))
    hpc_login = _first_env(base_env, ("MUP_SEND_HPC_LOGIN", "MUP_HPC_LOGIN"))
    hpc_password = resolve_hpc_password(base_env)
    if hpc_password:
        secrets.append(hpc_password)
    missing = [name for name, value in (
        ("MUP_SEND_VAULT_URI/MUP_VAULT_URI", vault_uri),
        ("MUP_SEND_HPC_URL/MUP_HPC_URL", hpc_url),
        ("MUP_SEND_HPC_LOGIN/MUP_HPC_LOGIN", hpc_login),
        ("MUP_SEND_HPC_PASSWORD(_FILE)", hpc_password),
    ) if not value]
    if missing:
        receipt["exitCode"] = 2
        receipt["reason"] = "config_error"
        receipt["warnings"].append("缺少必填配置: {}".format("; ".join(missing)))
        return redact_value(receipt, secrets)
    if mode == MODE_APPLY and _tls_gate(receipt, warnings, hpc_url, insecure_tls):
        return redact_value(receipt, secrets)
    cmd, host_error = _prepare_host_cmd(host_cmd, host_exe, receipt, warnings)
    if host_error:
        return redact_value(receipt, secrets)

    log_path = log_path or os.path.join(
        tempfile.gettempdir(), "mup_send_host_{}.log".format(time.strftime("%Y%m%d_%H%M%S")))
    events_path = events_path or _fresh_temp_path("mup_send_host_", ".jsonl")
    resolved_mup_dir = (mup_dir or _first_env(base_env, ("MUP_SEND_MUP_DIR", "MUP_INSTALL_DIR"))
                        or mup_assets.install_dir() or mup_assets.MUP_DEFAULT_DIR)
    resolved_settings = settings or os.path.join(resolved_mup_dir, HOST_SETTINGS_FILE)
    host_env = build_host_env(
        base_env, kind=kind, db_conn=db_conn, case_id=case_info["id"],
        subject_id=send_tokens[0], subject_ids=send_tokens,
        login=login, mode=mode, vault_uri=vault_uri, hpc_url=hpc_url,
        hpc_login=hpc_login, hpc_password=hpc_password,
        timeout_min=timeout_min, poll_seconds=poll_seconds,
        events_path=events_path, log_path=log_path,
        mup_dir=resolved_mup_dir, settings=resolved_settings,
        insecure_tls=insecure_tls, priority=priority_value)

    # ---- 拉起宿主（运行中逐事件推进度）----
    started = time.monotonic()
    started_at = _utcnow_iso()
    budget = max(0.1, float(timeout_min) * 60.0 + float(process_grace_sec))
    receipt["host"].update(logPath=log_path, eventsPath=events_path,
                           startedAt=started_at)
    try:
        exit_code, timed_out, cancelled = _spawn_host_with_progress(
            cmd, host_env, log_path, budget, events_path, on_event,
            cancel_check=cancel_check)
    except OSError as exc:
        ended_at = _utcnow_iso()
        receipt["host"].update(endedAt=ended_at,
                               elapsedSec=round(time.monotonic() - started, 1))
        receipt["exitCode"] = 1
        receipt["reason"] = "host_error"
        receipt["warnings"].append("宿主启动失败: {}".format(exc))
        return redact_value(receipt, secrets)
    receipt["dispatched"] = True   # 进程确实拉起：可能已 Add，按已派发处理（保守）
    ended_at = _utcnow_iso()
    receipt["host"].update(endedAt=ended_at,
                           elapsedSec=round(time.monotonic() - started, 1))

    events, ev_warnings = parse_events_file(events_path)
    warnings.extend(ev_warnings)
    receipt["events"] = events
    if cancelled:
        # 用户停止：宿主已被终止。作业可能已经提交到集群，事实要如实保留。
        receipt["exitCode"] = None
        receipt["reason"] = "cancelled_by_user"
        receipt["cancelled"] = True
        receipt["warnings"].append(
            "用户停止：MUP 发送宿主已终止；已提交的 HPC 作业可能仍在集群运行，"
            "结果可能无法自动写回")
    elif timed_out:
        receipt["exitCode"] = 7
        receipt["reason"] = "timeout"
        receipt["warnings"].append(
            "宿主超进程预算（{:.0f}s = timeout + 宽限 {:.0f}s），已终止".format(
                receipt["host"]["elapsedSec"], float(process_grace_sec)))
    else:
        if exit_code not in REASON_BY_EXIT:
            warnings.append("宿主退出码 {} 不在契约 0-8 内，按装配/运行异常处理".format(exit_code))
        receipt["exitCode"] = int(exit_code)
        receipt["reason"] = REASON_BY_EXIT.get(exit_code, "host_error")

    exit_ok = receipt["exitCode"] in OK_EXITS
    result = extract_result(events)
    if result is not None:
        event_code = result.get("exitCode")
        try:
            event_code = int(event_code) if event_code is not None else None
        except (TypeError, ValueError):
            event_code = None
            warnings.append("result 事件 exitCode 不是整数: {!r}".format(result.get("exitCode")))
        if not cancelled and event_code is not None and event_code != receipt["exitCode"]:
            warnings.append(
                "result 事件 exitCode={} 与进程退出码 {} 不一致，以退出码为准".format(
                    event_code, receipt["exitCode"]))
        subjects_rows = result.get("subjects")
        if isinstance(subjects_rows, list):
            receipt["subjects"] = [row for row in subjects_rows if isinstance(row, dict)]
        elevation = result.get("elevation")
        if isinstance(elevation, dict):
            receipt["elevation"] = elevation
        rows = receipt["subjects"]
        if rows and len(rows) != len(send_tokens):
            warnings.append(
                "result 事件报告的完成对象数 {} 与发送清单 {} 不一致".format(
                    len(rows), len(send_tokens)))
        if rows and not all(bool(row.get("ok")) for row in rows):
            failed = [row for row in rows if not bool(row.get("ok"))]
            warnings.append("{} 个对象未以 Ok 终态结束".format(len(failed)))

    receipt["ok"] = bool(exit_ok and all(bool(row.get("ok")) for row in receipt["subjects"])) \
        if receipt["subjects"] else exit_ok
    if not receipt["ok"] and not cancelled:
        _attach_host_errors(receipt)
    return redact_value(receipt, secrets)


def spawn_detached(kind, *, db, case, subject, login, log_path, receipt_path,
                   timeout_min=DEFAULT_TIMEOUT_MIN, poll_seconds=DEFAULT_POLL_SECONDS,
                   insecure_tls=False, host_exe=None, env_extra=None,
                   python_executable=None, cwd=None, grace_seconds=3.0):
    """异步发送单个对象：拉起独立 ``mup_send_host.py`` 进程后立即返回（不等终态）。

    用途（2026-12-01「跳过等待综合4 Mapping」）：综合发送宿主必须一直存活到集群
    终态，结果才会被写回库；若链要跳过等待 Mapping，就不能在链进程内等它——由本
    函数把同一套**单对象发送命令**交给独立进程，链继续跑导出。

    口令仍只经继承的环境变量传递（``env_extra`` 可补充，绝不进 argv/日志）；
    argv 只有库名、Case/对象身份、登录名与路径。返回 ``{"pid","log","receipt",
    "stdout","started_at"}``；拉起失败抛 ``OSError``，由调用方停链/降级。

    ``grace_seconds``（2026-12-02）：Popen 成功只证明「进程起来了」，不证明「作业
    发出去了」。口令/连接/宿主配置缺失时子进程会立刻非 0 退出，父进程若不管就
    会把「秒退」记成已派发（进而抑制回滚、污染续跑判断）。这里在拉起后最多等
    grace_seconds 观察是否已经退出，把 ``status="exited"`` / ``exit_code`` 如实
    交回调用方；超时仍存活则不带该字段（= 正常运行中）。
    """
    if kind not in (KIND_CFD, KIND_WRA):
        raise ValueError("kind 必须是 {} / {}".format(KIND_CFD, KIND_WRA))
    subject = str(subject or "").strip()
    if not subject:
        raise ValueError("subject 不能为空")
    log_path = str(log_path)
    receipt_path = str(receipt_path)
    Path(log_path).parent.mkdir(parents=True, exist_ok=True)
    Path(receipt_path).parent.mkdir(parents=True, exist_ok=True)
    stdout_path = receipt_path + ".stdout.log"
    script = str(Path(__file__).resolve())
    cmd = [
        str(python_executable or sys.executable), script, kind,
        "--db", str(db), "--case", str(case), "--subject", subject,
        "--login", str(login), "--apply",
        "--timeout-min", "{:g}".format(float(timeout_min)),
        "--poll-seconds", "{:g}".format(float(poll_seconds)),
        "--log", log_path, "--receipt", receipt_path, "--json",
    ]
    if insecure_tls:
        cmd.append("--insecure-tls")
    if host_exe:
        cmd += ["--host-exe", str(host_exe)]
    env = dict(os.environ)
    env.update(env_extra or {})
    # DETACHED_PROCESS：父进程（链）退出后子进程继续跑；stdout/stderr 重定向到文件，
    # 不继承控制台管道。Windows 之外的平台忽略这些 flag（测试/开发用）。
    flags = 0
    if os.name == "nt":
        flags = (getattr(subprocess, "CREATE_NO_WINDOW", 0)
                 | getattr(subprocess, "DETACHED_PROCESS", 0))
    started_at = _utcnow_iso()
    with open(stdout_path, "ab") as out_handle:
        proc = subprocess.Popen(
            cmd, stdin=subprocess.DEVNULL, stdout=out_handle,
            stderr=subprocess.STDOUT, close_fds=True, env=env, cwd=cwd,
            creationflags=flags)
    record = {
        "pid": int(proc.pid),
        "log": log_path,
        "receipt": receipt_path,
        "stdout": stdout_path,
        "started_at": started_at,
    }
    if grace_seconds and grace_seconds > 0:
        try:
            exit_code = proc.wait(timeout=float(grace_seconds))
        except subprocess.TimeoutExpired:
            exit_code = None
        if exit_code is not None:
            record["status"] = "exited"
            record["exit_code"] = int(exit_code)
    return record


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def _build_parser():
    parser = argparse.ArgumentParser(
        description="MUP 发送宿主 Python 封装：只读预检 + 组装环境变量 + 拉起 "
                    "MupSendHost.exe。默认 --dry-run（不调宿主）；--nosubmit 只装配；"
                    "--apply 真发。口令只经环境变量（MUP_HPC_PW / MUP_HPC_PW_FILE），"
                    "绝不进 argv。")
    sub = parser.add_subparsers(dest="kind", required=True)

    def _common(p):
        p.add_argument("--db", required=True, help="目标数据库名")
        p.add_argument("--case", required=True, help="Case GUID 或站点名")
        p.add_argument("--subject", required=True,
                       help="CFD: ComputationObject.Id；WRA: 综合 Id / ComputationObject_Id / 名称")
        p.add_argument("--login", required=True, help="MUP 登录名")
        group = p.add_mutually_exclusive_group()
        group.add_argument("--dry-run", dest="mode", action="store_const",
                           const=MODE_DRY_RUN, help="只读预检（默认）")
        group.add_argument("--nosubmit", dest="mode", action="store_const",
                           const=MODE_NOSUBMIT, help="调宿主但只装配/注册，不提交")
        group.add_argument("--apply", dest="mode", action="store_const",
                           const=MODE_APPLY, help="真发（必须显式给出）")
        p.set_defaults(mode=MODE_DRY_RUN)
        p.add_argument("--receipt", default=None, help="receipt JSON 落盘路径")
        p.add_argument("--log", default=None,
                       help="宿主 stdout/stderr 日志路径（默认系统临时目录）")
        p.add_argument("--json", action="store_true", help="stdout 输出 receipt JSON")
        p.add_argument("--timeout-min", type=float, default=DEFAULT_TIMEOUT_MIN,
                       help="透传宿主的超时分钟数（默认 240；等待/进程兜底共用该预算）")
        p.add_argument("--poll-seconds", type=float, default=DEFAULT_POLL_SECONDS,
                       help="透传宿主/等待器的轮询秒数（默认 20）")
        p.add_argument("--host-exe", default=None,
                       help="宿主可执行路径（默认 {}）".format(DEFAULT_HOST_EXE))
        p.add_argument("--insecure-tls", action="store_true",
                       help="接受自签证书（透传 MUP_SEND_INSECURE_TLS=1，仅显式使用）")
        p.add_argument("--priority", default=DEFAULT_SEND_PRIORITY,
                       help="计算作业优先级：{}（默认 {}；也可写中文别名"
                            "如「中/高」）".format("/".join(PRIORITY_LEVELS),
                                                  DEFAULT_SEND_PRIORITY))

    cfd = sub.add_parser("cfd", help="CFD 重算发送")
    _common(cfd)
    wra = sub.add_parser("wra", help="综合发送（发送前等 CFD 算完）")
    _common(wra)
    wra.add_argument("--allow-gaps", action="store_true",
                     help="等 CFD 时接受结果族不齐（默认 False，fail-closed）")
    wra.add_argument("--wait-cfds", action="store_true",
                     help="dry-run/nosubmit 下也轮询到 CFD 全部算完（默认只快照盘点，"
                          "不阻塞；--apply 始终完整等待）")
    return parser


def _print_report(receipt, json_mode):
    if json_mode:
        print(json.dumps(receipt, ensure_ascii=False, indent=2))
        return
    db = receipt.get("db", "")
    if any("生产库名单" in w for w in receipt.get("warnings", [])):
        print("!!" * 20)
        print("!! 警告：目标库 {} 命中生产库名单 —— 发送是真实写操作".format(db))
        print("!!" * 20)
    print("[send-{}] db={} case={}/{} subject={}/{}".format(
        receipt.get("kind"), db,
        receipt["case"].get("id"), receipt["case"].get("name"),
        receipt["subject"].get("compId") or receipt["subject"].get("analysisId"),
        receipt["subject"].get("name")))
    for check in receipt["preflight"]["checks"]:
        print("  [{}] {} = {}{}".format(
            "OK" if check["ok"] else "NG", check["name"], check["value"],
            " —— " + check["detail"] if check["detail"] else ""))
    print("[send-{}] ok={} exitCode={} reason={}".format(
        receipt.get("kind"), receipt.get("ok"), receipt.get("exitCode"),
        receipt.get("reason")))
    host = receipt.get("host") or {}
    if host.get("startedAt"):
        print("  host exe={} elapsed={}s".format(host.get("exe"), host.get("elapsedSec")))
        print("  log={} events={}".format(host.get("logPath"), host.get("eventsPath")))
    for warning in receipt.get("warnings", []):
        print("  [WARN] {}".format(warning))


def main(argv=None):
    args = _build_parser().parse_args(argv)
    receipt = run_send(
        args.kind, db=args.db, case=args.case, subject=args.subject,
        login=args.login, mode=args.mode, timeout_min=args.timeout_min,
        poll_seconds=args.poll_seconds, allow_gaps=bool(getattr(args, "allow_gaps", False)),
        wait_cfds=True if getattr(args, "wait_cfds", False) else None,
        insecure_tls=bool(args.insecure_tls),
        priority=args.priority,
        host_exe=args.host_exe, log_path=args.log)
    _print_report(receipt, bool(args.json))
    receipt_path = getattr(args, "receipt", None)
    if receipt_path:
        try:
            path = Path(receipt_path)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(
                json.dumps(receipt, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8")
        except OSError as exc:
            # 落盘失败不能改变发送本身的结果；用 stderr 报告并保留退出码。
            print("receipt 写入失败: {}（{}）".format(receipt_path, exc),
                  file=sys.stderr)
        else:
            # --json 模式 stdout 必须是纯 JSON；落盘提示改走 stderr。
            print("receipt 已写入: {}".format(path),
                  file=sys.stderr if args.json else sys.stdout)
    return receipt["exitCode"]


if __name__ == "__main__":
    sys.exit(main())
