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
* 路径一律绝对路径，且必须落在记录里声明的 `root`（调用方给的 out_dir / workspace）内。
  越界即拒绝——否则一份被改过的 journal 就是任意删除器。
* journal 损坏、schema 不符、条目缺字段 → 抛 `FileJournalError`，不降级、不猜。
* 删除前校验：仅当文件仍存在且（记录 digest 为空或与当前字节一致）才删；文件被外部
  改过 → 记 `conflict` 并保留，绝不静默删。
* 回滚可重入：已删除的文件记 `already_absent`，已还原的备份记 `already_restored`。
* `mark_completed()` 之后的 journal 不再参与撤销（成功完成的产物不该被一次误调用清掉）。
"""
from __future__ import annotations

import hashlib
import json
import os
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

__all__ = [
    "SCHEMA",
    "DEFAULT_JOURNAL_NAME",
    "FileJournalError",
    "FileJournal",
    "as_journal",
    "default_journal_path",
    "sha256_file",
    "sha256_bytes",
    "rollback_journal",
    "mark_journal_completed",
]

SCHEMA = "mup_file_journal/v1"
DEFAULT_JOURNAL_NAME = "files_journal.json"

# 每条记录必须齐全的字段；缺任何一个都视为损坏（不猜默认值）。
_ENTRY_KEYS = ("path", "root", "owner", "action", "digest", "prior_digest", "backup")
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


def _abspath(path: str | os.PathLike[str]) -> str:
    return os.path.normcase(os.path.abspath(str(path)))


def _inside(path: str | os.PathLike[str], root: str | os.PathLike[str]) -> bool:
    """path 是否落在 root 之内（同盘、按大小写归一后的前缀比较）。"""
    target = _abspath(path)
    base = _abspath(root)
    try:
        return os.path.commonpath([target, base]) == base
    except ValueError:            # 不同盘符 / 混合绝对相对
        return False


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    """同目录临时文件 + fsync + os.replace。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=False)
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
        if payload.get("schema") != SCHEMA:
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
        path = entry["path"]
        root = entry["root"]
        if not isinstance(path, str) or not os.path.isabs(path):
            raise FileJournalError(f"journal 第 {index} 条记录 path 不是绝对路径: {path!r}")
        if not isinstance(root, str) or not os.path.isabs(root):
            raise FileJournalError(f"journal 第 {index} 条记录 root 不是绝对路径: {root!r}")
        action = entry["action"]
        if action not in _ACTIONS:
            raise FileJournalError(f"journal 第 {index} 条记录 action 非法: {action!r}")
        if action == "replace" and not entry.get("backup"):
            raise FileJournalError(
                f"journal 第 {index} 条记录是 replace 但无 backup: {path}"
            )
        if not _inside(path, root):
            raise FileJournalError(
                f"journal 第 {index} 条记录越界（{path} 不在 {root} 内）"
            )
        clean = dict(entry)
        clean["path"] = os.path.abspath(path)
        clean["root"] = os.path.abspath(root)
        clean["digest"] = str(entry["digest"] or "")
        clean["prior_digest"] = str(entry["prior_digest"] or "")
        clean["owner"] = str(entry["owner"] or "")
        clean["backup"] = str(entry["backup"]) if entry["backup"] else None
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
                f"journal 已标记 completed，拒绝追加记录: {self.path}"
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
                      digest: Optional[str] = None) -> dict[str, Any]:
        """记录「本次运行新建的文件」。digest 是即将写入字节的 sha256（未知可留空）。"""
        target = os.path.abspath(str(path))
        return self._add({
            "path": target,
            "root": os.path.abspath(str(root)),
            "owner": owner,
            "action": "create",
            "digest": digest or "",
            "prior_digest": "",
            "backup": None,
        })

    def record_replace(self, path: str | os.PathLike[str], backup_dir: str | os.PathLike[str],
                       owner: str, root: str | os.PathLike[str],
                       digest: Optional[str] = None) -> dict[str, Any]:
        """记录「即将覆盖的既有文件」：先把原字节备份进 journal 目录，再允许覆盖。"""
        target = os.path.abspath(str(path))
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
            backup.write_bytes(original)
        except OSError as exc:
            raise FileJournalError(f"备份原文件失败: {target}: {exc}") from exc
        return self._add({
            "path": target,
            "root": os.path.abspath(str(root)),
            "owner": owner,
            "action": "replace",
            "digest": digest or "",
            "prior_digest": prior_digest,
            "backup": str(backup),
        })

    def record_write(self, path: str | os.PathLike[str], owner: str,
                     root: str | os.PathLike[str],
                     digest: Optional[str] = None,
                     backup_dir: Optional[str | os.PathLike[str]] = None
                     ) -> dict[str, Any]:
        """写盘前的统一入口：目标已存在走 record_replace，否则 record_create。"""
        target = Path(str(path))
        if target.exists():
            base = backup_dir if backup_dir is not None else Path(self.path).parent / "backups"
            return self.record_replace(target, base, owner=owner, root=root, digest=digest)
        return self.record_create(target, owner=owner, root=root, digest=digest)

    def mark_completed(self) -> None:
        """成功完成：保留 journal 作审计面，之后不再参与撤销。"""
        self._completed = True
        self._completed_at = datetime.now().isoformat(timespec="seconds")
        self._flush()

    # --- 撤销 --------------------------------------------------------------
    def rollback(self) -> dict[str, Any]:
        """按记录倒序撤销。可重入；不做任何越界/覆盖外部改动的动作。

        返回 payload（可直接塞进接口结果）：
          ok            所有条目都到达了安全终态（removed/restored/already_*）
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
        for entry in reversed(self._entries):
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
        path = entry["path"]
        root = entry["root"]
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
            if recorded:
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
        backup = entry["backup"]
        if not backup or not os.path.isfile(backup):
            return dict(base, status="failed",
                        detail=f"备份缺失、无法还原: {backup}")
        try:
            original = Path(backup).read_bytes()
        except OSError as exc:
            return dict(base, status="failed", detail=f"备份不可读: {exc}")
        prior_digest = entry["prior_digest"] or sha256_bytes(original)
        if exists and os.path.isfile(path):
            try:
                current = sha256_file(path)
            except OSError as exc:
                return dict(base, status="failed", detail=f"无法校验当前文件: {exc}")
            if current == prior_digest:
                return dict(base, status="already_restored", detail="已是原始字节（幂等）")
            recorded = entry["digest"]
            if recorded and current != recorded:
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


def rollback_journal(path: str | os.PathLike[str]) -> dict[str, Any]:
    """按路径撤销一份 journal（编排器用）。缺失/损坏都返回带 error 的失败 payload。"""
    journal_path = Path(os.path.abspath(str(path)))
    if not journal_path.exists():
        return {"ok": True, "journal": str(journal_path), "skipped": "journal 不存在",
                "removed": [], "restored": [], "conflicts": [], "failed": [],
                "already_absent": [], "already_restored": []}
    try:
        journal = FileJournal.load(journal_path)
    except FileJournalError as exc:
        return {"ok": False, "journal": str(journal_path), "error": str(exc),
                "removed": [], "restored": [], "conflicts": [], "failed": [],
                "already_absent": [], "already_restored": []}
    return journal.rollback()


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
