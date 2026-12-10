# encoding: utf-8
"""mup_profiles（MUP 连接配置中心）的单元测试。

不读真实 MUP 安装、不连库、不联网：user.config 用临时 XML，store 用临时文件，
`test_connection` 的 SQL 通道注入假函数。重点守三条红线：
  · 永不读取/保存 Password 本体；
  · 应用配置只改环境变量、失败前不改半套；
  · MUP_VAULT_ROOT 只切 Vault，不搬数据根。
"""
import json
import os
from pathlib import Path

import pytest

import mup_paths
import mup_profiles as mp


def _write_mup_config(path: Path) -> Path:
    path.write_text(
        """<?xml version="1.0" encoding="utf-8"?>
<MUPConfigurationStore>
  <Version>1</Version>
  <Configurations>
    <MUPConfiguration>
      <MUPConfigurationDatabaseSettings>
        <IsLocal>false</IsLocal>
        <AccessType>Local</AccessType>
        <Server>(localdb)\\Meteodyn</Server>
        <Database>MUPLocalDb</Database>
        <Port>0</Port>
        <ConnectionMode>Windows</ConnectionMode>
        <Timeout>120</Timeout>
      </MUPConfigurationDatabaseSettings>
      <MUPConfigurationFtpSettings>
        <IsLocal>true</IsLocal>
        <FtpMode>FTP</FtpMode>
        <Port>21</Port>
        <IsSharedFolder>false</IsSharedFolder>
      </MUPConfigurationFtpSettings>
      <MUPConfigurationHPCSettings>
        <IsLocal>true</IsLocal>
        <Version>HPC_2012</Version>
        <APIMode>MICROSOFT</APIMode>
      </MUPConfigurationHPCSettings>
      <Name>MUP Local</Name>
    </MUPConfiguration>
    <MUPConfiguration>
      <MUPConfigurationDatabaseSettings>
        <IsLocal>false</IsLocal>
        <AccessType>SqlServer</AccessType>
        <Server>WIN-D1CV4QF2COF\\MUP</Server>
        <Database>MUPDB_sandbox</Database>
        <Port>1433</Port>
        <ConnectionMode>UserPassword</ConnectionMode>
        <Login>sa</Login>
        <Password>SHOULD-NEVER-BE-READ</Password>
        <Timeout>120</Timeout>
      </MUPConfigurationDatabaseSettings>
      <MUPConfigurationFtpSettings>
        <IsLocal>false</IsLocal>
        <Host>10.0.0.59</Host>
        <Port>21</Port>
        <Login>ftpuser</Login>
        <Password>SHOULD-NEVER-BE-READ</Password>
        <SharedFolder>#VaultAccess_SharedFolder#</SharedFolder>
        <IsSharedFolder>false</IsSharedFolder>
      </MUPConfigurationFtpSettings>
      <MUPConfigurationHPCSettings>
        <IsLocal>false</IsLocal>
        <Version>HPC_2019</Version>
        <Login>Administrator</Login>
        <Password>SHOULD-NEVER-BE-READ</Password>
        <APIMode>MICROSOFT</APIMode>
        <Url>https:\\\\10.0.0.64</Url>
        <JobTemplate>MTDJobs</JobTemplate>
      </MUPConfigurationHPCSettings>
      <Name>Sandbox SQL Server</Name>
    </MUPConfiguration>
    <MUPConfiguration>
      <MUPConfigurationDatabaseSettings>
        <AccessType>MySql</AccessType>
        <Server>10.0.0.59</Server>
        <Database>MUPDB</Database>
        <Port>3306</Port>
        <ConnectionMode>UserPassword</ConnectionMode>
        <Login>root</Login>
      </MUPConfigurationDatabaseSettings>
      <Name>CRRC MySql</Name>
    </MUPConfiguration>
  </Configurations>
</MUPConfigurationStore>
""",
        encoding="utf-8",
    )
    return path


def _store_file(tmp_path, monkeypatch):
    store = tmp_path / "mup_profiles.json"
    monkeypatch.setenv(mp.OVERRIDE_ENV, str(store))
    return store


def _no_install(monkeypatch):
    monkeypatch.setattr(mp, "_detect_mup_install_dir", lambda: "")
    monkeypatch.setattr(mp, "_mup_login_default", lambda: "admin")
    monkeypatch.setattr(mp, "_default_connection_name", lambda: "")


def _profiles(tmp_path, monkeypatch, store=None):
    config = _write_mup_config(tmp_path / "user.config")
    return mp.effective_profiles(store=store, config_path=config)


def _assert_no_secret_values(payload, marker="SHOULD-NEVER-BE-READ"):
    """没有口令值；任何 password 字段只能是 *PasswordFile 路径。"""
    text = json.dumps(payload, ensure_ascii=False)
    assert marker not in text

    def walk(obj):
        if isinstance(obj, dict):
            for key, value in obj.items():
                lowered = str(key).lower()
                if "password" in lowered and not lowered.endswith("passwordfile"):
                    raise AssertionError("unexpected password-like key: {}".format(key))
                walk(value)
        elif isinstance(obj, list):
            for item in obj:
                walk(item)

    walk(payload)


class TestParse:
    def test_parses_named_configs_without_passwords(self, tmp_path, monkeypatch):
        _no_install(monkeypatch)
        profiles = _profiles(tmp_path, monkeypatch)
        names = [p["name"] for p in profiles]
        assert names == ["MUP Local", "Sandbox SQL Server", "CRRC MySql"]

        local = profiles[0]
        assert local["db"]["server"] == r"(localdb)\Meteodyn"
        assert local["db"]["database"] == "MUPLocalDb"
        assert local["db"]["supported"] is True
        assert local["vault"]["kind"] == "local"

        sandbox = profiles[1]
        assert sandbox["db"]["login"] == "sa"
        assert sandbox["db"]["connectionMode"] == "UserPassword"
        assert sandbox["vault"]["kind"] == "ftp"
        assert sandbox["vault"]["uri"] == "ftp://ftpuser@10.0.0.59:21"
        assert sandbox["hpc"]["url"] == "https://10.0.0.64"
        assert sandbox["hpc"]["template"] == "MTDJobs"

        mysql = profiles[2]
        assert mysql["db"]["supported"] is False
        assert "只支持 SQL Server" in mysql["db"]["unsupportedReason"]

        _assert_no_secret_values(profiles)

    def test_missing_config_returns_fallback(self, tmp_path, monkeypatch):
        _no_install(monkeypatch)
        profiles = mp.effective_profiles(config_path=tmp_path / "missing.config")
        assert len(profiles) == 1
        assert profiles[0]["name"] == "本地默认"
        assert profiles[0]["db"]["database"] == "MUPLocalDb"

    def test_shared_folder_becomes_vault_root(self, tmp_path, monkeypatch):
        _no_install(monkeypatch)
        config = tmp_path / "user.config"
        config.write_text(
            """<MUPConfigurationStore><Configurations><MUPConfiguration>
            <MUPConfigurationDatabaseSettings><AccessType>SqlServer</AccessType>
            <Server>srv</Server><Database>MUPDB</Database></MUPConfigurationDatabaseSettings>
            <MUPConfigurationFtpSettings><IsSharedFolder>true</IsSharedFolder>
            <SharedFolder>\\\\nas\\MUPVault</SharedFolder></MUPConfigurationFtpSettings>
            <Name>Share</Name></MUPConfiguration></Configurations></MUPConfigurationStore>""",
            encoding="utf-8")
        profiles = mp.effective_profiles(config_path=config)
        assert profiles[0]["vault"]["kind"] == "shared"
        assert profiles[0]["vault"]["root"] == r"\\nas\MUPVault"


class TestStoreAndOverrides:
    def test_override_deep_merges_and_saves_without_secrets(self, tmp_path, monkeypatch):
        _no_install(monkeypatch)
        _store_file(tmp_path, monkeypatch)
        config = _write_mup_config(tmp_path / "user.config")
        mp.save_profile("Sandbox SQL Server",
                        {"db": {"database": "MUPDB_sandbox2"},
                         "vault": {"root": str(tmp_path)}},
                        config_path=config)
        profiles = mp.effective_profiles(config_path=config)
        sandbox = next(p for p in profiles if p["name"] == "Sandbox SQL Server")
        assert sandbox["db"]["database"] == "MUPDB_sandbox2"
        assert sandbox["db"]["server"] == r"WIN-D1CV4QF2COF\MUP"
        assert sandbox["vault"]["root"] == str(tmp_path)

        saved = json.loads(mp.default_store_path().read_text(encoding="utf-8"))
        _assert_no_secret_values(saved)
        assert saved["profiles"]["Sandbox SQL Server"]["db"]["database"] == "MUPDB_sandbox2"

    def test_explicit_insecure_tls_choice_persists(self, tmp_path, monkeypatch):
        """默认不跳过 TLS；连接配置显式勾选后必须落盘并在应用时生效。

        2026-12-10 决策：不做「安装器无条件写 insecureTls:true」的默认降级，
        只保留用户在连接配置里的显式选择。本用例锁住 false → true → 环境变量
        的完整链路，防止以后又把勾选态丢掉（等于悄悄恢复默认校验）。
        """
        _no_install(monkeypatch)
        _store_file(tmp_path, monkeypatch)
        config = _write_mup_config(tmp_path / "user.config")

        base = next(p for p in mp.effective_profiles(config_path=config)
                    if p["name"] == "Sandbox SQL Server")
        assert base["hpc"]["insecureTls"] is False

        # 同时切成 Windows 认证，避免测试夹具里的 SQL 用户没有配对口令文件而
        # 让 apply_profile 在 TLS 之前失败（与本用例无关）。
        mp.save_profile("Sandbox SQL Server",
                        {"db": {"connectionMode": "windows", "login": ""},
                         "hpc": {"insecureTls": True}},
                        config_path=config)
        saved = next(p for p in mp.effective_profiles(config_path=config)
                     if p["name"] == "Sandbox SQL Server")
        assert saved["hpc"]["insecureTls"] is True

        env = {}
        mp.apply_profile(saved, env=env)
        assert env["MUP_SEND_INSECURE_TLS"] == "1"

    def test_installer_custom_profile_is_effective(self, tmp_path):
        """安装器写 customProfiles 的「安装向导」必须真的出现在连接配置里。

        2026-12-10 发现：安装器旧实现把 profile 写到 ``store.profiles``，而该
        字典只是 MUP 命名连接的覆盖层；没有同名 MUP 连接时整个 profile（包括
        凭据和 TLS 选择）都不会出现在 ``effective_profiles``，属于静默失效。
        """
        store = {
            "version": 1,
            "active": "安装向导",
            "profiles": {},
            "customProfiles": [{
                "name": "安装向导",
                "db": {"supported": True, "backend": "dotnet"},
                "vault": {},
                "hpc": {"insecureTls": True},
                "mup": {},
            }],
            "mupLogins": [],
        }
        config = tmp_path / "missing.config"
        profiles = mp.effective_profiles(store=store, config_path=config)
        installer = next(p for p in profiles if p["name"] == "安装向导")
        assert installer["source"] == "custom"
        assert installer["hpc"]["insecureTls"] is True
        assert mp.active_profile(store=store, config_path=config)["name"] == "安装向导"

        env = {}
        mp.apply_profile(installer, env=env)
        assert env["MUP_SEND_INSECURE_TLS"] == "1"

    def test_rejects_password_material(self, tmp_path, monkeypatch):
        _no_install(monkeypatch)
        _store_file(tmp_path, monkeypatch)
        with pytest.raises(mp.ProfileError):
            mp.save_store({"version": 1, "profiles": {"x": {"db": {"password": "p"}}}})
        with pytest.raises(mp.ProfileError):
            mp.save_store({"version": 1, "profiles": {"x": {"db": {"connectionString": "cs"}}}})

    def test_password_file_path_is_allowed(self, tmp_path, monkeypatch):
        _no_install(monkeypatch)
        _store_file(tmp_path, monkeypatch)
        path = mp.save_store({"version": 1, "profiles": {
            "x": {"db": {"sqlPasswordFile": str(tmp_path / "pw.txt")}}}})
        assert path.exists()

    def test_clone_and_delete_custom_profile(self, tmp_path, monkeypatch):
        _no_install(monkeypatch)
        store_path = _store_file(tmp_path, monkeypatch)
        config = _write_mup_config(tmp_path / "user.config")
        mp.clone_profile("Sandbox SQL Server", "沙箱副本",
                         {"db": {"database": "MUPDB_sandbox"}},
                         config_path=config)
        assert mp.get_profile("沙箱副本", config_path=config) is not None
        profiles = mp.effective_profiles(config_path=config)
        clone = next(p for p in profiles if p["name"] == "沙箱副本")
        assert clone["source"] == "custom"
        assert clone["db"]["database"] == "MUPDB_sandbox"
        assert clone["db"]["server"] == r"WIN-D1CV4QF2COF\MUP"

        mp.delete_profile("沙箱副本", config_path=config)
        assert all(p["name"] != "沙箱副本" for p in mp.effective_profiles(config_path=config))
        assert store_path.exists()

    def test_reset_override_restores_mup_value(self, tmp_path, monkeypatch):
        _no_install(monkeypatch)
        _store_file(tmp_path, monkeypatch)
        config = _write_mup_config(tmp_path / "user.config")
        mp.save_profile("MUP Local", {"db": {"database": "X_verify"}}, config_path=config)
        assert mp.get_profile("MUP Local", mp.load_store(),
                              config_path=config)["db"]["database"] == "X_verify"
        mp.reset_profile("MUP Local")
        assert mp.get_profile("MUP Local", mp.load_store(),
                              config_path=config)["db"]["database"] == "MUPLocalDb"

    def test_active_prefers_saved_then_default_connection(self, tmp_path, monkeypatch):
        _no_install(monkeypatch)
        _store_file(tmp_path, monkeypatch)
        config = _write_mup_config(tmp_path / "user.config")
        mp.set_active("Sandbox SQL Server", config_path=config)
        # monkeypatch 的 _no_install 会覆盖 _default_connection_name；这里直接断言保存值
        assert mp.active_profile(config_path=config)["name"] == "Sandbox SQL Server"

        monkeypatch.setattr(mp, "_default_connection_name", lambda: "MUP Local")
        store = mp.load_store()
        store["active"] = "不存在"
        monkeypatch.setattr(mp, "load_store", lambda *a, **k: store)
        assert mp.active_profile(config_path=config)["name"] == "MUP Local"

    def test_remember_mup_login_dedupes_and_persists(self, tmp_path, monkeypatch):
        _no_install(monkeypatch)
        _store_file(tmp_path, monkeypatch)
        config = _write_mup_config(tmp_path / "user.config")
        monkeypatch.setattr(mp, "_mup_login_default", lambda: "")

        assert mp.known_mup_logins(config_path=config) == []
        mp.remember_mup_login("20251080", config_path=config)
        # 大小写不同视为同一账号，不重复记
        logins = mp.remember_mup_login("20251080", config_path=config)
        assert logins == ["20251080"]
        logins = mp.remember_mup_login("ZhangSan", config_path=config)
        assert logins == ["ZhangSan", "20251080"]
        # 最新在前，落盘可重读（下拉下次启动直接可用）
        assert mp.load_store()["mupLogins"] == ["ZhangSan", "20251080"]
        assert mp.known_mup_logins(config_path=config)[:2] == ["ZhangSan", "20251080"]

    def test_remember_mup_login_caps_history(self, tmp_path, monkeypatch):
        _no_install(monkeypatch)
        _store_file(tmp_path, monkeypatch)
        config = _write_mup_config(tmp_path / "user.config")
        monkeypatch.setattr(mp, "_mup_login_default", lambda: "")
        for index in range(mp.MAX_REMEMBERED_MUP_LOGINS + 5):
            mp.remember_mup_login("user{:03d}".format(index), config_path=config)
        logins = mp.known_mup_logins(config_path=config)
        assert len(logins) == mp.MAX_REMEMBERED_MUP_LOGINS
        assert logins[0] == "user{:03d}".format(mp.MAX_REMEMBERED_MUP_LOGINS + 4)

    def test_load_store_normalizes_login_memory(self, tmp_path, monkeypatch):
        _no_install(monkeypatch)
        store_path = _store_file(tmp_path, monkeypatch)
        store_path.write_text(json.dumps({
            "version": mp.STORE_VERSION, "active": "", "profiles": {},
            "customProfiles": [],
            "mupLogins": [" 20251080 ", "20251080", "", "ZhangSan"],
        }, ensure_ascii=False), encoding="utf-8")
        assert mp.load_store()["mupLogins"] == ["20251080", "ZhangSan"]


class TestApplyProfile:
    def test_applies_sql_vault_hpc_env(self, tmp_path, monkeypatch):
        _no_install(monkeypatch)
        config = _write_mup_config(tmp_path / "user.config")
        sandbox = next(p for p in mp.effective_profiles(config_path=config)
                       if p["name"] == "Sandbox SQL Server")
        pw_file = tmp_path / "sql_pw.txt"
        mp.write_password_file(pw_file, "pw")
        sandbox["db"]["sqlPasswordFile"] = str(pw_file)
        ftp_pw_file = tmp_path / "ftp_pw.txt"
        mp.write_password_file(ftp_pw_file, "ftppw")
        sandbox["vault"]["passwordFile"] = str(ftp_pw_file)
        env = {}
        result = mp.apply_profile(sandbox, env)
        assert env["MUP_LOCALDB_SERVER"] == r"WIN-D1CV4QF2COF\MUP"
        assert env["MUP_LOCALDB_NAME"] == "MUPDB_sandbox"
        assert env["MUP_PROD_DBS"] == "MUPLocalDb;MUPDB"
        assert env["MUP_SQL_BACKEND"] == "dotnet"
        assert env["MUP_SQL_USER"] == "sa"
        assert env["MUP_SQL_PASSWORD_FILE"] == str(pw_file)
        assert env["MUP_SEND_VAULT_URI"] == "ftp://ftpuser@10.0.0.59:21"
        assert env["MUP_FTP_PW_FILE"] == str(ftp_pw_file)
        assert "MUP_FTP_PW" not in env
        assert env["MUP_SEND_HPC_URL"] == "https://10.0.0.64"
        assert env["MUP_SEND_HPC_TEMPLATE"] == "MTDJobs"
        assert env["MUP_SEND_LOGIN"] == "admin"
        assert result["db"]["database"] == "MUPDB_sandbox"
        assert "MUP_DATA_DIR" not in env

    def test_windows_auth_clears_stale_user_and_password_file(self, tmp_path, monkeypatch):
        _no_install(monkeypatch)
        config = _write_mup_config(tmp_path / "user.config")
        local = next(p for p in mp.effective_profiles(config_path=config)
                     if p["name"] == "MUP Local")
        env = {"MUP_SQL_USER": "old", "MUP_SQL_PASSWORD_FILE": "old.txt",
               "MUP_FTP_PW_FILE": "old_ftp.txt", "MUP_FTP_PW": "inline"}
        mp.apply_profile(local, env)
        assert "MUP_SQL_USER" not in env
        assert "MUP_SQL_PASSWORD_FILE" not in env
        assert "MUP_FTP_PW_FILE" not in env
        assert "MUP_FTP_PW" not in env

    def test_auth_pair_is_fail_closed_before_env_mutation(self, tmp_path, monkeypatch):
        _no_install(monkeypatch)
        config = _write_mup_config(tmp_path / "user.config")
        sandbox = next(p for p in mp.effective_profiles(config_path=config)
                       if p["name"] == "Sandbox SQL Server")
        sandbox["db"]["sqlPasswordFile"] = ""
        env = {"KEEP": "1"}
        with pytest.raises(mp.ProfileError):
            mp.apply_profile(sandbox, env)
        assert env == {"KEEP": "1"}

    def test_unsupported_mysql_refuses_without_mutation(self, tmp_path, monkeypatch):
        _no_install(monkeypatch)
        config = _write_mup_config(tmp_path / "user.config")
        mysql = next(p for p in mp.effective_profiles(config_path=config)
                     if p["name"] == "CRRC MySql")
        env = {"KEEP": "1"}
        with pytest.raises(mp.ProfileError):
            mp.apply_profile(mysql, env)
        assert env == {"KEEP": "1"}

    def test_warning_for_db_without_replica_suffix(self, tmp_path, monkeypatch):
        _no_install(monkeypatch)
        config = _write_mup_config(tmp_path / "user.config")
        local = next(p for p in mp.effective_profiles(config_path=config)
                     if p["name"] == "MUP Local")
        local["db"]["database"] = "WT_DB"
        result = mp.apply_profile(local, {})
        assert "不在生产名单" in result["warning"]

    def test_temporary_env_restores_everything(self, tmp_path, monkeypatch):
        _no_install(monkeypatch)
        config = _write_mup_config(tmp_path / "user.config")
        local = next(p for p in mp.effective_profiles(config_path=config)
                     if p["name"] == "MUP Local")
        monkeypatch.setenv("MUP_LOCALDB_NAME", "before")
        with mp.temporary_env(local):
            assert os.environ["MUP_LOCALDB_NAME"] == "MUPLocalDb"
        assert os.environ["MUP_LOCALDB_NAME"] == "before"

    def test_startup_profile_follows_saved_active(self, tmp_path, monkeypatch):
        _no_install(monkeypatch)
        _store_file(tmp_path, monkeypatch)
        config = _write_mup_config(tmp_path / "user.config")
        pw_file = tmp_path / "sql_pw.txt"
        mp.write_password_file(pw_file, "pw")
        mp.save_profile("Sandbox SQL Server",
                        {"db": {"sqlPasswordFile": str(pw_file)}},
                        config_path=config)
        mp.set_active("Sandbox SQL Server", config_path=config)
        env = {}
        info = mp.apply_startup_profile(env)
        assert info["name"] == "Sandbox SQL Server"
        assert env["MUP_LOCALDB_NAME"] == "MUPDB_sandbox"
        assert env["MUP_SEND_VAULT_URI"] == "ftp://ftpuser@10.0.0.59:21"
        assert info["note"] == ""

    def test_startup_profile_falls_back_from_unsupported(self, tmp_path, monkeypatch):
        _no_install(monkeypatch)
        _store_file(tmp_path, monkeypatch)
        config = _write_mup_config(tmp_path / "user.config")
        mp.set_active("CRRC MySql", config_path=config)
        env = {}
        info = mp.apply_startup_profile(env)
        assert "已改用" in info["note"]
        assert info["name"] == "MUP Local"
        assert env["MUP_LOCALDB_NAME"] == "MUPLocalDb"

    def test_startup_profile_can_be_skipped(self, tmp_path, monkeypatch):
        _no_install(monkeypatch)
        monkeypatch.setenv("WT_SKIP_MUP_PROFILE", "1")
        env = {"KEEP": "1"}
        info = mp.apply_startup_profile(env)
        assert info == {"skipped": True}
        assert env == {"KEEP": "1"}

    def test_is_prod_database(self, tmp_path, monkeypatch):
        _no_install(monkeypatch)
        config = _write_mup_config(tmp_path / "user.config")
        local = next(p for p in mp.effective_profiles(config_path=config)
                     if p["name"] == "MUP Local")
        assert mp.is_prod_database(local, "MUPLocalDb") is True
        assert mp.is_prod_database(local, "mupdb") is True
        assert mp.is_prod_database(local, "MUPDB_sandbox") is False


class TestSecretsAndDisplay:
    def test_redacted_profile_has_no_password_fields(self, tmp_path, monkeypatch):
        _no_install(monkeypatch)
        config = _write_mup_config(tmp_path / "user.config")
        sandbox = next(p for p in mp.effective_profiles(config_path=config)
                       if p["name"] == "Sandbox SQL Server")
        view = mp.redacted_profile(sandbox)
        _assert_no_secret_values(view)
        assert view["db"]["login"] == "sa"
        assert view["hpc"]["login"] == "Administrator"

    def test_write_password_file(self, tmp_path):
        path = tmp_path / "secret" / "sql.txt"
        mp.write_password_file(path, "p@ss")
        assert path.read_text(encoding="utf-8") == "p@ss\n"
        with pytest.raises(mp.ProfileError):
            mp.write_password_file(path, "other")
        mp.write_password_file(path, "other", overwrite=True)
        assert path.read_text(encoding="utf-8") == "other\n"


class TestTestConnection:
    def test_reports_checks_with_fake_sql(self, tmp_path, monkeypatch):
        _no_install(monkeypatch)
        config = _write_mup_config(tmp_path / "user.config")
        vault = tmp_path / "vault"
        (vault / "SYNTHESIS_FILES").mkdir(parents=True)
        local = next(p for p in mp.effective_profiles(config_path=config)
                     if p["name"] == "MUP Local")
        local["vault"] = {"kind": "local", "root": str(vault), "uri": ""}
        local["hpc"] = {"url": "https://hpc", "login": "u"}
        mup_dir = tmp_path / "MUP"
        mup_dir.mkdir()
        (mup_dir / "PROD_MUPSmartClient.ini").write_text("[data]\n", encoding="utf-8")
        local["mup"] = {"installDir": str(mup_dir),
                        "settings": str(mup_dir / "PROD_MUPSmartClient.ini")}
        import mup_sql
        monkeypatch.setattr(
            mup_sql, "run_sql",
            lambda db, sql, timeout=120, read_only=False: (True, "MUPLocalDb", ""))
        result = mp.test_connection(local)
        assert result["ok"] is True
        names = [c["name"] for c in result["checks"]]
        assert names == ["db", "vault", "mup", "hpc"]

    def test_failed_sql_is_a_failed_check(self, tmp_path, monkeypatch):
        _no_install(monkeypatch)
        config = _write_mup_config(tmp_path / "user.config")
        local = next(p for p in mp.effective_profiles(config_path=config)
                     if p["name"] == "MUP Local")
        local["mup"] = {"installDir": str(tmp_path), "settings": ""}
        local["hpc"] = {"url": ""}
        import mup_sql
        monkeypatch.setattr(
            mup_sql, "run_sql",
            lambda db, sql, timeout=120, read_only=False: (False, "", "login failed"))
        result = mp.test_connection(local)
        assert result["ok"] is False
        assert any(c["name"] == "db" and not c["ok"] for c in result["checks"])


class TestMupPathsSemantics:
    def test_vault_root_does_not_change_data_root(self, tmp_path, monkeypatch):
        data_root = tmp_path / "data"
        vault = data_root / "local_admin_x"
        (vault / "SYNTHESIS_FILES").mkdir(parents=True)
        monkeypatch.setenv("MUP_DATA_DIR", str(data_root))
        monkeypatch.setenv("MUP_VAULT_ROOT", str(vault))
        assert Path(mup_paths.data_root()) == data_root
        assert Path(mup_paths.vault_root()) == vault

    def test_env_vault_root_wins_over_data_root(self, tmp_path, monkeypatch):
        data_root = tmp_path / "data"
        other = data_root / "local_other"
        other.mkdir(parents=True)
        explicit = tmp_path / "explicit_vault"
        (explicit / "SYNTHESIS_FILES").mkdir(parents=True)
        monkeypatch.setenv("MUP_DATA_DIR", str(data_root))
        monkeypatch.setenv("MUP_VAULT_ROOT", str(explicit))
        assert Path(mup_paths.vault_root()) == explicit
        assert Path(mup_paths.vault_root(str(explicit))) == explicit

    def test_vault_root_prefers_data_bearing_local(self, tmp_path, monkeypatch):
        import time
        base = tmp_path / "data"
        empty = base / "local_u_new"
        with_data = base / "local_u_old"
        (empty / "SYNTHESIS_FILES").mkdir(parents=True)
        (with_data / "SYNTHESIS_FILES").mkdir(parents=True)
        (with_data / "SYNTHESIS_FILES" / "x_synthesis_1.wrp").write_bytes(b"x")
        now = time.time()
        # 空 vault 目录更新；有产物的更旧 —— 默认仍应选有产物的
        os.utime(str(empty), (now, now))
        os.utime(str(with_data), (now - 100, now - 100))
        monkeypatch.setenv("MUP_DATA_DIR", str(base))
        monkeypatch.delenv("MUP_VAULT_ROOT", raising=False)
        assert Path(mup_paths.vault_root()) == with_data

    def test_vault_root_falls_back_to_newest_without_artifacts(self, tmp_path, monkeypatch):
        import time
        base = tmp_path / "data"
        older = base / "local_u_older"
        newer = base / "local_u_newer"
        for path in (older, newer):
            (path / "SYNTHESIS_FILES").mkdir(parents=True)
        now = time.time()
        os.utime(str(older), (now - 100, now - 100))
        os.utime(str(newer), (now, now))
        monkeypatch.setenv("MUP_DATA_DIR", str(base))
        monkeypatch.delenv("MUP_VAULT_ROOT", raising=False)
        assert Path(mup_paths.vault_root()) == newer

    def test_explicit_empty_vault_root_is_respected(self, tmp_path, monkeypatch):
        base = tmp_path / "data"
        explicit = base / "local_u_empty"
        (explicit / "SYNTHESIS_FILES").mkdir(parents=True)
        other = base / "local_u_data"
        (other / "SYNTHESIS_FILES").mkdir(parents=True)
        (other / "SYNTHESIS_FILES" / "a.wrp").write_bytes(b"x")
        monkeypatch.setenv("MUP_DATA_DIR", str(base))
        monkeypatch.delenv("MUP_VAULT_ROOT", raising=False)
        assert Path(mup_paths.vault_root(str(explicit))) == explicit
