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
    python mup_switch_db.py MUPLocalDb --dry-run       # 只打印计划，不关 MUP、不写盘
    python mup_switch_db.py MUPLocalDb                 # 备份 -> 关 MUP -> 切 -> 重启登录
    python mup_switch_db.py MUPLocalDb --no-restart    # 只切库，不启动 MUP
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


class SwitchError(RuntimeError):
    """切库流程中的可预期失败（配置形状、进程、登录）。"""


def default_config_path() -> Path:
    """MUP 用户数据根下的 user.config（解析器唯一 owner 是 mup_paths）。"""
    return Path(mup_paths.data_root()) / CONFIG_NAME


def read_database(config: Path) -> str:
    """读取当前 `<Database>` 值；形状不对就 fail-closed。"""
    try:
        raw = Path(config).read_bytes()
    except OSError as exc:
        raise SwitchError("读不到 user.config: {} ({})".format(config, exc)) from exc
    matches = _DB_TAG.findall(raw)
    if len(matches) != 1:
        raise SwitchError(
            "user.config 里 <Database> 标签数量为 {}（期望恰 1 个）：{}".format(len(matches), config))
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


def replace_database_bytes(raw: bytes, target: str) -> bytes:
    """把唯一 `<Database>` 标签换成 target；标签数不是 1 就拒绝。"""
    validate_database_name(target)
    replacement = _OPEN + target.encode("utf-8") + _CLOSE
    new, count = _DB_TAG.subn(replacement, raw)
    if count != 1:
        raise SwitchError("<Database> 标签数量为 {}（期望恰 1 个），拒绝改写".format(count))
    return new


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


def write_database(config: Path, target: str, *, backup: bool = True,
                   dry_run: bool = False, backup_prefix: str = BACKUP_PREFIX) -> dict:
    """把 config 的 Database 改为 target。返回 {changed, before, after, backup, dry_run}。"""
    config = Path(config)
    validate_database_name(target)
    current = read_database(config)
    if current == target:
        return {"changed": False, "before": current, "after": current,
                "backup": "", "dry_run": dry_run}
    if dry_run:
        return {"changed": True, "before": current, "after": target,
                "backup": "", "dry_run": True}
    backup_path = _backup(config, backup_prefix) if backup else None
    raw = config.read_bytes()
    _atomic_replace(config, replace_database_bytes(raw, target))
    written = read_database(config)
    if written != target:
        raise SwitchError("写入后回读不一致：期望 {!r}，实际 {!r}".format(target, written))
    return {"changed": True, "before": current, "after": written,
            "backup": str(backup_path) if backup_path else "",
            "dry_run": False}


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
        description="MUP 切库：备份 user.config -> 关 MUP -> 改 <Database> -> 重启登录。"
                    "密码只从环境变量 MUP_PASSWORD 读。")
    parser.add_argument("database", nargs="?", help="目标数据库名（如 MUPLocalDb）")
    parser.add_argument("--config", type=Path, help="user.config 路径（默认按 mup_paths 解析）")
    parser.add_argument("--show", action="store_true", help="只显示当前库与配置路径，不改任何东西")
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


def main(argv: Optional[list[str]] = None) -> int:
    args = _parse_args(argv)
    config = Path(args.config) if args.config else default_config_path()
    try:
        current = read_database(config)
    except SwitchError as exc:
        print("[FAIL] " + str(exc))
        return 2

    if args.show:
        payload = {"config": str(config), "database": current}
        print(json.dumps(payload, ensure_ascii=False, indent=2) if args.json
              else "配置: {}\n当前库: {}".format(config, current))
        return 0

    restore_mode = bool(args.restore or args.restore_latest)
    if restore_mode and args.database:
        print("[FAIL] --restore/--restore-latest 与目标库名不能同时给")
        return 2
    if not restore_mode and not args.database:
        print("[FAIL] 必须给目标库名，或 --restore/--restore-latest；只看当前库用 --show")
        return 2

    try:
        if restore_mode:
            source = Path(args.restore) if args.restore else latest_backup(config)
            if not source.is_file():
                raise SwitchError("备份不存在: {}".format(source))
            target = read_database(source)
            plan = {"config": str(config), "before": current, "after": target,
                    "restore_from": str(source)}
        else:
            target = validate_database_name(args.database)
            plan = {"config": str(config), "before": current, "after": target,
                    "restore_from": ""}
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
        print(json.dumps(plan, ensure_ascii=False, indent=2) if args.json else
              "配置: {config}\n当前库: {before}\n目标库: {after}\n"
              "MUP 运行中: {mup_running}\n（dry-run：未关 MUP、未写盘、未重启）".format(**plan))
        return 0

    # 写配置前必须让 MUP 退出：运行中的客户端可能在退出时回写 user.config。
    if not close_mup():
        print("[FAIL] 无法关闭 MUP，未改配置（避免退出回写覆盖）")
        return 3

    result = plan
    result["backup"] = ""
    try:
        if restore_mode:
            # 还原也是「把 backup 的 Database 写回 config」，同样留一份当前值的备份；
            # 用 pre_restore 前缀，避免下次 --restore-latest 选中它。
            write = write_database(config, target, backup=not args.no_backup,
                                   backup_prefix=PRE_RESTORE_PREFIX)
            if not args.no_backup:
                result["backup"] = write["backup"]
        else:
            write = write_database(config, target, backup=not args.no_backup)
            result["backup"] = write["backup"]
        result.update({"changed": write["changed"], "after": write["after"]})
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
        if result["restarted"]:
            print("MUP 已重启 (pid={pid})，登录: {}".format(
                "成功" if result["logged_in"] else "未登录/未执行", **result))
    if not args.no_restart and not args.no_login and not result["logged_in"]:
        return 6
    return 0


if __name__ == "__main__":
    sys.exit(main())
