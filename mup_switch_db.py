# encoding: utf-8
"""MUP 切库工具：把 `user.config` 的 `<Database>` 切到目标库并（可选）重启登录。

为什么单独成工具：GUI 抽查、内网测试、给员工开独立库时都要「登录不同账号 → MUP
指向对应库」。手工改 XML 有三个坑：MUP 运行中改会被退出时回写覆盖；改错标签会
让客户端起不来；没有备份就无法回退。本工具把这几步固化成一条可重复的流程：

    读当前库 → 校验目标名 → 检查目标库存在 → 关闭 MUP → 备份 user.config →
    原子替换 → 回读校验 → 重启 → 登录（密码只从 MUP_PASSWORD 读）

用法：
    set MUP_PASSWORD=...
    python mup_switch_db.py --show                     # 只看当前库与配置路径
    python mup_switch_db.py --list-configurations      # 列出全部命名连接（名称/库）
    python mup_switch_db.py --configuration "MUPDB 副本" --show
    python mup_switch_db.py MUPLocalDb --dry-run       # 只打印计划，不关 MUP、不写盘
    python mup_switch_db.py MUPLocalDb                 # 备份 -> 关 MUP -> 切 -> 重启登录
    python mup_switch_db.py MUPLocalDb --no-restart    # 只切库，不启动 MUP
    python mup_switch_db.py MUPLocalDb --configuration "MUPDB 副本" \
        --vault-ftp 10.102.96.50 --vault-login ftpuser \
        --vault-shared-folder /vault        # 同时把该连接的 FTP vault 指到 .50（不改口令）
    python mup_switch_db.py --restore-latest           # 从最近一次备份还原
    python mup_switch_db.py --restore <bak> --no-login # 指定备份还原，只重启不登录

安全：
  · 默认先备份（`user.config.bak_<时间戳>`），再原子替换；`--no-backup` 需显式给出；
  · 目标是生产库也不会被本工具拒绝——切库本身是合法操作；但请确认 `--db` 语义后
    再让写工具（--apply）指向它；
  · 只在 MUP 进程全部退出后写配置，避免退出回写覆盖；
  · 密码不落盘、不进 argv、不打印。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Optional

import mup_paths

CONFIG_NAME = "user.config"
BACKUP_PREFIX = "user.config.bak_"
# 还原前给「当前值」留的安全备份。刻意不叫 .bak_：`--restore-latest` 只挑 .bak_*，
# 否则连跑两次会先还原成旧值、再被自己刚写的安全备份还原回切换后的值（来回翻）。
PRE_RESTORE_PREFIX = "user.config.pre_restore_"
_DB_TAG = re.compile(rb"<Database>[^<]*</Database>")
_OPEN = b"<Database>"
_CLOSE = b"</Database>"
# 1.10.1 起的 user.config 是「多命名连接」形态：MUPConfigurationStore/Configurations
# 下每个 MUPConfiguration 都有自己的 <Database> 与 <MUPConfigurationFtpSettings>
# （本机实测 10 个连接、10 个 Database 标签）。旧实现要求恰 1 个标签，在这种文件上
# 直接 fail-closed；现在按「当前选中连接（LOCALAPPDATA 的 DefaultConnection）」定位，
# 也允许 --configuration 显式指定。
_CONFIG_BLOCK = re.compile(rb"<MUPConfiguration>.*?</MUPConfiguration>", re.S)
_CONFIG_NAME = re.compile(rb"<Name>([^<]*)</Name>")
_FTP_BLOCK = re.compile(
    rb"<MUPConfigurationFtpSettings>.*?</MUPConfigurationFtpSettings>", re.S)
_VAULT_FIELDS = ("IsLocal", "Host", "Port", "Login", "SharedFolder")


class SwitchError(RuntimeError):
    """切库流程中的可预期失败（配置形状、进程、登录）。"""


def default_config_path() -> Path:
    """MUP 用户数据根下的 user.config（解析器唯一 owner 是 mup_paths）。"""
    return Path(mup_paths.data_root()) / CONFIG_NAME


def default_configuration_name() -> str:
    """MUP 客户端当前选中的连接名（LOCALAPPDATA user.config 的 DefaultConnection）。

    只作默认值；读不到返回空串（多连接文件这时必须显式 --configuration）。
    """
    try:
        import mup_profiles
        return str(mup_profiles._default_connection_name() or "").strip()
    except Exception:  # noqa: BLE001 —— 当前连接名只是默认值
        return ""


def _decode_name(value: bytes) -> str:
    try:
        return value.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise SwitchError("MUP 连接名不是 UTF-8 文本: {}".format(exc)) from exc


def _config_blocks(raw: bytes) -> list[dict]:
    blocks = []
    for match in _CONFIG_BLOCK.finditer(raw):
        name_match = _CONFIG_NAME.search(match.group(0))
        blocks.append({
            "name": _decode_name(name_match.group(1)) if name_match else "",
            "start": match.start(), "end": match.end(),
            "bytes": match.group(0),
        })
    return blocks


def resolve_configuration(raw: bytes, configuration: Optional[str] = None) -> Optional[dict]:
    """定位要编辑的 MUPConfiguration 块。

    返回 None = 旧式「整个文件恰一个 <Database>」配置（保持原行为）；
    否则返回 {name,start,end,bytes,blocks}。多连接文件里：
      · 显式 --configuration 优先（先精确、再大小写不敏感匹配）；
      · 否则用当前选中连接名（DefaultConnection）；
      · 两者都定位不到唯一块 → fail-closed（不猜、不改别的连接）。
    """
    blocks = _config_blocks(raw)
    if not blocks:
        return None
    if len(blocks) == 1:
        only = blocks[0]
        wanted = str(configuration or "").strip()
        if wanted and wanted.lower() != only["name"].strip().lower():
            raise SwitchError(
                "user.config 里只有一个 MUP 连接 {!r}，与指定的 {!r} 不一致".format(
                    only["name"] or "（无名）", wanted))
        return {**only, "blocks": blocks}
    names = [b["name"] or "（无名）" for b in blocks]
    requested = str(configuration or "").strip() or default_configuration_name()
    if not requested:
        raise SwitchError(
            "user.config 有 {} 个 MUP 连接，且读不到当前选中的连接名；"
            "请用 --configuration 指定其一：{}".format(len(blocks), "、".join(names)))
    exact = [b for b in blocks if b["name"] == requested]
    if len(exact) == 1:
        return {**exact[0], "blocks": blocks}
    loose = [b for b in blocks if b["name"].strip().lower() == requested.lower()]
    if len(loose) == 1:
        return {**loose[0], "blocks": blocks}
    raise SwitchError(
        "连接名 {!r} 在 user.config 里匹配到 {} 个 MUPConfiguration（可选：{}）".format(
            requested, max(len(exact), len(loose)), "、".join(names)))


def _block_scope(raw: bytes, configuration=None) -> tuple[Optional[dict], bytes]:
    resolved = resolve_configuration(raw, configuration)
    return resolved, (resolved["bytes"] if resolved else raw)


def read_database(config: Path, configuration: Optional[str] = None) -> str:
    """读取目标连接的 `<Database>` 值；形状不对就 fail-closed。"""
    try:
        raw = Path(config).read_bytes()
    except OSError as exc:
        raise SwitchError("读不到 user.config: {} ({})".format(config, exc)) from exc
    resolved, scope = _block_scope(raw, configuration)
    matches = _DB_TAG.findall(scope)
    if len(matches) != 1:
        where = "连接 {!r}".format(resolved["name"]) if resolved else "整个文件"
        raise SwitchError(
            "{} 里 <Database> 标签数量为 {}（期望恰 1 个）：{}".format(
                where, len(matches), config))
    value = matches[0][len(_OPEN):-len(_CLOSE)]
    try:
        return value.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise SwitchError("当前数据库名不是 UTF-8 文本: {}".format(exc)) from exc


def validate_database_name(name: str) -> str:
    """目标库名校验：XML 安全、非空、无首尾空白。"""
    if not isinstance(name, str) or not name:
        raise SwitchError("目标库名不能为空")
    if name != name.strip():
        raise SwitchError("目标库名不能有首尾空白: {!r}".format(name))
    bad = [ch for ch in ("<", ">", "&") if ch in name]
    if bad:
        raise SwitchError("目标库名含 XML 特殊字符 {}，会破坏 user.config: {!r}".format(bad, name))
    try:
        name.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise SwitchError("目标库名无法编码为 UTF-8: {}".format(exc)) from exc
    return name


def _validate_xml_value(field: str, value: str) -> str:
    text = str(value)
    if text != text.strip():
        raise SwitchError("{} 不能有首尾空白: {!r}".format(field, text))
    bad = [ch for ch in ("<", ">", "&") if ch in text]
    if bad:
        raise SwitchError("{} 含 XML 特殊字符 {}: {!r}".format(field, bad, text))
    return text


def replace_database_bytes(raw: bytes, target: str,
                           configuration: Optional[str] = None) -> bytes:
    """把目标连接的 `<Database>` 换成 target；标签数不是 1 就拒绝。"""
    validate_database_name(target)
    resolved, scope = _block_scope(raw, configuration)
    matches = _DB_TAG.findall(scope)
    if len(matches) != 1:
        where = "连接 {!r}".format(resolved["name"]) if resolved else "整个文件"
        raise SwitchError(
            "{} 里 <Database> 标签数量为 {}（期望恰 1 个），拒绝改写".format(
                where, len(matches)))
    replacement = _OPEN + target.encode("utf-8") + _CLOSE
    new, count = _DB_TAG.subn(replacement, scope, count=1)
    if count != 1:
        raise SwitchError("<Database> 替换失败（匹配 {} 次）".format(count))
    if resolved is None:
        return new
    return raw[:resolved["start"]] + new + raw[resolved["end"]:]


# --- 连接里的 vault（FTP）设置 ---------------------------------------------
# 2026-11-26 用户要求：内网副本库与主库共用 .50 生产 vault。切库工具因此还要能把
# **目标连接**的 MUPConfigurationFtpSettings 指到同一 FTP：只改地址/端口/登录/
# 共享目录与 IsLocal，**不碰 Password/ApiUrl 等既有字段**（口令可能已加密存储，
# 且重写它超出本工具授权）。

def parse_vault_settings(raw: bytes, configuration: Optional[str] = None) -> dict:
    """读取目标连接的 vault 设置摘要（**不含口令**）。"""
    _resolved, scope = _block_scope(raw, configuration)
    match = _FTP_BLOCK.search(scope)
    if not match:
        return {}
    block = match.group(0)
    out: dict = {}
    for field in _VAULT_FIELDS:
        tag = re.compile(b"<" + field.encode() + rb">([^<]*)</" + field.encode() + b">")
        m = tag.search(block)
        if m:
            out[field] = _decode_name(m.group(1)).strip()
    return out


def _set_or_insert(block: bytes, tag: str, value: str) -> bytes:
    tag_b = tag.encode()
    pattern = re.compile(b"<" + tag_b + rb">[^<]*</" + tag_b + b">")
    replacement = b"<" + tag_b + b">" + value.encode("utf-8") + b"</" + tag_b + b">"
    if pattern.search(block):
        return pattern.sub(lambda _m: replacement, block, count=1)
    close = b"</MUPConfigurationFtpSettings>"
    idx = block.rfind(close)
    if idx < 0:
        raise SwitchError("MUPConfigurationFtpSettings 块缺少结束标签，拒绝改写")
    eol = b"\r\n" if b"\r\n" in block else b"\n"
    line = b"      <" + tag_b + b">" + value.encode("utf-8") + b"</" + tag_b + b">" + eol
    return block[:idx] + line + block[idx:]


def rewrite_vault_bytes(raw: bytes, vault_spec: dict,
                        configuration: Optional[str] = None) -> bytes:
    """把目标连接的 FTP 设置指到 vault_spec；未给的字段保持原值。"""
    resolved, scope = _block_scope(raw, configuration)
    match = _FTP_BLOCK.search(scope)
    if not match:
        raise SwitchError("目标连接没有 MUPConfigurationFtpSettings 块，无法设置 vault")
    block = match.group(0)
    block = _set_or_insert(block, "IsLocal", "false")
    if vault_spec.get("host") is not None:
        _validate_xml_value("FTP Host", vault_spec["host"])
        block = _set_or_insert(block, "Host", str(vault_spec["host"]))
    if vault_spec.get("port") is not None:
        port = int(vault_spec["port"])
        if port <= 0 or port > 65535:
            raise SwitchError("FTP 端口越界: {}".format(port))
        block = _set_or_insert(block, "Port", str(port))
    if vault_spec.get("login") is not None:
        _validate_xml_value("FTP Login", vault_spec["login"])
        block = _set_or_insert(block, "Login", str(vault_spec["login"]))
    if vault_spec.get("shared_folder") is not None:
        _validate_xml_value("FTP SharedFolder", vault_spec["shared_folder"])
        block = _set_or_insert(block, "SharedFolder", str(vault_spec["shared_folder"]))
    new_scope = scope[:match.start()] + block + scope[match.end():]
    if resolved is None:
        return new_scope
    return raw[:resolved["start"]] + new_scope + raw[resolved["end"]:]


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _backup(config: Path, prefix: str = BACKUP_PREFIX) -> Path:
    stamp = time.strftime("%Y%m%d_%H%M%S")
    backup = config.with_name(prefix + stamp)
    suffix = 1
    while backup.exists():
        backup = config.with_name("{}{}_{}".format(prefix, stamp, suffix))
        suffix += 1
    shutil.copy2(config, backup)
    if _sha256(backup) != _sha256(config):
        raise SwitchError("备份校验失败（备份与源文件哈希不一致）: {}".format(backup))
    return backup


def _atomic_replace(config: Path, data: bytes) -> None:
    """同目录临时文件 + fsync + os.replace；保留原文件权限。"""
    fd, tmp_name = tempfile.mkstemp(prefix=config.name + ".", suffix=".tmp", dir=str(config.parent))
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        try:
            shutil.copymode(config, tmp)
        except OSError:
            pass
        os.replace(tmp, config)
    except Exception:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


def _vault_targets(vault: Optional[dict]) -> dict:
    """vault spec → 要写进 FTP 块的字段值（None = 保持原值不改）。"""
    if not vault:
        return {}
    return {
        "IsLocal": "false",
        "Host": vault.get("host"),
        "Port": str(vault["port"]) if vault.get("port") is not None else None,
        "Login": vault.get("login"),
        "SharedFolder": vault.get("shared_folder"),
    }


def _same_vault_value(field: str, before: str, value: str) -> bool:
    """vault 现值与目标值是否等价；布尔字段大小写不敏感（MUP 可能写 False）。"""
    if field == "IsLocal":
        return str(before or "").strip().lower() == str(value).strip().lower()
    return str(before or "") == str(value)


def _vault_changes(before: dict, vault: Optional[dict]) -> list[str]:
    """按 spec 比较现值，返回真正会变的字段名（顺序稳定）。"""
    return [field for field, value in _vault_targets(vault).items()
            if value is not None and not _same_vault_value(field, before.get(field), value)]


def write_database(config: Path, target: str, *, configuration: Optional[str] = None,
                   vault: Optional[dict] = None, backup: bool = True,
                   dry_run: bool = False, backup_prefix: str = BACKUP_PREFIX) -> dict:
    """把目标连接的 Database（可选 vault）改为指定值。

    vault={"host","port","login","shared_folder"}；未给的字段保持原值。
    返回 {changed, before, after, backup, dry_run, configuration,
          vault_before, vault_after, vault_changes}。
    """
    config = Path(config)
    validate_database_name(target)
    raw = config.read_bytes()
    resolved = resolve_configuration(raw, configuration)
    current = read_database(config, configuration)
    vault_before = parse_vault_settings(raw, configuration)
    vault_changes = _vault_changes(vault_before, vault)
    vault_after = dict(vault_before)
    targets = _vault_targets(vault)
    if vault:
        if not _FTP_BLOCK.search(resolved["bytes"] if resolved else raw):
            raise SwitchError("目标连接没有 MUPConfigurationFtpSettings 块，无法设置 vault")
        for field in vault_changes:
            vault_after[field] = targets[field]
    changed = current != target or bool(vault_changes)
    if not changed:
        return {"changed": False, "before": current, "after": current,
                "backup": "", "dry_run": dry_run,
                "configuration": resolved["name"] if resolved else "",
                "vault_before": vault_before, "vault_after": vault_after,
                "vault_changes": vault_changes}
    if dry_run:
        return {"changed": True, "before": current, "after": target,
                "backup": "", "dry_run": True,
                "configuration": resolved["name"] if resolved else "",
                "vault_before": vault_before, "vault_after": vault_after,
                "vault_changes": vault_changes}
    backup_path = _backup(config, backup_prefix) if backup else None
    new_raw = replace_database_bytes(raw, target, configuration)
    # 只有真有字段要变才重写 FTP 块：避免把已等价的 IsLocal=False 之类的
    # 写法顺手改成小写（字节无谓变化也会让 MUP 认为配置被外部改动）。
    if vault_changes:
        new_raw = rewrite_vault_bytes(new_raw, vault, configuration)
    _atomic_replace(config, new_raw)
    written = read_database(config, configuration)
    if written != target:
        raise SwitchError("写入后回读不一致：期望 {!r}，实际 {!r}".format(target, written))
    if vault_changes:
        written_vault = parse_vault_settings(config.read_bytes(), configuration)
        for field in vault_changes:
            expected = vault_after.get(field) or ""
            actual = written_vault.get(field) or ""
            if actual != expected:
                raise SwitchError(
                    "vault 写入后回读不一致：{} 期望 {!r}，实际 {!r}".format(
                        field, expected, actual))
    return {"changed": True, "before": current, "after": written,
            "backup": str(backup_path) if backup_path else "",
            "dry_run": False,
            "configuration": resolved["name"] if resolved else "",
            "vault_before": vault_before, "vault_after": vault_after,
            "vault_changes": vault_changes}


def database_exists(name: str) -> Optional[bool]:
    """目标库是否存在：True/False；查询通道不可用时返回 None（不阻断切库）。"""
    try:
        import mup_weather_import as mw
        rows = mw._query_rows("master", "SELECT name FROM sys.databases WHERE name={};"
                              .format(mw._sql_text(name)))
        return any(row and str(row[0]).lower() == name.lower() for row in rows)
    except Exception:
        return None


def latest_backup(config: Path) -> Path:
    """同目录下最新的 user.config.bak_*；没有就报错。"""
    candidates = sorted(Path(config).parent.glob(CONFIG_NAME + ".bak_*"),
                        key=lambda p: p.stat().st_mtime, reverse=True)
    if not candidates:
        raise SwitchError("{} 目录下没有 user.config.bak_* 备份".format(Path(config).parent))
    return candidates[0]


# --- MUP 进程 / 启动 / 登录 -------------------------------------------------

def mup_pids() -> list[int]:
    """已运行的 MUPSmartClient 进程；用 psutil（GUI 关闭需要精确 pid）。"""
    import psutil
    return [p.pid for p in psutil.process_iter(["name"])
            if (p.info.get("name") or "").lower() == "mupsmartclient.exe"]


def _exe_path() -> Path:
    """从官方 ini 的同目录定位 MUPSmartClient.exe（不写死单机路径）。"""
    for ini in mup_paths.INSTALL_INI_CANDIDATES:
        candidate = Path(ini).parent / "MUPSmartClient.exe"
        if candidate.is_file():
            return candidate
    raise SwitchError("找不到 MUPSmartClient.exe（已查官方安装目录候选: {}）".format(
        ", ".join(str(Path(p).parent) for p in mup_paths.INSTALL_INI_CANDIDATES)))


def close_mup(timeout: float = 45.0) -> bool:
    """先请求软关闭，超时再 terminate；返回是否已全部退出。"""
    from pywinauto import Application
    pids = mup_pids()
    for pid in pids:
        try:
            Application(backend="uia").connect(process=pid).kill(soft=True)
        except Exception:
            pass
    deadline = time.time() + timeout
    while time.time() < deadline and mup_pids():
        time.sleep(1)
    for pid in mup_pids():
        try:
            import psutil
            psutil.Process(pid).terminate()
        except Exception:
            pass
    deadline = time.time() + 15
    while time.time() < deadline and mup_pids():
        time.sleep(0.5)
    return not mup_pids()


def start_mup() -> int:
    exe = _exe_path()
    # 不能让 GUI 继承本工具的 stdout/stderr：否则调用方用管道采集输出时会一直等
    # 到 MUP 退出（2026-11-11 实测：tail 卡住，工具本身已成功退出）。MUP 的日志本
    # 就写自己的文件，这里直接丢弃子进程标准流。
    proc = subprocess.Popen(
        [str(exe)], cwd=str(exe.parent),
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return proc.pid


def wait_and_login(timeout: float = 240.0, dashboard: bool = True) -> bool:
    """等 MUP 起来并登录；密码只从 MUP_PASSWORD 读。"""
    import mup_login_auto as mla
    deadline = time.time() + timeout
    while time.time() < deadline and not mla._mup_pids():
        time.sleep(2)
    if not mla._mup_pids():
        raise SwitchError("MUPSmartClient 在 {} 秒内没有启动".format(timeout))
    return mla.login(timeout=int(timeout), dashboard=dashboard)


# --- CLI --------------------------------------------------------------------

def _parse_args(argv: Optional[list[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="MUP 切库：备份 user.config -> 关 MUP -> 改 <Database>（可选把该连接的 "
                    "FTP vault 指到共享 .50）-> 重启登录。密码只从环境变量 MUP_PASSWORD 读。")
    parser.add_argument("database", nargs="?", help="目标数据库名（如 MUPLocalDb）")
    parser.add_argument("--config", type=Path, help="user.config 路径（默认按 mup_paths 解析）")
    parser.add_argument("--configuration",
                        help="要编辑的 MUP 命名连接（多连接文件；缺省用当前选中的连接名）")
    parser.add_argument("--list-configurations", action="store_true",
                        help="列出 user.config 的全部 MUP 连接（名称/数据库），不改任何东西")
    parser.add_argument("--show", action="store_true", help="只显示当前库与配置路径，不改任何东西")
    parser.add_argument("--vault-ftp", metavar="HOST[:PORT]",
                        help="同时把目标连接的 vault 指到该 FTP 主机（内网 .50 共享 vault）")
    parser.add_argument("--vault-port", type=int, help="FTP 端口（缺省 21 或 --vault-ftp 自带端口）")
    parser.add_argument("--vault-login", help="FTP 登录名（不改口令字段）")
    parser.add_argument("--vault-shared-folder", help="FTP SharedFolder 值（缺省保持原值）")
    parser.add_argument("--dry-run", action="store_true", help="只打印计划：不关 MUP、不写盘、不重启")
    parser.add_argument("--no-backup", action="store_true", help="不备份直接改（危险，需显式给出）")
    parser.add_argument("--restore", type=Path, metavar="BAK", help="从指定备份文件还原")
    parser.add_argument("--restore-latest", action="store_true", help="从最近一次备份还原")
    parser.add_argument("--no-restart", action="store_true", help="只切库，不启动 MUP")
    parser.add_argument("--no-login", action="store_true", help="重启但不自动登录")
    parser.add_argument("--timeout", type=float, default=240.0, help="启动/登录超时秒数")
    parser.add_argument("--no-db-check", action="store_true",
                        help="跳过「目标库是否存在」的只读检查（默认检查；查询通道不可用时只告警）")
    parser.add_argument("--json", action="store_true", help="以 JSON 输出结果")
    return parser.parse_args(argv)


def _vault_spec_from_args(args) -> Optional[dict]:
    """--vault-* 参数 → vault spec；没给任何 vault 参数返回 None。"""
    if args.vault_ftp is None and args.vault_port is None \
            and args.vault_login is None and args.vault_shared_folder is None:
        return None
    spec: dict = {}
    if args.vault_ftp is not None:
        text = str(args.vault_ftp).strip()
        if text.lower().startswith("ftp://"):
            text = text[6:]
        if ":" in text:
            host, _, port_text = text.rpartition(":")
            if not port_text.isdigit():
                raise SwitchError("--vault-ftp 的端口不是数字: {!r}".format(text))
            spec["host"] = host
            spec["port"] = int(port_text)
        else:
            spec["host"] = text
    if args.vault_port is not None:
        spec["port"] = int(args.vault_port)
    if args.vault_login is not None:
        spec["login"] = args.vault_login
    if args.vault_shared_folder is not None:
        spec["shared_folder"] = args.vault_shared_folder
    if not str(spec.get("host") or "").strip():
        raise SwitchError(
            "--vault-ftp 主机不能为空（--vault-port/--vault-login/--vault-shared-folder "
            "必须与 --vault-ftp 一起给出）")
    return spec


def _vault_text(vault: dict) -> str:
    """vault 摘要的可读文本（**绝不含口令**）。"""
    if not vault:
        return "（无 FTP 设置）"
    parts = []
    if str(vault.get("IsLocal") or "").lower() == "true":
        parts.append("本地模式(IsLocal=true)")
    if vault.get("Host"):
        parts.append("{}:{}".format(vault.get("Host"), vault.get("Port") or 21))
    if vault.get("Login"):
        parts.append("login=" + vault["Login"])
    if vault.get("SharedFolder"):
        parts.append("shared=" + vault["SharedFolder"])
    return "，".join(parts) or "（空）"


def _spec_text(spec: Optional[dict]) -> str:
    """vault spec 的可读文本（用于 dry-run 计划）。"""
    if not spec:
        return "（不改 vault）"
    return _vault_text({"Host": spec.get("host"), "Port": spec.get("port"),
                        "Login": spec.get("login"),
                        "SharedFolder": spec.get("shared_folder")})


def list_configurations(config: Path) -> list[dict]:
    """列出 user.config 里的全部 MUP 连接（只读；不解析口令）。"""
    try:
        raw = Path(config).read_bytes()
    except OSError as exc:
        raise SwitchError("读不到 user.config: {} ({})".format(config, exc)) from exc
    blocks = _config_blocks(raw)
    if not blocks:
        return [{"name": "", "database": read_database(config), "active": True}]
    active = default_configuration_name()
    rows = []
    for block in blocks:
        matches = _DB_TAG.findall(block["bytes"])
        database = ""
        if len(matches) == 1:
            database = _decode_name(matches[0][len(_OPEN):-len(_CLOSE)])
        rows.append({
            "name": block["name"],
            "database": database,
            "active": bool(active) and block["name"].strip().lower() == active.lower(),
        })
    return rows


def main(argv: Optional[list[str]] = None) -> int:
    args = _parse_args(argv)
    config = Path(args.config) if args.config else default_config_path()

    if args.list_configurations:
        try:
            rows = list_configurations(config)
        except SwitchError as exc:
            print("[FAIL] " + str(exc))
            return 2
        if args.json:
            print(json.dumps({"config": str(config), "configurations": rows},
                             ensure_ascii=False, indent=2))
        else:
            print("配置: {}".format(config))
            for row in rows:
                print("{} {} （库: {}）".format(
                    "→" if row["active"] else " ", row["name"] or "（整文件）",
                    row["database"] or "?"))
        return 0

    try:
        current = read_database(config, args.configuration)
        raw = config.read_bytes()
        resolved = resolve_configuration(raw, args.configuration)
        vault_current = parse_vault_settings(raw, args.configuration)
        vault_spec = _vault_spec_from_args(args)
    except SwitchError as exc:
        print("[FAIL] " + str(exc))
        return 2

    if args.show:
        payload = {"config": str(config), "database": current,
                   "configuration": resolved["name"] if resolved else "",
                   "vault": vault_current}
        if args.json:
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        else:
            print("配置: {}".format(config))
            if resolved:
                print("连接: {}".format(resolved["name"] or "（无名）"))
            print("当前库: {}".format(current))
            print("vault: {}".format(_vault_text(vault_current)))
        return 0

    restore_mode = bool(args.restore or args.restore_latest)
    if restore_mode and args.database:
        print("[FAIL] --restore/--restore-latest 与目标库名不能同时给")
        return 2
    if restore_mode and vault_spec:
        print("[FAIL] 还原模式不修改 vault；--vault-* 只能在正常切库时使用")
        return 2
    if not restore_mode and not args.database:
        print("[FAIL] 必须给目标库名，或 --restore/--restore-latest；只看当前库用 --show")
        return 2

    try:
        if restore_mode:
            source = Path(args.restore) if args.restore else latest_backup(config)
            if not source.is_file():
                raise SwitchError("备份不存在: {}".format(source))
            target = read_database(source, args.configuration)
            plan = {"config": str(config), "before": current, "after": target,
                    "configuration": resolved["name"] if resolved else "",
                    "restore_from": str(source)}
        else:
            target = validate_database_name(args.database)
            plan = {"config": str(config), "before": current, "after": target,
                    "configuration": resolved["name"] if resolved else "",
                    "restore_from": "",
                    "vault_before": vault_current,
                    "vault_target": vault_spec,
                    "vault_changes": _vault_changes(vault_current, vault_spec)}
    except SwitchError as exc:
        print("[FAIL] " + str(exc))
        return 2

    if not restore_mode and not args.no_db_check:
        exists = database_exists(target)
        plan["db_exists"] = exists
        if exists is False:
            print("[FAIL] 目标库 {} 在 SQL 实例上不存在；先用副本/备份建库，或加 --no-db-check 跳过检查"
                  .format(target))
            return 2
        if exists is None and not args.json:
            print("[WARN] 无法通过 SQL 只读通道确认目标库 {} 是否存在（继续切库）".format(target))

    running = mup_pids()
    plan["mup_running"] = running
    plan["would_close_mup"] = bool(running)
    plan["dry_run"] = bool(args.dry_run)

    if args.dry_run:
        if args.json:
            print(json.dumps(plan, ensure_ascii=False, indent=2))
        else:
            lines = ["配置: {}".format(plan["config"]),
                     "连接: {}".format(plan["configuration"] or "（整文件）"),
                     "当前库: {}".format(plan["before"]),
                     "目标库: {}".format(plan["after"])]
            if vault_spec:
                lines.append("vault 当前: {}".format(_vault_text(plan["vault_before"])))
                lines.append("vault 目标: {}".format(_spec_text(vault_spec)))
                if plan["vault_changes"]:
                    lines.append("vault 将变更: {}".format("、".join(plan["vault_changes"])))
            lines.append("MUP 运行中: {}".format(plan["mup_running"]))
            lines.append("（dry-run：未关 MUP、未写盘、未重启）")
            print("\n".join(lines))
        return 0

    # 写配置前必须让 MUP 退出：运行中的客户端可能在退出时回写 user.config。
    if not close_mup():
        print("[FAIL] 无法关闭 MUP，未改配置（避免退出回写覆盖）")
        return 3

    result = plan
    result["backup"] = ""
    try:
        # 还原也是「把 backup 的 Database 写回 config」，同样留一份当前值的备份；
        # 用 pre_restore 前缀，避免下次 --restore-latest 选中它。
        write = write_database(
            config, target, configuration=args.configuration,
            vault=None if restore_mode else vault_spec,
            backup=not args.no_backup,
            backup_prefix=PRE_RESTORE_PREFIX if restore_mode else BACKUP_PREFIX)
        result["backup"] = write["backup"]
        result.update({"changed": write["changed"], "after": write["after"],
                       "configuration": write["configuration"],
                       "vault_before": write["vault_before"],
                       "vault_after": write["vault_after"],
                       "vault_changes": write["vault_changes"]})
    except (SwitchError, OSError) as exc:
        print("[FAIL] 写配置失败或回读不一致（配置可能已切换，备份保留）: {}".format(exc))
        return 4

    result["restarted"] = False
    result["logged_in"] = False
    if not args.no_restart:
        try:
            pid = start_mup()
            result["restarted"] = True
            result["pid"] = pid
            if not args.no_login:
                result["logged_in"] = bool(wait_and_login(args.timeout))
        except (SwitchError, RuntimeError, OSError) as exc:
            # 有些 pywinauto 异常（ElementNotVisible 等）str() 为空，直接 format 会打印出
            # "[FAIL] 启动/登录失败: " 后面一片空白，看起来像未知故障。带上类型名兜底。
            reason = str(exc) or type(exc).__name__
            print("[FAIL] 启动/登录失败: {}".format(reason))
            print("[HINT] 配置已切换并留有备份: {}".format(result["backup"]))
            return 5

    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print("配置: {config}".format(**result))
        print("数据库: {before} -> {after}".format(**result))
        if result["backup"]:
            print("备份: {backup}".format(**result))
        if result.get("vault_changes"):
            print("vault: {} -> {}（变更字段: {}）".format(
                _vault_text(result["vault_before"]), _vault_text(result["vault_after"]),
                "、".join(result["vault_changes"])))
            if "Login" in result["vault_changes"]:
                print("[HINT] FTP 登录名已改，口令字段未动；请在 MUP 连接里确认 FTP 口令。")
        elif vault_spec:
            print("vault: {}（未变更）".format(_vault_text(result["vault_after"])))
        if result["restarted"]:
            print("MUP 已重启 (pid={pid})，登录: {}".format(
                "成功" if result["logged_in"] else "未登录/未执行", **result))
    if not args.no_restart and not args.no_login and not result["logged_in"]:
        return 6
    return 0


if __name__ == "__main__":
    sys.exit(main())
