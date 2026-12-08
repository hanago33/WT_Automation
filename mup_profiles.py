# encoding: utf-8
"""MUP 连接配置中心：把 MUP 自带的命名连接（数据库 / Vault / HPC）读成可切换配置。

为什么需要
----------
WT_Automation 里的 SQL、Vault、发送宿主各自按环境变量解析（``mup_sql`` /
``mup_paths`` / ``mup_send_host``）。内网换库、切沙箱库、换 Vault 根或换集群时，
用户不该去手工改一堆环境变量。

本模块是这些配置的**唯一读写入口**：

  · **默认值来自 MUP 自己的配置**：``<MUP 数据根>/user.config`` 里的每个
    ``MUPConfiguration``（Name = MUP Local / Sandbox SQL Server / ...），
    只读 DB / FTP(Vault) / HPC 三个设置块；
  · 用户可以在 WT 里改名、改库、改地址、另存为副本库；改动存在
    ``%LOCALAPPDATA%\\WT_Automation\\mup_profiles.json``（不写仓库、不写 MUP 配置）；
  · 选定「当前配置」后，``apply_profile()`` 把对应值写进 ``os.environ``，
    现有模块无需改动即可生效（它们本来就是调用期读环境变量）。

红线
----
  · **绝不读取、复制、显示 MUP 配置里的 Password 字段**。本模块只记录
    口令文件的路径（``*PasswordFile``）；口令本体由用户写进本地文件，
    或继续用既有的 ``MUP_SQL_PASSWORD_FILE`` / ``MUP_HPC_PW_FILE`` 约定。
  · 不改写 MUP 的 user.config；本模块只读它。
  · 不联网、不执行 SQL 的入口只有 ``test_connection()``（只读 SELECT DB_NAME()），
    其余函数纯解析。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import socket
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import urlparse

import mup_paths
from mup_sql import DEFAULT_PROD_DBS

__all__ = [
    "ProfileError",
    "APP_NAME",
    "OVERRIDE_ENV",
    "DEFAULT_PROD_DBS",
    "default_store_path",
    "mup_config_path",
    "parse_mup_configurations",
    "load_store",
    "save_store",
    "effective_profiles",
    "get_profile",
    "active_profile",
    "set_active",
    "save_profile",
    "clone_profile",
    "delete_profile",
    "reset_profile",
    "write_password_file",
    "apply_profile",
    "temporary_env",
    "is_prod_database",
    "redacted_profile",
    "test_connection",
    "main",
]

APP_NAME = "WT_Automation"
OVERRIDE_ENV = "WT_MUP_PROFILES"
STORE_VERSION = 1

# 生产库默认名单的 owner 是 mup_sql（唯一一份，见其 DEFAULT_PROD_DBS）；
# 本模块 re-export 同一常量供配置默认值 / prodDbNames / is_prod_database 复用。

_SUPPORTED_ACCESS = {"local", "sqlserver"}
_SECRET_KEY_HINTS = ("password", "secret", "token", "credential", "connectionstring")

_MUP_INSTALL_CANDIDATES = (
    r"H:\Program Files\Meteodyn\MeteodynUniverse",
    r"C:\Program Files\Meteodyn\MeteodynUniverse",
    r"D:\Program Files\Meteodyn\MeteodynUniverse",
    r"E:\Program Files\Meteodyn\MeteodynUniverse",
)


class ProfileError(ValueError):
    """配置形状/取值不允许（给用户看的原因，不含敏感值）。"""


# ---------------------------------------------------------------------------
# 路径与存储
# ---------------------------------------------------------------------------
def mup_config_path() -> Path:
    """MUP 命名连接所在的 user.config（解析器唯一 owner 是 mup_paths）。"""
    return Path(mup_paths.data_root()) / "user.config"


def default_store_path() -> Path:
    """WT 自己的覆盖层；环境变量 WT_MUP_PROFILES 可指向别处（测试/便携部署）。"""
    override = os.environ.get(OVERRIDE_ENV, "").strip()
    if override:
        return Path(override).expanduser()
    base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
    return Path(base) / APP_NAME / "mup_profiles.json"


def _empty_store() -> dict[str, Any]:
    return {"version": STORE_VERSION, "active": "", "profiles": {}, "customProfiles": [],
            "mupLogins": []}


def load_store(path: str | Path | None = None) -> dict[str, Any]:
    """读覆盖层；文件缺失/损坏返回空 store（不崩、不猜）。"""
    file_path = Path(path) if path else default_store_path()
    try:
        payload = json.loads(file_path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return _empty_store()
    if not isinstance(payload, dict):
        return _empty_store()
    store = _empty_store()
    store["active"] = str(payload.get("active") or "")
    profiles = payload.get("profiles")
    if isinstance(profiles, dict):
        store["profiles"] = {
            str(name): value for name, value in profiles.items()
            if isinstance(value, dict)
        }
    custom = payload.get("customProfiles")
    if isinstance(custom, list):
        store["customProfiles"] = [item for item in custom if isinstance(item, dict)]
    logins = payload.get("mupLogins")
    if isinstance(logins, list):
        seen = set()
        clean = []
        for item in logins:
            text = str(item or "").strip()
            if not text or text.casefold() in seen:
                continue
            seen.add(text.casefold())
            clean.append(text)
        store["mupLogins"] = clean
    return store


def _assert_no_secrets(payload: Any, path: str = "") -> None:
    """覆盖层只能存配置与**口令文件路径**，不能存口令/连接串本体。"""
    if isinstance(payload, dict):
        for key, value in payload.items():
            lowered = str(key).lower()
            if lowered.endswith(("passwordfile", "password_file", "connectionstringfile")):
                # 只允许「口令/连接串文件路径」；本体永远不落本配置文件。
                continue
            if any(hint in lowered for hint in _SECRET_KEY_HINTS):
                raise ProfileError(
                    "拒绝保存疑似敏感字段 {}（口令只能放本地文件，路径用 *PasswordFile）"
                    .format((path + "." + str(key)).lstrip(".")))
            _assert_no_secrets(value, path + "." + str(key) if path else str(key))
    elif isinstance(payload, list):
        for index, item in enumerate(payload):
            _assert_no_secrets(item, "{}[{}]".format(path, index))


def save_store(store: dict[str, Any], path: str | Path | None = None) -> Path:
    """原子写覆盖层；已有文件先按时间戳备份（与仓库其它配置工具同口径）。"""
    _assert_no_secrets(store)
    file_path = Path(path) if path else default_store_path()
    file_path.parent.mkdir(parents=True, exist_ok=True)
    if file_path.exists():
        stamp = time.strftime("%Y%m%d_%H%M%S")
        backup = file_path.with_name("{}.bak_{}".format(file_path.name, stamp))
        suffix = 1
        while backup.exists():
            backup = file_path.with_name("{}.bak_{}_{}".format(file_path.name, stamp, suffix))
            suffix += 1
        shutil.copy2(file_path, backup)
    payload = dict(store)
    payload["version"] = STORE_VERSION
    fd, tmp_name = tempfile.mkstemp(prefix=file_path.name + ".", suffix=".tmp",
                                    dir=str(file_path.parent))
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, file_path)
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise
    return file_path


# ---------------------------------------------------------------------------
# 解析 MUP 命名连接（只读；绝不碰 Password）
# ---------------------------------------------------------------------------
def _child_text(node: ET.Element | None, tag: str, default: str = "") -> str:
    if node is None:
        return default
    child = node.find(tag)
    if child is None or child.text is None:
        return default
    return child.text.strip()


def _child_int(node: ET.Element | None, tag: str) -> int | None:
    text = _child_text(node, tag)
    if not text:
        return None
    try:
        return int(text)
    except ValueError:
        return None


def _child_bool(node: ET.Element | None, tag: str, default: bool = False) -> bool:
    text = _child_text(node, tag).lower()
    if text in ("true", "1", "yes"):
        return True
    if text in ("false", "0", "no"):
        return False
    return default


def _clean_label(value: str) -> str:
    """MUP 用 #Name# 占位表示未配置；占位不当作可用值。"""
    text = str(value or "").strip()
    if len(text) >= 2 and text.startswith("#") and text.endswith("#"):
        return ""
    return text


def _normalize_url(value: str) -> str:
    """MUP 把 URL 存成 ``https:\\\\host``；统一成 https://host（不改端口/路径）。"""
    text = _clean_label(value)
    if not text:
        return ""
    text = text.replace("\\", "/")
    text = re.sub(r"^(https?):/+", lambda m: m.group(1) + "://", text, flags=re.IGNORECASE)
    return text.rstrip("/")


def _detect_mup_install_dir() -> str:
    """安装目录：环境变量 → 常见盘符 → mup_assets 探测。只认含官方 ini 的目录。"""
    candidates = []
    for key in ("MUP_INSTALL_DIR", "MUP_SEND_MUP_DIR"):
        value = os.environ.get(key, "").strip()
        if value:
            candidates.append(value)
    candidates.extend(_MUP_INSTALL_CANDIDATES)
    for candidate in candidates:
        try:
            if os.path.isfile(os.path.join(candidate, "PROD_MUPSmartClient.ini")):
                return candidate
        except OSError:
            continue
    return ""


def _vault_defaults(ftp: dict[str, Any]) -> dict[str, Any]:
    """FTP 设置块 → WT 的 vault 视图。

    · 共享目录（UNC/本地路径）优先：直接作为可读 vault 根；
    · IsLocal=true：用 mup_paths 解析出的 local_* 根；
    · 远端 FTP：只给出 URI（不含口令），真正读写仍由调用方处理。
    """
    shared = _clean_label(str(ftp.get("sharedFolder") or ""))
    if shared and (os.path.isabs(shared) or shared.startswith("\\\\") or "/" in shared):
        return {"kind": "shared", "root": shared, "uri": "", "host": "",
                "port": ftp.get("port"), "login": "", "sharedFolder": shared,
                "passwordFile": ""}
    host = _clean_label(str(ftp.get("host") or ""))
    port = ftp.get("port")
    login = _clean_label(str(ftp.get("login") or ""))
    if ftp.get("isLocal") or ftp.get("isSharedFolder") and not host:
        root = mup_paths.vault_root()
        return {"kind": "local" if root else "", "root": root, "uri": "",
                "host": "", "port": port, "login": "", "sharedFolder": shared,
                "passwordFile": ""}
    if host:
        authority = "{}:{}".format(host, int(port) if port else 21)
        if login:
            authority = "{}@{}".format(login, authority)
        return {"kind": "ftp", "root": "", "uri": "ftp://" + authority,
                "host": host, "port": int(port) if port else 21, "login": login,
                "sharedFolder": shared, "passwordFile": ""}
    return {"kind": "", "root": "", "uri": "", "host": "", "port": port,
            "login": login, "sharedFolder": shared, "passwordFile": ""}


def parse_mup_configurations(config_path: str | Path | None = None) -> list[dict[str, Any]]:
    """读 MUP 的命名连接（保持文件顺序）。

    返回 [{name, source, db, vault, hpc, mup}]；文件缺失/损坏返回 []。
    ``db.supported`` 只对 SQL Server/LocalDB 为 True —— 本工具链的 SQL 通道
    不支持 MUP 的 MySQL 配置，必须显式告诉用户，不能静默当可用。
    """
    path = Path(config_path) if config_path else mup_config_path()
    try:
        root = ET.parse(path).getroot()
    except (OSError, ET.ParseError):
        return []

    install_dir = _detect_mup_install_dir()
    settings_ini = os.path.join(install_dir, "PROD_MUPSmartClient.ini") if install_dir else ""
    profiles: list[dict[str, Any]] = []
    seen: set[str] = set()

    for config in root.iter("MUPConfiguration"):
        name = _child_text(config, "Name")
        if not name or name in seen:
            continue
        seen.add(name)

        db_node = config.find("MUPConfigurationDatabaseSettings")
        access = _child_text(db_node, "AccessType") or "Local"
        access_key = access.strip().lower()
        supported = access_key in _SUPPORTED_ACCESS
        db = {
            "accessType": access,
            "server": _child_text(db_node, "Server"),
            "database": _child_text(db_node, "Database"),
            "port": _child_int(db_node, "Port"),
            "connectionMode": _child_text(db_node, "ConnectionMode"),
            "login": _child_text(db_node, "Login"),
            "prodDbNames": list(DEFAULT_PROD_DBS),
            "sqlPasswordFile": "",
            "backend": "dotnet",
            "sqlcmd": "",
            "connectionStringFile": "",
            "supported": supported,
            "unsupportedReason": "" if supported else
            "MUP 配置是 {}，本工具链只支持 SQL Server/LocalDB".format(access),
        }

        ftp_node = config.find("MUPConfigurationFtpSettings")
        ftp = {
            "isLocal": _child_bool(ftp_node, "IsLocal"),
            "isSharedFolder": _child_bool(ftp_node, "IsSharedFolder"),
            "host": _child_text(ftp_node, "Host"),
            "port": _child_int(ftp_node, "Port"),
            "login": _child_text(ftp_node, "Login"),
            "sharedFolder": _child_text(ftp_node, "SharedFolder"),
        }
        vault = _vault_defaults(ftp)

        hpc_node = config.find("MUPConfigurationHPCSettings")
        hpc = {
            "url": _normalize_url(_child_text(hpc_node, "Url")),
            "login": _child_text(hpc_node, "Login"),
            "passwordFile": "",
            "template": _child_text(hpc_node, "JobTemplate") or "MTDJobs",
            "version": _child_text(hpc_node, "Version") or "HPC_2019",
            "apiMode": _child_text(hpc_node, "APIMode") or "MICROSOFT",
            "insecureTls": False,
            "exePath": _child_text(hpc_node, "ExePath"),
            "isLocal": _child_bool(hpc_node, "IsLocal"),
        }

        profiles.append({
            "name": name,
            "source": "mup",
            "db": db,
            "vault": vault,
            "hpc": hpc,
            "mup": {"installDir": install_dir, "settings": settings_ini,
                    "login": _mup_login_default()},
        })
    return profiles


def _mup_login_default() -> str:
    """MUP 客户端最近登录名（LOCALAPPDATA user.config 的 Login）。只读、可空。"""
    try:
        base = os.environ.get("LOCALAPPDATA") or ""
        if not base:
            return ""
        import glob as _glob
        paths = sorted(
            _glob.glob(os.path.join(base, "Meteodyn", "MUPSmartClient.exe_Url_*", "*",
                                    "user.config")),
            key=os.path.getmtime, reverse=True)
        for path in paths:
            try:
                root = ET.parse(path).getroot()
            except (OSError, ET.ParseError):
                continue
            for setting in root.iter("setting"):
                if setting.get("name") == "Login":
                    for node in setting:
                        text = (node.text or "").strip()
                        if text:
                            return text
    except Exception:  # noqa: BLE001 —— 登录名只作默认值，取不到不影响任何流程
        pass
    return ""


def _default_connection_name() -> str:
    """MUP 客户端当前选中的连接名（DefaultConnection），取不到返回空串。"""
    try:
        base = os.environ.get("LOCALAPPDATA") or ""
        if not base:
            return ""
        import glob as _glob
        paths = sorted(
            _glob.glob(os.path.join(base, "Meteodyn", "MUPSmartClient.exe_Url_*", "*",
                                    "user.config")),
            key=os.path.getmtime, reverse=True)
        for path in paths:
            try:
                root = ET.parse(path).getroot()
            except (OSError, ET.ParseError):
                continue
            for setting in root.iter("setting"):
                if setting.get("name") == "DefaultConnection":
                    for node in setting:
                        text = (node.text or "").strip()
                        if text:
                            return text
    except Exception:  # noqa: BLE001
        pass
    return ""


# ---------------------------------------------------------------------------
# 覆盖层合并与查询
# ---------------------------------------------------------------------------
def _deep_merge(base: dict[str, Any], patch: dict[str, Any]) -> dict[str, Any]:
    merged = dict(base)
    for key, value in patch.items():
        if key.endswith("PasswordFile") or key.endswith("File"):
            merged[key] = value
        elif isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = _deep_merge(merged[key], value)
        else:
            merged[key] = value
    return merged


def _fallback_profile() -> dict[str, Any]:
    """MUP 配置读不到时的最小可用配置（本机 LocalDB，行为与旧默认一致）。"""
    install_dir = _detect_mup_install_dir()
    return {
        "name": "本地默认",
        "source": "builtin",
        "db": {
            "accessType": "Local",
            "server": "(localdb)\\Meteodyn",
            "database": "MUPLocalDb",
            "port": None,
            "connectionMode": "Windows",
            "login": "",
            "prodDbNames": list(DEFAULT_PROD_DBS),
            "sqlPasswordFile": "",
            "backend": "dotnet",
            "sqlcmd": "",
            "connectionStringFile": "",
            "supported": True,
            "unsupportedReason": "",
        },
        "vault": {"kind": "", "root": "", "uri": "", "host": "", "port": None,
                  "login": "", "sharedFolder": "", "passwordFile": ""},
        "hpc": {"url": "", "login": "", "passwordFile": "", "template": "MTDJobs",
                "version": "HPC_2019", "apiMode": "MICROSOFT", "insecureTls": False,
                "exePath": "", "isLocal": True},
        "mup": {"installDir": install_dir,
                "settings": os.path.join(install_dir, "PROD_MUPSmartClient.ini")
                if install_dir else "",
                "login": _mup_login_default()},
    }


def effective_profiles(store: dict[str, Any] | None = None,
                       config_path: str | Path | None = None) -> list[dict[str, Any]]:
    """MUP 默认配置 + WT 覆盖层 + 自定义配置，按显示顺序返回。"""
    store = store if store is not None else load_store()
    profiles: list[dict[str, Any]] = []
    seen: set[str] = set()

    for base in parse_mup_configurations(config_path):
        patch = store.get("profiles", {}).get(base["name"]) or {}
        merged = _deep_merge(base, patch)
        merged["source"] = "mup"
        profiles.append(merged)
        seen.add(merged["name"])

    for item in store.get("customProfiles", []):
        if not isinstance(item, dict) or not item.get("name"):
            continue
        name = str(item["name"])
        if name in seen:
            continue
        merged = _deep_merge(_fallback_profile(), item)
        merged["name"] = name
        merged["source"] = "custom"
        profiles.append(merged)
        seen.add(name)

    if not profiles:
        profiles.append(_fallback_profile())
    return profiles


def get_profile(name: str, store: dict[str, Any] | None = None,
                config_path: str | Path | None = None) -> dict[str, Any] | None:
    for profile in effective_profiles(store, config_path=config_path):
        if profile["name"] == name:
            return profile
    return None


def active_profile(store: dict[str, Any] | None = None,
                   config_path: str | Path | None = None) -> dict[str, Any]:
    """当前生效配置；未指定则优先 MUP DefaultConnection，其次第一个受支持的。"""
    store = store if store is not None else load_store()
    profiles = effective_profiles(store, config_path=config_path)
    name = store.get("active") or ""
    if name:
        found = next((p for p in profiles if p["name"] == name), None)
        if found:
            return found
    preferred = _default_connection_name()
    if preferred:
        found = next((p for p in profiles if p["name"] == preferred), None)
        if found:
            return found
    supported = [p for p in profiles if p.get("db", {}).get("supported", True)]
    return supported[0] if supported else profiles[0]


def set_active(name: str, store: dict[str, Any] | None = None, *,
               config_path: str | Path | None = None) -> Path:
    store = store if store is not None else load_store()
    if get_profile(name, store, config_path=config_path) is None:
        raise ProfileError("配置不存在：{}".format(name))
    store["active"] = str(name)
    return save_store(store)


# MUP 登录名记忆：它同时是写者的 OwnerId 解析口径，操作员常在同一台机上
# 用不同账号建不同项目。只记登录名（不记口令），下拉列表的来源固定为
# 「store 里的历史账号 + 所有已保存配置的 mup.login」，不做全文搜索/猜账号。
MAX_REMEMBERED_MUP_LOGINS = 20


def known_mup_logins(store: dict[str, Any] | None = None, *,
                     config_path: str | Path | None = None) -> list[str]:
    """按「最近使用 → 保存顺序」返回可选 MUP 登录名（去重，不读口令）。"""
    store = store if store is not None else load_store()
    out: list[str] = []
    seen: set[str] = set()

    def _add(value: Any) -> None:
        text = str(value or "").strip()
        if not text or text.casefold() in seen:
            return
        seen.add(text.casefold())
        out.append(text)

    for item in store.get("mupLogins") or []:
        _add(item)
    try:
        profiles = effective_profiles(store, config_path=config_path)
    except Exception:  # noqa: BLE001 —— 下拉是便利功能，配置解析失败不阻断对话框
        profiles = []
    for profile in profiles:
        _add((profile.get("mup") or {}).get("login"))
    return out


def remember_mup_login(login: str, store: dict[str, Any] | None = None, *,
                       config_path: str | Path | None = None) -> list[str]:
    """把登录名放到记忆列表最前（大小写不敏感去重）并落盘；返回新列表。"""
    text = str(login or "").strip()
    if not text:
        return known_mup_logins(store, config_path=config_path)
    store = store if store is not None else load_store()
    current = known_mup_logins(store, config_path=config_path)
    ordered = [text] + [item for item in current if item.casefold() != text.casefold()]
    store["mupLogins"] = ordered[:MAX_REMEMBERED_MUP_LOGINS]
    save_store(store)
    return list(store["mupLogins"])


def _strip_meta(profile: dict[str, Any]) -> dict[str, Any]:
    """把生效配置变成可保存的覆盖层（去掉派生/元数据字段）。"""
    out = {}
    for section in ("db", "vault", "hpc", "mup"):
        value = profile.get(section)
        if isinstance(value, dict):
            out[section] = {k: v for k, v in value.items()
                            if k not in ("supported", "unsupportedReason", "source")}
    return out


def save_profile(name: str, patch: dict[str, Any], *,
                 store: dict[str, Any] | None = None,
                 config_path: str | Path | None = None) -> Path:
    """保存对某个配置的修改（MUP 配置只存差异；自定义配置存全量）。"""
    store = store if store is not None else load_store()
    base = get_profile(name, store, config_path=config_path)
    if base is None:
        raise ProfileError("配置不存在：{}".format(name))
    if not isinstance(patch, dict):
        raise ProfileError("patch 必须是对象")
    _assert_no_secrets(patch)
    merged = _deep_merge(base, patch)
    if base.get("source") == "custom":
        custom = [p for p in store.get("customProfiles", []) if p.get("name") != name]
        item = _strip_meta(merged)
        item["name"] = name
        custom.append(item)
        store["customProfiles"] = custom
    else:
        saved = _strip_meta(merged)
        store.setdefault("profiles", {})[name] = saved
    return save_store(store)


def clone_profile(source_name: str, new_name: str, patch: dict[str, Any] | None = None, *,
                  store: dict[str, Any] | None = None,
                  config_path: str | Path | None = None) -> Path:
    """基于现有配置另存为自定义配置（典型：把生产库名改成 *_sandbox 副本）。"""
    store = store if store is not None else load_store()
    source = get_profile(source_name, store, config_path=config_path)
    if source is None:
        raise ProfileError("源配置不存在：{}".format(source_name))
    new_name = str(new_name or "").strip()
    if not new_name:
        raise ProfileError("新配置名不能为空")
    if get_profile(new_name, store, config_path=config_path) is not None:
        raise ProfileError("配置名已存在：{}".format(new_name))
    patch = patch or {}
    _assert_no_secrets(patch)
    item = _strip_meta(_deep_merge(source, patch))
    item["name"] = new_name
    store.setdefault("customProfiles", []).append(item)
    return save_store(store)


def delete_profile(name: str, store: dict[str, Any] | None = None, *,
                   config_path: str | Path | None = None) -> Path:
    """删除自定义配置；MUP 配置只能 reset 覆盖层，不能删。"""
    store = store if store is not None else load_store()
    profile = get_profile(name, store, config_path=config_path)
    if profile is None:
        raise ProfileError("配置不存在：{}".format(name))
    if profile.get("source") != "custom":
        raise ProfileError("MUP 自带配置不能删除；可「恢复默认」清除覆盖")
    store["customProfiles"] = [
        p for p in store.get("customProfiles", []) if p.get("name") != name
    ]
    if store.get("active") == name:
        store["active"] = ""
    return save_store(store)


def reset_profile(name: str, store: dict[str, Any] | None = None) -> Path:
    """清掉某个 MUP 配置在 WT 里的覆盖，恢复 MUP 原值。"""
    store = store if store is not None else load_store()
    store.get("profiles", {}).pop(name, None)
    return save_store(store)


def write_password_file(path: str | Path, password: str, *, overwrite: bool = False) -> Path:
    """把口令写进本地文件（首行）；默认不覆盖。路径应放在用户目录，不入仓库。"""
    if not password:
        raise ProfileError("口令不能为空")
    file_path = Path(path)
    file_path.parent.mkdir(parents=True, exist_ok=True)
    if file_path.exists() and not overwrite:
        raise ProfileError("口令文件已存在（如需覆盖请显式确认）：{}".format(file_path))
    fd, tmp_name = tempfile.mkstemp(prefix=file_path.name + ".", suffix=".tmp",
                                    dir=str(file_path.parent))
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(password)
            handle.write("\n")
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        os.replace(tmp, file_path)
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise
    return file_path


# ---------------------------------------------------------------------------
# 应用配置（唯一 env 写入口）
# ---------------------------------------------------------------------------
def _set(env: dict[str, str], key: str, value: Any) -> None:
    text = "" if value is None else str(value).strip()
    if text:
        env[key] = text
    else:
        env.pop(key, None)


def _require_pair(env: dict[str, str], user: str, password_file: str, label: str) -> None:
    if bool(user) != bool(password_file):
        raise ProfileError("{}：用户与口令文件必须成对设置".format(label))


def apply_profile(profile: str | dict[str, Any] | None = None, env: dict[str, str] | None = None,
                  *, store: dict[str, Any] | None = None) -> dict[str, Any]:
    """把配置写进环境变量（调用期生效，现有模块无需改动）。

    返回 ``{"name", "db", "vault", "hpc", "mup", "warning"}``（只含非敏感展示值）。
    配置不受支持（如 MySQL）时直接抛 ProfileError，且不改任何环境变量。
    """
    if isinstance(profile, str):
        found = get_profile(profile, store)
        if found is None:
            raise ProfileError("配置不存在：{}".format(profile))
        profile = found
    elif profile is None:
        profile = active_profile(store)
    if not isinstance(profile, dict):
        raise ProfileError("profile 必须是名称或配置对象")

    db = profile.get("db") or {}
    if not db.get("supported", True):
        raise ProfileError("配置 {} 不可用：{}".format(
            profile.get("name"), db.get("unsupportedReason") or "不支持的数据库类型"))
    env = os.environ if env is None else env

    server = str(db.get("server") or "").strip()
    database = str(db.get("database") or "").strip()
    if not server or not database:
        raise ProfileError("配置 {} 缺少数据库服务器或库名".format(profile.get("name")))

    # 所有可能失败的输入先校验完，再动环境变量：避免半应用状态。
    conn_file = str(db.get("connectionStringFile") or "").strip()
    conn_text = ""
    if conn_file:
        try:
            conn_text = Path(conn_file).read_text(encoding="utf-8-sig").splitlines()[0].strip()
        except (OSError, IndexError) as exc:
            raise ProfileError("连接串文件不可读：{}（{}）".format(conn_file, exc)) from exc
        if not conn_text:
            raise ProfileError("连接串文件首行为空：{}".format(conn_file))
    auth_user = str(db.get("login") or "").strip() if str(
        db.get("connectionMode") or "").lower() == "userpassword" else ""
    sql_password_file = str(db.get("sqlPasswordFile") or "").strip()
    _require_pair(env, auth_user, sql_password_file, "SQL 认证")

    _set(env, "MUP_LOCALDB_SERVER", server)
    _set(env, "MUP_LOCALDB_NAME", database)

    prod_names = [str(n).strip() for n in (db.get("prodDbNames") or []) if str(n).strip()]
    if not prod_names:
        prod_names = list(DEFAULT_PROD_DBS)
    _set(env, "MUP_PROD_DBS", ";".join(prod_names))

    if auth_user and sql_password_file:
        _set(env, "MUP_SQL_USER", auth_user)
        _set(env, "MUP_SQL_PASSWORD_FILE", sql_password_file)
    else:
        # Windows 集成认证：清掉上一份配置可能留下的账号/口令文件
        env.pop("MUP_SQL_USER", None)
        env.pop("MUP_SQL_PASSWORD_FILE", None)

    _set(env, "MUP_SQL_BACKEND", db.get("backend") or "dotnet")
    _set(env, "MUP_SQLCMD", db.get("sqlcmd") or "")

    # 显式连接串只从文件读，且只放环境变量（不进 argv/日志）；换配置时清掉旧值。
    if conn_text:
        env["MUP_SEND_CONN"] = conn_text
        env.pop("MUP_SB_CONN", None)
    else:
        env.pop("MUP_SEND_CONN", None)
        env.pop("MUP_SB_CONN", None)

    vault = profile.get("vault") or {}
    kind = str(vault.get("kind") or "").strip().lower()
    root = str(vault.get("root") or "").strip()
    uri = str(vault.get("uri") or "").strip()
    if kind in ("local", "shared") and root:
        # 只切 Vault 根；数据根（user.config / DATA / 粗糙度资产）保持不动。
        _set(env, "MUP_VAULT_ROOT", root)
    else:
        env.pop("MUP_VAULT_ROOT", None)
    if uri:
        _set(env, "MUP_SEND_VAULT_URI", uri)
        _set(env, "MUP_VAULT_URI", uri)
    else:
        env.pop("MUP_SEND_VAULT_URI", None)
        env.pop("MUP_VAULT_URI", None)
    _set(env, "MUP_SEND_VAULT_PASSWORD_FILE", vault.get("passwordFile") or "")
    # vault 类型声明：写者据此拒绝把内网 local_* 空壳当写目标（mup_vault_write P0-4）。
    if kind:
        _set(env, "MUP_VAULT_KIND", kind)
    else:
        env.pop("MUP_VAULT_KIND", None)
    # FTP 写后端的口令变量归 mup_ftp_vault 所有（内联 / _FILE 两种）；配置里的
    # passwordFile 桥接成 _FILE，切走 FTP 时清掉文件指向与内联口令（不残留旧口令）。
    ftp_pw_file = str(vault.get("passwordFile") or "").strip()
    if kind == "ftp" and ftp_pw_file:
        _set(env, "MUP_FTP_PW_FILE", ftp_pw_file)
        env.pop("MUP_FTP_PW", None)
    else:
        env.pop("MUP_FTP_PW_FILE", None)
        env.pop("MUP_FTP_PW", None)

    hpc = profile.get("hpc") or {}
    _set(env, "MUP_SEND_HPC_URL", hpc.get("url") or "")
    _set(env, "MUP_SEND_HPC_LOGIN", hpc.get("login") or "")
    _set(env, "MUP_SEND_HPC_TEMPLATE", hpc.get("template") or "MTDJobs")
    _set(env, "MUP_SEND_HPC_VERSION", hpc.get("version") or "HPC_2019")
    _set(env, "MUP_SEND_HPC_API_MODE", hpc.get("apiMode") or "MICROSOFT")
    hpc_pw_file = str(hpc.get("passwordFile") or "").strip()
    if hpc_pw_file:
        _set(env, "MUP_HPC_PW_FILE", hpc_pw_file)
        env.pop("MUP_HPC_PW", None)
    else:
        env.pop("MUP_HPC_PW_FILE", None)
        env.pop("MUP_HPC_PW", None)
    if hpc.get("insecureTls"):
        env["MUP_SEND_INSECURE_TLS"] = "1"
    else:
        env.pop("MUP_SEND_INSECURE_TLS", None)

    mup = profile.get("mup") or {}
    install_dir = str(mup.get("installDir") or "").strip()
    _set(env, "MUP_SEND_MUP_DIR", install_dir)
    _set(env, "MUP_INSTALL_DIR", install_dir)
    _set(env, "MUP_SEND_SETTINGS", mup.get("settings") or "")
    _set(env, "MUP_SEND_LOGIN", mup.get("login") or "")
    if install_dir:
        try:
            import mup_assets
            mup_assets.configure_mup_install_dir(install_dir)
        except Exception:  # noqa: BLE001 —— 安装目录提示失败不回滚环境变量
            pass

    warning = ""
    db_name = database.lower()
    if db_name not in {n.lower() for n in prod_names} and not db_name.endswith(
            ("_verify", "_test", "_sandbox")):
        warning = ("目标库 {} 不在生产名单、也不以 _verify/_test/_sandbox 结尾；"
                   "数据层写者会按自身白名单拒绝写入".format(database))
    if profile.get("vault", {}).get("kind") == "ftp":
        warning = (warning + "；" if warning else "") + \
            ("Vault 为远端 FTP：地形/粗糙度/气象文件会直接上传并做 SIZE 校核；"
             "本机离线导出仍需可访问的本地/UNC 根")

    return {
        "name": profile.get("name") or "",
        "db": {"server": server, "database": database,
               "auth": "userpassword" if auth_user else "windows"},
        "vault": {"kind": kind, "root": root, "uri": uri},
        "hpc": {"url": hpc.get("url") or "", "login": hpc.get("login") or ""},
        "mup": {"installDir": install_dir},
        "warning": warning,
    }


def apply_startup_profile(env: dict[str, str] | None = None) -> dict[str, Any]:
    """GUI 启动时加载活动配置的唯一实现（Launcher / 发送控制台共用）。

    · 跟随 MUP 的 DefaultConnection / WT 已保存的活动配置；
    · 活动配置是 MySQL 等不支持的访问方式时，退回第一个受支持的配置并给出 note；
    · 任何失败返回 ``{"error": ...}``，**不抛异常、不改半套环境**，调用方继续启动；
    · ``WT_SKIP_MUP_PROFILE=1`` 时完全不动环境（调试/手工指定库时用）。
    """
    if str(os.environ.get("WT_SKIP_MUP_PROFILE", "")).strip().lower() in (
            "1", "true", "yes", "on", "是"):
        return {"skipped": True}
    try:
        active = active_profile()
        note = ""
        if not (active.get("db") or {}).get("supported", True):
            supported = [p for p in effective_profiles()
                         if (p.get("db") or {}).get("supported", True)]
            if not supported:
                return {"error": "MUP 里没有本工具链支持的 SQL Server/LocalDB 配置"}
            note = "活动配置「{}」是 {}，已改用「{}」".format(
                active.get("name") or "?",
                (active.get("db") or {}).get("accessType") or "非 SQL Server",
                supported[0].get("name") or "?")
            active = supported[0]
        info = apply_profile(active, env)
        info["note"] = note
        return info
    except Exception as exc:  # noqa: BLE001 —— 启动面绝不因配置失败而崩
        return {"error": str(exc)}


@contextmanager
def temporary_env(profile: str | dict[str, Any] | None = None):
    """临时应用配置（测试/CLI 单次连接）；退出时完整恢复原环境。

    注意：GUI 多线程下不要用它来并行跑不同配置——环境变量是进程级的。
    """
    saved = dict(os.environ)
    try:
        apply_profile(profile)
        yield
    finally:
        os.environ.clear()
        os.environ.update(saved)


def is_prod_database(profile: dict[str, Any], database: str | None = None) -> bool:
    """按该配置声明的生产名单判断目标库；与 mup_sql.is_prod_db 同一归一化口径。"""
    name = str(database if database is not None else
               (profile.get("db") or {}).get("database") or "").strip().lower()
    if not name:
        return False
    names = {str(n).strip().lower()
             for n in (profile.get("db") or {}).get("prodDbNames") or DEFAULT_PROD_DBS}
    return name in names


# ---------------------------------------------------------------------------
# 展示 / 诊断
# ---------------------------------------------------------------------------
def redacted_profile(profile: dict[str, Any]) -> dict[str, Any]:
    """给 UI/日志用的副本：只保留展示字段，口令文件路径保留（不是口令本体）。"""
    return {
        "name": profile.get("name") or "",
        "source": profile.get("source") or "",
        "db": {
            "accessType": (profile.get("db") or {}).get("accessType") or "",
            "server": (profile.get("db") or {}).get("server") or "",
            "database": (profile.get("db") or {}).get("database") or "",
            "connectionMode": (profile.get("db") or {}).get("connectionMode") or "",
            "login": (profile.get("db") or {}).get("login") or "",
            "supported": bool((profile.get("db") or {}).get("supported", True)),
            "unsupportedReason": (profile.get("db") or {}).get("unsupportedReason") or "",
            "prodDbNames": list((profile.get("db") or {}).get("prodDbNames") or []),
            "sqlPasswordFile": (profile.get("db") or {}).get("sqlPasswordFile") or "",
        },
        "vault": {
            "kind": (profile.get("vault") or {}).get("kind") or "",
            "root": (profile.get("vault") or {}).get("root") or "",
            "uri": (profile.get("vault") or {}).get("uri") or "",
            "passwordFile": (profile.get("vault") or {}).get("passwordFile") or "",
        },
        "hpc": {
            "url": (profile.get("hpc") or {}).get("url") or "",
            "login": (profile.get("hpc") or {}).get("login") or "",
            "template": (profile.get("hpc") or {}).get("template") or "",
            "version": (profile.get("hpc") or {}).get("version") or "",
            "passwordFile": (profile.get("hpc") or {}).get("passwordFile") or "",
            "isLocal": bool((profile.get("hpc") or {}).get("isLocal", False)),
        },
        "mup": {
            "installDir": (profile.get("mup") or {}).get("installDir") or "",
            "settings": (profile.get("mup") or {}).get("settings") or "",
            "login": (profile.get("mup") or {}).get("login") or "",
        },
    }


def _check_vault(vault: dict[str, Any]) -> dict[str, Any]:
    kind = str(vault.get("kind") or "").lower()
    root = str(vault.get("root") or "")
    if kind in ("local", "shared"):
        if not root:
            return {"name": "vault", "ok": False, "detail": "未解析到本地/共享 Vault 根"}
        exists = os.path.isdir(root)
        detail = root if exists else "目录不存在：{}".format(root)
        if exists:
            synthesis = os.path.join(root, "SYNTHESIS_FILES")
            detail += "（SYNTHESIS_FILES {}）".format(
                "存在" if os.path.isdir(synthesis) else "缺失")
        return {"name": "vault", "ok": exists, "detail": detail}
    if kind == "ftp":
        uri = str(vault.get("uri") or "")
        parsed = urlparse(uri)
        if not parsed.hostname:
            return {"name": "vault", "ok": False, "detail": "FTP 地址无法解析：{}".format(uri)}
        if parsed.username and not str(vault.get("passwordFile") or "").strip():
            # 口令只从 MUP_FTP_PW / MUP_FTP_PW_FILE 取；缺文件时写通道必然认证失败。
            return {"name": "vault", "ok": False,
                    "detail": "FTP 地址带登录名但未配置口令文件（写通道无法认证）"}
        try:
            with socket.create_connection((parsed.hostname, parsed.port or 21), timeout=3.0):
                pass
            return {"name": "vault", "ok": True,
                    "detail": "FTP 端口可达：{}:{}（未做登录测试）".format(
                        parsed.hostname, parsed.port or 21)}
        except OSError as exc:
            return {"name": "vault", "ok": False,
                    "detail": "FTP 不可达：{}:{}（{}）".format(
                        parsed.hostname, parsed.port or 21, exc)}
    return {"name": "vault", "ok": False, "detail": "未配置 Vault"}


def test_connection(profile: str | dict[str, Any] | None = None) -> dict[str, Any]:
    """只读自检：目标库 SELECT DB_NAME()、Vault 可达性、MUP 安装目录。

    返回 ``{"ok", "profile", "checks":[{name, ok, detail}]}``；不会写库、不建表。
    """
    if isinstance(profile, str) or profile is None:
        profile = get_profile(profile, None) if isinstance(profile, str) else active_profile()
    if not isinstance(profile, dict):
        raise ProfileError("profile 必须是名称或配置对象")
    name = str(profile.get("name") or "")
    checks: list[dict[str, Any]] = []
    db = profile.get("db") or {}
    if not db.get("supported", True):
        checks.append({"name": "db", "ok": False,
                       "detail": db.get("unsupportedReason") or "不支持的数据库类型"})
    else:
        database = str(db.get("database") or "").strip() or "master"
        try:
            import mup_sql
            with temporary_env(profile):
                ok, out, err = mup_sql.run_sql(database, "SELECT DB_NAME() AS db;",
                                               timeout=20, read_only=True)
            detail = out.replace("\n", " ") if ok else (err or "查询失败")[:300]
            checks.append({"name": "db", "ok": bool(ok), "detail": detail})
        except Exception as exc:  # noqa: BLE001 —— 自检失败要给人看原因，不吞
            checks.append({"name": "db", "ok": False, "detail": str(exc)[:300]})

    checks.append(_check_vault(profile.get("vault") or {}))

    mup = profile.get("mup") or {}
    install_dir = str(mup.get("installDir") or "")
    settings = str(mup.get("settings") or "")
    if install_dir and os.path.isdir(install_dir):
        checks.append({"name": "mup", "ok": bool(settings and os.path.isfile(settings)),
                       "detail": install_dir + ("" if settings and os.path.isfile(settings)
                                                else "（缺 PROD_MUPSmartClient.ini）")})
    else:
        checks.append({"name": "mup", "ok": False,
                       "detail": "未找到 MUP 安装目录（可手工指定）"})

    hpc = profile.get("hpc") or {}
    url = str(hpc.get("url") or "")
    if url:
        parsed = urlparse(url)
        checks.append({"name": "hpc", "ok": bool(parsed.scheme and parsed.hostname),
                       "detail": "{}（未发作业测试）".format(url)})
    elif hpc.get("isLocal"):
        checks.append({"name": "hpc", "ok": True,
                       "detail": "本地计算（该配置未设置集群地址）"})
    else:
        checks.append({"name": "hpc", "ok": False, "detail": "未配置 HPC 地址"})

    return {"ok": all(c["ok"] for c in checks), "profile": name, "checks": checks}


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="MUP 连接配置中心：列出/应用/编辑 WT 的 MUP 连接配置。")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("list", help="列出全部配置（来自 MUP + WT 自定义）")
    show = sub.add_parser("show", help="显示一个配置（已脱敏）")
    show.add_argument("name", nargs="?")
    use = sub.add_parser("use", help="设为当前配置（只改 WT 覆盖层，不写 MUP）")
    use.add_argument("name")
    test = sub.add_parser("test", help="只读自检数据库/Vault/MUP/HPC")
    test.add_argument("name", nargs="?")
    clone = sub.add_parser("clone", help="基于现有配置另存为自定义配置")
    clone.add_argument("source")
    clone.add_argument("new_name")
    clone.add_argument("--database", help="新配置的数据库名（如 MUPDB_sandbox）")
    clone.add_argument("--server", help="新配置的数据库服务器")
    reset = sub.add_parser("reset", help="清除某个 MUP 配置的 WT 覆盖")
    reset.add_argument("name")
    delete = sub.add_parser("delete", help="删除自定义配置")
    delete.add_argument("name")
    return parser


def _print_profile(profile: dict[str, Any]) -> None:
    view = redacted_profile(profile)
    print("配置：{}（{}）".format(view["name"], view["source"]))
    print("  数据库：{} / {}  [{}]".format(
        view["db"]["server"] or "-", view["db"]["database"] or "-",
        view["db"]["accessType"] or "-"))
    if not view["db"]["supported"]:
        print("  ! " + view["db"]["unsupportedReason"])
    print("  Vault：{} {}".format(view["vault"]["kind"] or "-",
                                  view["vault"]["root"] or view["vault"]["uri"] or "-"))
    print("  HPC：{} {}".format(view["hpc"]["url"] or "-", view["hpc"]["login"] or "-"))
    print("  MUP：{}".format(view["mup"]["installDir"] or "-"))


def main(argv: Iterable[str] | None = None) -> int:
    args = _build_parser().parse_args(list(argv) if argv is not None else None)
    try:
        if args.command == "list":
            store = load_store()
            active = active_profile(store)["name"]
            for profile in effective_profiles(store):
                mark = "*" if profile["name"] == active else " "
                print("{} {:<32s} {} / {}{}".format(
                    mark, profile["name"],
                    (profile.get("db") or {}).get("server") or "-",
                    (profile.get("db") or {}).get("database") or "-",
                    "" if (profile.get("db") or {}).get("supported", True) else "  [不支持]"))
            return 0
        if args.command == "show":
            profile = get_profile(args.name) if args.name else active_profile()
            if profile is None:
                print("[FAIL] 配置不存在：{}".format(args.name), file=sys.stderr)
                return 2
            _print_profile(profile)
            return 0
        if args.command == "use":
            path = set_active(args.name)
            applied = apply_profile(args.name)
            print("已切换到：{}（{}）".format(applied["name"], path))
            if applied.get("warning"):
                print("[WARN] " + applied["warning"], file=sys.stderr)
            return 0
        if args.command == "test":
            result = test_connection(args.name)
            for check in result["checks"]:
                print("[{}] {}：{}".format(
                    "OK" if check["ok"] else "NG", check["name"], check["detail"]))
            print("结论：{}".format("通过" if result["ok"] else "未通过"))
            return 0 if result["ok"] else 2
        if args.command == "clone":
            patch = {}
            if args.database:
                patch.setdefault("db", {})["database"] = args.database
            if args.server:
                patch.setdefault("db", {})["server"] = args.server
            path = clone_profile(args.source, args.new_name, patch)
            print("已创建自定义配置：{}（{}）".format(args.new_name, path))
            return 0
        if args.command == "reset":
            path = reset_profile(args.name)
            print("已清除覆盖：{}（{}）".format(args.name, path))
            return 0
        if args.command == "delete":
            path = delete_profile(args.name)
            print("已删除自定义配置：{}（{}）".format(args.name, path))
            return 0
    except ProfileError as exc:
        print("[FAIL] {}".format(exc), file=sys.stderr)
        return 2
    print("[FAIL] 未知命令", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
