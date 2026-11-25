# encoding: utf-8
"""mup_switch_db 单元测试：纯字节变换 + 临时配置，不碰真实 user.config、不启 MUP。"""
from __future__ import annotations

import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import mup_switch_db as switch  # noqa: E402


def _config_text(database: str = "MUPLocalDb_gui9_verify") -> bytes:
    return (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        "<configuration>\n"
        "  <userSettings>\n"
        "    <MUP.Properties.Settings>\n"
        "      <setting name=\"Database\" serializeAs=\"String\">\n"
        "        <value><Database>{}</Database></value>\n"
        "      </setting>\n"
        "    </MUP.Properties.Settings>\n"
        "  </userSettings>\n"
        "</configuration>\n"
    ).format(database).encode("utf-8")


def _multi_config_text(entries=None) -> bytes:
    """1.10.1 的多命名连接 user.config（10 个 MUPConfiguration，各有 Database/FTP）。"""
    if entries is None:
        entries = [
            {"name": "MUP Local", "database": "MUPLocalDb",
             "ftp": {"IsLocal": "False", "Host": "10.102.96.59", "Port": "21",
                     "Login": "ftpuser", "Password": "ENC==", "ApiUrl": "",
                     "SharedFolder": "/vault"}},
            {"name": "MUPDB 副本", "database": "MUPLocalDb_copy_verify",
             "ftp": {"IsLocal": "False", "Host": "10.102.96.59", "Port": "21",
                     "Login": "ftpuser", "Password": "ENC==", "ApiUrl": "",
                     "SharedFolder": "/vault"}},
        ]
    lines = ['<?xml version="1.0" encoding="utf-8"?>', "<MUPConfigurationStore>",
             "  <Configurations>"]
    for entry in entries:
        lines += ["    <MUPConfiguration>",
                  "      <Name>{}</Name>".format(entry["name"]),
                  "      <MUPConfigurationDatabaseSettings>",
                  "        <Database>{}</Database>".format(entry["database"]),
                  "      </MUPConfigurationDatabaseSettings>",
                  "      <MUPConfigurationFtpSettings>"]
        for key, value in entry["ftp"].items():
            lines.append("        <{0}>{1}</{0}>".format(key, value))
        lines += ["      </MUPConfigurationFtpSettings>", "    </MUPConfiguration>"]
    lines += ["  </Configurations>", "</MUPConfigurationStore>"]
    return ("\n".join(lines) + "\n").encode("utf-8")


def _block_bytes(raw: bytes, name: str) -> bytes:
    for block in switch._config_blocks(raw):
        if block["name"] == name:
            return block["bytes"]
    raise AssertionError("找不到连接块: " + name)


class TestConfigTransform(unittest.TestCase):
    def test_read_and_replace_roundtrip(self):
        with tempfile.TemporaryDirectory() as td:
            config = Path(td) / "user.config"
            config.write_bytes(_config_text("OLD_DB_verify"))
            self.assertEqual(switch.read_database(config), "OLD_DB_verify")
            result = switch.write_database(config, "NEW_DB")
            self.assertTrue(result["changed"])
            self.assertEqual(result["before"], "OLD_DB_verify")
            self.assertEqual(result["after"], "NEW_DB")
            self.assertEqual(switch.read_database(config), "NEW_DB")
            self.assertTrue(Path(result["backup"]).is_file())
            self.assertEqual(Path(result["backup"]).read_bytes(), _config_text("OLD_DB_verify"))

    def test_same_database_is_idempotent_and_creates_no_backup(self):
        with tempfile.TemporaryDirectory() as td:
            config = Path(td) / "user.config"
            config.write_bytes(_config_text("SAME_DB"))
            result = switch.write_database(config, "SAME_DB")
            self.assertFalse(result["changed"])
            self.assertFalse(list(Path(td).glob("user.config.bak_*")))

    def test_dry_run_does_not_touch_file(self):
        with tempfile.TemporaryDirectory() as td:
            config = Path(td) / "user.config"
            config.write_bytes(_config_text("OLD_DB"))
            result = switch.write_database(config, "NEW_DB", dry_run=True)
            self.assertTrue(result["changed"])
            self.assertTrue(result["dry_run"])
            self.assertEqual(config.read_bytes(), _config_text("OLD_DB"))
            self.assertFalse(list(Path(td).glob("user.config.bak_*")))

    def test_multiple_database_tags_fail_closed(self):
        with tempfile.TemporaryDirectory() as td:
            config = Path(td) / "user.config"
            config.write_bytes(_config_text("A") + b"<Database>B</Database>")
            with self.assertRaises(switch.SwitchError):
                switch.read_database(config)
            with self.assertRaises(switch.SwitchError):
                switch.write_database(config, "C")

    def test_xml_metacharacters_rejected(self):
        for bad in ("", " A", "A ", "A<B", "A&B", "A>B"):
            with self.assertRaises(switch.SwitchError, msg=bad):
                switch.validate_database_name(bad)

    def test_restore_latest_picks_newest_backup(self):
        with tempfile.TemporaryDirectory() as td:
            config = Path(td) / "user.config"
            config.write_bytes(_config_text("CURRENT"))
            older = Path(td) / "user.config.bak_20260101_000000"
            newer = Path(td) / "user.config.bak_20260102_000000"
            older.write_bytes(_config_text("OLD"))
            newer.write_bytes(_config_text("NEW"))
            import os
            os.utime(older, (1, 1))
            os.utime(newer, (2, 2))
            self.assertEqual(switch.latest_backup(config), newer)


class TestMultiConfigAndVault(unittest.TestCase):
    def test_multi_config_edits_only_selected_block(self):
        with tempfile.TemporaryDirectory() as td:
            config = Path(td) / "user.config"
            config.write_bytes(_multi_config_text())
            result = switch.write_database(config, "MUPLocalDb_copy_verify2",
                                           configuration="MUPDB 副本")
            self.assertTrue(result["changed"])
            self.assertEqual(result["configuration"], "MUPDB 副本")
            raw = config.read_bytes()
            self.assertEqual(switch.read_database(config, "MUPDB 副本"),
                             "MUPLocalDb_copy_verify2")
            self.assertEqual(switch.read_database(config, "MUP Local"), "MUPLocalDb")
            self.assertEqual(_block_bytes(raw, "MUP Local"),
                             _block_bytes(_multi_config_text(), "MUP Local"))

    def test_multi_config_uses_active_connection_by_default(self):
        with tempfile.TemporaryDirectory() as td:
            config = Path(td) / "user.config"
            config.write_bytes(_multi_config_text())
            with mock.patch.object(switch, "default_configuration_name",
                                   return_value="MUP Local"):
                self.assertEqual(switch.read_database(config), "MUPLocalDb")
            with mock.patch.object(switch, "default_configuration_name", return_value=""):
                with self.assertRaises(switch.SwitchError) as ctx:
                    switch.read_database(config)
            self.assertIn("MUPDB 副本", str(ctx.exception))

    def test_unknown_configuration_fails_with_names(self):
        with tempfile.TemporaryDirectory() as td:
            config = Path(td) / "user.config"
            config.write_bytes(_multi_config_text())
            with self.assertRaises(switch.SwitchError) as ctx:
                switch.read_database(config, "不存在")
            self.assertIn("MUP Local", str(ctx.exception))

    def test_list_configurations_reports_all(self):
        with tempfile.TemporaryDirectory() as td:
            config = Path(td) / "user.config"
            config.write_bytes(_multi_config_text())
            with mock.patch.object(switch, "default_configuration_name",
                                   return_value="MUPDB 副本"):
                rows = switch.list_configurations(config)
            self.assertEqual([row["name"] for row in rows], ["MUP Local", "MUPDB 副本"])
            self.assertEqual([row["database"] for row in rows],
                             ["MUPLocalDb", "MUPLocalDb_copy_verify"])
            self.assertEqual([row["active"] for row in rows], [False, True])

    def test_vault_rewrite_keeps_wind_credentials_and_other_connections(self):
        with tempfile.TemporaryDirectory() as td:
            config = Path(td) / "user.config"
            config.write_bytes(_multi_config_text())
            result = switch.write_database(
                config, "MUPLocalDb_copy_verify", configuration="MUPDB 副本",
                vault={"host": "10.102.96.50", "port": 21, "login": "ftpuser",
                       "shared_folder": "/vault"}, backup=False)
            self.assertIn("Host", result["vault_changes"])
            raw = config.read_bytes()
            block = _block_bytes(raw, "MUPDB 副本")
            self.assertIn(b"<Host>10.102.96.50</Host>", block)
            # 口令字段原样保留（值本身是密文；测试夹具用 ENC== 代表）。
            self.assertIn(b"<Password>ENC==</Password>", block)
            self.assertEqual(_block_bytes(raw, "MUP Local"),
                             _block_bytes(_multi_config_text(), "MUP Local"))

    def test_vault_rewrite_is_idempotent(self):
        with tempfile.TemporaryDirectory() as td:
            config = Path(td) / "user.config"
            config.write_bytes(_multi_config_text())
            spec = {"host": "10.102.96.50", "port": 21, "login": "ftpuser"}
            switch.write_database(config, "MUPLocalDb_copy_verify",
                                  configuration="MUPDB 副本", vault=spec, backup=False)
            backup_count = len(list(Path(td).glob("user.config.bak_*")))
            result = switch.write_database(config, "MUPLocalDb_copy_verify",
                                           configuration="MUPDB 副本", vault=spec)
            self.assertFalse(result["changed"])
            self.assertEqual(result["vault_changes"], [])
            self.assertEqual(len(list(Path(td).glob("user.config.bak_*"))), backup_count)

    def test_vault_on_legacy_config_without_ftp_block_fails(self):
        with tempfile.TemporaryDirectory() as td:
            config = Path(td) / "user.config"
            config.write_bytes(_config_text("OLD_DB"))
            with self.assertRaises(switch.SwitchError) as ctx:
                switch.write_database(config, "NEW_DB", vault={"host": "10.102.96.50"})
            self.assertIn("vault", str(ctx.exception))
            self.assertEqual(switch.read_database(config), "OLD_DB")

    def test_restore_mode_rejects_vault_flags(self):
        with tempfile.TemporaryDirectory() as td:
            config = Path(td) / "user.config"
            config.write_bytes(_multi_config_text())
            out = io.StringIO()
            with contextlib.redirect_stdout(out), \
                 mock.patch.object(switch, "default_configuration_name",
                                   return_value="MUPDB 副本"):
                rc = switch.main(["--config", str(config), "--restore-latest",
                                  "--vault-ftp", "10.102.96.50"])
            self.assertEqual(rc, 2)
            self.assertIn("还原模式不修改 vault", out.getvalue())

    def test_dry_run_reports_vault_changes(self):
        with tempfile.TemporaryDirectory() as td:
            config = Path(td) / "user.config"
            config.write_bytes(_multi_config_text())
            before = config.read_bytes()
            with mock.patch.object(switch, "default_configuration_name",
                                   return_value="MUPDB 副本"), \
                 mock.patch.object(switch, "mup_pids", return_value=[]), \
                 contextlib.redirect_stdout(io.StringIO()):
                rc = switch.main(["--config", str(config), "MUPLocalDb_copy_verify",
                                  "--vault-ftp", "10.102.96.50", "--dry-run", "--json",
                                  "--no-db-check"])
            self.assertEqual(rc, 0)
            self.assertEqual(config.read_bytes(), before)


class TestMainFlow(unittest.TestCase):
    def setUp(self):
        # 默认假装目标库存在：单测不该去连真实 SQL 实例。
        self._db_exists = mock.patch.object(switch, "database_exists", return_value=True)
        self._db_exists.start()
        self.addCleanup(self._db_exists.stop)

    def _config(self, td: str) -> Path:
        config = Path(td) / "user.config"
        config.write_bytes(_config_text("OLD_DB"))
        return config

    def test_show_does_not_change_anything(self):
        with tempfile.TemporaryDirectory() as td:
            config = self._config(td)
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                rc = switch.main(["--config", str(config), "--show", "--json"])
            self.assertEqual(rc, 0)
            payload = json.loads(out.getvalue())
            self.assertEqual(payload["database"], "OLD_DB")
            self.assertEqual(switch.read_database(config), "OLD_DB")

    def test_dry_run_does_not_close_or_write(self):
        with tempfile.TemporaryDirectory() as td:
            config = self._config(td)
            with mock.patch.object(switch, "mup_pids", return_value=[123]), \
                 mock.patch.object(switch, "close_mup") as close:
                rc = switch.main(["--config", str(config), "NEW_DB", "--dry-run", "--json"])
            self.assertEqual(rc, 0)
            close.assert_not_called()
            self.assertEqual(switch.read_database(config), "OLD_DB")

    def test_switch_closes_mup_before_write_and_logs_in(self):
        with tempfile.TemporaryDirectory() as td:
            config = self._config(td)
            events = []

            def fake_close():
                events.append(("close", switch.read_database(config)))
                return True

            def fake_start():
                events.append(("start", switch.read_database(config)))
                return 999

            with mock.patch.object(switch, "mup_pids", return_value=[123]), \
                 mock.patch.object(switch, "close_mup", side_effect=fake_close), \
                 mock.patch.object(switch, "start_mup", side_effect=fake_start), \
                 mock.patch.object(switch, "wait_and_login", return_value=True), \
                 contextlib.redirect_stdout(io.StringIO()):
                rc = switch.main(["--config", str(config), "NEW_DB"])
            self.assertEqual(rc, 0)
            # 关 MUP 时库里仍是旧值；启动时已切成新值（证明顺序）。
            self.assertEqual(events, [("close", "OLD_DB"), ("start", "NEW_DB")])
            self.assertEqual(switch.read_database(config), "NEW_DB")

    def test_restore_from_backup(self):
        with tempfile.TemporaryDirectory() as td:
            config = self._config(td)
            backup = Path(td) / "user.config.bak_20260101_000000"
            backup.write_bytes(_config_text("RESTORED_DB"))
            with mock.patch.object(switch, "mup_pids", return_value=[]), \
                 mock.patch.object(switch, "close_mup", return_value=True), \
                 contextlib.redirect_stdout(io.StringIO()):
                rc = switch.main(["--config", str(config), "--restore", str(backup),
                                  "--no-restart"])
            self.assertEqual(rc, 0)
            self.assertEqual(switch.read_database(config), "RESTORED_DB")
            # 还原前也留一份当前值的备份：必须是新文件，且内容是还原前的 OLD_DB。
            added = set(Path(td).glob("user.config.pre_restore_*"))
            self.assertEqual(len(added), 1, added)
            self.assertEqual(switch.read_database(added.pop()), "OLD_DB")
            # 安全备份不能被 --restore-latest 选中，否则连跑两次会来回翻。
            self.assertEqual(switch.latest_backup(config), backup)
            with mock.patch.object(switch, "mup_pids", return_value=[]), \
                 mock.patch.object(switch, "close_mup", return_value=True), \
                 contextlib.redirect_stdout(io.StringIO()):
                rc = switch.main(["--config", str(config), "--restore-latest",
                                  "--no-restart"])
            self.assertEqual(rc, 0)
            self.assertEqual(switch.read_database(config), "RESTORED_DB")

    def test_missing_target_db_aborts_before_touching_config(self):
        with tempfile.TemporaryDirectory() as td:
            config = self._config(td)
            with mock.patch.object(switch, "database_exists", return_value=False), \
                 mock.patch.object(switch, "close_mup") as close, \
                 contextlib.redirect_stdout(io.StringIO()):
                rc = switch.main(["--config", str(config), "TYPO_DB"])
            self.assertEqual(rc, 2)
            close.assert_not_called()
            self.assertEqual(switch.read_database(config), "OLD_DB")

    def test_db_check_unavailable_warns_and_continues(self):
        with tempfile.TemporaryDirectory() as td:
            config = self._config(td)
            with mock.patch.object(switch, "database_exists", return_value=None), \
                 mock.patch.object(switch, "mup_pids", return_value=[]), \
                 mock.patch.object(switch, "close_mup", return_value=True), \
                 contextlib.redirect_stdout(io.StringIO()):
                rc = switch.main(["--config", str(config), "NEW_DB", "--no-restart"])
            self.assertEqual(rc, 0)
            self.assertEqual(switch.read_database(config), "NEW_DB")

    def test_no_db_check_skips_lookup(self):
        with tempfile.TemporaryDirectory() as td:
            config = self._config(td)
            with mock.patch.object(switch, "database_exists") as exists, \
                 mock.patch.object(switch, "mup_pids", return_value=[]), \
                 mock.patch.object(switch, "close_mup", return_value=True), \
                 contextlib.redirect_stdout(io.StringIO()):
                rc = switch.main(["--config", str(config), "NEW_DB", "--no-restart",
                                  "--no-db-check"])
            self.assertEqual(rc, 0)
            exists.assert_not_called()

    def test_close_failure_aborts_without_writing(self):
        with tempfile.TemporaryDirectory() as td:
            config = self._config(td)
            with mock.patch.object(switch, "mup_pids", return_value=[123]), \
                 mock.patch.object(switch, "close_mup", return_value=False), \
                 contextlib.redirect_stdout(io.StringIO()):
                rc = switch.main(["--config", str(config), "NEW_DB"])
            self.assertEqual(rc, 3)
            self.assertEqual(switch.read_database(config), "OLD_DB")

    def test_empty_exception_message_still_reports_type_name(self):
        """2026-11-17 实测：ElementNotVisible 等 str() 为空，不能打印成空白失败原因。"""
        with tempfile.TemporaryDirectory() as td:
            config = self._config(td)
            out = io.StringIO()

            def raise_blank(*_a, **_k):
                raise RuntimeError()

            with mock.patch.object(switch, "database_exists", return_value=True), \
                 mock.patch.object(switch, "mup_pids", return_value=[]), \
                 mock.patch.object(switch, "close_mup", return_value=True), \
                 mock.patch.object(switch, "start_mup", return_value=999), \
                 mock.patch.object(switch, "wait_and_login", side_effect=raise_blank), \
                 contextlib.redirect_stdout(out):
                rc = switch.main(["--config", str(config), "NEW_DB"])
            self.assertEqual(rc, 5)
            self.assertIn("启动/登录失败: RuntimeError", out.getvalue())

    def test_start_mup_does_not_inherit_pipes(self):
        """GUI 继承 stdout 会让 `... | tail` 永远不结束（工具已退出、管道仍被 MUP 持有）。"""
        proc = mock.Mock(pid=4242)
        with mock.patch.object(switch, "_exe_path", return_value=Path("C:/MUP/MUPSmartClient.exe")), \
             mock.patch.object(switch.subprocess, "Popen", return_value=proc) as popen:
            pid = switch.start_mup()
        self.assertEqual(pid, 4242)
        kwargs = popen.call_args.kwargs
        self.assertEqual(kwargs["stdin"], switch.subprocess.DEVNULL)
        self.assertEqual(kwargs["stdout"], switch.subprocess.DEVNULL)
        self.assertEqual(kwargs["stderr"], switch.subprocess.DEVNULL)


if __name__ == "__main__":
    unittest.main()
