# encoding: utf-8
"""写盘文件 journal：写前落记录、失败按记录撤销、成功留作审计面。

DB 写入有 `rollback.sql`，文件写入过去没有撤销面：写后校验失败 / 回滚之后会留下孤儿
文件（weather .tim、terrain .tif、export 五件套、large-park 工作区 GeoJSON），下一次
运行可能把它们当既有产物或冲突。本模块给出统一的文件 journal：

    fj = FileJournal(work / "files_journal.json")
    fj.record_create(target, owner="weather", root=vault_root, digest=sha256(payload))
    target.write_bytes(payload)                      # 记录落盘之后才允许覆盖
    ...
    if failed:
        report = fj.rollback()                       # 删本次新建 / 还原被覆盖
    else:
        fj.mark_completed()                          # 保留 journal 作为审计面

约定（都是 fail-closed，宁可不删也不猜）：

* journal 自身原子写（同目录临时文件 + fsync + `os.replace`），每条记录立即落盘，
  Ctrl-C 不会留下截断的 journal；截断的 journal 比没有 journal 更危险。
* 路径一律解析为真实绝对路径，且必须落在记录里声明的 `root`（调用方给的
  out_dir / workspace）内。`..`、符号链接/junction 解析后越界即拒绝——否则一份
  被改过的 journal 就是任意删除器。
* journal 损坏、schema 不符、条目缺字段 → 抛 `FileJournalError`，不降级、不猜。
* 删除前校验：仅当文件仍存在且与记录 digest 一致才删；文件被外部改过 → 记
  `conflict` 并保留，绝不静默删。digest 是必需字段，不提供“未知所以照删”的降级。
* 回滚可重入：已删除的文件记 `already_absent`，已还原的备份记 `already_restored`。
* `mark_completed()` 之后的 journal 不再参与撤销（成功完成的产物不该被一次误调用清掉）。
* 跨 run 隔离：多 run 共用的交付目录里，写者默认 journal 用 `unique_journal_path()`
  按「时间戳 + uuid」起名；调用方显式传入共享 journal 时，用
  `rollback(from_index=N)` 只撤本次调用新增的条目（N = 调用前的 `len(entries)`）。
  共享 journal 只保证**串行**生产者安全；并发写请让每个 run 用独立 journal
  （`FileJournal` 不加文件锁，`_flush` 全量覆盖）。
* overwrite 备份默认落在写者声明 root 下的 `.mup_file_journal_backups/`
  （`record_replace(backup_dir=...)` 可显式指定；weather 即 `vault_root` 下同名目录）。
  它是回滚还原所需的正常产物，成功 `mark_completed()` 后由调用方/运维清理；
  不属于孤儿文件。

FTP 对象条目（schema v3，2026-11-25 路线 C）
--------------------------------------------
内网 vault 是远端 FTP 扁平根：文件不在本机，`path`/`root` 是 `ftp://…` 对象而不是
OS 路径。条目用 `scheme: "ftp"` 标记，并额外带：

* `ftp`: `{host, port, username, rel, flat}`——重建连接所需（**不含口令**；
  回滚时口令仍只从 `MUP_FTP_PW` / `MUP_FTP_PW_FILE` 取）；
* `size`: 上传字节数；`path` = `ftp://host:port/<flat>`，`root` = `ftp://host:port/`。

FTP **覆盖写**会先把远端旧字节下载到本地 `backup_dir`，条目记 `replace`；
没有备份目录时写者会拒绝覆盖。回滚 create 前先 `RETR` 回来对 sha256，只有与
记录一致才 `DELE`；不一致按 `conflict` 保留（绝不盲删远端文件）。回滚 replace
同样先对账再上传备份字节。

v2 的旧 journal 仍可载入（条目按 `scheme="file"` 处理）。
"""
from __future__ import annotations

import hashlib
import json
import os
import tempfile
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

import mup_paths  # 路径归属判定唯一 owner（UNC 共享根见 mup_paths.is_under）

__all__ = [
    "SCHEMA",
    "DEFAULT_JOURNAL_NAME",
    "FileJournalError",
    "FileJournal",
    "as_journal",
    "default_journal_path",
    "unique_journal_path",
    "sha256_file",
    "sha256_bytes",
    "rollback_journal",
    "mark_journal_completed",
    "atomic_write_json",
]

SCHEMA = "mup_file_journal/v3"
_SUPPORTED_SCHEMAS = ("mup_file_journal/v2", SCHEMA)
DEFAULT_JOURNAL_NAME = "files_journal.json"

# 每条记录必须齐全的字段；缺任何一个都视为损坏（不猜默认值）。
_ENTRY_KEYS = (
    "path", "root", "owner", "action", "digest", "prior_digest", "backup",
    "backup_digest",
)
_ACTIONS = ("create", "replace")


class FileJournalError(RuntimeError):
    """journal 损坏 / 字段缺失 / 路径越界 / 备份不可用。一律 fail-closed。"""


def sha256_bytes(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


def sha256_file(path: str | os.PathLike[str], chunk_size: int = 1 << 20) -> str:
    """分块算 sha256（大 tif 不进内存）。"""
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        while True:
            block = handle.read(chunk_size)
            if not block:
                break
            digest.update(block)
    return digest.hexdigest()


def default_journal_path(base_dir: str | os.PathLike[str]) -> Path:
    """out_dir / 回滚产物同目录下的默认 journal 名。"""
    return Path(base_dir) / DEFAULT_JOURNAL_NAME


def unique_journal_path(base_dir: str | os.PathLike[str]) -> Path:
    """run 隔离的 journal 路径：`files_journal-<时间戳>-<uuid8>.json`。

    单写者自己的默认 journal 必须按运行隔离：同一个交付目录会被多次运行复用，
    固定文件名会让后一次运行载入前一次的记录，失败回滚时按旧记录删掉上一轮
    已成功交付的产物（P0-1/P1-2 复现路径）。写者自建的 journal 成功时
    `mark_completed()` 收口，失败时整份撤销；两者都不该影响别的运行。
    """
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    stem = DEFAULT_JOURNAL_NAME[:-len(".json")]
    return Path(base_dir) / ("%s-%s-%s.json" % (stem, stamp, uuid.uuid4().hex[:8]))


def as_journal(value: "FileJournal | str | os.PathLike[str] | None") -> Optional["FileJournal"]:
    """把调用方给的三态（None / 路径 / 已构造实例）统一成 FileJournal。

    None → None（调用方没要 journal，写者保持旧行为、不落任何记录）；
    路径 → 新建/续写该 journal（目录不存在时由 FileJournal 首次落盘时创建）。
    """
    if value is None:
        return None
    if isinstance(value, FileJournal):
        return value
    return FileJournal(value)


def _inside(path: str | os.PathLike[str], root: str | os.PathLike[str]) -> bool:
    """path 是否落在 root 之内（先解析链接，再按大小写归一后的组件比较）。

    口径归 `mup_paths.is_under()` 独有：本模块原先自带一份 `commonpath` 实现，
    在 UNC 共享根（`\\\\server\\share`，splitdrive 尾巴为空）上会抛
    `ValueError: Can't mix absolute and relative paths` 并被当成「越界」——
    内网沙盒 vault 正是这个形态，journal 会把每一次合法写入都拒掉。
    """
    return mup_paths.is_under(path, root)


def _ftp_public_root(host: str, port: int) -> str:
    """FTP 条目的公开根 URI（不含 userinfo/口令）；与 mup_ftp_vault 的显示口径一致。"""
    text = str(host)
    if ":" in text and not text.startswith("["):
        text = "[" + text + "]"
    return "ftp://{}:{}/".format(text, int(port))


def atomic_write_json(path: Path | str, payload: dict[str, Any]) -> None:
    """同目录临时文件 + fsync + os.replace。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=False, default=str)
    fd, tmp_name = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp",
                                    dir=str(path.parent))
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise
    # 目录项落盘（Windows 打不开目录做 fsync，best-effort）
    try:
        dir_fd = os.open(str(path.parent), os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(dir_fd)
    except OSError:
        pass
    finally:
        os.close(dir_fd)


_atomic_write_json = atomic_write_json


class FileJournal:
    """一个 journal 文件 = 本次运行的全部文件写盘记录。"""

    def __init__(self, path: str | os.PathLike[str]):
        if str(path).strip() == "":
            raise FileJournalError("journal 路径为空")
        self.path = Path(os.path.abspath(str(path)))
        self._entries: list[dict[str, Any]] = []
        self._completed = False
        self._completed_at: Optional[str] = None
        if self.path.exists():
            self._load_existing()

    # --- 读取 --------------------------------------------------------------
    @classmethod
    def load(cls, path: str | os.PathLike[str]) -> "FileJournal":
        """从既有 journal 载入（缺失即报错；损坏 fail-closed）。"""
        journal = cls(path)
        if not journal.path.exists():
            raise FileJournalError(f"journal 不存在: {journal.path}")
        return journal

    def _load_existing(self) -> None:
        try:
            raw = self.path.read_text(encoding="utf-8")
        except OSError as exc:
            raise FileJournalError(f"journal 不可读: {self.path}: {exc}") from exc
        try:
            payload = json.loads(raw)
        except ValueError as exc:
            raise FileJournalError(f"journal 不是合法 JSON: {self.path}: {exc}") from exc
        if not isinstance(payload, dict):
            raise FileJournalError(f"journal 顶层必须是对象: {self.path}")
        if payload.get("schema") not in _SUPPORTED_SCHEMAS:
            raise FileJournalError(
                f"journal schema 不符（期望 {SCHEMA}，实际 {payload.get('schema')!r}）: {self.path}"
            )
        entries = payload.get("entries")
        if not isinstance(entries, list):
            raise FileJournalError(f"journal 缺少 entries 列表: {self.path}")
        for index, entry in enumerate(entries):
            self._entries.append(self._validate_entry(entry, index))
        self._completed = bool(payload.get("completed", False))
        completed_at = payload.get("completed_at")
        self._completed_at = str(completed_at) if completed_at else None

    def _validate_entry(self, entry: Any, index: int) -> dict[str, Any]:
        if not isinstance(entry, dict):
            raise FileJournalError(f"journal 第 {index} 条记录不是对象: {self.path}")
        missing = [key for key in _ENTRY_KEYS if key not in entry]
        if missing:
            raise FileJournalError(
                f"journal 第 {index} 条记录缺字段 {missing}: {self.path}"
            )
        scheme = str(entry.get("scheme") or "file").strip().lower()
        if scheme == "file":
            return self._validate_file_entry(entry, index)
        if scheme == "ftp":
            return self._validate_ftp_entry(entry, index)
        raise FileJournalError(
            f"journal 第 {index} 条记录 scheme 非法: {scheme!r}")

    def _validate_file_entry(self, entry: dict[str, Any], index: int) -> dict[str, Any]:
        path = entry["path"]
        root = entry["root"]
        if not isinstance(path, str) or not os.path.isabs(path):
            raise FileJournalError(f"journal 第 {index} 条记录 path 不是绝对路径: {path!r}")
        if not isinstance(root, str) or not os.path.isabs(root):
            raise FileJournalError(f"journal 第 {index} 条记录 root 不是绝对路径: {root!r}")
        action = entry["action"]
        if action not in _ACTIONS:
            raise FileJournalError(f"journal 第 {index} 条记录 action 非法: {action!r}")
        digest = entry["digest"]
        if not isinstance(digest, str) or not digest:
            raise FileJournalError(
                f"journal 第 {index} 条记录缺 digest（无法校验外部修改）: {path}"
            )
        if action == "replace" and not entry.get("backup"):
            raise FileJournalError(
                f"journal 第 {index} 条记录是 replace 但无 backup: {path}"
            )
        if not _inside(path, root):
            raise FileJournalError(
                f"journal 第 {index} 条记录越界（{path} 不在 {root} 内）"
            )
        backup = entry.get("backup")
        backup_digest = entry.get("backup_digest")
        if action == "replace":
            if not isinstance(backup, str) or not os.path.isabs(backup):
                raise FileJournalError(
                    f"journal 第 {index} 条记录 backup 不是绝对路径: {backup!r}"
                )
            if not _inside(backup, root):
                raise FileJournalError(
                    f"journal 第 {index} 条记录 backup 越界（{backup} 不在 {root} 内）"
                )
            if not isinstance(backup_digest, str) or not backup_digest:
                raise FileJournalError(
                    f"journal 第 {index} 条记录缺 backup_digest: {path}"
                )
        clean = dict(entry)
        clean["scheme"] = "file"
        clean["ftp"] = None
        clean["backup_root"] = ""
        clean["size"] = int(entry.get("size") or 0)
        clean["path"] = os.path.realpath(os.path.abspath(path))
        clean["root"] = os.path.realpath(os.path.abspath(root))
        clean["digest"] = str(digest)
        clean["prior_digest"] = str(entry["prior_digest"] or "")
        clean["owner"] = str(entry["owner"] or "")
        clean["backup"] = (
            os.path.realpath(os.path.abspath(backup)) if backup else None
        )
        clean["backup_digest"] = str(backup_digest or "")
        return clean

    def _validate_ftp_entry(self, entry: dict[str, Any], index: int) -> dict[str, Any]:
        import mup_ftp_vault as mfv   # 拍平规则的唯一 owner

        action = entry["action"]
        if action not in _ACTIONS:
            raise FileJournalError(f"journal 第 {index} 条记录 action 非法: {action!r}")
        info = entry.get("ftp")
        if not isinstance(info, dict):
            raise FileJournalError(
                f"journal 第 {index} 条记录是 ftp 但缺少 ftp 连接信息")
        host = str(info.get("host") or "").strip()
        if not host or any(ch.isspace() or ord(ch) < 32 for ch in host):
            raise FileJournalError(
                f"journal 第 {index} 条记录 ftp.host 非法: {host!r}")
        try:
            port = int(info.get("port"))
        except (TypeError, ValueError):
            raise FileJournalError(
                f"journal 第 {index} 条记录 ftp.port 非法: {info.get('port')!r}")
        if not (0 < port < 65536):
            raise FileJournalError(
                f"journal 第 {index} 条记录 ftp.port 越界: {port}")
        username = str(info.get("username") or "")
        if any(ord(ch) < 32 for ch in username):
            raise FileJournalError(
                f"journal 第 {index} 条记录 ftp.username 含控制字符")
        rel = info.get("rel")
        if not isinstance(rel, str) or not rel:
            raise FileJournalError(
                f"journal 第 {index} 条记录 ftp.rel 非法: {rel!r}")
        try:
            flat = mfv.flat_rel(rel)
        except mfv.FtpVaultConfigError as exc:
            raise FileJournalError(
                f"journal 第 {index} 条记录 ftp.rel 非法: {exc}") from exc
        if str(info.get("flat") or "") != flat:
            raise FileJournalError(
                f"journal 第 {index} 条记录 ftp.flat 与拍平规则不符: "
                f"{info.get('flat')!r} != {flat!r}")
        root_uri = _ftp_public_root(host, port)
        if entry["path"] != root_uri + flat:
            raise FileJournalError(
                f"journal 第 {index} 条记录 path 与 ftp 信息不符: {entry['path']!r}")
        if entry["root"] != root_uri:
            raise FileJournalError(
                f"journal 第 {index} 条记录 root 与 ftp 信息不符: {entry['root']!r}")
        digest = entry["digest"]
        if not isinstance(digest, str) or len(digest) != 64:
            raise FileJournalError(
                f"journal 第 {index} 条记录 digest 必须是 sha256（64 hex）: {digest!r}")
        try:
            size = int(entry.get("size"))
        except (TypeError, ValueError):
            raise FileJournalError(
                f"journal 第 {index} 条记录 ftp size 非法: {entry.get('size')!r}")
        if size < 0:
            raise FileJournalError(
                f"journal 第 {index} 条记录 ftp size 为负: {size}")
        backup = entry.get("backup")
        backup_digest = str(entry.get("backup_digest") or "")
        backup_root = str(entry.get("backup_root") or "")
        prior_digest = str(entry["prior_digest"] or "")
        if action == "create":
            if backup or prior_digest or backup_digest or backup_root:
                raise FileJournalError(
                    f"journal 第 {index} 条记录 create 不应带备份字段: {entry['path']}")
        else:
            if not isinstance(backup, str) or not os.path.isabs(backup):
                raise FileJournalError(
                    f"journal 第 {index} 条记录 backup 不是绝对路径: {backup!r}")
            if not backup_root or not os.path.isabs(backup_root):
                raise FileJournalError(
                    f"journal 第 {index} 条记录缺 backup_root: {entry['path']}")
            if not _inside(backup, backup_root):
                raise FileJournalError(
                    f"journal 第 {index} 条记录 backup 越界（{backup} 不在 {backup_root} 内）")
            if len(prior_digest) != 64 or backup_digest != prior_digest:
                raise FileJournalError(
                    f"journal 第 {index} 条记录 prior_digest/backup_digest 不一致")
        clean = dict(entry)
        clean["scheme"] = "ftp"
        clean["ftp"] = {"host": host, "port": port, "username": username,
                        "rel": rel, "flat": flat}
        clean["path"] = root_uri + flat
        clean["root"] = root_uri
        clean["digest"] = digest
        clean["prior_digest"] = prior_digest
        clean["owner"] = str(entry["owner"] or "")
        clean["size"] = size
        clean["backup"] = (
            os.path.realpath(os.path.abspath(backup)) if backup else None)
        clean["backup_digest"] = backup_digest
        clean["backup_root"] = (
            os.path.realpath(os.path.abspath(backup_root)) if backup_root else "")
        return clean

    # --- 写入 --------------------------------------------------------------
    @property
    def entries(self) -> list[dict[str, Any]]:
        return [dict(item) for item in self._entries]

    @property
    def completed(self) -> bool:
        return self._completed

    def _payload(self) -> dict[str, Any]:
        return {
            "schema": SCHEMA,
            "journal": str(self.path),
            "completed": self._completed,
            "completed_at": self._completed_at,
            "entries": self._entries,
        }

    def _flush(self) -> None:
        _atomic_write_json(self.path, self._payload())

    def _add(self, entry: dict[str, Any]) -> dict[str, Any]:
        if self._completed:
            raise FileJournalError(
                f"journal 已标记 completed，拒绝追加记录: {self.path}；"
                "复跑请用新的 --file-journal 路径（Excel 链请换 --out-dir，"
                "或使用 unique_journal_path 派生新名）"
            )
        checked = self._validate_entry(entry, len(self._entries))
        self._entries.append(checked)
        try:
            self._flush()
        except BaseException:
            self._entries.pop()
            raise
        return dict(checked)

    def record_create(self, path: str | os.PathLike[str], owner: str,
                      root: str | os.PathLike[str],
                      digest: str) -> dict[str, Any]:
        """记录「本次运行新建的文件」；digest 是即将写入字节的 sha256。"""
        target = os.path.realpath(os.path.abspath(str(path)))
        if not digest:
            raise FileJournalError("record_create 必须提供 digest")
        return self._add({
            "path": target,
            "root": os.path.realpath(os.path.abspath(str(root))),
            "owner": owner,
            "action": "create",
            "digest": digest,
            "prior_digest": "",
            "backup": None,
            "backup_digest": "",
        })

    def record_replace(self, path: str | os.PathLike[str], backup_dir: str | os.PathLike[str],
                       owner: str, root: str | os.PathLike[str],
                       digest: str) -> dict[str, Any]:
        """记录「即将覆盖的既有文件」：先把原字节备份进 journal 目录，再允许覆盖。"""
        if not digest:
            raise FileJournalError("record_replace 必须提供 digest")
        target = os.path.realpath(os.path.abspath(str(path)))
        if not _inside(target, root):
            raise FileJournalError(f"路径越界（{target} 不在 {root} 内），拒绝记录")
        if not os.path.isfile(target):
            raise FileJournalError(f"record_replace 目标不是既有文件: {target}")
        try:
            original = Path(target).read_bytes()
        except OSError as exc:
            raise FileJournalError(f"原文件不可读、无法备份: {target}: {exc}") from exc
        prior_digest = sha256_bytes(original)
        backup_dir = Path(backup_dir)
        try:
            backup_dir.mkdir(parents=True, exist_ok=True)
            backup = backup_dir / ("%s.%s.bak" % (Path(target).name, prior_digest[:12]))
            _atomic_write_bytes(backup, original)
        except OSError as exc:
            raise FileJournalError(f"备份原文件失败: {target}: {exc}") from exc
        real_root = os.path.realpath(os.path.abspath(str(root)))
        real_backup = os.path.realpath(os.path.abspath(str(backup)))
        if not _inside(real_backup, real_root):
            try:
                backup.unlink()
            except OSError:
                pass
            raise FileJournalError(
                f"备份目录越界（{real_backup} 不在 {real_root} 内），拒绝记录"
            )
        return self._add({
            "path": target,
            "root": real_root,
            "owner": owner,
            "action": "replace",
            "digest": digest,
            "prior_digest": prior_digest,
            "backup": real_backup,
            "backup_digest": prior_digest,
        })

    def record_write(self, path: str | os.PathLike[str], owner: str,
                     root: str | os.PathLike[str],
                     digest: str,
                     backup_dir: Optional[str | os.PathLike[str]] = None
                     ) -> dict[str, Any]:
        """写盘前的统一入口：目标已存在走 record_replace，否则 record_create。"""
        target = Path(str(path))
        if target.exists():
            base = (backup_dir if backup_dir is not None
                    else Path(root) / ".mup_file_journal_backups")
            return self.record_replace(target, base, owner=owner, root=root, digest=digest)
        return self.record_create(target, owner=owner, root=root, digest=digest)

    def record_ftp_create(self, *, rel: str, owner: str, ftp: dict[str, Any],
                          digest: str, size: int) -> dict[str, Any]:
        """记录「本次在 FTP vault 新建的对象」；digest 是即将上传字节的 sha256。"""
        return self._add(self._ftp_entry(
            rel=rel, owner=owner, ftp=ftp, action="create", digest=digest,
            size=size, prior_digest="", backup=None, backup_digest="",
            backup_root=""))

    def record_ftp_replace(self, *, rel: str, owner: str, ftp: dict[str, Any],
                           digest: str, size: int, prior_bytes: bytes,
                           backup_dir: str | os.PathLike[str]
                           ) -> dict[str, Any]:
        """记录「即将覆盖的 FTP 对象」：先把远端旧字节备份到本地 backup_dir。"""
        if not digest:
            raise FileJournalError("record_ftp_replace 必须提供 digest")
        import mup_ftp_vault as mfv
        flat = mfv.flat_rel(rel)
        prior_digest = sha256_bytes(prior_bytes)
        backup_dir = Path(backup_dir)
        try:
            backup_dir.mkdir(parents=True, exist_ok=True)
            backup = backup_dir / ("%s.%s.bak" % (flat, prior_digest[:12]))
            _atomic_write_bytes(backup, prior_bytes)
        except OSError as exc:
            raise FileJournalError(f"备份远端旧字节失败: {rel}: {exc}") from exc
        return self._add(self._ftp_entry(
            rel=rel, owner=owner, ftp=ftp, action="replace", digest=digest,
            size=size, prior_digest=prior_digest, backup=str(backup),
            backup_digest=prior_digest, backup_root=str(backup_dir)))

    def _ftp_entry(self, *, rel: str, owner: str, ftp: dict[str, Any],
                   action: str, digest: str, size: int, prior_digest: str,
                   backup: Optional[str], backup_digest: str,
                   backup_root: str) -> dict[str, Any]:
        import mup_ftp_vault as mfv
        flat = mfv.flat_rel(rel)
        host = str((ftp or {}).get("host") or "").strip()
        port = int((ftp or {}).get("port"))
        username = str((ftp or {}).get("username") or "")
        root_uri = _ftp_public_root(host, port)
        return {
            "scheme": "ftp",
            "path": root_uri + flat,
            "root": root_uri,
            "owner": owner,
            "action": action,
            "digest": digest,
            "prior_digest": prior_digest,
            "backup": backup,
            "backup_digest": backup_digest,
            "backup_root": backup_root,
            "size": int(size),
            "ftp": {"host": host, "port": port, "username": username,
                    "rel": rel, "flat": flat},
        }

    def mark_completed(self) -> None:
        """成功完成：保留 journal 作审计面，之后不再参与撤销。"""
        self._completed = True
        self._completed_at = datetime.now().isoformat(timespec="seconds")
        self._flush()

    # --- 撤销 --------------------------------------------------------------
    def rollback(self, from_index: int = 0) -> dict[str, Any]:
        """按记录倒序撤销。可重入；不做任何越界/覆盖外部改动的动作。

        `from_index`（P1-2）：只撤销「第 from_index 条起」的记录。调用方传入共享
        journal 时先记下 `len(journal.entries)`，失败时从该索引回滚——绝不能把
        别人（上一轮运行 / 另一个调用）写进同一份 journal 的条目一起撤掉。
        索引越界（大于现有记录数）视为 journal 被外部改写，fail-closed 不猜。

        返回 payload（可直接塞进接口结果）：
          ok            所有条目都到达了安全终态（removed/restored/already_*）
          from_index    本次撤销的起始记录索引
          removed       本次删除的新建文件
          restored      本次还原的被覆盖文件
          already_absent / already_restored   上一次回滚已处理（幂等证据）
          conflicts     文件被外部改过、已保留（需人工判断）
          failed        删除/还原失败（需人工清理）
          completed     journal 已标记完成，整轮跳过
        """
        report: dict[str, Any] = {
            "ok": True,
            "journal": str(self.path),
            "completed": self._completed,
            "from_index": 0,
            "removed": [],
            "restored": [],
            "already_absent": [],
            "already_restored": [],
            "conflicts": [],
            "failed": [],
        }
        if self._completed:
            report["skipped"] = "journal 已标记 completed，不执行撤销（审计面保留）"
            return report
        if isinstance(from_index, bool) or not isinstance(from_index, int) or from_index < 0:
            report["ok"] = False
            report["error"] = "from_index 必须是非负整数: %r" % (from_index,)
            return report
        if from_index > len(self._entries):
            report["ok"] = False
            report["error"] = ("from_index={} 超出 journal 记录数 {}（journal 可能已被外部改写）"
                               .format(from_index, len(self._entries)))
            return report
        report["from_index"] = from_index
        for entry in reversed(self._entries[from_index:]):
            outcome = self._rollback_entry(entry)
            status = outcome["status"]
            if status == "removed":
                report["removed"].append(outcome)
            elif status == "restored":
                report["restored"].append(outcome)
            elif status == "already_absent":
                report["already_absent"].append(outcome)
            elif status == "already_restored":
                report["already_restored"].append(outcome)
            elif status == "conflict":
                report["conflicts"].append(outcome)
            else:
                report["failed"].append(outcome)
        report["ok"] = not report["conflicts"] and not report["failed"]
        return report

    def _rollback_entry(self, entry: dict[str, Any]) -> dict[str, Any]:
        if str(entry.get("scheme") or "file") == "ftp":
            return self._rollback_ftp_entry(entry)
        path = os.path.realpath(entry["path"])
        root = os.path.realpath(entry["root"])
        base = {"path": path, "owner": entry["owner"], "action": entry["action"]}
        # 二次校验：journal 可能被外部改过，回滚时再验一遍越界。
        if not _inside(path, root):
            return dict(base, status="failed", detail=f"路径越界（不在 {root} 内），拒绝处理")
        exists = os.path.exists(path)
        if entry["action"] == "create":
            if not exists:
                return dict(base, status="already_absent", detail="文件已不存在（幂等）")
            if not os.path.isfile(path):
                return dict(base, status="conflict", detail="路径存在但不是普通文件，保留")
            recorded = entry["digest"]
            if not recorded:
                return dict(base, status="failed", detail="记录缺 digest，拒绝删除")
            try:
                current = sha256_file(path)
            except OSError as exc:
                return dict(base, status="failed", detail=f"无法校验当前文件: {exc}")
            if current != recorded:
                return dict(base, status="conflict",
                            detail="文件已被外部修改（digest 不符），保留不删",
                            recorded_digest=recorded, current_digest=current)
            try:
                os.unlink(path)
            except OSError as exc:
                return dict(base, status="failed", detail=f"删除失败: {exc}")
            return dict(base, status="removed", detail="已删除本次新建文件")
        # replace：先看备份在不在（备份丢了就不能假装还原成功）
        backup = os.path.realpath(entry["backup"]) if entry["backup"] else None
        if not backup or not os.path.isfile(backup):
            return dict(base, status="failed",
                        detail=f"备份缺失、无法还原: {backup}")
        if not _inside(backup, root):
            return dict(base, status="failed",
                        detail=f"备份越界（{backup} 不在 {root} 内），拒绝使用")
        try:
            original = Path(backup).read_bytes()
        except OSError as exc:
            return dict(base, status="failed", detail=f"备份不可读: {exc}")
        prior_digest = entry["prior_digest"]
        backup_digest = entry["backup_digest"]
        actual_backup_digest = sha256_bytes(original)
        if not prior_digest or not backup_digest:
            return dict(base, status="failed", detail="记录缺 prior_digest/backup_digest")
        if actual_backup_digest != backup_digest or actual_backup_digest != prior_digest:
            return dict(base, status="failed",
                        detail="备份字节与记录 digest 不符，拒绝还原",
                        backup_digest=backup_digest,
                        actual_backup_digest=actual_backup_digest)
        if exists and os.path.isfile(path):
            try:
                current = sha256_file(path)
            except OSError as exc:
                return dict(base, status="failed", detail=f"无法校验当前文件: {exc}")
            if current == prior_digest:
                return dict(base, status="already_restored", detail="已是原始字节（幂等）")
            recorded = entry["digest"]
            if not recorded:
                return dict(base, status="failed", detail="记录缺 digest，拒绝覆盖")
            if current != recorded:
                return dict(base, status="conflict",
                            detail="文件已被外部修改（digest 不符），保留不还原",
                            recorded_digest=recorded, current_digest=current)
        try:
            Path(path).parent.mkdir(parents=True, exist_ok=True)
            _atomic_write_bytes(Path(path), original)
        except OSError as exc:
            return dict(base, status="failed", detail=f"还原失败: {exc}")
        return dict(base, status="restored", detail="已还原被覆盖的原字节",
                    backup=backup, prior_digest=prior_digest)

    def _rollback_ftp_entry(self, entry: dict[str, Any]) -> dict[str, Any]:
        """撤销 FTP 对象：先对账再删/还原；对不上按 conflict 保留。"""
        info = entry["ftp"]
        base = {"path": entry["path"], "owner": entry["owner"],
                "action": entry["action"]}
        rel = info["rel"]
        backend = None
        try:
            import mup_vault_write as mvw
            backend = mvw.ftp_backend(info["host"], info["port"],
                                      info.get("username") or "")
        except Exception as exc:  # noqa: BLE001 - 回滚失败要变成记录
            return dict(base, status="failed",
                        detail="无法重建 FTP 连接（口令只从 MUP_FTP_PW / "
                               "MUP_FTP_PW_FILE 读取）: %s" % exc)
        try:
            exists = backend.exists(rel)
            if entry["action"] == "create":
                if not exists:
                    return dict(base, status="already_absent",
                                detail="远端文件已不存在（幂等）")
                current_digest = sha256_bytes(backend.read(rel))
                if current_digest != entry["digest"]:
                    return dict(base, status="conflict",
                                detail="远端文件已被外部修改（digest 不符），保留不删",
                                recorded_digest=entry["digest"],
                                current_digest=current_digest)
                backend.delete(rel)
                return dict(base, status="removed",
                            detail="已删除本次上传的远端文件")
            backup = entry["backup"]
            backup_root = entry["backup_root"]
            if not backup or not os.path.isfile(backup):
                return dict(base, status="failed",
                            detail="备份缺失、无法还原: %s" % backup)
            if not backup_root or not _inside(backup, backup_root):
                return dict(base, status="failed", detail="备份越界，拒绝使用")
            original = Path(backup).read_bytes()
            actual = sha256_bytes(original)
            if (not entry["prior_digest"] or not entry["backup_digest"]
                    or actual != entry["backup_digest"]
                    or actual != entry["prior_digest"]):
                return dict(base, status="failed",
                            detail="备份字节与记录 digest 不符，拒绝还原")
            if exists:
                current_digest = sha256_bytes(backend.read(rel))
                if current_digest == entry["prior_digest"]:
                    return dict(base, status="already_restored",
                                detail="远端已是原始字节（幂等）")
                if current_digest != entry["digest"]:
                    return dict(base, status="conflict",
                                detail="远端文件已被外部修改（digest 不符），保留不还原",
                                recorded_digest=entry["digest"],
                                current_digest=current_digest)
            backend.write(rel, original)
            size = backend.size(rel)
            if size != len(original):
                return dict(base, status="failed",
                            detail="还原后 SIZE 不符: got=%s want=%s"
                                   % (size, len(original)))
            return dict(base, status="restored",
                        detail="已还原被覆盖的远端字节",
                        backup=backup, prior_digest=entry["prior_digest"])
        except Exception as exc:  # noqa: BLE001 - 回滚失败要变成记录
            return dict(base, status="failed", detail="FTP 回滚失败: %s" % exc)
        finally:
            if backend is not None:
                try:
                    backend.close()
                except Exception:  # noqa: BLE001 - 关闭失败不覆盖回滚结论
                    pass


def _atomic_write_bytes(path: Path, payload: bytes) -> None:
    path = Path(path)
    fd, tmp_name = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp",
                                    dir=str(path.parent))
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


def rollback_journal(path: str | os.PathLike[str],
                     expect_existing: bool = False,
                     from_index: int = 0) -> dict[str, Any]:
    """按路径撤销一份 journal（编排器用）。损坏返回带 error 的失败 payload。

    `from_index` 透传给 `FileJournal.rollback()`：共享 journal 只撤本次调用新增的条目。
    """
    journal_path = Path(os.path.abspath(str(path)))
    if not journal_path.exists():
        if expect_existing:
            return {"ok": False, "journal": str(journal_path),
                    "error": "已声明的 journal 不存在，无法确认文件撤销面",
                    "removed": [], "restored": [], "conflicts": [], "failed": [],
                    "already_absent": [], "already_restored": []}
        return {"ok": True, "journal": str(journal_path), "skipped": "journal 不存在",
                "removed": [], "restored": [], "conflicts": [], "failed": [],
                "already_absent": [], "already_restored": []}
    try:
        journal = FileJournal.load(journal_path)
    except FileJournalError as exc:
        return {"ok": False, "journal": str(journal_path), "error": str(exc),
                "removed": [], "restored": [], "conflicts": [], "failed": [],
                "already_absent": [], "already_restored": []}
    return journal.rollback(from_index=from_index)


def mark_journal_completed(path: str | os.PathLike[str]) -> dict[str, Any]:
    """按路径把 journal 标记完成（编排器用）。"""
    journal_path = Path(os.path.abspath(str(path)))
    if not journal_path.exists():
        return {"ok": False, "journal": str(journal_path), "error": "journal 不存在"}
    try:
        journal = FileJournal.load(journal_path)
        journal.mark_completed()
    except (FileJournalError, OSError) as exc:
        return {"ok": False, "journal": str(journal_path), "error": str(exc)}
    return {"ok": True, "journal": str(journal_path), "completed": True,
            "entries": len(journal.entries)}
