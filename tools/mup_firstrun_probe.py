# encoding: utf-8
"""内网首验只读探针（env / db / case / evidence）。

为什么有这个工具
----------------
内网首次真实集群验证之前，必须先确认三件事，而且都要**只读**地确认：

  1. **环境对不对**：连的是哪套库、哪个 Vault、哪个集群、哪个 MUP 安装目录；
  2. **是不是同一个库**：客户端机器与 HPC 节点必须看到同一个库（节点按
     ``case.Id`` 查不到同一个库，是「高程失败」的真实原因之一）；
  3. **目标对象处于什么状态**：Case 下有多少 CFD 对象、多少综合卡、每个对象
     在库面是什么状态（``ExecutionStatus`` / ``ErrorCode`` / 结果族数）。

本工具只做 SELECT 与本机目录探测，**绝不写库、绝不发送、绝不启动 MUP/HPC**。

红线
----
  · 只读：所有 SQL 都是 SELECT；本文件没有任何 INSERT/UPDATE/DELETE/DDL；
  · 脱敏：输出与落盘 JSON 里**不出现口令、连接串、URI userinfo、token**；
    口令类环境变量只报告「是否已配置」，不报告值，也不报告变量名；
  · 不碰 HASP / 许可绕过，不启动 MUP GUI，不拉起发送宿主；
  · ``dbo.Identities.PasswordHash`` 永不读取（本工具根本没查这张表）。

通道复用（不另起炉灶）
----------------------
  · SQL：``mup_weather_import._query_rows``（底层 ``mup_sql.run_sql``，
    尊重 ``MUP_SQL_BACKEND=dotnet``，内网没有 sqlcmd 也能跑）；
  · 连接配置：``mup_profiles.active_profile()`` / ``get_profile()``；
  · Vault 根：``mup_paths.vault_root()``；
  · Case 身份与状态分类：``mup_compute_wait.resolve_case_id`` /
    ``classify_cfd`` / ``classify_synthesis``（判据 owner 仍是 ``mup_compute_wait``）。

用法
----
    py -3.11 tools/mup_firstrun_probe.py env
    py -3.11 tools/mup_firstrun_probe.py db --json
    py -3.11 tools/mup_firstrun_probe.py case <Case GUID 或站点名>
    py -3.11 tools/mup_firstrun_probe.py evidence --out logs/firstrun_evidence.json

退出码：0 成功；2 输入/配置/读库错误（其它一律按 2 收口，便于脚本判断）。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from pathlib import Path
from typing import Any, Callable, Iterable, Optional

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import mup_compute_wait as cw  # noqa: E402
import mup_paths  # noqa: E402
import mup_profiles  # noqa: E402
import mup_sql  # noqa: E402
import mup_weather_import as mw  # noqa: E402

__all__ = [
    "EXIT_OK",
    "EXIT_ERROR",
    "ProbeError",
    "redact_text",
    "sanitize_uri",
    "scrub_payload",
    "build_env_summary",
    "probe_db",
    "probe_case",
    "build_evidence",
    "main",
]

EXIT_OK = 0
EXIT_ERROR = 2

REDACTED = "<REDACTED>"
DEFAULT_EVIDENCE_PATH = "logs/firstrun_evidence.json"

# 总控台持久化状态所在位置（只读其中「库面完成门」这一个键）。
LAUNCHER_STATE_FILE = ROOT / "launcher_state.json"


class ProbeError(RuntimeError):
    """探针的输入/配置/读库错误（对操作员可读，不含敏感值）。"""


# ---------------------------------------------------------------------------
# 脱敏
# ---------------------------------------------------------------------------
_SECRET_KV_RE = re.compile(
    r"(?i)\b(password|pwd|passwd|secret|token)\s*=\s*[^;,\s'\"&]*")
_URI_USERINFO_RE = re.compile(r"(?i)^([a-z][a-z0-9+.\-]*)://([^/@]*)@(.*)$")
_SECRET_HINT = ("password", "passwd", "pwd", "secret", "token", "conn")


def redact_text(text: Any) -> str:
    """把连接串里的口令段换成 ``<REDACTED>``。

    只做**形状**脱敏（不读口令文件、不比对字典），目的是「万一某条错误消息里
    夹带了连接串，也不至于原样打印」。真正的防线是「根本不读那些值」。
    """
    out = "" if text is None else str(text)
    return _SECRET_KV_RE.sub(lambda m: "{}={}".format(m.group(1), REDACTED), out)


def sanitize_uri(uri: Any) -> tuple:
    """去掉 URI 的 userinfo（形如 scheme://user:xxx@host → scheme://<REDACTED>@host）。

    返回 ``(安全 URI, 是否原本带 userinfo)``。
    """
    raw = "" if uri is None else str(uri).strip()
    match = _URI_USERINFO_RE.match(raw)
    if not match:
        return raw, False
    return "{}://{}@{}".format(match.group(1), REDACTED, match.group(3)), True


def _looks_secret_key(key: str) -> bool:
    """键名是否属于「绝不进输出」的敏感面（含口令文件路径）。"""
    lowered = str(key or "").lower()
    if "password" in lowered or "passwd" in lowered:
        return True
    if lowered.endswith("_pwd"):
        return True
    if "conn" in lowered and "string" in lowered:
        return True
    return False


def scrub_payload(value: Any) -> Any:
    """递归脱敏任意结构（给 env 摘要兜底用）。

    键名像敏感项（口令/连接串/token/口令文件路径）→ 整项替换为 ``<REDACTED>``；
    其余字符串 → 走 :func:`redact_text`。
    """
    if isinstance(value, dict):
        out = {}
        for key, item in value.items():
            if _looks_secret_key(str(key)):
                # 只把「可能是敏感值」的字符串换成占位符；
                # 布尔/整数（如 passwordConfigured=True）不是敏感值，保留原样。
                out[str(key)] = REDACTED if isinstance(item, str) else item
            else:
                out[str(key)] = scrub_payload(item)
        return out
    if isinstance(value, (list, tuple)):
        return [scrub_payload(item) for item in value]
    if isinstance(value, str):
        return redact_text(value)
    return value


# ---------------------------------------------------------------------------
# 环境摘要（脱敏）
# ---------------------------------------------------------------------------
def _env_has_password_var(env: dict) -> bool:
    """环境里是否配置了口令类变量（只报布尔，不报变量名、不报值）。"""
    for key in env:
        lowered = str(key).lower()
        if "password" in lowered or lowered.endswith("_pwd"):
            return True
    return False


def _env_has_password_file(env: dict) -> bool:
    for key in env:
        lowered = str(key).lower()
        if "password" in lowered and lowered.endswith("_file"):
            return True
    return False


def _env_has_connection_string(env: dict) -> bool:
    for key in ("MUP_SEND_CONN", "MUP_SB_CONN"):
        if str(env.get(key) or "").strip():
            return True
    return False


def _read_launcher_db_face_switch(path: Optional[Path] = None) -> Optional[bool]:
    """读总控台持久化的「库面完成门」开关（``launcher_state.json`` 的单个键）。

    只取这一个键；文件里还有队列 token 等敏感字段，**整份文件绝不能进输出**。
    文件不存在/损坏 → 返回 None（表示「不知道」）。
    """
    target = Path(path) if path else LAUNCHER_STATE_FILE
    try:
        payload = json.loads(target.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    value = payload.get("simpleGateDbFace")
    if value is None:
        return None
    return bool(value)


def build_env_summary(profile: Optional[dict] = None,
                      env: Optional[dict] = None,
                      vault_root: str = "",
                      launcher_state: Optional[dict] = None,
                      profile_applied: bool = True) -> dict:
    """把「连接配置 + 当前进程环境」压成一份**脱敏**摘要（纯函数，可测）。

    绝不输出：口令、连接串、URI userinfo、口令文件路径、token。
    """
    env = dict(os.environ if env is None else env)
    profile = profile if isinstance(profile, dict) else {}
    db = profile.get("db") or {}
    vault = profile.get("vault") or {}
    hpc = profile.get("hpc") or {}
    mup = profile.get("mup") or {}

    declared_server = str(db.get("server") or "").strip()
    declared_db = str(db.get("database") or "").strip()
    effective_server = (str(env.get("MUP_LOCALDB_SERVER") or "").strip()
                        or declared_server or mup_sql.DEFAULT_SERVER)
    effective_db = (str(env.get("MUP_LOCALDB_NAME") or "").strip()
                    or declared_db or mup_sql.DEFAULT_DB_NAME)

    backend = str(env.get("MUP_SQL_BACKEND") or "").strip() or mup_sql.sql_backend()
    prod_env = [x.strip() for x in str(env.get("MUP_PROD_DBS") or "").split(";")
                if x.strip()]
    prod_names = [str(x).strip() for x in (db.get("prodDbNames") or []) if str(x).strip()]
    # 生产库口径 = 连接配置声明的名单 ∪ 环境里的 MUP_PROD_DBS（两者任一命中即算生产库）。
    prod_effective = set(prod_names) | set(prod_env)
    is_prod = (effective_db.lower()
               in set(name.lower() for name in prod_effective))

    vault_uri, vault_has_user = sanitize_uri(
        vault.get("uri") or env.get("MUP_SEND_VAULT_URI") or env.get("MUP_VAULT_URI"))
    hpc_url, hpc_has_user = sanitize_uri(
        hpc.get("url") or env.get("MUP_SEND_HPC_URL"))

    db_face = None
    if isinstance(launcher_state, dict):
        db_face = launcher_state.get("simpleGateDbFace")
    db_face = bool(db_face) if db_face is not None else None

    summary = {
        "probe": "mup_firstrun_probe/env",
        "generatedAt": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "profile": {
            "name": str(profile.get("name") or ""),
            "source": str(profile.get("source") or ""),
            "applied": bool(profile_applied),
        },
        "db": {
            "declaredServer": declared_server,
            "effectiveServer": effective_server,
            "declaredDatabase": declared_db,
            "effectiveDatabase": effective_db,
            "accessType": str(db.get("accessType") or ""),
            "connectionMode": str(db.get("connectionMode") or ""),
            "login": str(db.get("login") or ""),
            "supported": bool(db.get("supported", True)),
            "unsupportedReason": str(db.get("unsupportedReason") or ""),
            "prodDbNames": prod_names,
            "prodDbNamesEnv": prod_env,
            "isProdDatabase": is_prod,
            "backend": backend,
            "authMode": ("userpassword"
                         if str(env.get("MUP_SQL_USER") or "").strip() else "windows"),
            "passwordConfigured": _env_has_password_var(env),
            "passwordFileConfigured": _env_has_password_file(env),
            "connectionStringConfigured": _env_has_connection_string(env),
        },
        "vault": {
            "kind": str(vault.get("kind") or ""),
            "root": str(vault_root or ""),
            "rootReachable": bool(vault_root) and os.path.isdir(str(vault_root)),
            "uri": vault_uri,
            "uriHasUserinfo": vault_has_user,
            "passwordConfigured": _env_has_password_var(env),
        },
        "hpc": {
            "url": hpc_url,
            "urlHasUserinfo": hpc_has_user,
            "login": str(hpc.get("login") or ""),
            "template": str(hpc.get("template") or ""),
            "version": str(hpc.get("version") or ""),
            "apiMode": str(hpc.get("apiMode") or ""),
            "isLocal": bool(hpc.get("isLocal", False)),
            "passwordConfigured": _env_has_password_var(env),
        },
        "mup": {
            "installDir": str(mup.get("installDir") or ""),
            "settings": str(mup.get("settings") or ""),
            "settingsExists": (bool(mup.get("settings"))
                               and os.path.isfile(str(mup.get("settings")))),
            "login": str(mup.get("login") or ""),
        },
        "switches": {
            "sqlBackend": backend,
            "dbFaceGate": db_face,
            "skipMupProfile": (str(env.get("WT_SKIP_MUP_PROFILE") or "").strip().lower()
                               in ("1", "true", "yes", "on")),
            "vaultRootEnvConfigured": bool(str(env.get("MUP_VAULT_ROOT") or "").strip()),
        },
        "python": {
            "version": "{}.{}.{}".format(*sys.version_info[:3]),
        },
    }
    return scrub_payload(summary)


# ---------------------------------------------------------------------------
# db / case 探针
# ---------------------------------------------------------------------------
def _default_query(db: str, sql: str):
    """默认读通道：``mup_weather_import._query_rows``（底层 mup_sql.run_sql，
    尊重 MUP_SQL_BACKEND=dotnet）。"""
    return mw._query_rows(db, sql)


def _int_or_none(value):
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


def probe_db(query=None, db: str = "", server: str = "", login: str = "") -> dict:
    """``SELECT @@SERVERNAME, DB_NAME(), SUSER_SNAME();``（原样打印结果）。

    读库失败 → 抛 :class:`ProbeError`（CLI 收口为退出码 2）。
    """
    q = query or _default_query
    if not str(db or "").strip():
        raise ProbeError("未确定目标库：请用 --db 指定，或先在连接配置里选好目标配置")
    sql = "SELECT @@SERVERNAME, DB_NAME(), SUSER_SNAME();"
    try:
        rows = q(str(db).strip(), sql)
    except Exception as exc:  # noqa: BLE001 —— 读库失败统一按输入/环境错误收口
        raise ProbeError("读库失败：{}".format(redact_text(exc))) from exc
    if not rows:
        raise ProbeError("读库失败：查询无返回行（数据库={}）".format(db))
    first = list(rows[0] or [])
    info = {
        "probe": "mup_firstrun_probe/db",
        "generatedAt": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "database": str(db).strip(),
        "serverName": str(first[0]).strip() if len(first) > 0 else "",
        "databaseName": str(first[1]).strip() if len(first) > 1 else "",
        "loginName": str(first[2]).strip() if len(first) > 2 else "",
        "raw": "|".join(str(cell).strip() for cell in first),
        "rows": [[str(cell).strip() for cell in row] for row in rows],
    }
    if server:
        info["targetServer"] = str(server)
    return info


def _cfd_rows_sql(case_id: str) -> str:
    """Case 下 CFD 对象的库面状态（形状与 ``mup_compute_wait._cfd_targets`` 对齐）。

    这里用 LEFT JOIN 而不是 INNER JOIN：缺 ``dbo.CFD`` 行的 CFD 对象也必须被数出来
    （它就是「坏对象」，不能因为 join 掉了就消失）。
    """
    return (
        "SELECT co.Id, "
        "ISNULL(CONVERT(nvarchar(20), cfd.Direction), ''), "
        "ISNULL(CONVERT(nvarchar(20), cfd.Stability), ''), "
        "(SELECT COUNT(*) FROM dbo.CFDOutputs o WHERE o.CFD_Id=cfd.Id), "
        "ISNULL((SELECT MAX(o.ExecutionStatus) FROM dbo.CFDOutputs o "
        "        WHERE o.CFD_Id=cfd.Id), -1), "
        "ISNULL((SELECT MAX(CONVERT(nvarchar(200), o.ErrorCode)) FROM dbo.CFDOutputs o "
        "        WHERE o.CFD_Id=cfd.Id), ''), "
        "(SELECT COUNT(DISTINCT f.Discriminator) FROM dbo.CFDResultFiles crf "
        " JOIN dbo.Files f ON f.Id=crf.FileId WHERE crf.CFDId=cfd.Id) "
        "FROM dbo.ComputationObject co LEFT JOIN dbo.CFD cfd ON cfd.Id=co.CFD_Id "
        "WHERE co.Parent_Id={} AND co.Discriminator={} "
        "ORDER BY co.Id;".format(cw._lit(case_id), cw._lit(cw.DISC_CFD_OBJECT)))


def _synthesis_rows_sql(case_id: str) -> str:
    """Case 下综合卡（WRAAnalysis）与其库面状态。"""
    return (
        "SELECT a.Id, ISNULL(CONVERT(nvarchar(200), a.Name), ''), "
        "ISNULL(CONVERT(nvarchar(20), a.SynthesisNumber), ''), "
        "(SELECT COUNT(*) FROM dbo.WROutputs o WHERE o.WRAnalysis_Id=a.Id), "
        "ISNULL((SELECT MAX(o.ExecutionStatus) FROM dbo.WROutputs o "
        "        WHERE o.WRAnalysis_Id=a.Id), -1), "
        "ISNULL((SELECT MAX(CONVERT(nvarchar(200), o.ErrorCode)) FROM dbo.WROutputs o "
        "        WHERE o.WRAnalysis_Id=a.Id), '') "
        "FROM dbo.WRAAnalysis a "
        "JOIN dbo.ComputationObject co ON co.Id=a.ComputationObject_Id "
        "WHERE co.Parent_Id={} "
        "ORDER BY a.SynthesisNumber;".format(cw._lit(case_id)))


def _cfd_items(rows) -> list:
    """把 CFD 查询行解析成结构化条目 + 库面状态分类。"""
    items = []
    for row in rows or ():
        cells = list(row or [])
        if len(cells) < 7:
            continue
        outputs_rows = _int_or_none(cells[3])
        exec_status = _int_or_none(cells[4])
        error = str(cells[5] or "")
        families = _int_or_none(cells[6])
        state = cw.classify_cfd(
            outputs_rows if outputs_rows is not None else -1,
            exec_status if exec_status is not None else -1,
            error,
            families if families is not None else 0)
        items.append({
            "id": str(cells[0] or "").strip(),
            "direction": str(cells[1] or "").strip(),
            "stability": str(cells[2] or "").strip(),
            "outputsRows": outputs_rows,
            "executionStatus": exec_status,
            "errorCode": error,
            "families": families,
            "state": state,
        })
    return items


def _synthesis_items(rows) -> list:
    """把综合查询行解析成结构化条目 + 库面状态分类。"""
    items = []
    for row in rows or ():
        cells = list(row or [])
        if len(cells) < 6:
            continue
        outputs_rows = _int_or_none(cells[3])
        exec_status = _int_or_none(cells[4])
        error = str(cells[5] or "")
        state = cw.classify_synthesis(
            outputs_rows if outputs_rows is not None else -1,
            exec_status if exec_status is not None else -1,
            error)
        items.append({
            "id": str(cells[0] or "").strip(),
            "name": str(cells[1] or "").strip(),
            "synthesisNumber": str(cells[2] or "").strip(),
            "outputsRows": outputs_rows,
            "executionStatus": exec_status,
            "errorCode": error,
            "state": state,
        })
    return items


def _state_counts(items) -> dict:
    """逐对象状态计数（词表与 ``mup_compute_wait`` 一致）。"""
    counts = dict((state, 0) for state in cw._TARGET_STATES)
    for item in items:
        state = str(item.get("state") or "unknown")
        counts[state] = counts.get(state, 0) + 1
    counts["total"] = len(items)
    return counts


def probe_case(query=None, db: str = "", token: str = "", vault_root: str = "") -> dict:
    """Case 概览：CFD 对象数、综合卡数、逐对象状态计数、Vault 根可达性。

    Case 标识必须唯一：GUID 直通；站点名下有多个 Case → 明确报错（fail-closed）。
    """
    q = query or _default_query
    if not str(db or "").strip():
        raise ProbeError("未确定目标库：请用 --db 指定，或先在连接配置里选好目标配置")
    token = str(token or "").strip()
    if not token:
        raise ProbeError("必须给 Case 标识（Case GUID 或站点名）")
    try:
        case_id = cw.resolve_case_id(q, str(db).strip(), token)
    except cw.WaitInputError as exc:
        raise ProbeError("Case 解析失败：{}".format(exc)) from exc
    except Exception as exc:  # noqa: BLE001
        raise ProbeError("Case 解析失败：{}".format(redact_text(exc))) from exc

    try:
        cfd_rows = q(str(db).strip(), _cfd_rows_sql(case_id))
    except Exception as exc:  # noqa: BLE001
        raise ProbeError("读 CFD 对象失败：{}".format(redact_text(exc))) from exc
    try:
        syn_rows = q(str(db).strip(), _synthesis_rows_sql(case_id))
    except Exception as exc:  # noqa: BLE001
        raise ProbeError("读综合卡失败：{}".format(redact_text(exc))) from exc

    cfd_items = _cfd_items(cfd_rows or [])
    syn_items = _synthesis_items(syn_rows or [])
    return {
        "probe": "mup_firstrun_probe/case",
        "generatedAt": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "database": str(db).strip(),
        "token": token,
        "caseId": case_id,
        "cfd": {
            "objects": len(cfd_items),
            "states": _state_counts(cfd_items),
            "items": cfd_items,
        },
        "synthesis": {
            "cards": len(syn_items),
            "states": _state_counts(syn_items),
            "items": syn_items,
        },
        "vault": {
            "root": str(vault_root or ""),
            "reachable": bool(vault_root) and os.path.isdir(str(vault_root)),
        },
    }


# ---------------------------------------------------------------------------
# 证据包
# ---------------------------------------------------------------------------
def build_evidence(env_summary: dict, db_info=None, case_info=None,
                   errors=None) -> dict:
    """把 env / db / case 三段拼成一份可带回的 JSON（脱敏）。"""
    payload = {
        "schema": "mup-firstrun-evidence/1",
        "generatedAt": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "env": env_summary,
        "db": db_info,
        "case": case_info,
        "errors": list(errors or []),
        "redacted": True,
    }
    return scrub_payload(payload)

# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def _resolve_profile(name):
    try:
        if name:
            profile = mup_profiles.get_profile(name)
            if profile is None:
                raise ProbeError("连接配置不存在：{}".format(name))
            return profile
        return mup_profiles.active_profile()
    except mup_profiles.ProfileError as exc:
        raise ProbeError("连接配置不可用：{}".format(exc)) from exc


def _target_db(profile: dict, explicit) -> str:
    if explicit and str(explicit).strip():
        return str(explicit).strip()
    db = (profile.get("db") or {}).get("database")
    if db and str(db).strip():
        return str(db).strip()
    return str(mup_sql.default_db_name()).strip()


def _print_env(summary: dict) -> None:
    profile = summary.get("profile") or {}
    db = summary.get("db") or {}
    vault = summary.get("vault") or {}
    hpc = summary.get("hpc") or {}
    mup = summary.get("mup") or {}
    switches = summary.get("switches") or {}
    print("配置：{}（{}，applied={}）".format(
        profile.get("name") or "-", profile.get("source") or "-",
        profile.get("applied")))
    print("  库：{} / {}  [{}] 认证={} 后端={}".format(
        db.get("effectiveServer") or "-", db.get("effectiveDatabase") or "-",
        db.get("accessType") or "-", db.get("authMode") or "-",
        db.get("backend") or "-"))
    print("  生产库名单：{}（当前库是否生产库：{}）".format(
        ";".join(db.get("prodDbNames") or []) or "-",
        "是" if db.get("isProdDatabase") else "否"))
    print("  口令/连接串：口令已配置={} 口令文件已配置={} 整串连接串已配置={}".format(
        db.get("passwordConfigured"), db.get("passwordFileConfigured"),
        db.get("connectionStringConfigured")))
    print("  Vault：{} 根={} 可达={}".format(
        vault.get("kind") or "-", vault.get("root") or "-",
        "是" if vault.get("rootReachable") else "否"))
    if vault.get("uri"):
        print("  Vault URI：{}（含 userinfo：{}）".format(
            vault.get("uri"), "是" if vault.get("uriHasUserinfo") else "否"))
    print("  HPC：{} 登录={} 模板={} 版本={}".format(
        hpc.get("url") or "-", hpc.get("login") or "-",
        hpc.get("template") or "-", hpc.get("version") or "-"))
    print("  MUP：{}（settings 存在={}）".format(
        mup.get("installDir") or "-", "是" if mup.get("settingsExists") else "否"))
    print("  开关：库面完成门={} 跳过配置加载={} Vault 根已由环境指定={}".format(
        switches.get("dbFaceGate"), switches.get("skipMupProfile"),
        switches.get("vaultRootEnvConfigured")))
    print("  Python：{}".format((summary.get("python") or {}).get("version") or "-"))


def _print_db(info: dict) -> None:
    print("[db] database={}".format(info.get("database")))
    print("  @@SERVERNAME  = {}".format(info.get("serverName")))
    print("  DB_NAME()     = {}".format(info.get("databaseName")))
    print("  SUSER_SNAME() = {}".format(info.get("loginName")))
    print("  原样结果：{}".format(info.get("raw")))


def _fmt_counts(counts) -> str:
    if not counts:
        return "-"
    parts = ["{}={}".format(key, value)
             for key, value in counts.items()
             if value and key != "total"]
    parts.append("total={}".format(counts.get("total", 0)))
    return ", ".join(parts) if parts else "-"


def _print_case(info: dict) -> None:
    print("[case] token={} → Case GUID={}".format(
        info.get("token"), info.get("caseId")))
    cfd = info.get("cfd") or {}
    print("  CFD 对象：{} 个  状态计数：{}".format(
        cfd.get("objects"), _fmt_counts(cfd.get("states"))))
    for item in cfd.get("items") or []:
        print("    - {} dir={} stab={} state={} outputs={} status={} fam={} err={!r}".format(
            item.get("id"), item.get("direction"), item.get("stability"),
            item.get("state"), item.get("outputsRows"), item.get("executionStatus"),
            item.get("families"), item.get("errorCode")))
    syn = info.get("synthesis") or {}
    print("  综合卡：{} 张  状态计数：{}".format(
        syn.get("cards"), _fmt_counts(syn.get("states"))))
    for item in syn.get("items") or []:
        print("    - {} {} 号={} state={} outputs={} status={} err={!r}".format(
            item.get("id"), item.get("name"), item.get("synthesisNumber"),
            item.get("state"), item.get("outputsRows"), item.get("executionStatus"),
            item.get("errorCode")))
    vault = info.get("vault") or {}
    print("  Vault 根：{}（可达={}）".format(
        vault.get("root") or "-", "是" if vault.get("reachable") else "否"))


def _add_common(parser) -> None:
    """把公共开关挂到子命令上（默认 SUPPRESS，避免覆盖父解析器的值）。"""
    parser.add_argument("--profile", default=argparse.SUPPRESS,
                        help="连接配置名（缺省=当前活动配置）")
    parser.add_argument("--no-apply-profile", action="store_true",
                        default=argparse.SUPPRESS,
                        help="不把连接配置临时应用到环境（只读当前环境变量）")
    parser.add_argument("--json", action="store_true", default=argparse.SUPPRESS,
                        help="stdout 输出 JSON")


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="内网首验只读探针：环境摘要 / 同库判据 / Case 概览 / 证据包。"
                    "只做 SELECT 与本机目录探测，绝不写库、绝不发送、绝不启动 MUP/HPC。")
    parser.add_argument("--profile", default=None,
                        help="连接配置名（缺省=当前活动配置）")
    parser.add_argument("--no-apply-profile", action="store_true",
                        help="不把连接配置临时应用到环境（只读当前环境变量）")
    parser.add_argument("--json", action="store_true", help="stdout 输出 JSON")

    sub = parser.add_subparsers(dest="command", required=True)

    env_parser = sub.add_parser("env", help="脱敏环境摘要（配置/库/Vault/HPC/MUP/开关）")
    _add_common(env_parser)

    db_parser = sub.add_parser(
        "db", help="SELECT @@SERVERNAME, DB_NAME(), SUSER_SNAME()")
    db_parser.add_argument("--db", default=None, help="目标库名（缺省=连接配置里的库）")
    _add_common(db_parser)

    case_parser = sub.add_parser(
        "case", help="Case 概览（CFD 对象数/综合卡数/状态计数）")
    case_parser.add_argument("token", help="Case GUID 或站点名（必须唯一）")
    case_parser.add_argument("--db", default=None, help="目标库名（缺省=连接配置里的库）")
    _add_common(case_parser)

    evidence_parser = sub.add_parser(
        "evidence", help="把 env/db/case 写成脱敏 JSON 证据包")
    evidence_parser.add_argument("--out", default=None,
                                 help="输出路径（缺省={}）".format(DEFAULT_EVIDENCE_PATH))
    evidence_parser.add_argument("--db", default=None,
                                 help="目标库名（缺省=连接配置里的库）")
    evidence_parser.add_argument("--case", default=None,
                                 help="顺带采集的 Case GUID 或站点名（缺省不采集）")
    _add_common(evidence_parser)
    return parser


def main(argv=None) -> int:
    parser = _build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    profile_name = getattr(args, "profile", None)
    no_apply = bool(getattr(args, "no_apply_profile", False))
    as_json = bool(getattr(args, "json", False))

    try:
        profile = _resolve_profile(profile_name)
    except ProbeError as exc:
        print("[FAIL] {}".format(exc), file=sys.stderr)
        return EXIT_ERROR

    def _run(action):
        """在「临时应用连接配置」的环境里执行只读动作。"""
        if no_apply:
            return action()
        try:
            with mup_profiles.temporary_env(profile):
                return action()
        except mup_profiles.ProfileError as exc:
            raise ProbeError("连接配置无法应用：{}".format(exc)) from exc

    try:
        if args.command == "env":
            def _env_action():
                return build_env_summary(
                    profile, vault_root=mup_paths.vault_root(),
                    launcher_state={"simpleGateDbFace":
                                    _read_launcher_db_face_switch()},
                    profile_applied=not no_apply)
            summary = _run(_env_action)
            if as_json:
                print(json.dumps(summary, ensure_ascii=False, indent=2))
            else:
                _print_env(summary)
            return EXIT_OK

        if args.command == "db":
            server = str((profile.get("db") or {}).get("server") or "")
            info = _run(lambda: probe_db(
                db=_target_db(profile, getattr(args, "db", None)),
                server=server))
            if as_json:
                print(json.dumps(info, ensure_ascii=False, indent=2))
            else:
                _print_db(info)
            return EXIT_OK

        if args.command == "case":
            # 库名与 Vault 根都必须在 temporary_env 内解析：--profile 选的配置
            # 只有应用后才会进入 MUP_LOCALDB_NAME / MUP_VAULT_ROOT。
            info = _run(lambda: probe_case(
                db=_target_db(profile, getattr(args, "db", None)),
                token=args.token, vault_root=mup_paths.vault_root()))
            if as_json:
                print(json.dumps(info, ensure_ascii=False, indent=2))
            else:
                _print_case(info)
            return EXIT_OK

        if args.command == "evidence":
            server = str((profile.get("db") or {}).get("server") or "")
            errors = []

            def _collect_env():
                # 同 case 子命令：先应用配置，再解析 Vault 根。
                root = mup_paths.vault_root()
                return root, build_env_summary(
                    profile, vault_root=root,
                    launcher_state={"simpleGateDbFace":
                                    _read_launcher_db_face_switch()},
                    profile_applied=not no_apply)

            root, env_summary = _run(_collect_env)
            db_info = None
            case_info = None
            try:
                db_info = _run(lambda: probe_db(
                    db=_target_db(profile, getattr(args, "db", None)),
                    server=server))
            except ProbeError as exc:
                errors.append(str(exc))
            if getattr(args, "case", None):
                try:
                    case_info = _run(lambda: probe_case(
                        db=_target_db(profile, getattr(args, "db", None)),
                        token=args.case, vault_root=root))
                except ProbeError as exc:
                    errors.append(str(exc))
            payload = build_evidence(env_summary, db_info, case_info, errors)
            out_path = Path(getattr(args, "out", None) or DEFAULT_EVIDENCE_PATH)
            if not out_path.is_absolute():
                out_path = ROOT / out_path
            try:
                if out_path.parent and str(out_path.parent):
                    out_path.parent.mkdir(parents=True, exist_ok=True)
                out_path.write_text(
                    json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
                    encoding="utf-8")
            except OSError as exc:
                print("[FAIL] 证据文件写入失败：{}（{}）".format(out_path, exc),
                      file=sys.stderr)
                return EXIT_ERROR
            if as_json:
                print(json.dumps(payload, ensure_ascii=False, indent=2))
            else:
                print("证据已写入：{}".format(out_path))
                for item in errors:
                    print("[WARN] {}".format(item))
            return EXIT_ERROR if errors else EXIT_OK
    except ProbeError as exc:
        print("[FAIL] {}".format(exc), file=sys.stderr)
        return EXIT_ERROR
    except KeyboardInterrupt:
        print("[FAIL] 已中断", file=sys.stderr)
        return EXIT_ERROR
    print("[FAIL] 未知命令", file=sys.stderr)
    return EXIT_ERROR


if __name__ == "__main__":
    sys.exit(main())
