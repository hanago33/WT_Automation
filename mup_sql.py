# encoding: utf-8
"""公共 SQL 配置与凭据通道。

统一管理 SQL Server 实例解析、sqlcmd 路径解析、生产库名单、认证参数与子进程环境。
保持本机 LocalDB + Windows 集成认证默认行为不变；内网或远端通过环境变量覆盖。
"""
from __future__ import annotations

import os
import shutil
from pathlib import Path
from typing import Optional

__all__ = [
    "DEFAULT_SQLCMD",
    "DEFAULT_SERVER",
    "DEFAULT_PROD_DBS",
    "DEFAULT_DB_NAME",
    "sqlcmd_path",
    "sql_server",
    "default_db_name",
    "prod_db_names",
    "is_prod_db",
    "auth_args",
    "subprocess_env",
]

DEFAULT_SQLCMD = r"C:\Program Files\Microsoft SQL Server\Client SDK\ODBC\110\Tools\Binn\SQLCMD.EXE"
DEFAULT_SERVER = r"(localdb)\Meteodyn"
DEFAULT_PROD_DBS = ("MUPLocalDb",)
DEFAULT_DB_NAME = "MUPLocalDb"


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
