# encoding: utf-8
"""mup_ftp_vault（MUP FTP vault 只读探针）契约测试。

全程零网络、零真实凭据：FTP 用进程内假对象（``FakeFtpFactory``）注入，
口令全部是本地假字面量；只断言命令形状与 receipt 语义。
"""
import contextlib
import ftplib
import io
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import mup_ftp_vault as mv  # noqa: E402

URI = "ftp://newftpuser@10.102.96.50:21"
SECRET = "unit-test-password-do-not-use"
PW_ENV = "MUP_FTP_PW"
PW_FILE_ENV = "MUP_FTP_PW_FILE"


class FakeFtpFactory:
    """按调用方给定的文件表/目录列表模拟 ftplib.FTP。"""

    def __init__(self, files=None, payloads=None, listing=None, mdtm=None,
                 perm_errors=None, retr_error=None, login_error=None,
                 connect_unicode_errors=False, connect_os_error=False,
                 size_unicode_errors=False, list_unicode_errors=False,
                 retr_unicode_errors=False, type_i_error=None,
                 stor_error=None, delete_error=None, size_after_store=None):
        self.files = dict(files or {})
        self.payloads = dict(payloads or {})
        self.listing = list(listing or [])
        self.mdtm = dict(mdtm or {})
        self.perm_errors = dict(perm_errors or {})
        self.retr_error = dict(retr_error or {})
        self.login_error = login_error
        self.connect_unicode_errors = connect_unicode_errors
        self.connect_os_error = connect_os_error
        self.size_unicode_errors = size_unicode_errors
        self.list_unicode_errors = list_unicode_errors
        self.retr_unicode_errors = retr_unicode_errors
        self.type_i_error = type_i_error
        self.stor_error = stor_error
        self.delete_error = delete_error
        # 模拟服务器端写入后 SIZE 与上传字节数不一致（截断/残留）。
        self.size_after_store = dict(size_after_store or {})
        self.instances = []

    def __call__(self, timeout=None, encoding="utf-8"):
        return FakeFtp(self, timeout, encoding)


class FakeFtp:
    def __init__(self, factory, timeout, encoding):
        self.factory = factory
        self.timeout = timeout
        self.encoding = encoding
        self.commands = []
        self.logins = []
        self.passive = None
        self.quit_called = False
        self.closed = False
        factory.instances.append(self)

    def connect(self, host, port):
        self.commands.append(("connect", host, port))
        if self.factory.connect_os_error:
            raise OSError("模拟连接失败")
        if self.factory.connect_unicode_errors and self.encoding == "utf-8":
            raise UnicodeDecodeError(
                "utf-8", b"\xff", 0, 1, "模拟服务器非 UTF-8")

    def login(self, user="", passwd="", acct=""):
        self.logins.append((user, passwd))
        if self.factory.login_error:
            raise ftplib.error_perm(self.factory.login_error)

    def set_pasv(self, flag):
        self.passive = bool(flag)

    def voidcmd(self, command):
        self.commands.append(("voidcmd", command))
        if self.factory.type_i_error:
            raise ftplib.error_perm(self.factory.type_i_error)
        return "200 Type set to I"

    def size(self, name):
        self.commands.append(("SIZE", name))
        if self.factory.size_unicode_errors and self.encoding == "utf-8":
            raise UnicodeDecodeError(
                "utf-8", b"\xff", 0, 1, "模拟 SIZE 响应非 UTF-8")
        if name in self.factory.perm_errors:
            raise ftplib.error_perm(self.factory.perm_errors[name])
        if name not in self.factory.files:
            raise ftplib.error_perm("550 File not found")
        return self.factory.files[name]

    def sendcmd(self, command):
        self.commands.append(("sendcmd", command))
        name = command.split(" ", 1)[1] if " " in command else command
        if name in self.factory.perm_errors:
            raise ftplib.error_perm(self.factory.perm_errors[name])
        if name not in self.factory.files:
            raise ftplib.error_perm("550 File not found")
        return "213 " + self.factory.mdtm.get(name, "20260102030405")

    def retrlines(self, command, callback=None):
        self.commands.append(("retrlines", command))
        if self.factory.list_unicode_errors and self.encoding == "utf-8":
            raise UnicodeDecodeError(
                "utf-8", b"\xff", 0, 1, "模拟 NLST 响应非 UTF-8")
        pattern = command[len("NLST "):] if command.startswith("NLST ") else ""
        if pattern.endswith("*"):
            prefix = pattern[:-1]
        else:
            prefix = pattern
        matched = [line for line in self.factory.listing
                   if line.startswith(prefix)]
        if not matched and prefix in self.factory.perm_errors:
            raise ftplib.error_perm(self.factory.perm_errors[prefix])
        for line in matched:
            callback(line)

    def retrbinary(self, command, callback, blocksize=8192):
        self.commands.append(("retrbinary", command))
        if self.factory.retr_unicode_errors and self.encoding == "utf-8":
            raise UnicodeDecodeError(
                "utf-8", b"\xff", 0, 1, "模拟 RETR 响应非 UTF-8")
        name = command.split(" ", 1)[1]
        if name in self.factory.retr_error:
            raise ftplib.error_perm(self.factory.retr_error[name])
        payload = self.factory.payloads.get(name, b"")
        for start in range(0, len(payload), blocksize):
            callback(payload[start:start + blocksize])

    def storbinary(self, command, fp, blocksize=8192):
        self.commands.append(("storbinary", command))
        if self.factory.stor_error:
            raise ftplib.error_perm(self.factory.stor_error)
        name = command.split(" ", 1)[1]
        data = fp.read() if hasattr(fp, "read") else b""
        self.factory.payloads[name] = data
        self.factory.files[name] = self.factory.size_after_store.get(
            name, len(data))

    def delete(self, name):
        self.commands.append(("DELE", name))
        if self.factory.delete_error:
            raise ftplib.error_perm(self.factory.delete_error)
        if name not in self.factory.files:
            raise ftplib.error_perm("550 File not found")
        self.factory.files.pop(name, None)
        self.factory.payloads.pop(name, None)

    def quit(self):
        self.quit_called = True

    def close(self):
        self.closed = True


def _make_vault(factory, password=""):
    target = mv.parse_vault_uri(URI)
    return mv.FtpVault(target, password, ftp_factory=factory)


def _run_main(argv, factory, env):
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = mv.main(argv, env=env, ftp_factory=factory)
    return code, out.getvalue()


class FlatRelTest(unittest.TestCase):
    def test_normal_flatten(self):
        self.assertEqual(
            mv.flat_rel(
                r"SYNTHESIS_FILES\c3b8bc02-1111-2222-3333-444455556666"
                r"_synthesis_3.wrp"),
            "SYNTHESIS_FILES_c3b8bc02-1111-2222-3333-444455556666"
            "_synthesis_3.wrp")
        self.assertEqual(
            mv.flat_rel(r"DATAFILES\OROGRAPHY\x.tif"),
            "DATAFILES_OROGRAPHY_x.tif")
        self.assertEqual(
            mv.flat_rel("DATAFILES/ROUGHNESS/x.tif"),
            "DATAFILES_ROUGHNESS_x.tif")

    def test_reject_invalid(self):
        invalid = [
            "",
            r"\abs\x.tif",
            "/abs/x.tif",
            r"C:\x.tif",
            "C:x.tif",
            ".",
            "..",
            r"A\..\B",
            r"A\.\B",
            " A",
            "A ",
            "A\x01B",
            "A\nB",
            "A\tB",
            "A\x7fB",
            "A\\",
            "A/",
            r"A\\B",
            "A//B",
        ]
        for value in invalid:
            with self.subTest(value=repr(value)):
                with self.assertRaises(mv.FtpVaultConfigError):
                    mv.flat_rel(value)

    def test_non_string_rejected(self):
        with self.assertRaises(mv.FtpVaultConfigError):
            mv.flat_rel(None)


class VaultUriTest(unittest.TestCase):
    def test_parse_with_user(self):
        target = mv.parse_vault_uri(URI)
        self.assertEqual(target.host, "10.102.96.50")
        self.assertEqual(target.port, 21)
        self.assertEqual(target.username, "newftpuser")
        self.assertEqual(target.public_uri, "ftp://10.102.96.50:21")

    def test_parse_defaults(self):
        target = mv.parse_vault_uri("ftp://10.102.96.50")
        self.assertEqual(target.port, 21)
        self.assertEqual(target.username, "")
        self.assertEqual(target.public_uri, "ftp://10.102.96.50:21")
        target = mv.parse_vault_uri("ftp://10.102.96.50:2121/")
        self.assertEqual(target.port, 2121)

    def test_reject_password_uri_without_echo(self):
        bad = "ftp://user:" + SECRET + "@10.102.96.50:21"
        with self.assertRaises(mv.FtpVaultConfigError) as ctx:
            mv.parse_vault_uri(bad)
        message = str(ctx.exception)
        self.assertNotIn(SECRET, message)
        self.assertNotIn(bad, message)
        self.assertNotIn("user:" + SECRET, message)

    def test_reject_other_shapes(self):
        for bad in ("", "   ", "https://host", "ftp://", "ftp://host:21/sub",
                    "ftp://host/x", "ftp://host?q=1", "ftp://host#frag",
                    "ftp://host:notaport", "ftp://host:70000",
                    "ftp://user%3Apw@host"):
            with self.subTest(bad=bad):
                with self.assertRaises(mv.FtpVaultConfigError):
                    mv.parse_vault_uri(bad)

    def test_resolve_priority(self):
        env = {
            "MUP_FTP_URI": "ftp://ftp-env@host1",
            "MUP_SEND_VAULT_URI": "ftp://send-env@host2",
            "MUP_VAULT_URI": "ftp://vault-env@host3",
        }
        self.assertEqual(
            mv.resolve_target_uri("ftp://cli@host0", env), "ftp://cli@host0")
        self.assertEqual(
            mv.resolve_target_uri(None, env), "ftp://ftp-env@host1")
        env.pop("MUP_FTP_URI")
        self.assertEqual(
            mv.resolve_target_uri(None, env), "ftp://send-env@host2")
        env.pop("MUP_SEND_VAULT_URI")
        self.assertEqual(
            mv.resolve_target_uri(None, env), "ftp://vault-env@host3")
        env.pop("MUP_VAULT_URI")
        with self.assertRaises(mv.FtpVaultConfigError):
            mv.resolve_target_uri(None, env)


class PasswordTest(unittest.TestCase):
    def test_inline_wins_over_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "pw.txt"
            path.write_text("file-secret\r\nignored\r\n", encoding="utf-8")
            env = {PW_ENV: SECRET, PW_FILE_ENV: str(path)}
            self.assertEqual(mv.resolve_password(env), SECRET)

    def test_file_first_line_without_eol(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "pw.txt"
            path.write_text("file-secret\r\nignored\r\n", encoding="utf-8")
            self.assertEqual(mv.resolve_password({PW_FILE_ENV: str(path)}),
                             "file-secret")

    def test_missing_and_empty_file_fail_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            missing = Path(tmp) / "missing.txt"
            with self.assertRaises(mv.FtpVaultConfigError):
                mv.resolve_password({PW_FILE_ENV: str(missing)})
            empty = Path(tmp) / "empty.txt"
            empty.write_text("\r\nvalue\r\n", encoding="utf-8")
            with self.assertRaises(mv.FtpVaultConfigError):
                mv.resolve_password({PW_FILE_ENV: str(empty)})

    def test_no_password_allows_anonymous(self):
        self.assertEqual(mv.resolve_password({}), "")

    def test_password_without_username_rejected(self):
        target = mv.parse_vault_uri("ftp://10.102.96.50")
        with self.assertRaises(mv.FtpVaultConfigError):
            mv.FtpVault(target, SECRET)

    def test_bad_timeout_rejected(self):
        target = mv.parse_vault_uri(URI)
        for bad in ("abc", 0, -1, None):
            with self.subTest(bad=bad):
                with self.assertRaises(mv.FtpVaultConfigError):
                    mv.FtpVault(target, timeout=bad)


class ReadPrimitiveTest(unittest.TestCase):
    def test_connect_login_passive_utf8(self):
        factory = FakeFtpFactory(files={"A_b.wrp": 3})
        vault = _make_vault(factory, SECRET)
        vault.connect()
        try:
            fake = factory.instances[0]
            self.assertEqual(fake.logins, [("newftpuser", SECRET)])
            self.assertTrue(fake.passive)
            self.assertEqual(fake.encoding, "utf-8")
            self.assertEqual(vault.encoding, "utf-8")
            self.assertEqual(fake.timeout, mv.DEFAULT_TIMEOUT_SECONDS)
            self.assertIn(("voidcmd", "TYPE I"), fake.commands)
        finally:
            vault.close()
        self.assertTrue(factory.instances[0].quit_called)

    def test_type_i_sent_before_size_and_mdtm(self):
        factory = FakeFtpFactory(files={"A_b.wrp": 3})
        vault = _make_vault(factory)
        try:
            vault.size(r"A\b.wrp")
            vault.mtime(r"A\b.wrp")
        finally:
            vault.close()
        commands = factory.instances[0].commands
        type_index = commands.index(("voidcmd", "TYPE I"))
        size_index = commands.index(("SIZE", "A_b.wrp"))
        mdtm_index = commands.index(("sendcmd", "MDTM A_b.wrp"))
        self.assertLess(type_index, size_index)
        self.assertLess(type_index, mdtm_index)

    def test_type_i_failure_is_typed_and_closes(self):
        factory = FakeFtpFactory(
            files={"A_b.wrp": 3},
            type_i_error="504 ASCII mode only")
        vault = _make_vault(factory)
        with self.assertRaises(mv.FtpVaultError) as ctx:
            vault.connect()
        self.assertNotIsInstance(ctx.exception, mv.FtpVaultNotFound)
        self.assertIn("TYPE I", str(ctx.exception))
        self.assertFalse(vault.is_open)
        self.assertTrue(factory.instances[0].quit_called)

    def test_exists(self):
        factory = FakeFtpFactory(files={"A_b.wrp": 3})
        vault = _make_vault(factory)
        try:
            self.assertTrue(vault.exists(r"A\b.wrp"))
            self.assertFalse(vault.exists(r"A\missing.wrp"))
            self.assertIn(("SIZE", "A_b.wrp"), factory.instances[0].commands)
        finally:
            vault.close()

    def test_size(self):
        factory = FakeFtpFactory(files={"A_b.wrp": 1080108})
        vault = _make_vault(factory)
        try:
            self.assertEqual(vault.size(r"A\b.wrp"), 1080108)
            with self.assertRaises(mv.FtpVaultNotFound):
                vault.size(r"A\missing.wrp")
        finally:
            vault.close()

    def test_size_other_error_is_typed(self):
        factory = FakeFtpFactory(files={}, perm_errors={
            "A_b.wrp": "553 Permission denied"})
        vault = _make_vault(factory)
        try:
            with self.assertRaises(mv.FtpVaultError) as ctx:
                vault.size(r"A\b.wrp")
            self.assertNotIsInstance(ctx.exception, mv.FtpVaultNotFound)
        finally:
            vault.close()

    def test_mtime_utc(self):
        factory = FakeFtpFactory(files={"A_b.wrp": 3})
        vault = _make_vault(factory)
        try:
            moment = vault.mtime(r"A\b.wrp")
            self.assertEqual(moment, datetime(2026, 1, 2, 3, 4, 5,
                                              tzinfo=timezone.utc))
            self.assertIsNone(vault.mtime(r"A\missing.wrp"))
        finally:
            vault.close()

    def test_mtime_unparsable_is_typed(self):
        factory = FakeFtpFactory(files={"A_b.wrp": 3},
                                 mdtm={"A_b.wrp": "garbage"})
        vault = _make_vault(factory)
        try:
            with self.assertRaises(mv.FtpVaultError):
                vault.mtime(r"A\b.wrp")
        finally:
            vault.close()

    def test_download_atomic(self):
        payload = b"0123456789"
        factory = FakeFtpFactory(files={"A_b.wrp": len(payload)},
                                 payloads={"A_b.wrp": payload})
        vault = _make_vault(factory)
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "out.bin"
            dest.write_bytes(b"old")
            try:
                vault.download(r"A\b.wrp", dest)
            finally:
                vault.close()
            self.assertEqual(dest.read_bytes(), payload)
            self.assertEqual(list(Path(tmp).glob("*.part")), [])

    def test_download_size_mismatch_keeps_dest(self):
        factory = FakeFtpFactory(files={"A_b.wrp": 10},
                                 payloads={"A_b.wrp": b"1234"})
        vault = _make_vault(factory)
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "out.bin"
            dest.write_bytes(b"old")
            try:
                with self.assertRaises(mv.FtpVaultError) as ctx:
                    vault.download(r"A\b.wrp", dest)
            finally:
                vault.close()
            self.assertIn("字节数不符", str(ctx.exception))
            self.assertEqual(dest.read_bytes(), b"old")
            self.assertEqual(list(Path(tmp).glob("*.part")), [])

    def test_download_transfer_error_cleans_temp(self):
        factory = FakeFtpFactory(files={"A_b.wrp": 4},
                                 retr_error={"A_b.wrp": "426 aborted"})
        vault = _make_vault(factory)
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "out.bin"
            try:
                with self.assertRaises(mv.FtpVaultError):
                    vault.download(r"A\b.wrp", dest)
            finally:
                vault.close()
            self.assertFalse(dest.exists())
            self.assertEqual(list(Path(tmp).glob("*.part")), [])

    def test_download_missing_file(self):
        factory = FakeFtpFactory()
        vault = _make_vault(factory)
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "out.bin"
            try:
                with self.assertRaises(mv.FtpVaultNotFound):
                    vault.download(r"A\b.wrp", dest)
            finally:
                vault.close()
            self.assertFalse(dest.exists())


class ListPrefixTest(unittest.TestCase):
    def test_filters_and_honours_limit(self):
        listing = ["SYNTHESIS_FILES_a.wrp"] * 1 + [
            "SYNTHESIS_FILES_{}.wrp".format(i) for i in range(300)
        ] + ["DATAFILES_OROGRAPHY_x.tif", "RESULT_FILES_x.dat"]
        factory = FakeFtpFactory(listing=listing)
        vault = _make_vault(factory)
        names = vault.list_prefix("SYNTHESIS_FILES_", limit=5)
        fake = factory.instances[0]
        try:
            self.assertEqual(len(names), 5)
            self.assertTrue(all(n.startswith("SYNTHESIS_FILES_")
                                for n in names))
            self.assertIn(("retrlines", "NLST SYNTHESIS_FILES_*"),
                          fake.commands)
            # 达到 limit 提前停止后必须关闭控制连接。
            self.assertTrue(fake.quit_called)
        finally:
            vault.close()

    def test_limit_capped_at_2000(self):
        self.assertEqual(mv._check_limit(9999), mv.MAX_LIST_LIMIT)
        self.assertEqual(mv._check_limit(mv.DEFAULT_LIST_LIMIT),
                         mv.DEFAULT_LIST_LIMIT)
        with self.assertRaises(mv.FtpVaultConfigError):
            mv._check_limit(0)
        with self.assertRaises(mv.FtpVaultConfigError):
            mv._check_limit("abc")

    def test_prefix_validation(self):
        for bad in ("", "SYNTHESIS_FILES_\\x", "SYNTHESIS_FILES_/x", " x",
                    "x ", "x\x01", ".", ".hidden", "*", "SYNTHESIS*",
                    "SYNTHESIS_FILES_?"):
            with self.subTest(bad=repr(bad)):
                with self.assertRaises(mv.FtpVaultConfigError):
                    mv._flat_prefix(bad)

    def test_no_match_550_is_empty(self):
        factory = FakeFtpFactory(
            listing=[], perm_errors={"SYNTHESIS_FILES_": "550 No files found"})
        vault = _make_vault(factory)
        try:
            self.assertEqual(vault.list_prefix("SYNTHESIS_FILES_"), [])
        finally:
            vault.close()

    def test_deduplicates(self):
        factory = FakeFtpFactory(
            listing=["SYNTHESIS_FILES_a.wrp", "SYNTHESIS_FILES_a.wrp"])
        vault = _make_vault(factory)
        try:
            self.assertEqual(vault.list_prefix("SYNTHESIS_FILES_", limit=10),
                             ["SYNTHESIS_FILES_a.wrp"])
        finally:
            vault.close()


class EncodingFallbackTest(unittest.TestCase):
    def test_falls_back_to_latin1_and_records_it(self):
        factory = FakeFtpFactory(files={"A_b.wrp": 3},
                                 connect_unicode_errors=True)
        receipt = mv.probe(
            files=[r"A\b.wrp"], env={"MUP_FTP_URI": URI},
            ftp_factory=factory)
        self.assertTrue(receipt["ok"], receipt)
        self.assertEqual(receipt["encoding"], "latin-1")
        self.assertEqual(factory.instances[0].encoding, "utf-8")
        self.assertEqual(factory.instances[1].encoding, "latin-1")

    def test_command_level_size_falls_back_and_records_it(self):
        factory = FakeFtpFactory(files={"A_b.wrp": 3},
                                 size_unicode_errors=True)
        receipt = mv.probe(
            files=[r"A\b.wrp"], env={"MUP_FTP_URI": URI},
            ftp_factory=factory)
        self.assertTrue(receipt["ok"], receipt)
        self.assertEqual(receipt["encoding"], "latin-1")
        self.assertEqual([fake.encoding for fake in factory.instances],
                         ["utf-8", "latin-1"])

    def test_command_level_list_falls_back_and_records_it(self):
        factory = FakeFtpFactory(
            listing=["SYNTHESIS_FILES_a.wrp"], list_unicode_errors=True)
        receipt = mv.probe(
            list_prefixes=["SYNTHESIS_FILES_"],
            env={"MUP_FTP_URI": URI}, ftp_factory=factory)
        self.assertTrue(receipt["ok"], receipt)
        self.assertEqual(receipt["encoding"], "latin-1")
        self.assertEqual(receipt["checks"][0]["names"],
                         ["SYNTHESIS_FILES_a.wrp"])

    def test_command_level_retr_falls_back(self):
        payload = b"abcdefghij"
        factory = FakeFtpFactory(files={"A_b.wrp": len(payload)},
                                 payloads={"A_b.wrp": payload},
                                 retr_unicode_errors=True)
        vault = _make_vault(factory)
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "out.bin"
            try:
                vault.download(r"A\b.wrp", dest)
            finally:
                vault.close()
            self.assertEqual(dest.read_bytes(), payload)
            self.assertEqual(list(Path(tmp).glob("*.part")), [])


class ProbeTest(unittest.TestCase):
    def test_probe_pass(self):
        factory = FakeFtpFactory(files={"SYNTHESIS_FILES_a.wrp": 1080108})
        receipt = mv.probe(
            files=[r"SYNTHESIS_FILES\a.wrp=1080108"],
            env={"MUP_FTP_URI": URI}, ftp_factory=factory)
        self.assertTrue(receipt["ok"], receipt)
        self.assertEqual(receipt["exitCode"], mv.EXIT_OK)
        self.assertEqual(receipt["schema"], mv.RECEIPT_SCHEMA)
        self.assertEqual(receipt["uri"], "ftp://10.102.96.50:21")
        self.assertEqual(receipt["user"], "newftpuser")
        check = receipt["checks"][0]
        self.assertTrue(check["ok"])
        self.assertEqual(check["actual"], 1080108)
        self.assertEqual(check["expected"], 1080108)
        self.assertEqual(check["mtimeUtc"], "2026-01-02T03:04:05Z")

    def test_probe_size_mismatch(self):
        factory = FakeFtpFactory(files={"SYNTHESIS_FILES_a.wrp": 9})
        receipt = mv.probe(
            files=[r"SYNTHESIS_FILES\a.wrp"], expect_size=10,
            env={"MUP_FTP_URI": URI}, ftp_factory=factory)
        self.assertFalse(receipt["ok"])
        self.assertEqual(receipt["exitCode"], mv.EXIT_RUNTIME)
        self.assertFalse(receipt["checks"][0]["ok"])
        self.assertIn("大小不符", receipt["checks"][0]["detail"])

    def test_probe_missing(self):
        factory = FakeFtpFactory()
        receipt = mv.probe(
            files=[r"SYNTHESIS_FILES\a.wrp"],
            env={"MUP_FTP_URI": URI}, ftp_factory=factory)
        self.assertFalse(receipt["ok"])
        self.assertEqual(receipt["exitCode"], mv.EXIT_RUNTIME)
        self.assertEqual(receipt["checks"][0]["detail"], "不存在")

    def test_probe_list(self):
        factory = FakeFtpFactory(
            listing=["SYNTHESIS_FILES_a.wrp", "SYNTHESIS_FILES_b.wrp",
                     "OTHER_x"])
        receipt = mv.probe(
            list_prefixes=["SYNTHESIS_FILES_"], limit=99,
            env={"MUP_FTP_URI": URI}, ftp_factory=factory)
        self.assertTrue(receipt["ok"], receipt)
        item = receipt["checks"][0]
        self.assertEqual(item["kind"], "list")
        self.assertEqual(item["prefix"], "SYNTHESIS_FILES_")
        self.assertEqual(item["count"], 2)
        self.assertFalse(item["truncated"])

    def test_probe_config_errors(self):
        cases = [
            dict(env={}, files=[r"A\b.wrp"]),
            dict(env={"MUP_FTP_URI": "ftp://u:" + SECRET + "@host"},
                 files=[r"A\b.wrp"]),
            dict(env={"MUP_FTP_URI": URI}, files=[]),
            dict(env={"MUP_FTP_URI": URI}, files=[r"A\b.wrp=abc"]),
            dict(env={"MUP_FTP_URI": URI}, files=[r"A\b.wrp=1", r"C\d.wrp=2"],
                 expect_size=1),
            dict(env={"MUP_FTP_URI": URI}, files=[r"A\b.wrp=1"],
                 expect_size=1),
            dict(env={"MUP_FTP_URI": URI}, list_prefixes=["a\\b"]),
        ]
        for case in cases:
            with self.subTest(case=case):
                receipt = mv.probe(ftp_factory=FakeFtpFactory(), **case)
                self.assertEqual(receipt["exitCode"], mv.EXIT_CONFIG)
                self.assertEqual(receipt["error"]["type"], "config_error")

    def test_probe_config_receipt_keeps_sanitized_target(self):
        receipt = mv.probe(
            files=[r"A\b.wrp=abc"], env={"MUP_FTP_URI": URI},
            ftp_factory=FakeFtpFactory())
        self.assertEqual(receipt["exitCode"], mv.EXIT_CONFIG)
        self.assertEqual(receipt["uri"], "ftp://10.102.96.50:21")
        self.assertEqual(receipt["user"], "newftpuser")

    def test_probe_connect_failure(self):
        factory = FakeFtpFactory(connect_os_error=True)
        receipt = mv.probe(
            files=[r"A\b.wrp"], env={"MUP_FTP_URI": URI},
            ftp_factory=factory)
        self.assertFalse(receipt["ok"])
        self.assertEqual(receipt["exitCode"], mv.EXIT_RUNTIME)
        self.assertEqual(receipt["error"]["type"], "runtime_error")

    def test_probe_type_i_failure_stops_before_size(self):
        factory = FakeFtpFactory(
            files={"A_b.wrp": 3},
            type_i_error="550 SIZE not allowed in ASCII mode")
        receipt = mv.probe(
            files=[r"A\b.wrp"], env={"MUP_FTP_URI": URI},
            ftp_factory=factory)
        self.assertFalse(receipt["ok"])
        self.assertEqual(receipt["exitCode"], mv.EXIT_RUNTIME)
        self.assertEqual(receipt["error"]["type"], "runtime_error")
        self.assertIn("TYPE I", receipt["error"]["message"])
        self.assertNotIn(("SIZE", "A_b.wrp"),
                         factory.instances[0].commands)

    def test_probe_redacts_password_in_errors(self):
        factory = FakeFtpFactory(
            files={"A_b.wrp": 3},
            perm_errors={"A_b.wrp": "553 server echo " + SECRET})
        receipt = mv.probe(
            files=[r"A\b.wrp"],
            env={"MUP_FTP_URI": URI, PW_ENV: SECRET},
            ftp_factory=factory)
        dumped = json.dumps(receipt, ensure_ascii=False)
        self.assertNotIn(SECRET, dumped)
        self.assertFalse(receipt["ok"])
        self.assertIn("***", receipt["checks"][0]["detail"])
        # 口令确实交给假服务器（证明凭据来源生效），但不出现在输出里。
        self.assertEqual(factory.instances[0].logins, [("newftpuser", SECRET)])

    def test_probe_redacts_short_password_too(self):
        short = "zq"
        factory = FakeFtpFactory(
            files={"A_b.wrp": 3},
            perm_errors={"A_b.wrp": "553 server echo " + short})
        receipt = mv.probe(
            files=[r"A\b.wrp"],
            env={"MUP_FTP_URI": URI, PW_ENV: short},
            ftp_factory=factory)
        self.assertNotIn(short, receipt["checks"][0]["detail"])
        self.assertIn("***", receipt["checks"][0]["detail"])

    def test_probe_password_from_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "pw.txt"
            path.write_text(SECRET + "\r\n", encoding="utf-8")
            factory = FakeFtpFactory(files={"A_b.wrp": 3})
            receipt = mv.probe(
                files=[r"A\b.wrp"],
                env={"MUP_FTP_URI": URI, PW_FILE_ENV: str(path)},
                ftp_factory=factory)
            self.assertTrue(receipt["ok"], receipt)
            self.assertEqual(factory.instances[0].logins,
                             [("newftpuser", SECRET)])
            self.assertNotIn(SECRET,
                             json.dumps(receipt, ensure_ascii=False))


class CliTest(unittest.TestCase):
    def test_exit_ok_json(self):
        factory = FakeFtpFactory(files={"SYNTHESIS_FILES_a.wrp": 3})
        code, out = _run_main(
            ["probe", "--file", r"SYNTHESIS_FILES\a.wrp=3", "--json"],
            factory, {"MUP_FTP_URI": URI, PW_ENV: SECRET})
        self.assertEqual(code, 0)
        receipt = json.loads(out)
        self.assertTrue(receipt["ok"])
        self.assertNotIn(SECRET, out)

    def test_exit_runtime_on_missing(self):
        code, out = _run_main(
            ["probe", "--file", r"SYNTHESIS_FILES\missing.wrp", "--json"],
            FakeFtpFactory(), {"MUP_FTP_URI": URI})
        self.assertEqual(code, 1)
        self.assertFalse(json.loads(out)["ok"])

    def test_exit_config_without_uri(self):
        code, out = _run_main(
            ["probe", "--file", r"A\b.wrp", "--json"],
            FakeFtpFactory(), {})
        self.assertEqual(code, 2)
        self.assertEqual(json.loads(out)["error"]["type"], "config_error")

    def test_exit_config_bad_input(self):
        code, _out = _run_main(
            ["probe", "--file", r"A\b.wrp=abc", "--json"],
            FakeFtpFactory(), {"MUP_FTP_URI": URI})
        self.assertEqual(code, 2)

    def test_list_prefix_cli(self):
        factory = FakeFtpFactory(
            listing=["SYNTHESIS_FILES_a.wrp", "SYNTHESIS_FILES_b.wrp"])
        code, out = _run_main(
            ["probe", "--list-prefix", "SYNTHESIS_FILES_", "--limit", "20",
             "--json"],
            factory, {"MUP_FTP_URI": URI})
        self.assertEqual(code, 0)
        receipt = json.loads(out)
        self.assertEqual(receipt["checks"][0]["count"], 2)
        self.assertEqual(receipt["checks"][0]["limit"], 20)

    def test_receipt_file(self):
        factory = FakeFtpFactory(files={"A_b.wrp": 3})
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "receipt.json"
            code, out = _run_main(
                ["probe", "--file", r"A\b.wrp=3", "--json",
                 "--receipt", str(path)],
                factory, {"MUP_FTP_URI": URI})
            self.assertEqual(code, 0)
            self.assertEqual(json.loads(out)["schema"], mv.RECEIPT_SCHEMA)
            self.assertEqual(json.loads(path.read_text(encoding="utf-8")),
                             json.loads(out))

    def test_human_output(self):
        factory = FakeFtpFactory(files={"A_b.wrp": 3})
        code, out = _run_main(
            ["probe", "--file", r"A\b.wrp=3"], factory,
            {"MUP_FTP_URI": URI})
        self.assertEqual(code, 0)
        self.assertIn("ok     : True", out)
        self.assertIn("file   : A_b.wrp", out)


class UploadWriteTest(unittest.TestCase):
    """P0-1 写原语：上传拍平、SIZE 对账、可选 MD5、删除确认。"""

    REL = r"DATAFILES\ROUGHNESS\rough1.tif"

    def test_upload_flattens_and_checks_size(self):
        factory = FakeFtpFactory()
        vault = _make_vault(factory)
        self.assertEqual(vault.upload(self.REL, b"abc"), 3)
        self.assertEqual(factory.files["DATAFILES_ROUGHNESS_rough1.tif"], 3)
        self.assertEqual(factory.payloads["DATAFILES_ROUGHNESS_rough1.tif"],
                         b"abc")
        self.assertTrue(any(cmd[0] == "storbinary"
                            for cmd in factory.instances[0].commands))

    def test_upload_size_mismatch_raises(self):
        factory = FakeFtpFactory(size_after_store={
            "DATAFILES_ROUGHNESS_rough1.tif": 2})
        vault = _make_vault(factory)
        with self.assertRaises(mv.FtpVaultMismatch):
            vault.upload(self.REL, b"abc")

    def test_upload_file_streams_from_disk(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "x.tif"
            source.write_bytes(b"0123456789")
            factory = FakeFtpFactory()
            vault = _make_vault(factory)
            self.assertEqual(vault.upload_file(self.REL, source), 10)
            self.assertEqual(
                factory.payloads["DATAFILES_ROUGHNESS_rough1.tif"],
                b"0123456789")

    def test_upload_file_missing_source(self):
        factory = FakeFtpFactory()
        vault = _make_vault(factory)
        with self.assertRaises(mv.FtpVaultConfigError):
            vault.upload_file(self.REL, "no-such-file.tif")

    def test_verify_remote_size_only_by_default(self):
        import hashlib

        payload = b"WXYZ"
        md5 = hashlib.md5(payload).hexdigest()
        factory = FakeFtpFactory(files={"A_b.tim": 4},
                                 payloads={"A_b.tim": payload})
        vault = _make_vault(factory)
        note = vault.verify_remote(r"A\b.tim", expect_size=4,
                                   expect_md5_hex=md5)
        self.assertEqual(note["size"], 4)
        self.assertEqual(note["md5"], "skipped")
        self.assertFalse(note["md5_checked"])

    def test_verify_remote_deep_checks_md5(self):
        import hashlib
        payload = b"WXYZ"
        md5 = hashlib.md5(payload).hexdigest()
        factory = FakeFtpFactory(files={"A_b.tim": 4},
                                 payloads={"A_b.tim": payload})
        vault = _make_vault(factory)
        note = vault.verify_remote(r"A\b.tim", expect_size=4,
                                   expect_md5_hex=md5, deep=True)
        self.assertTrue(note["md5_checked"])
        self.assertEqual(note["md5"], md5.upper())

    def test_verify_remote_mismatches(self):
        factory = FakeFtpFactory(files={"A_b.tim": 3},
                                 payloads={"A_b.tim": b"OLD"})
        vault = _make_vault(factory)
        with self.assertRaises(mv.FtpVaultMismatch):
            vault.verify_remote(r"A\b.tim", expect_size=4)
        with self.assertRaises(mv.FtpVaultMismatch):
            vault.verify_remote(r"A\b.tim", expect_size=3,
                                expect_md5_hex="00" * 16, deep=True)
        with self.assertRaises(mv.FtpVaultNotFound):
            vault.verify_remote(r"A\missing.tim", expect_size=1)

    def test_delete_removes_and_confirms(self):
        factory = FakeFtpFactory(files={"A_b.tim": 3},
                                 payloads={"A_b.tim": b"OLD"})
        vault = _make_vault(factory)
        self.assertTrue(vault.delete(r"A\b.tim"))
        self.assertNotIn("A_b.tim", factory.files)

    def test_delete_missing_returns_false(self):
        factory = FakeFtpFactory()
        vault = _make_vault(factory)
        self.assertFalse(vault.delete(r"A\b.tim"))

    def test_download_bytes_mismatch_is_typed(self):
        factory = FakeFtpFactory(files={"A_b.tim": 5},
                                 payloads={"A_b.tim": b"OLD"})
        vault = _make_vault(factory)
        with self.assertRaises(mv.FtpVaultMismatch):
            vault.download_bytes(r"A\b.tim")


if __name__ == "__main__":
    unittest.main()