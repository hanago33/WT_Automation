# encoding: utf-8
"""MUP FTP Vault 适配层 —— 读写原语与只读诊断探针（纯 stdlib）。

定位
----
内网 MUP 是「服务器库 + FTP vault」形态：SQL Server 的 ``Files`` 表只有元数据，
真实字节在 ``ftp://newftpuser@10.102.96.50:21``（2026-11-23 起，原 ``.59`` 已废弃）。
结果文件读取已由 ``mup_result_fetch`` 走宿主 ``MTDFileObject.Resolve``/``Save``
完成，本模块**不替代**它；这里提供纯 Python FTP 原语，供：

1. 只读诊断：确认某相对路径在 vault 上是否存在、字节数、mtime；
2. 资源写者（weather/terrain/roughness）把主数据字节上传到 FTP vault：
   ``upload`` / ``upload_file`` / ``verify_remote`` / ``delete``（Python API）。

只读 CLI、可写 API
------------------
``python mup_ftp_vault.py probe ...`` 仍是**只读探针**：CLI 不暴露上传/删除/改名
入口，只发 ``TYPE I`` + ``SIZE``/``MDTM``/``NLST``/``RETR``。写命令只经
``FtpVault.upload`` / ``upload_file`` / ``delete`` 这些 Python 方法暴露给资源写者
（``mup_vault_write``），并由写者结合文件 journal 做撤销。连接只登录、设被动模式、
设二进制传输类型，不执行站点级管理命令。

上传后的校验口径：``SIZE`` 必须等于本地字节数；``verify_remote(deep=True)`` 再
``RETR`` 回来算 MD5 对账（默认由 ``MUP_FTP_VERIFY=bytes`` 开启；默认只做 ``SIZE``，
与内网 P0-3「SIZE + 可选字节校验」同口径）。删除前同样先对账，绝不盲删。

> FileZilla Server 在 ASCII 传输模式下会拒绝 ``SIZE``（550
> ``SIZE not allowed in ASCII mode``），而 probe/download 都先发 ``SIZE``；
> 因此登录并 ``set_pasv`` 之后必须立刻 ``TYPE I``，失败按 ``FtpVaultError``
> 处理，不继续探针。

拍平规则（vault 是纯扁平根）
---------------------------
实测：vault 根 **0 个目录、约 65.4 万个文件**。DB ``Files.Path`` 的相对路径到
FTP 名字的映射是「目录分隔符 ``\\`` 或 ``/`` → ``_``，级联保留」：

    SYNTHESIS_FILES\\c3b8bc02-..._synthesis_3.wrp  ->  SYNTHESIS_FILES_c3b8bc02-..._synthesis_3.wrp
    DATAFILES\\OROGRAPHY\\x.tif                     ->  DATAFILES_OROGRAPHY_x.tif
    DATAFILES\\ROUGHNESS\\x.tif                     ->  DATAFILES_ROUGHNESS_x.tif

**不做反向反解**：``_`` 本身有歧义（``DATAFILES_OROGRAPHY_x.tif`` 可能是
``DATAFILES\\OROGRAPHY\\x.tif``，也可能是 ``DATAFILES_OROGRAPHY\\x.tif``），
反向拆名不唯一。枚举只接受调用方给出的显式前缀（如 ``SYNTHESIS_FILES_``）。

连接配置
--------
URI 优先级（前者优先）：

1. ``--vault-uri``
2. ``MUP_FTP_URI``
3. ``MUP_SEND_VAULT_URI``
4. ``MUP_VAULT_URI``

后两项复用 ``mup_send_host.resolve_vault_uri``（不复制优先级逻辑）。URI 形如
``ftp://user@host:21``，可无 user；**拒绝内嵌口令的 URI**（``ftp://user:pw@host``），
错误文本不回显该串。

口令来源（绝不进 argv / 日志 / 异常 / receipt）：

- ``MUP_FTP_PW``（内联，优先）；或
- ``MUP_FTP_PW_FILE``（首行，去掉行尾换行）；都未设 → 匿名/空口令。

连接固定 UTF-8；若服务器编码不兼容（``UnicodeDecodeError``/``UnicodeEncodeError``），
先关闭再按 ``latin-1`` 安全回退，实际使用的 encoding 写进 receipt（不猜、不静默）。

用法
----
    # 单文件存在性 + 期望字节数（内联等号语法）
    py -3.11 mup_ftp_vault.py probe \\
        --file "SYNTHESIS_FILES\\\\c3b8bc02-..._synthesis_3.wrp=1080108" --json

    # 单文件 + --expect-size
    py -3.11 mup_ftp_vault.py probe \\
        --file "SYNTHESIS_FILES\\\\c3b8bc02-..._synthesis_3.wrp" \\
        --expect-size 1080108 --json

    # 显式前缀枚举（只读；limit 上限 2000）
    py -3.11 mup_ftp_vault.py probe --list-prefix SYNTHESIS_FILES_ --limit 20 --json

退出码：0 全部通过；2 配置/输入错误；1 运行错误、文件不存在或大小不符。

已知边界
--------
- vault 无目录，FTP 根由服务端账号 Home 决定，URI 不接受路径段；
- 约 65.4 万文件：禁止对根做无界全量列举，``list_prefix`` 必须带显式前缀；
- ``10.102.96.50`` 的 445/SMB 关闭，不能挂 UNC；``.59`` 的 vault 已废弃，不要参考；
- 写 API 不改变拍平规则，也不做反向反解；删除前必须按记录字节对账。
"""
from __future__ import annotations

import argparse
import ftplib
import hashlib
import io
import json
import os
import re
import sys
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import unquote, urlsplit

import mup_send_host as msh

__all__ = [
    "RECEIPT_SCHEMA",
    "EXIT_OK",
    "EXIT_RUNTIME",
    "EXIT_CONFIG",
    "DEFAULT_TIMEOUT_SECONDS",
    "DEFAULT_LIST_LIMIT",
    "MAX_LIST_LIMIT",
    "FtpVaultConfigError",
    "FtpVaultError",
    "FtpVaultNotFound",
    "FtpVaultMismatch",
    "VaultTarget",
    "flat_rel",
    "parse_vault_uri",
    "resolve_target_uri",
    "read_password_file",
    "resolve_password",
    "FtpVault",
    "probe",
    "main",
]

RECEIPT_SCHEMA = "mup-ftp-vault-probe/1"

EXIT_OK = 0
EXIT_RUNTIME = 1
EXIT_CONFIG = 2

DEFAULT_TIMEOUT_SECONDS = 30.0
DEFAULT_LIST_LIMIT = 200
MAX_LIST_LIMIT = 2000
DEFAULT_FTP_PORT = 21

# 服务器编码回退链：先 UTF-8；不兼容时退到 latin-1（单字节可逆，不猜含义）。
ENCODING_CHAIN = ("utf-8", "latin-1")

_URI_ENV = "MUP_FTP_URI"
_PW_ENV_INLINE = "MUP_FTP_PW"
_PW_ENV_FILE = "MUP_FTP_PW_FILE"

_DRIVE_RE = re.compile(r"^[A-Za-z]:")
_SEP_RE = re.compile(r"[\\/]")
_MDTM_RE = re.compile(r"^(\d{14})(?:\.\d+)?$")
_ERROR_CODE_RE = re.compile(r"^([0-9]{3})")


# ---------------------------------------------------------------------------
# 异常
# ---------------------------------------------------------------------------
class FtpVaultConfigError(ValueError):
    """配置/输入错误（URI、口令来源、拍平路径、limit 等）：CLI 退出码 2。"""


class FtpVaultError(RuntimeError):
    """FTP 连接或命令运行错误：CLI 退出码 1。"""


class FtpVaultNotFound(FtpVaultError):
    """vault 上不存在该文件（SIZE/MDTM 返回 550）。"""


class FtpVaultMismatch(FtpVaultError):
    """远端字节数与期望不符（上传后 SIZE、下载后字节数、MD5 对账失败）。"""


# ---------------------------------------------------------------------------
# URI 与凭据
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class VaultTarget:
    """解析后的 vault 连接目标（不含口令，可安全进 receipt）。"""

    host: str
    port: int
    username: str

    @property
    def public_uri(self):
        """脱敏 URI：``ftp://host:port``，绝不带 userinfo。"""
        host = self.host
        if ":" in host and not host.startswith("["):
            host = "[" + host + "]"
        return "ftp://{}:{}".format(host, self.port)


def parse_vault_uri(uri):
    """解析 ``ftp://[user@]host[:port][/]``；带口令的 URI 直接拒绝。

    错误信息固定措辞，不回显原始 URI（避免把内嵌口令带进异常/receipt）。
    """
    text = str(uri or "").strip()
    if not text:
        raise FtpVaultConfigError("vault URI 为空")
    for ch in text:
        if ch.isspace() or ord(ch) < 32 or ord(ch) == 127:
            raise FtpVaultConfigError("vault URI 含空白或控制字符")
    try:
        parts = urlsplit(text)
    except ValueError:
        raise FtpVaultConfigError("vault URI 形状非法（无法解析）")
    if parts.scheme.lower() != "ftp":
        raise FtpVaultConfigError(
            "vault URI 只支持 ftp:// 方案（当前不是 ftp）")
    if parts.query or parts.fragment:
        raise FtpVaultConfigError("vault URI 不接受 query/fragment")
    if parts.path not in ("", "/"):
        raise FtpVaultConfigError(
            "vault URI 不接受路径段：vault 根由服务端账号 Home 决定")
    netloc = parts.netloc
    userinfo = ""
    if "@" in netloc:
        userinfo = netloc.rpartition("@")[0]
    if ":" in userinfo:
        # 不做任何回显：连用户名也不打印，避免拼回完整 userinfo。
        raise FtpVaultConfigError(
            "拒绝带口令的 vault URI：口令只能经 MUP_FTP_PW / MUP_FTP_PW_FILE 提供")
    try:
        host = parts.hostname or ""
        port = parts.port
    except ValueError:
        raise FtpVaultConfigError("vault URI 的主机或端口非法")
    if not host:
        raise FtpVaultConfigError("vault URI 缺少主机")
    username = unquote(userinfo) if userinfo else ""
    if username:
        for ch in username:
            if ch.isspace() or ord(ch) < 32 or ord(ch) == 127:
                raise FtpVaultConfigError("vault URI 的用户名含空白或控制字符")
        if ":" in username:
            # 百分号编码冒号也不接受：避免把 user:password 形状交给登录命令。
            raise FtpVaultConfigError(
                "拒绝带口令的 vault URI：用户名不得含冒号")
    return VaultTarget(host=host,
                       port=int(port or DEFAULT_FTP_PORT),
                       username=username)


def _first_env(env, names):
    """按序取第一个非空环境变量值（普通配置，可安全 strip）。"""
    for name in names:
        raw = env.get(name)
        if raw is not None and raw.strip() != "":
            return raw.strip()
    return ""


def resolve_target_uri(cli_uri=None, env=None):
    """URI 优先级：``--vault-uri`` > ``MUP_FTP_URI`` > resolve_vault_uri 两项。"""
    env = os.environ if env is None else env
    text = str(cli_uri or "").strip()
    if text:
        return text
    text = _first_env(env, (_URI_ENV,))
    if text:
        return text
    text = msh.resolve_vault_uri(env)
    if text:
        return text
    raise FtpVaultConfigError(
        "未配置 vault URI：请用 --vault-uri，或设置 MUP_FTP_URI / "
        "MUP_SEND_VAULT_URI / MUP_VAULT_URI")


def read_password_file(path):
    """口令文件首行（去掉行尾换行，不 strip 其他空白）；fail-closed。"""
    file_path = Path(str(path))
    if not file_path.exists():
        raise FtpVaultConfigError(
            "MUP_FTP_PW_FILE 不存在：{}".format(file_path))
    if not file_path.is_file():
        raise FtpVaultConfigError(
            "MUP_FTP_PW_FILE 不是文件：{}".format(file_path))
    try:
        with file_path.open("r", encoding="utf-8-sig", newline="") as handle:
            line = handle.readline()
    except UnicodeDecodeError:
        raise FtpVaultConfigError(
            "MUP_FTP_PW_FILE 不是有效 UTF-8：{}".format(file_path))
    except OSError as exc:
        raise FtpVaultConfigError(
            "读取 MUP_FTP_PW_FILE 失败：{}（{}）".format(file_path, exc))
    line = line.rstrip("\r\n")
    if line == "":
        raise FtpVaultConfigError(
            "MUP_FTP_PW_FILE 首行为空：{}".format(file_path))
    return line


def resolve_password(env=None):
    """口令：``MUP_FTP_PW`` 内联优先，其次 ``MUP_FTP_PW_FILE`` 首行，否则空串。"""
    env = os.environ if env is None else env
    inline = env.get(_PW_ENV_INLINE)
    if inline:
        return inline
    path = _first_env(env, (_PW_ENV_FILE,))
    if path:
        return read_password_file(path)
    return ""


# ---------------------------------------------------------------------------
# 拍平规则
# ---------------------------------------------------------------------------
def flat_rel(rel):
    """把 DB 相对路径拍平成 FTP vault 的扁平文件名（``\\`` / ``/`` → ``_``）。

    拒绝：空串、首尾空白、控制字符、绝对路径、盘符、``.``/``..``/空段。
    不做反向反解（``_`` 有歧义）。
    """
    if not isinstance(rel, str):
        raise FtpVaultConfigError("相对路径必须是字符串")
    text = rel
    if text == "":
        raise FtpVaultConfigError("相对路径不得为空")
    if text != text.strip():
        raise FtpVaultConfigError("相对路径首尾不得含空白")
    for ch in text:
        if ord(ch) < 32 or ord(ch) == 127:
            raise FtpVaultConfigError("相对路径含控制字符")
    if text.startswith("\\") or text.startswith("/"):
        raise FtpVaultConfigError("相对路径不得是绝对路径")
    if _DRIVE_RE.match(text):
        raise FtpVaultConfigError("相对路径不得带盘符")
    for segment in _SEP_RE.split(text):
        if segment == "":
            raise FtpVaultConfigError("相对路径含空段（连续或尾随分隔符）")
        if segment in (".", ".."):
            raise FtpVaultConfigError("相对路径不得含 . 或 .. 段")
    return text.replace("\\", "_").replace("/", "_")


def _flat_prefix(prefix):
    """校验调用方给的显式前缀：必须是已拍平名字（不得含分隔符）。"""
    if not isinstance(prefix, str):
        raise FtpVaultConfigError("list 前缀必须是字符串")
    text = prefix
    if text == "":
        raise FtpVaultConfigError("list 前缀不得为空")
    if text != text.strip():
        raise FtpVaultConfigError("list 前缀首尾不得含空白")
    for ch in text:
        if ord(ch) < 32 or ord(ch) == 127:
            raise FtpVaultConfigError("list 前缀含控制字符")
    if "\\" in text or "/" in text:
        raise FtpVaultConfigError(
            "list 前缀必须是拍平后的显式前缀（不得含目录分隔符）")
    if "*" in text or "?" in text:
        raise FtpVaultConfigError(
            "list 前缀不得含通配符 * 或 ?（必须是显式前缀）")
    if text.startswith(".") or text in (".", ".."):
        raise FtpVaultConfigError("list 前缀不得以 . 开头")
    return text


def _check_limit(limit):
    try:
        value = int(limit)
    except (TypeError, ValueError):
        raise FtpVaultConfigError("limit 必须是整数")
    if value <= 0:
        raise FtpVaultConfigError("limit 必须是正整数")
    return min(value, MAX_LIST_LIMIT)


def _check_expected_size(value):
    try:
        size = int(value)
    except (TypeError, ValueError):
        raise FtpVaultConfigError("期望字节数必须是整数")
    if size < 0:
        raise FtpVaultConfigError("期望字节数不得为负")
    return size


def _error_code(exc):
    match = _ERROR_CODE_RE.match(str(exc))
    return match.group(1) if match else ""


# ---------------------------------------------------------------------------
# FTP 只读客户端
# ---------------------------------------------------------------------------
class _StopListing(Exception):
    """内部信号：已达到 limit，提前停止读取 NLST 数据流。"""


class FtpVault:
    """MUP vault 的只读 FTP 客户端（TYPE I / SIZE / MDTM / NLST / RETR）。

    连接懒建立；``with FtpVault(...) as vault:`` 进入即连接、退出即关闭。
    ``ftp_factory`` 仅用于测试注入（默认 ``ftplib.FTP``），签名须接受
    ``timeout`` 与 ``encoding`` 关键字。
    """

    def __init__(self, target, password="", *, timeout=DEFAULT_TIMEOUT_SECONDS,
                 passive=True, encoding_chain=ENCODING_CHAIN, ftp_factory=None):
        if not isinstance(target, VaultTarget):
            raise FtpVaultConfigError("target 必须是 VaultTarget")
        self.target = target
        try:
            self.timeout = float(timeout)
        except (TypeError, ValueError):
            raise FtpVaultConfigError("超时必须是数字")
        if self.timeout <= 0:
            raise FtpVaultConfigError("超时必须大于 0")
        self.passive = bool(passive)
        self._password = str(password or "")
        self._secrets = [self._password] if self._password else []
        if self._password and not target.username:
            raise FtpVaultConfigError(
                "配置了口令但 vault URI 未含用户名：拒绝向空用户名发送口令")
        self._encoding_chain = tuple(encoding_chain)
        self._encoding_index = 0
        self._ftp_factory = ftplib.FTP if ftp_factory is None else ftp_factory
        self._ftp = None
        self.encoding = ""
        # 最近一次成功使用的编码；close() 不重置，供 receipt 记录真实值。
        self.encoding_used = ""

    # -- 生命周期 --------------------------------------------------------
    @property
    def is_open(self):
        return self._ftp is not None

    def connect(self):
        """建立并登录连接（幂等）；失败抛 ``FtpVaultError``。"""
        self._open()
        return self

    def _open(self):
        if self._ftp is not None:
            return self._ftp
        while self._encoding_index < len(self._encoding_chain):
            encoding = self._encoding_chain[self._encoding_index]
            ftp = None
            try:
                ftp = self._ftp_factory(timeout=self.timeout, encoding=encoding)
                ftp.connect(self.target.host, self.target.port)
                if self.target.username:
                    ftp.login(self.target.username, self._password)
                else:
                    ftp.login()
                ftp.set_pasv(self.passive)
                # FileZilla Server 在 ASCII 传输模式下会拒绝 SIZE
                # （550 'SIZE not allowed in ASCII mode'），而 probe/download
                # 都先发 SIZE。登录后立刻切二进制传输类型（只改传输类型，
                # 不写服务器内容），再标记连接可用。
                try:
                    ftp.voidcmd("TYPE I")
                except ftplib.all_errors as exc:
                    self._safe_close(ftp)
                    raise FtpVaultError(
                        self._message(
                            "连接 vault 失败（{}）：TYPE I 被拒绝".format(
                                self.target.public_uri), exc))
                self._ftp = ftp
                self.encoding = encoding
                self.encoding_used = encoding
                return ftp
            except (UnicodeDecodeError, UnicodeEncodeError):
                self._safe_close(ftp)
                self._encoding_index += 1
                continue
            except ftplib.all_errors as exc:
                self._safe_close(ftp)
                raise FtpVaultError(
                    self._message("连接 vault 失败（{}）".format(
                        self.target.public_uri), exc))
        raise FtpVaultError(
            "连接 vault 失败：服务器与所有安全回退编码均不兼容")

    def _downgrade_encoding(self):
        """命令期编码不兼容：关连接、换下一种编码；无回退时返回 False。"""
        self.close()
        self._encoding_index += 1
        return self._encoding_index < len(self._encoding_chain)

    def close(self):
        """关闭控制连接（可重复调用）。"""
        if self._ftp is not None:
            self._safe_close(self._ftp)
            self._ftp = None
            self.encoding = ""

    def __enter__(self):
        self.connect()
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()
        return False

    @staticmethod
    def _safe_close(ftp):
        if ftp is None:
            return
        try:
            ftp.quit()
            return
        except Exception:  # 半连接/已被服务器关闭：退化为 close
            pass
        try:
            ftp.close()
        except Exception:
            pass

    def _message(self, prefix, exc):
        """统一错误文本：过 ``redact_text``，绝不带口令或完整 userinfo。

        口令字面量无论长短都再替换一次：``redact_text`` 为防误伤只替换
        ``>= 4`` 字符的秘密，而错误文本的红线是无条件不出现口令。
        """
        text = msh.redact_text(prefix + "：" + str(exc), self._secrets)
        for secret in self._secrets:
            if secret:
                text = text.replace(secret, msh.REDACTED)
        return text

    # -- 只读原语 --------------------------------------------------------
    def _size_flat(self, flat):
        ftp = self._open()
        try:
            value = ftp.size(flat)
        except (UnicodeDecodeError, UnicodeEncodeError) as exc:
            if self._downgrade_encoding():
                return self._size_flat(flat)
            raise FtpVaultError(
                self._message("SIZE 编码不兼容：{}".format(flat), exc))
        except ftplib.error_perm as exc:
            if _error_code(exc) == "550":
                raise FtpVaultNotFound(
                    "vault 中不存在：{}".format(flat))
            raise FtpVaultError(
                self._message("SIZE 失败：{}".format(flat), exc))
        except ftplib.all_errors as exc:
            raise FtpVaultError(
                self._message("SIZE 失败：{}".format(flat), exc))
        if value is None:
            raise FtpVaultError(
                "SIZE 未返回字节数：{}".format(flat))
        try:
            return int(value)
        except (TypeError, ValueError):
            raise FtpVaultError(
                "SIZE 返回非整数值：{}".format(flat))

    def exists(self, rel):
        """``SIZE`` 成功即存在；550 视为不存在；其他错误抛 typed error。"""
        flat = flat_rel(rel)
        try:
            self._size_flat(flat)
        except FtpVaultNotFound:
            return False
        return True

    def _md5_flat(self, flat):
        """``RETR`` 流式计算 MD5，返回 ``(hexdigest, 实际字节数)``。

        大文件（地形 531MB）不进内存：按 64KB 块喂给 hashlib，传输字节数由调用方
        与 SIZE 对账。编码不兼容时与 ``download_bytes`` 同口径换编码重试。
        """
        ftp = self._open()
        digest = hashlib.md5()
        written = 0

        def _sink(chunk):
            nonlocal written
            digest.update(chunk)
            written += len(chunk)

        try:
            ftp.retrbinary("RETR " + flat, _sink, blocksize=64 * 1024)
        except (UnicodeDecodeError, UnicodeEncodeError) as exc:
            if self._downgrade_encoding():
                return self._md5_flat(flat)
            raise FtpVaultError(
                self._message("RETR 编码不兼容：{}".format(flat), exc))
        except ftplib.all_errors as exc:
            raise FtpVaultError(
                self._message("RETR 失败：{}".format(flat), exc))
        return digest.hexdigest().upper(), written

    def size(self, rel):
        """``SIZE`` 返回字节数；550 → ``FtpVaultNotFound``。"""
        return self._size_flat(flat_rel(rel))

    def mtime(self, rel):
        """``MDTM`` 的 UTC ``datetime``；550（不存在）返回 ``None``。"""
        flat = flat_rel(rel)
        ftp = self._open()
        try:
            response = ftp.sendcmd("MDTM " + flat)
        except (UnicodeDecodeError, UnicodeEncodeError) as exc:
            if self._downgrade_encoding():
                return self.mtime(rel)
            raise FtpVaultError(
                self._message("MDTM 编码不兼容：{}".format(flat), exc))
        except ftplib.error_perm as exc:
            if _error_code(exc) == "550":
                return None
            raise FtpVaultError(
                self._message("MDTM 失败：{}".format(flat), exc))
        except ftplib.all_errors as exc:
            raise FtpVaultError(
                self._message("MDTM 失败：{}".format(flat), exc))
        parts = str(response or "").split()
        if len(parts) < 2 or parts[0] != "213":
            raise FtpVaultError("MDTM 响应不可解析：{}".format(flat))
        match = _MDTM_RE.match(parts[1])
        if not match:
            raise FtpVaultError("MDTM 时间戳形状不识别：{}".format(flat))
        try:
            naive = datetime.strptime(match.group(1), "%Y%m%d%H%M%S")
        except ValueError:
            raise FtpVaultError("MDTM 时间戳非法：{}".format(flat))
        return naive.replace(tzinfo=timezone.utc)

    def download(self, rel, dest):
        """``RETR`` 到 ``dest`` 同目录临时文件，校验字节数后原子替换。

        期望字节数取自 ``SIZE``；实际字节数不符或传输失败时删除临时文件，
        已存在的 ``dest`` 保持原样。
        """
        flat = flat_rel(rel)
        dest_text = str(dest or "")
        if dest_text == "":
            raise FtpVaultConfigError("下载目标路径不得为空")
        dest_path = Path(dest_text)
        if dest_path.exists() and dest_path.is_dir():
            raise FtpVaultConfigError("下载目标已存在且是目录：{}".format(dest_path))
        parent = dest_path.parent
        if not parent.exists():
            raise FtpVaultConfigError("下载目标目录不存在：{}".format(parent))
        expected = self._size_flat(flat)
        ftp = self._open()
        fd, tmp_name = tempfile.mkstemp(
            prefix=dest_path.name + ".", suffix=".part", dir=str(parent))
        written = 0
        try:
            with os.fdopen(fd, "wb") as handle:
                def _write(chunk):
                    nonlocal written
                    written += len(chunk)
                    handle.write(chunk)

                ftp.retrbinary("RETR " + flat, _write, blocksize=64 * 1024)
            if written != expected:
                raise FtpVaultMismatch(
                    "下载字节数不符：{}（期望 {}，实际 {}）".format(
                        flat, expected, written))
            os.replace(tmp_name, str(dest_path))
        except (UnicodeDecodeError, UnicodeEncodeError) as exc:
            _unlink_quiet(tmp_name)
            if self._downgrade_encoding():
                return self.download(rel, dest)
            raise FtpVaultError(
                self._message("RETR 编码不兼容：{}".format(flat), exc))
        except ftplib.all_errors as exc:
            _unlink_quiet(tmp_name)
            raise FtpVaultError(
                self._message("RETR 失败：{}".format(flat), exc))
        except BaseException:
            _unlink_quiet(tmp_name)
            raise

    # -- 写原语（资源写者专用；CLI 不暴露） ------------------------------
    def download_bytes(self, rel):
        """``RETR`` 到内存并校验字节数（只给回滚对账等小对象用）。"""
        flat = flat_rel(rel)
        expected = self._size_flat(flat)
        ftp = self._open()
        buffer = io.BytesIO()
        try:
            ftp.retrbinary("RETR " + flat, buffer.write, blocksize=64 * 1024)
        except (UnicodeDecodeError, UnicodeEncodeError) as exc:
            if self._downgrade_encoding():
                return self.download_bytes(rel)
            raise FtpVaultError(
                self._message("RETR 编码不兼容：{}".format(flat), exc))
        except ftplib.all_errors as exc:
            raise FtpVaultError(
                self._message("RETR 失败：{}".format(flat), exc))
        data = buffer.getvalue()
        if len(data) != expected:
            raise FtpVaultMismatch(
                "下载字节数不符：{}（期望 {}，实际 {}）".format(
                    flat, expected, len(data)))
        return data

    def upload(self, rel, payload):
        """``STOR`` 内存字节；返回远端 SIZE（必须等于字节数，否则抛 mismatch）。"""
        data = bytes(payload)
        flat = flat_rel(rel)
        ftp = self._open()
        try:
            ftp.storbinary("STOR " + flat, io.BytesIO(data), blocksize=64 * 1024)
        except (UnicodeDecodeError, UnicodeEncodeError) as exc:
            if self._downgrade_encoding():
                return self.upload(rel, data)
            raise FtpVaultError(
                self._message("STOR 编码不兼容：{}".format(flat), exc))
        except ftplib.all_errors as exc:
            raise FtpVaultError(
                self._message("STOR 失败：{}".format(flat), exc))
        size = self._size_flat(flat)
        if size != len(data):
            raise FtpVaultMismatch(
                "上传后 SIZE 不符：{}（期望 {}，实际 {}）".format(
                    flat, len(data), size))
        return size

    def upload_file(self, rel, source_path):
        """``STOR`` 本地文件（大 tif 不进内存）；返回远端 SIZE。"""
        source = Path(str(source_path))
        if not source.is_file():
            raise FtpVaultConfigError("上传源文件不存在：{}".format(source))
        expected = source.stat().st_size
        flat = flat_rel(rel)
        while True:
            ftp = self._open()
            try:
                with source.open("rb") as handle:
                    ftp.storbinary("STOR " + flat, handle, blocksize=64 * 1024)
            except (UnicodeDecodeError, UnicodeEncodeError) as exc:
                if self._downgrade_encoding():
                    continue
                raise FtpVaultError(
                    self._message("STOR 编码不兼容：{}".format(flat), exc))
            except ftplib.all_errors as exc:
                raise FtpVaultError(
                    self._message("STOR 失败：{}".format(flat), exc))
            break
        size = self._size_flat(flat)
        if size != expected:
            raise FtpVaultMismatch(
                "上传后 SIZE 不符：{}（期望 {}，实际 {}）".format(
                    flat, expected, size))
        return size

    def verify_remote(self, rel, expect_size=None, expect_md5_hex=None,
                      deep=False):
        """对远端做 SIZE（+ 可选字节 MD5）对账；不符抛 ``FtpVaultMismatch``。

        ``deep=False`` 时只做 SIZE；``expect_md5_hex`` 会记 ``md5: skipped``，
        不伪装成已校验。``deep=True`` 再 ``RETR`` **流式**算 MD5（不把整份文件
        读进内存：地形 531MB 曾按 BytesIO 整份缓存，峰值近 1GB），并把实际传输
        字节数与 SIZE 对账。
        """
        flat = flat_rel(rel)
        actual = self._size_flat(flat)
        note = {"rel": rel, "flat": flat, "size": actual,
                "md5": None, "md5_checked": False}
        if expect_size is not None:
            expected = _check_expected_size(expect_size)
            if actual != expected:
                raise FtpVaultMismatch(
                    "远端 SIZE 与期望不符：{}（期望 {}，实际 {}）".format(
                        flat, expected, actual))
        want_md5 = str(expect_md5_hex or "").strip().upper()
        if want_md5:
            if not deep:
                note["md5"] = "skipped"
            else:
                digest, written = self._md5_flat(flat)
                note["md5"] = digest
                note["md5_checked"] = True
                if written != actual:
                    raise FtpVaultMismatch(
                        "远端 RETR 字节数与 SIZE 不符：{}（SIZE {}，RETR {}）".format(
                            flat, actual, written))
                if digest != want_md5:
                    raise FtpVaultMismatch(
                        "远端 MD5 与期望不符：{}（期望 {}，实际 {}）".format(
                            flat, want_md5, digest))
        return note

    def delete(self, rel):
        """``DELE`` 后确认文件确实消失；返回 True=已删除，False=本来就不存在。

        不做盲删：调用方（journal）负责先按记录的字节 digest 对账，再调这里。
        """
        flat = flat_rel(rel)
        ftp = self._open()
        try:
            ftp.delete(flat)
        except (UnicodeDecodeError, UnicodeEncodeError) as exc:
            if self._downgrade_encoding():
                return self.delete(rel)
            raise FtpVaultError(
                self._message("DELE 编码不兼容：{}".format(flat), exc))
        except ftplib.error_perm as exc:
            if _error_code(exc) == "550":
                return False
            raise FtpVaultError(
                self._message("DELE 失败：{}".format(flat), exc))
        except ftplib.all_errors as exc:
            raise FtpVaultError(
                self._message("DELE 失败：{}".format(flat), exc))
        try:
            self._size_flat(flat)
        except FtpVaultNotFound:
            return True
        raise FtpVaultError(
            "DELE 之后 SIZE 仍成功（文件仍存在）：{}".format(flat))

    def list_prefix(self, prefix, limit=DEFAULT_LIST_LIMIT):
        """按显式前缀列名字（``NLST <prefix>*``），最多返回 ``limit`` 个。

        ``limit`` 上限 2000（超出按 2000 截断）。达到 limit 即停止读取并关闭
        控制连接（避免半读数据连接污染后续命令）；内存只保留命中名字。
        """
        flat_prefix = _flat_prefix(prefix)
        max_names = _check_limit(limit)
        while True:
            ftp = self._open()
            matches = []
            seen = set()
            stopped_early = False

            def _on_line(line):
                nonlocal stopped_early
                name = str(line or "")
                if not name or name in (".", ".."):
                    return
                if not name.startswith(flat_prefix):
                    return
                if name in seen:
                    return
                seen.add(name)
                matches.append(name)
                if len(matches) >= max_names:
                    stopped_early = True
                    raise _StopListing()

            try:
                ftp.retrlines("NLST " + flat_prefix + "*", _on_line)
            except _StopListing:
                stopped_early = True
            except (UnicodeDecodeError, UnicodeEncodeError) as exc:
                self.close()
                if self._downgrade_encoding():
                    continue
                raise FtpVaultError(
                    self._message(
                        "NLST 编码不兼容：{}*".format(flat_prefix), exc))
            except ftplib.error_perm as exc:
                self.close()
                if _error_code(exc) != "550":
                    raise FtpVaultError(
                        self._message(
                            "NLST 失败：{}*".format(flat_prefix), exc))
                return []
            except ftplib.all_errors as exc:
                self.close()
                raise FtpVaultError(
                    self._message("NLST 失败：{}*".format(flat_prefix), exc))
            finally:
                if stopped_early:
                    self.close()
            return matches


def _unlink_quiet(path):
    try:
        os.unlink(path)
    except OSError:
        pass


# ---------------------------------------------------------------------------
# probe（只读校验）
# ---------------------------------------------------------------------------
def _parse_file_spec(item):
    """``REL`` 或 ``REL=SIZE``。"""
    text = str(item or "")
    if text == "":
        raise FtpVaultConfigError("--file 不得为空")
    if "=" in text:
        rel, _, size_text = text.rpartition("=")
        if rel == "":
            raise FtpVaultConfigError("--file 的 = 前缺少相对路径")
        if not size_text.isdigit():
            raise FtpVaultConfigError(
                "--file 的 = 后必须是十进制字节数（{}）".format(size_text))
        return rel, int(size_text)
    return text, None


def _config_receipt(message):
    return {
        "schema": RECEIPT_SCHEMA,
        "ok": False,
        "uri": "",
        "user": "",
        "encoding": "",
        "checks": [],
        "error": {"type": "config_error", "message": str(message)},
        "exitCode": EXIT_CONFIG,
    }


def probe(files=(), list_prefixes=(), expect_size=None, *, uri=None,
          limit=DEFAULT_LIST_LIMIT, timeout=DEFAULT_TIMEOUT_SECONDS,
          env=None, ftp_factory=None):
    """只读探针：逐文件 ``SIZE``（可选期望字节数）+ 显式前缀枚举。

    返回 JSON-ready receipt；不抛配置错误（转成 ``error`` + exitCode 2），
    运行错误逐检查记录并汇总为 exitCode 1。所有输出统一脱敏。
    """
    env = os.environ if env is None else env
    password = ""
    target = None
    try:
        target = parse_vault_uri(resolve_target_uri(uri, env))
        password = resolve_password(env)
        vault = FtpVault(target, password, timeout=timeout,
                         ftp_factory=ftp_factory)
        specs = [_parse_file_spec(item) for item in files]
        if expect_size is not None:
            size = _check_expected_size(expect_size)
            if len(specs) != 1:
                raise FtpVaultConfigError(
                    "--expect-size 只能与单个 --file 搭配使用")
            if specs[0][1] is not None:
                raise FtpVaultConfigError(
                    "--expect-size 与 --file 内联 =SIZE 不得同时使用")
            specs[0] = (specs[0][0], size)
        else:
            for _rel, inline_size in specs:
                if inline_size is not None:
                    _check_expected_size(inline_size)
        prefix_list = [_flat_prefix(item) for item in list_prefixes]
        max_names = _check_limit(limit)
        if not specs and not prefix_list:
            raise FtpVaultConfigError(
                "至少提供一个 --file 或 --list-prefix")
        # 预校验相对路径，避免连上以后才发现输入错误。
        for rel, _size in specs:
            flat_rel(rel)
    except FtpVaultConfigError as exc:
        receipt = _config_receipt(exc)
        if target is not None:
            receipt["uri"] = target.public_uri
            receipt["user"] = target.username
        return msh.redact_value(receipt, [password])

    receipt = {
        "schema": RECEIPT_SCHEMA,
        "ok": False,
        "uri": target.public_uri,
        "user": target.username,
        "encoding": "",
        "checks": [],
        "error": None,
        "exitCode": EXIT_RUNTIME,
    }
    secrets = [password] if password else []
    try:
        vault.connect()
    except FtpVaultError as exc:
        vault.close()
        receipt["error"] = {"type": "runtime_error", "message": str(exc)}
        return msh.redact_value(receipt, secrets)
    receipt["encoding"] = vault.encoding

    all_ok = True
    try:
        for rel, expected in specs:
            flat = flat_rel(rel)
            check = {
                "kind": "file",
                "rel": rel,
                "flat": flat,
                "expected": expected,
                "actual": None,
                "ok": False,
                "detail": "",
            }
            try:
                actual = vault.size(rel)
                check["actual"] = actual
                if expected is not None and actual != expected:
                    check["detail"] = "大小不符：期望 {}，实际 {}".format(
                        expected, actual)
                    all_ok = False
                else:
                    check["ok"] = True
                try:
                    moment = vault.mtime(rel)
                except FtpVaultError as exc:
                    check["mtimeError"] = str(exc)
                else:
                    check["mtimeUtc"] = (
                        moment.strftime("%Y-%m-%dT%H:%M:%SZ")
                        if moment is not None else None)
            except FtpVaultNotFound:
                check["detail"] = "不存在"
                all_ok = False
            except FtpVaultError as exc:
                check["detail"] = str(exc)
                check["errorType"] = "runtime_error"
                all_ok = False
            receipt["checks"].append(check)

        for prefix in prefix_list:
            item = {
                "kind": "list",
                "prefix": prefix,
                "limit": max_names,
                "count": 0,
                "names": [],
                "truncated": False,
                "ok": False,
                "detail": "",
            }
            try:
                names = vault.list_prefix(prefix, max_names)
                item["names"] = names
                item["count"] = len(names)
                item["truncated"] = len(names) >= max_names
                item["ok"] = True
            except FtpVaultError as exc:
                item["detail"] = str(exc)
                item["errorType"] = "runtime_error"
                all_ok = False
            receipt["checks"].append(item)
    finally:
        vault.close()

    # 命令期编码回退可能发生在 connect 之后，收尾时记真实使用值。
    receipt["encoding"] = vault.encoding_used or receipt["encoding"]
    receipt["ok"] = all_ok
    receipt["exitCode"] = EXIT_OK if all_ok else EXIT_RUNTIME
    if not all_ok:
        receipt["error"] = {
            "type": "check_failed",
            "message": "存在未通过的只读检查（见 checks）",
        }
    return msh.redact_value(receipt, secrets)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def _build_parser():
    parser = argparse.ArgumentParser(
        prog="mup_ftp_vault.py",
        description="MUP FTP vault 只读探针（TYPE I/SIZE/MDTM/NLST；无任何写命令）")
    sub = parser.add_subparsers(dest="command", required=True)
    probe_parser = sub.add_parser(
        "probe", help="只读校验文件存在性/字节数，或按显式前缀枚举")
    probe_parser.add_argument(
        "--vault-uri", default="",
        help="ftp://[user@]host[:port]；优先于 MUP_FTP_URI")
    probe_parser.add_argument(
        "--file", action="append", default=[], metavar="REL[=SIZE]",
        help="相对路径（可重复）；可内联 =期望字节数")
    probe_parser.add_argument(
        "--expect-size", type=int, default=None,
        help="单个 --file 的期望字节数（不得与内联 =SIZE 同用）")
    probe_parser.add_argument(
        "--list-prefix", action="append", default=[], metavar="PREFIX",
        help="显式拍平前缀（如 SYNTHESIS_FILES_；可重复）")
    probe_parser.add_argument(
        "--limit", type=int, default=DEFAULT_LIST_LIMIT,
        help="每个前缀最多返回的名字数（默认 200，上限 2000）")
    probe_parser.add_argument(
        "--timeout", type=float, default=DEFAULT_TIMEOUT_SECONDS,
        help="连接/命令超时秒数（默认 30）")
    probe_parser.add_argument(
        "--json", action="store_true", help="输出 JSON receipt")
    probe_parser.add_argument(
        "--receipt", default="", help="可选的 receipt 落盘路径")
    return parser


def _print_receipt(receipt, as_json):
    if as_json:
        print(json.dumps(receipt, ensure_ascii=False, indent=2))
        return
    print("schema : {}".format(receipt.get("schema")))
    print("uri    : {}".format(receipt.get("uri") or "-"))
    print("ok     : {}  exitCode={}".format(
        receipt.get("ok"), receipt.get("exitCode")))
    if receipt.get("encoding"):
        print("encoding: {}".format(receipt["encoding"]))
    if receipt.get("error"):
        print("error  : {}（{}）".format(
            receipt["error"].get("type"), receipt["error"].get("message")))
    for check in receipt.get("checks") or []:
        if check.get("kind") == "file":
            print("file   : {}  size={} expected={} ok={} {}".format(
                check.get("flat"), check.get("actual"),
                check.get("expected"), check.get("ok"),
                check.get("detail") or ""))
        else:
            print("list   : {}*  count={} ok={} {}".format(
                check.get("prefix"), check.get("count"), check.get("ok"),
                check.get("detail") or ""))


def main(argv=None, env=None, ftp_factory=None):
    """CLI 入口；返回退出码（0/1/2），不吞运行错误。"""
    parser = _build_parser()
    args = parser.parse_args(argv)
    receipt = probe(
        files=args.file,
        list_prefixes=args.list_prefix,
        expect_size=args.expect_size,
        uri=args.vault_uri,
        limit=args.limit,
        timeout=args.timeout,
        env=env,
        ftp_factory=ftp_factory,
    )
    _print_receipt(receipt, bool(args.json))
    if args.receipt:
        path = Path(args.receipt)
        try:
            path.write_text(
                json.dumps(receipt, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8")
        except OSError as exc:
            print("receipt 写入失败: {}（{}）".format(args.receipt, exc),
                  file=sys.stderr)
        else:
            print("receipt 已写入: {}".format(path), file=sys.stderr)
    return receipt["exitCode"]


if __name__ == "__main__":
    sys.exit(main())