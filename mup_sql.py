# encoding: utf-8
"""公共 SQL 配置与凭据通道。

统一管理 SQL Server 实例解析、sqlcmd 路径解析、生产库名单、认证参数与子进程环境。
保持本机 LocalDB + Windows 集成认证默认行为不变；内网或远端通过环境变量覆盖。
"""
from __future__ import annotations

import os
import shutil
import subprocess
import uuid
from pathlib import Path
from typing import Optional

__all__ = [
    "DEFAULT_SQLCMD",
    "DEFAULT_SERVER",
    "DEFAULT_PROD_DBS",
    "DEFAULT_DB_NAME",
    "SQL_BACKEND_SQLCMD",
    "SQL_BACKEND_DOTNET",
    "sqlcmd_path",
    "sql_server",
    "default_db_name",
    "prod_db_names",
    "is_prod_db",
    "auth_args",
    "subprocess_env",
    "PS_CONNECTION_AUTH_SNIPPET",
    "decode_console",
    "sql_backend",
    "run_sql",
    "run_sql_many",
]

DEFAULT_SQLCMD = r"C:\Program Files\Microsoft SQL Server\Client SDK\ODBC\110\Tools\Binn\SQLCMD.EXE"
DEFAULT_SERVER = r"(localdb)\Meteodyn"
# 生产库默认名单的**唯一 owner**（mup_profiles 直接复用本常量，不再各写一份）：
# 本机 LocalDB 与内网主库都覆盖。副本库必须以 _verify / _test / _sandbox 结尾
# （各写者自己的白名单），所以把主库名显式列进来不会误伤副本库；未列名的远端
# 生产库应由用户在连接配置的 prodDbNames 里补。
DEFAULT_PROD_DBS = ("MUPLocalDb", "MUPDB")
DEFAULT_DB_NAME = "MUPLocalDb"

SQL_BACKEND_SQLCMD = "sqlcmd"
SQL_BACKEND_DOTNET = "dotnet"
DEFAULT_POWERSHELL = "powershell.exe"
# 会话级锁等待上限（毫秒）：被其它会话锁住时 30 秒内返回 SQL 1222，
# 而不是让查询挂到子进程超时（全链步骤 120s、综合部分查询 600s）才被杀。
# 只影响锁等待，不改变隔离级别（仍是严格读/写），也不影响正常的长查询。
# 边界（实测）：本机 MUP 库 is_read_committed_snapshot_on=1（RCSI），纯 SELECT
# 读者只取 Sch-S，不会被行锁/表级 X 锁挡住——读路径的超时挂死不是 DML 锁；
# 真正会被这个上限救回来的是**写**（X 互斥，任何隔离级别都生效）和 schema
# 变更锁（Sch-M）。两条路径都已在 MUPLocalDb_sandbox 上实测：写者在 30.1s
# （sqlcmd）/32.2s（dotnet）拿到 1222，而不是挂满 600 秒。
LOCK_TIMEOUT_MS = 30000


def sqlcmd_path() -> str:
    """MUP_SQLCMD 显式设置时必须是存在的文件，否则报错（带路径与原因）；
    未设置时才依次回退 shutil.which("sqlcmd")、DEFAULT_SQLCMD。

    注：MUP_SQLCMD 设置为全空白（如 "   "）视为未设置，静默回退到自动发现。
    这是可接受行为：空白值无法作为合法路径，让调用者无需区分"未设置"与"误留空格"。
    """
    configured = os.environ.get("MUP_SQLCMD")
    if configured is not None and configured.strip() != "":
        raw = configured.strip()
        cleaned = raw
        while len(cleaned) >= 2 and (
            (cleaned.startswith('"') and cleaned.endswith('"'))
            or (cleaned.startswith("'") and cleaned.endswith("'"))
        ):
            cleaned = cleaned[1:-1].strip()
        p = Path(cleaned)
        if not p.is_file():
            detail = f"{configured} (cleaned: {cleaned})" if cleaned != configured else configured
            raise RuntimeError(f"MUP_SQLCMD path does not exist or is not a file: {detail}")
        return cleaned
    found = shutil.which("sqlcmd")
    if found:
        return found
    if Path(DEFAULT_SQLCMD).is_file():
        return DEFAULT_SQLCMD
    raise RuntimeError(
        f"sqlcmd not found; set MUP_SQLCMD (checked shutil.which('sqlcmd') and {DEFAULT_SQLCMD})"
    )


def sql_server() -> str:
    """调用期读取 MUP_LOCALDB_SERVER，缺省 DEFAULT_SERVER。"""
    raw = os.environ.get("MUP_LOCALDB_SERVER")
    if raw is not None and raw.strip() != "":
        return raw.strip()
    return DEFAULT_SERVER


def default_db_name() -> str:
    """调用期读取 MUP_LOCALDB_NAME，缺省 DEFAULT_DB_NAME。"""
    raw = os.environ.get("MUP_LOCALDB_NAME")
    if raw is not None and raw.strip() != "":
        return raw.strip()
    return DEFAULT_DB_NAME


def prod_db_names() -> set[str]:
    """调用期读取 MUP_PROD_DBS（分号分隔，去空白、去空项），并与 DEFAULT_PROD_DBS 取并集；
    未设置/为空时只有 DEFAULT_PROD_DBS。
    """
    raw = os.environ.get("MUP_PROD_DBS", "")
    env_names = {p.strip() for p in raw.split(";") if p.strip()}
    return set(DEFAULT_PROD_DBS) | env_names


def is_prod_db(db: str) -> bool:
    """去空白 + 小写归一后与 prod_db_names() 比较。

    注（P2-7）：生产库匹配采用去空白+小写不敏感比对；对于非标准排序规则（区分大小写）的 SQL 实例，
    当前通过 MUP_PROD_DBS 显式配置并集覆盖。暂不改实现。
    """
    cleaned = str(db or "").strip().lower()
    if not cleaned:
        return False
    return cleaned in {name.strip().lower() for name in prod_db_names()}


def _read_password_from_file(file_path: str) -> str:
    path = Path(file_path)
    if not path.exists():
        raise RuntimeError(f"MUP_SQL_PASSWORD_FILE not found: {path}")
    if not path.is_file():
        raise RuntimeError(f"MUP_SQL_PASSWORD_FILE is not a file: {path}")
    try:
        content = path.read_text(encoding="utf-8-sig")
    except UnicodeDecodeError:
        raise RuntimeError(f"MUP_SQL_PASSWORD_FILE is not valid UTF-8: {path}")
    except OSError as exc:
        raise RuntimeError(f"Failed to read MUP_SQL_PASSWORD_FILE at {path}: {exc}") from exc
    lines = content.splitlines()
    if not lines or not lines[0]:
        raise RuntimeError(f"MUP_SQL_PASSWORD_FILE first line is empty: {path}")
    return lines[0]


def _get_auth_config() -> tuple[Optional[str], Optional[str]]:
    raw_user = os.environ.get("MUP_SQL_USER")
    raw_pwd_file = os.environ.get("MUP_SQL_PASSWORD_FILE")

    user = raw_user.strip() if raw_user is not None and raw_user.strip() != "" else None
    pwd_file = raw_pwd_file.strip() if raw_pwd_file is not None and raw_pwd_file.strip() != "" else None

    if user and not pwd_file:
        raise RuntimeError("MUP_SQL_USER is set but MUP_SQL_PASSWORD_FILE is not set")
    if pwd_file and not user:
        raise RuntimeError("MUP_SQL_PASSWORD_FILE is set but MUP_SQL_USER is not set")

    return user, pwd_file


def auth_args() -> list[str]:
    """MUP_SQL_USER 设置时返回 ["-U", user]；未设置返回 []。

    注（F-08）：ODBC 18 / 远端 SQL Server 强制加密时的 -C (TrustServerCertificate)
    或 Encrypt 参数留给批次 2 统一执行器扩展。
    """
    user, pwd_file = _get_auth_config()
    if not user or not pwd_file:
        return []
    # Fail-closed: ensure password file is valid
    _read_password_from_file(pwd_file)
    return ["-U", user]


def subprocess_env() -> dict[str, str]:
    """os.environ 副本；MUP_SQL_PASSWORD_FILE 设置时把首行写入 SQLCMDPASSWORD。
    密码不得出现在 argv、日志、异常文本里。

    注（P2-5）：密码文件读取生命周期与内存驻留：当前通过 subprocess_env 在调用期读取
    并注入子进程环境变量，密码不进 argv 与日志；内存常驻由 Python 运行时进程生存期限定，
    文件级权限控制依赖 OS ACL。暂不改实现。
    """
    user, pwd_file = _get_auth_config()
    env = os.environ.copy()
    if not pwd_file:
        return env
    password = _read_password_from_file(pwd_file)
    env["SQLCMDPASSWORD"] = password
    return env


def auth_env_overrides() -> dict[str, str]:
    """认证相关的子进程环境增量（未配置 SQL 认证时返回 {}）。

    给「故意不继承 ambient env」的子进程用（如 PCM 的 .NET 宿主）：
    口令只在调用期从文件读取、只进子进程环境，不进 argv/日志。
    """
    user, pwd_file = _get_auth_config()
    if not user or not pwd_file:
        return {}
    return {"MUP_SQL_USER": user, "SQLCMDPASSWORD": _read_password_from_file(pwd_file)}


# PS 侧连接串认证片段（$cs 已含 "Server=...;Database=...;" 前缀，此处追加认证段）。
# 未设 MUP_SQL_USER → Integrated Security=True（本机默认行为不变）；
# 设了 MUP_SQL_USER → User ID/Password 从 $env:MUP_SQL_USER / $env:SQLCMDPASSWORD 拼。
# 密码只经 subprocess_env() 注入的子进程环境变量，绝不进 Python 字符串、argv 或日志。
PS_CONNECTION_AUTH_SNIPPET = (
    "if ($env:MUP_SQL_USER) { "
    "$cs = $cs + 'User ID=' + $env:MUP_SQL_USER + ';Password=' + $env:SQLCMDPASSWORD + ';' "
    "} else { $cs = $cs + 'Integrated Security=True;' }"
)


def sql_backend() -> str:
    """调用期读取 MUP_SQL_BACKEND：未设置/sqlcmd → sqlcmd；dotnet → .NET SqlClient。

    其他值（含大小写与空白之外的拼写变体）直接报错，不静默回退；
    空白值视为未设置，与 MUP_SQLCMD 的既定语义一致。
    """
    raw = os.environ.get("MUP_SQL_BACKEND")
    if raw is None or raw.strip() == "":
        return SQL_BACKEND_SQLCMD
    backend = raw.strip().lower()
    if backend not in (SQL_BACKEND_SQLCMD, SQL_BACKEND_DOTNET):
        raise RuntimeError(
            f"MUP_SQL_BACKEND has invalid value {raw!r}; "
            f"expected {SQL_BACKEND_SQLCMD!r} or {SQL_BACKEND_DOTNET!r}"
        )
    return backend


def sqlclient_exec_script() -> str:
    """dotnet 后端执行脚本（tools/sqlclient_exec.ps1）路径；缺失即报错。"""
    script = Path(__file__).resolve().parent / "tools" / "sqlclient_exec.ps1"
    if not script.is_file():
        raise RuntimeError(f"dotnet backend script not found: {script}")
    return str(script)


def decode_console(data: bytes) -> str:
    """控制台输出解码（唯一 owner）：UTF-8 优先、GB18030 回退。

    sqlcmd 的控制台输出码页随共享控制台 CP 变化（跑过带 `-f 65001` 的调用后可能变
    UTF-8，否则 GBK），所以不能只按一种编码解。各调用方（weather/turbine/context）
    统一委托本函数，不再各自复制。
    """
    for enc in ("utf-8", "gb18030"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="replace")


def _sqlcmd_command(db: str, var_width: Optional[int], exe: str) -> list[str]:
    """sqlcmd 后端 argv：与原 weather/turbine _run_sql 逐参数一致。

    var_width 非空 ⇒ 用 -y <width> 且不带 -W（-W 与 -y 互斥，见 weather 注释）。
    """
    width_args = ["-y", str(int(var_width))] if var_width else ["-W"]
    return (
        [exe, "-S", sql_server(), "-d", db,
         "-b", "-r1", "-h", "-1", "-s", "|", "-f", "65001"]
        + auth_args() + width_args
    )


def _dotnet_command(db: str, timeout: int) -> list[str]:
    """dotnet 后端 argv：密码只经 SQLCMDPASSWORD 环境（见 sqlclient_exec.ps1），不进 argv。"""
    powershell = shutil.which("powershell") or DEFAULT_POWERSHELL
    return [
        powershell, "-NoProfile", "-ExecutionPolicy", "Bypass",
        "-File", sqlclient_exec_script(),
        "-Server", sql_server(),
        "-Database", db,
        "-TimeoutSeconds", str(int(timeout)),
    ]


def _execute_payload(db: str, payload: str, timeout: int,
                     var_width: Optional[int], sql_for_message: str) -> tuple[bool, str, str]:
    """run_sql / run_sql_many 共用的子进程执行（argv/凭据/env/超时口径唯一 owner）。

    返回原始 stdout（未 strip；行解析归调用方）。
    """
    backend = sql_backend()
    if backend == SQL_BACKEND_DOTNET:
        command = _dotnet_command(db, timeout)
    else:
        try:
            exe = sqlcmd_path()
        except RuntimeError as exc:
            # sqlcmd 路径解析失败（含缺失/配错）：提示 dotnet 后端，不自动切换。
            raise RuntimeError(
                f"{exc}; 或设置 MUP_SQL_BACKEND=dotnet 改走 .NET SqlClient 后端"
            ) from exc
        command = _sqlcmd_command(db, var_width, exe)
    try:
        proc = subprocess.run(
            command,
            input=payload.encode("utf-8"),
            capture_output=True,
            timeout=timeout,
            env=subprocess_env(),
            # 不弹控制台窗口：GUI（pythonw）下每次 SQL 都会闪一个黑框，
            # 全链十几步每步多次调用，用户看到的就是「一直在闪」。
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except subprocess.TimeoutExpired:
        # 超时不能只说「超时」：内网第 10 步（CFD）就是这样——报错只有一行
        # `Command [...] timed out after 120 seconds`，看不出是读还是写、是哪条
        # 语句，只能靠猜（2026-11-26）。这里把后端、库和语句头带上。
        # 首词 `timed out:` 是稳定机器标记：WT_Launcher._simple_run_db_query 按
        # 「timed out」归 `timeout:` 原因词表，改写时必须同步（有单测钉住）。
        head = " ".join(str(sql_for_message).split())[:160]
        return False, "", (
            "timed out: SQL 超过 %d 秒未返回（后端=%s，库=%s）。语句：%s"
            "。常见原因：远端链路慢，或语句要扫大表/大 blob。"
            "锁等待已被 LOCK_TIMEOUT=%dms 兜住（会先报 SQL 1222），所以这里"
            "通常不是锁；要确认就查 sp_who2 或 sys.dm_exec_requests.blocking_session_id。"
            % (timeout, backend, db, head, LOCK_TIMEOUT_MS))
    except OSError as exc:
        return False, "", str(exc)
    out = decode_console(proc.stdout)
    err = decode_console(proc.stderr).strip()
    return proc.returncode == 0, out, err


def run_sql(db: str, sql: str, timeout: int = 120,
            var_width: Optional[int] = None) -> tuple[bool, str, str]:
    """统一 SQL 执行接口（唯一 owner）：(ok, stdout, stderr)。

    输出契约与 sqlcmd 参数对齐：无表头、去尾随空白、| 分隔；NULL 渲染为字面量
    `NULL`（sqlcmd 的实际行为，两个后端已对齐；空字符串字段才是空字段）。
    失败时 stderr 含 SQL Server 原始错误，不含密码。
    var_width 仅 sqlcmd 后端有意义（-y 显示宽度）；dotnet 后端无显示宽裁剪，忽略之。

    已知限制：datetime/decimal/float 等非字符串类型的渲染**未逐类型对照**——sqlcmd 与
    本 .NET 后端可能不同；调用方应继续在 SQL 侧用 CONVERT 成字符串（现有调用方如此）。
    bit 已按 sqlcmd 口径对齐为 0/1（此前 .NET 的 Boolean.ToString() 输出 True/False，
    会让写后校验把正确的 0 误判成不一致）。

    配置类错误（后端非法、sqlcmd 缺失、凭据配置非法、脚本缺失）抛 RuntimeError；
    执行类失败（进程异常/超时/退出码非 0）返回 (False, ...)。

    每个批次先发 ``SET LOCK_TIMEOUT <LOCK_TIMEOUT_MS>``：被其它会话锁住时 30 秒
    内以 SQL 1222 失败，而不是挂到子进程超时（120s/600s）才被杀。只改锁等待上限，
    隔离级别与正常长查询不受影响；两个后端都走 stdin，前缀对二者一致生效。
    """
    payload = ("SET LOCK_TIMEOUT %d;\n" % LOCK_TIMEOUT_MS) + sql
    ok, out, err = _execute_payload(db, payload, timeout, var_width, sql)
    return ok, out.strip(), err


def run_sql_many(db: str, statements: list[str], timeout: int = 120,
                 var_width: Optional[int] = None) -> tuple[bool, list[str], str]:
    """一次子进程执行多条只读语句，返回 (ok, 逐条 stdout, stderr)。

    用途：把同一页面的多条只读探针合批，消除每条一次 sqlcmd 冷启动（每次
    0.3–1s，多站点/多综合工作簿的写后探针曾达数十次）。

    · sqlcmd 后端：每条语句后插入随机哨兵 ``SELECT N'<token>-<i>'``，按哨兵行
      把合并输出切回逐条 stdout（哨兵出现在该语句结果**之后**，真实 sqlcmd 顺序
      是「第一条的行、哨兵 0、第二条的行、哨兵 1……」）。``-b`` 遇错即停 ⇒ 失败
      语句及其后的 outs 为空串，且整体 ok=False；
    · dotnet 后端：sqlclient_exec.ps1 只读第一个结果集（无 NextResult）⇒ 退化为
      逐条 run_sql；结果语义一致，只是没有省进程。
    · 本接口只用于只读语句（探针）；哨兵是 SELECT，不改任何会话状态。NOCOUNT
      在批首设一次，避免 "(N rows affected)" 混进行数据。
    """
    statements = [str(s) for s in statements]
    if not statements:
        return True, [], ""
    if sql_backend() == SQL_BACKEND_DOTNET:
        outs: list[str] = []
        errors: list[str] = []
        ok_all = True
        for statement in statements:
            ok, out, err = run_sql(db, statement, timeout=timeout, var_width=var_width)
            ok_all = ok_all and ok
            outs.append(out)
            if err and not ok:
                errors.append(err)
        return ok_all, outs, "\n".join(errors)
    token = "MUPBATCH" + uuid.uuid4().hex
    parts = ["SET LOCK_TIMEOUT %d;" % LOCK_TIMEOUT_MS, "SET NOCOUNT ON;"]
    for index, statement in enumerate(statements):
        parts.append(statement)
        parts.append("SELECT N'%s-%d';" % (token, index))
    payload = "\n".join(parts)
    ok, out, err = _execute_payload(
        db, payload, timeout, var_width,
        "%s（批量第 1/%d 条）" % (statements[0], len(statements)))
    outs = [""] * len(statements)
    found: set[int] = set()
    current = 0
    for line in out.splitlines():
        stripped = line.strip()
        if stripped.startswith(token + "-"):
            suffix = stripped[len(token) + 1:]
            if suffix.isdigit():
                index = int(suffix)
                if 0 <= index < len(statements):
                    # 哨兵输出在第 index 条语句的结果**之后**（真实 sqlcmd 顺序：
                    # 行、哨兵、下一语句的行……）：它标记第 index 条结束，第
                    # index+1 条开始。这里写成 current=index 会把下一条的结果
                    # 记到上一条名下（2026-11-27 真机跑出来的 off-by-one）。
                    current = index + 1
                    found.add(index)
                    continue
        if current < len(statements):
            outs[current] += ("" if not outs[current] else "\n") + line
    if len(found) != len(statements):
        # 哨兵缺 = sqlcmd 在中间某条出错处中止（-b），或输出被截断：
        # 不能把「后面没跑到」当成空结果交给探针。
        return False, outs, err or (
            "批量探针缺少 %d/%d 条哨兵（sqlcmd 在语句出错处中止或输出被截断）"
            % (len(statements) - len(found), len(statements)))
    return ok, outs, err
