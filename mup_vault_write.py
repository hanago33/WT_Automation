# encoding: utf-8
"""资源写者的 vault 写后端：本地目录 / FTP 扁平根，二选一。

为什么要有这一层
----------------
内网 MUP 是「服务器库 + FTP vault」形态：DB 的 ``Files.Path`` 只是相对路径，
真实字节在 ``ftp://…``（纯扁平根、约 65.4 万文件）。历史写者（weather / terrain /
roughness）全部把字节写本地 ``Path(vault_root)/rel``；在 FTP 形态下这会
「改对服务器库、把物理文件写丢」，而写后校验又因本地文件存在而**假阳性**。

本模块是「字节往哪写」的唯一 owner：

* ``LocalVault``  —— 原来的本地/共享目录语义，逐字保留；
* ``FtpVaultBackend`` —— ``mup_ftp_vault.FtpVault`` 的可写包装，复用拍平规则
  （``\\``/``/`` → ``_``），上传后按 ``SIZE`` 对账，可选 RETR 回来算 MD5；
* ``build()`` —— 由调用方的 ``--vault-root`` 决定用哪个后端：
  ``ftp://`` 前缀 → FTP；其余 → 本地目录。
  **P0-4 空壳防线**：连接配置声明 ``MUP_VAULT_KIND=ftp`` 时，本地目录一律拒绝，
  避免把内网空壳 ``local_*`` 当成有效写目标。

journal 协作
------------
``journaled_write`` / ``journaled_write_file`` 在写之前把撤销面记进
``mup_file_journal``（本地路径或 FTP 对象），失败时写者调 ``journal.rollback()``。
FTP 覆盖写会先把远端旧字节下载到本地备份目录，再记 replace；没有备份目录时
拒绝覆盖（fail-closed）。口令永远只经 ``MUP_FTP_PW`` / ``MUP_FTP_PW_FILE``。
"""
from __future__ import annotations

import hashlib
import os
import shutil
from pathlib import Path
from typing import Any, Optional
from urllib.parse import quote

KIND_LOCAL = "local"
KIND_FTP = "ftp"

# 连接配置声明的 vault 类型（mup_profiles.apply_profile 写入）。
KIND_ENV = "MUP_VAULT_KIND"
# FTP 写后校验是否 RETR 回来算 MD5（默认只做 SIZE；bytes/1/true 开启）。
VERIFY_ENV = "MUP_FTP_VERIFY"

_TRUTHY = ("1", "true", "yes", "on", "bytes", "md5")


class VaultError(RuntimeError):
    """vault 后端错误基类。"""


class VaultConfigError(VaultError):
    """vault 配置/输入错误（缺根、URI 非法、空壳被声明为 FTP 等）。"""


class VaultWriteError(VaultError):
    """写入/删除/读取失败。"""


class VaultVerifyError(VaultError):
    """写后校验失败（远端缺失、SIZE 不符、MD5 不符）。"""


def is_ftp_uri(value) -> bool:
    """``ftp://`` 前缀判定；不把 Windows 路径误判成 URI。"""
    return str(value or "").strip().lower().startswith("ftp://")


def verify_bytes_enabled(env: Optional[dict[str, str]] = None) -> bool:
    """FTP 写后是否做字节级（MD5）校验；默认只做 SIZE。"""
    source = os.environ if env is None else env
    return str(source.get(VERIFY_ENV) or "").strip().lower() in _TRUTHY


def _md5_hex(value) -> str:
    """接受 MD5 原始字节或十六进制串，统一成大写 hex。"""
    if isinstance(value, (bytes, bytearray)):
        return bytes(value).hex().upper()
    return str(value or "").strip().upper()


class LocalVault:
    """本地/共享目录 vault（与旧写者 ``Path(vault_root)`` 语义一致）。"""

    kind = KIND_LOCAL

    def __init__(self, root):
        self.root = Path(os.path.realpath(os.path.abspath(str(root))))

    def describe(self) -> dict[str, Any]:
        return {"kind": KIND_LOCAL, "root": str(self.root)}

    def uri_for(self, rel) -> str:
        return str(self.local_path(rel))

    def local_path(self, rel) -> Path:
        return self.root / str(rel)

    def exists(self, rel) -> bool:
        return self.local_path(rel).is_file()

    def size(self, rel) -> Optional[int]:
        path = self.local_path(rel)
        try:
            return path.stat().st_size if path.is_file() else None
        except OSError:
            return None

    def read(self, rel) -> bytes:
        return self.local_path(rel).read_bytes()

    def read_to_file(self, rel, dest) -> int:
        """复制到本地目标（同目录临时文件 + 原子替换；失败不留半截）。"""
        source = self.local_path(rel)
        target = Path(str(dest))
        if not source.is_file():
            raise VaultWriteError(f"vault 文件缺失: {source}")
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(target.name + ".part")
        try:
            shutil.copyfile(str(source), str(tmp))
            os.replace(str(tmp), str(target))
        finally:
            if tmp.exists():
                try:
                    tmp.unlink()
                except OSError:
                    pass
        return target.stat().st_size

    def write(self, rel, payload: bytes) -> int:
        target = self.local_path(rel)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(payload)
        return len(payload)

    def write_file(self, rel, source_path) -> int:
        target = self.local_path(rel)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(str(source_path), str(target))
        return target.stat().st_size

    def verify(self, rel, expect_size=None, expect_md5=None, deep=True) -> dict:
        target = self.local_path(rel)
        if not target.is_file():
            raise VaultVerifyError(f"vault 文件缺失: {target}")
        size = target.stat().st_size
        note = {"kind": KIND_LOCAL, "path": str(target), "size": size,
                "md5": None, "md5_checked": False}
        if expect_size is not None and int(size) != int(expect_size):
            raise VaultVerifyError(
                f"vault 文件大小不一致: got={size} want={int(expect_size)}")
        want_md5 = _md5_hex(expect_md5)
        if want_md5:
            # 分块读：大 tif 不进内存（原先 terrain 用 _md5_file_chunked 就是为此）。
            digest = hashlib.md5()
            with target.open("rb") as handle:
                while True:
                    block = handle.read(1 << 20)
                    if not block:
                        break
                    digest.update(block)
            actual = digest.hexdigest().upper()
            note["md5"] = actual
            note["md5_checked"] = True
            if actual != want_md5:
                raise VaultVerifyError("vault 文件 MD5 与源不一致")
        return note

    def delete(self, rel) -> bool:
        target = self.local_path(rel)
        if not target.exists():
            return False
        target.unlink()
        return True

    def close(self) -> None:
        return None


class FtpVaultBackend:
    """FTP 扁平根 vault 的可写后端（拍平规则归 ``mup_ftp_vault``）。"""

    kind = KIND_FTP

    def __init__(self, uri, password: str = "", *, timeout=None,
                 ftp_factory=None):
        import mup_ftp_vault as mfv   # 惰性导入：避免 mup_send_host 的导入环

        try:
            self.target = mfv.parse_vault_uri(uri)
        except mfv.FtpVaultConfigError as exc:
            raise VaultConfigError(str(exc)) from exc
        kwargs = {}
        if timeout is not None:
            kwargs["timeout"] = timeout
        if ftp_factory is not None:
            kwargs["ftp_factory"] = ftp_factory
        try:
            self._client = mfv.FtpVault(self.target, password, **kwargs)
        except mfv.FtpVaultConfigError as exc:
            # FtpVaultConfigError 是 ValueError，不是本地 VaultError；不归一化会
            # 绕过写者的 VaultConfigError 结构化失败面（2026-11-25 FTP 口令实测）。
            raise VaultConfigError(str(exc)) from exc
        self._mfv = mfv

    # -- 身份与描述 ------------------------------------------------------
    def describe(self) -> dict[str, Any]:
        return {"kind": KIND_FTP, "uri": self.target.public_uri,
                "user": self.target.username}

    def journal_descriptor(self) -> dict[str, Any]:
        """写进 journal 的连接信息（**不含口令**）。"""
        return {"host": self.target.host, "port": int(self.target.port),
                "username": self.target.username}

    def uri_for(self, rel) -> str:
        flat = self._mfv.flat_rel(str(rel))
        return "{}{}".format(self.target.public_uri + "/", flat)

    # -- 基本操作 --------------------------------------------------------
    def _wrap(self, exc, prefix):
        if isinstance(exc, self._mfv.FtpVaultMismatch):
            return VaultVerifyError("{}：{}".format(prefix, exc))
        return VaultWriteError("{}：{}".format(prefix, exc))

    def exists(self, rel) -> bool:
        try:
            return self._client.exists(str(rel))
        except self._mfv.FtpVaultError as exc:
            raise self._wrap(exc, "FTP 存在性检查失败") from exc

    def size(self, rel) -> Optional[int]:
        try:
            return self._client.size(str(rel))
        except self._mfv.FtpVaultNotFound:
            return None
        except self._mfv.FtpVaultError as exc:
            raise self._wrap(exc, "FTP SIZE 失败") from exc

    def read(self, rel) -> bytes:
        try:
            return self._client.download_bytes(str(rel))
        except self._mfv.FtpVaultError as exc:
            raise self._wrap(exc, "FTP 读取失败") from exc

    def read_to_file(self, rel, dest) -> int:
        """流式下载到本地目标（不吃内存；FtpVault.download 自带 SIZE 对账）。"""
        target = Path(str(dest))
        target.parent.mkdir(parents=True, exist_ok=True)
        try:
            self._client.download(str(rel), str(target))
        except self._mfv.FtpVaultError as exc:
            raise self._wrap(exc, "FTP 下载失败") from exc
        return target.stat().st_size

    def write(self, rel, payload: bytes) -> int:
        try:
            return self._client.upload(str(rel), payload)
        except self._mfv.FtpVaultError as exc:
            raise self._wrap(exc, "FTP 上传失败") from exc

    def write_file(self, rel, source_path) -> int:
        try:
            return self._client.upload_file(str(rel), source_path)
        except self._mfv.FtpVaultError as exc:
            raise self._wrap(exc, "FTP 上传失败") from exc

    def verify(self, rel, expect_size=None, expect_md5=None, deep=False) -> dict:
        try:
            note = self._client.verify_remote(
                str(rel),
                expect_size=expect_size,
                expect_md5_hex=_md5_hex(expect_md5) or None,
                deep=bool(deep))
        except self._mfv.FtpVaultNotFound as exc:
            raise VaultVerifyError(f"vault 远端文件缺失: {rel}") from exc
        except self._mfv.FtpVaultError as exc:
            raise self._wrap(exc, "FTP 写后校验失败") from exc
        note["kind"] = KIND_FTP
        return note

    def delete(self, rel) -> bool:
        try:
            return self._client.delete(str(rel))
        except self._mfv.FtpVaultError as exc:
            raise self._wrap(exc, "FTP 删除失败") from exc

    def close(self) -> None:
        self._client.close()


def ftp_backend(host, port, username="", *, env=None, timeout=None,
                ftp_factory=None) -> FtpVaultBackend:
    """从 journal 记录的三元组重建 FTP 后端（口令从环境变量取）。"""
    import mup_ftp_vault as mfv

    authority = "{}:{}".format(host, int(port))
    if username:
        authority = "{}@{}".format(quote(str(username), safe=""), authority)
    password = mfv.resolve_password(env)
    return FtpVaultBackend("ftp://" + authority, password, timeout=timeout,
                           ftp_factory=ftp_factory)


def build(value, *, env=None, require_dir=False, require_local=False,
          ftp_factory=None, timeout=None):
    """把 ``--vault-root`` 的值解析成写后端。

    * ``ftp://`` → ``FtpVaultBackend``（口令经 MUP_FTP_PW / MUP_FTP_PW_FILE）；
    * 其他 → ``LocalVault``；``require_dir`` 时必须是已存在目录；
    * ``MUP_VAULT_KIND=ftp``（连接配置声明 FTP）时，本地路径一律拒绝——内网
      ``local_*`` 是登录时新建的空壳，字节写进去 MUP 永远读不到（P0-4）。
    """
    if isinstance(value, (LocalVault, FtpVaultBackend)):
        return value
    text = str(value or "").strip()
    if not text:
        raise VaultConfigError(
            "缺少 vault 根：文件只允许写入显式指定的 vault（本地目录或 ftp:// URI）")
    source = os.environ if env is None else env
    if is_ftp_uri(text):
        if require_local:
            raise VaultConfigError(
                "该操作需要本地 vault（文件已经/必须在本机）：当前给的是 FTP 地址 "
                + text)
        import mup_ftp_vault as mfv
        try:
            password = mfv.resolve_password(source)
        except mfv.FtpVaultConfigError as exc:
            # 口令文件缺失/为空属于配置错误：归一成 VaultConfigError，写者才能
            # 按结构化失败返回（移动/删除/etc），而不是裸 ValueError 崩掉 CLI。
            raise VaultConfigError(str(exc)) from exc
        return FtpVaultBackend(text, password, timeout=timeout,
                               ftp_factory=ftp_factory)
    kind_hint = str(source.get(KIND_ENV) or "").strip().lower()
    if kind_hint == KIND_FTP:
        raise VaultConfigError(
            "连接配置声明的 vault 是 FTP（{}={}），但 --vault-root 给的是本地路径 {}；"
            "本地目录不是有效写目标（内网 local_* 只是空壳），请改传 ftp:// URI"
            .format(KIND_ENV, KIND_FTP, text))
    root = Path(text)
    if require_dir and not root.is_dir():
        raise VaultConfigError(f"vault root 不存在: {text}")
    return LocalVault(root)


def sha256_bytes(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


def _sha256_file(path) -> str:
    digest = hashlib.sha256()
    with open(str(path), "rb") as handle:
        while True:
            block = handle.read(1 << 20)
            if not block:
                break
            digest.update(block)
    return digest.hexdigest()


def _journal_before_write(backend, rel, *, journal, owner, digest, size,
                          backup_dir):
    """写盘/上传**之前**落 journal：中断后按 journal 撤文件时条目仍然完整。

    本地覆盖写的备份目录必须落在 vault 根内（journal 的越界校验）；
    未显式给时由 journal 用 ``root/.mup_file_journal_backups``。
    FTP 没有远端目录概念，覆盖前的旧字节默认备份到 journal 同目录。
    """
    if journal is None:
        return
    if backend.kind == KIND_LOCAL:
        journal.record_write(
            backend.local_path(rel), owner=owner, root=backend.root,
            digest=digest,
            backup_dir=(Path(backup_dir) if backup_dir is not None else None))
        return
    descriptor = backend.journal_descriptor()
    if not backend.exists(rel):
        journal.record_ftp_create(
            rel=str(rel), owner=owner, ftp=descriptor, digest=digest,
            size=size)
        return
    prior = backend.read(rel)
    target_backup = (Path(backup_dir) if backup_dir is not None
                     else Path(journal.path).parent)
    journal.record_ftp_replace(
        rel=str(rel), owner=owner, ftp=descriptor, digest=digest,
        size=size, prior_bytes=prior, backup_dir=target_backup)


def journaled_write(backend, rel, payload: bytes, *, journal=None, owner: str,
                    backup_dir=None) -> dict:
    """写字节（可选 journal）；返回本次写入的摘要。

    journal 记录先落盘、再上传：中断后按 journal 撤文件时，远端条目仍然完整。
    FTP 覆盖写会把远端旧字节先下载到 ``backup_dir``（默认 journal 同目录）留底。
    """
    digest = sha256_bytes(payload)
    size = len(payload)
    note = {"backend": backend.kind, "rel": str(rel), "size": size,
            "sha256": digest, "journaled": journal is not None}
    _journal_before_write(backend, rel, journal=journal, owner=owner,
                          digest=digest, size=size, backup_dir=backup_dir)
    backend.write(rel, payload)
    return note


def journaled_write_file(backend, rel, source_path, *, journal=None,
                         owner: str, backup_dir=None) -> dict:
    """写本地文件（大 tif/分幅不进内存），语义同 ``journaled_write``。"""
    source = Path(str(source_path))
    if not source.is_file():
        raise VaultWriteError(f"待写入文件不存在: {source}")
    digest = _sha256_file(source)
    size = source.stat().st_size
    note = {"backend": backend.kind, "rel": str(rel), "size": size,
            "sha256": digest, "journaled": journal is not None}
    _journal_before_write(backend, rel, journal=journal, owner=owner,
                          digest=digest, size=size, backup_dir=backup_dir)
    backend.write_file(rel, source)
    return note


def probe_exists(backend, rel) -> dict:
    """存在性探测的结构化出口：``{"exists": bool|None, "error": str|None, "uri": str|None}``。

    后端故障（FTP 连接/认证失败等）在这里折成 ``error``，不向上抛裸异常：写者
    CLI 必须把它变成结构化 ImportResult；裸崩会让编排器只拿到空 stdout，manifest
    里只剩「接口退出码 1：」（2026-11-25 内网 terrain FTP 实测）。
    """
    try:
        uri = backend.uri_for(rel)
    except (VaultError, OSError):
        uri = None
    try:
        exists = bool(backend.exists(rel))
    except (VaultError, OSError) as exc:
        return {"exists": None, "error": str(exc) or type(exc).__name__, "uri": uri}
    return {"exists": exists, "error": None, "uri": uri}


def probe_file(backend, rel, source_path) -> dict:
    """只读探测「目标相对路径是否已有文件」——运行前预检的唯一口径。

    不读文件内容（FTP 只发 SIZE），只回报结构化事实，由调用方决定
    fail / skip / replace。``size_matches`` 为 None 表示拿不到目标大小
    （存在但读不到），此时不能据此接受「跳过上传」。后端故障写进 ``error``，
    不抛裸异常（预检与写者都要能结构化收口）。
    """
    source = Path(str(source_path))
    try:
        source_size = int(source.stat().st_size)
    except OSError as exc:
        raise VaultWriteError(f"待写入文件不可读: {source}: {exc}") from exc
    probed = probe_exists(backend, rel)
    note = {"rel": str(rel), "uri": probed["uri"] or str(rel),
            "kind": backend.kind, "exists": bool(probed["exists"]), "size": None,
            "source_size": source_size, "size_matches": None}
    if probed["error"] is not None:
        note["error"] = probed["error"]
        return note
    if not note["exists"]:
        return note
    try:
        verified = backend.verify(rel, deep=False)
        raw = verified.get("size")
        note["size"] = int(raw) if raw is not None else None
    except (VaultError, OSError) as exc:
        note["error"] = str(exc)
    if note["size"] is not None:
        note["size_matches"] = note["size"] == source_size
    return note


__all__ = [
    "KIND_LOCAL",
    "KIND_FTP",
    "KIND_ENV",
    "VERIFY_ENV",
    "VaultError",
    "VaultConfigError",
    "VaultWriteError",
    "VaultVerifyError",
    "is_ftp_uri",
    "verify_bytes_enabled",
    "LocalVault",
    "FtpVaultBackend",
    "ftp_backend",
    "build",
    "journaled_write",
    "journaled_write_file",
    "probe_exists",
    "probe_file",
]
