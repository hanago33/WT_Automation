# encoding: utf-8
"""tools/mup_firstrun_probe.py（内网首验只读探针）契约测试。

全程零真实库、零网络、零子进程：SQL 通道注入假 query 函数；连接配置注入假
profile；只验证纯逻辑与脱敏。

覆盖：
  · 脱敏：口令、连接串、URI userinfo、口令文件路径都不进输出；
  · env 摘要：配置/库/Vault/HPC/MUP/开关字段齐全，口令类只报布尔；
  · db 探针：原样结果、读库失败即 ProbeError（CLI 收口为退出码 2）；
  · case 探针：Case 不存在 / 多义 → 明确报错；CFD 与综合的计数与状态解析
    按真实 SQL 形状（外键拼写、列顺序）核对；
  · CLI：退出码 2（Case 不存在）、证据 JSON 落盘且脱敏。
"""
import contextlib
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tools"))

import mup_firstrun_probe as mfp  # noqa: E402

CASE_ID = "ea368c7f-9810-487d-be4c-bbcc9339c83e"
CASE_ID_2 = "11111111-2222-3333-4444-555555555555"
CFD_ID = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
SYN_ID = "99999999-8888-7777-6666-555555555555"

FAKE_PROFILE = {
    "name": "内网目标",
    "source": "custom",
    "db": {
        "accessType": "SqlServer",
        "server": "SQLHOST\\MUP,57000",
        "database": "MUPDB_sandbox",
        "connectionMode": "UserPassword",
        "login": "MUP_RO",
        "prodDbNames": ["MUPDB"],
        "sqlPasswordFile": r"C:\secret\pwd.txt",
        "backend": "dotnet",
        "supported": True,
        "unsupportedReason": "",
    },
    "vault": {
        "kind": "ftp",
        "root": "",
        "uri": "ftp://vaultuser:vaultpw@vaulthost:21",
    },
    "hpc": {
        "url": "https://hpcuser@cluster.example",
        "login": "hpcuser",
        "template": "MTDJobs",
        "version": "HPC_2019",
        "apiMode": "MICROSOFT",
        "isLocal": False,
    },
    "mup": {
        "installDir": r"C:\Program Files\Meteodyn\MeteodynUniverse",
        "settings": r"C:\Program Files\Meteodyn\MeteodynUniverse\PROD_MUPSmartClient.ini",
        "login": "mupuser",
    },
}


def _fake_query_factory(case_rows=None, cfd_rows=None, syn_rows=None):
    """假 query：按 SQL 形状分派，返回固定的行。"""
    calls = []

    def query(db, sql):
        calls.append((db, sql))
        text = " ".join(str(sql).split())
        if "SUSER_SNAME" in text:
            return [["MUPHOST\\MUP,57000", "MUPDB_sandbox", "DOMAIN\\mupuser"]]
        if "dbo.Sites" in text:
            return list(case_rows or [])
        if "FROM dbo.Cases" in text and "SELECT Id" in text:
            return [[CASE_ID]]
        if "DASCFDObject" in text:
            return list(cfd_rows or [])
        if "FROM dbo.WRAAnalysis a" in text:
            return list(syn_rows or [])
        return []

    query.calls = calls
    return query


class TestRedaction(unittest.TestCase):
    def test_redact_text_masks_password_value(self):
        text = "Server=SQLHOST;Database=MUPDB;Password=fakepass;"
        out = mfp.redact_text(text)
        self.assertNotIn("fakepass", out)
        self.assertIn("<REDACTED>", out)
        self.assertIn("Server=SQLHOST", out)

    def test_redact_text_keeps_harmless_text(self):
        self.assertEqual(mfp.redact_text("plain error text"), "plain error text")

    def test_sanitize_uri_strips_userinfo(self):
        safe, has_user = mfp.sanitize_uri("ftp://user:pw@host:21")
        self.assertTrue(has_user)
        self.assertNotIn("pw@", safe)
        self.assertIn("<REDACTED>@host:21", safe)

    def test_sanitize_uri_keeps_plain_uri(self):
        safe, has_user = mfp.sanitize_uri("https://cluster.example")
        self.assertFalse(has_user)
        self.assertEqual(safe, "https://cluster.example")

    def test_scrub_payload_masks_secret_like_keys(self):
        payload = {
            "sqlPasswordFile": r"C:\secret\pwd.txt",
            "passwordConfigured": True,
            "nested": {"connectionString": "Server=x;Password=fakepass;"},
        }
        out = mfp.scrub_payload(payload)
        self.assertNotIn("C:\\secret\\pwd.txt", json.dumps(out, ensure_ascii=False))
        self.assertNotIn("fakepass", json.dumps(out, ensure_ascii=False))
        self.assertIs(out["passwordConfigured"], True)


class TestEnvSummary(unittest.TestCase):
    def _env(self):
        return {
            "MUP_LOCALDB_SERVER": "SQLHOST\\MUP,57000",
            "MUP_LOCALDB_NAME": "MUPDB_sandbox",
            "MUP_SQL_BACKEND": "dotnet",
            "MUP_PROD_DBS": "MUPDB;MUPLocalDb",
            "MUP_SQL_USER": "MUP_RO",
            "MUP_SQL_PASSWORD_FILE": r"C:\secret\pwd.txt",
            "MUP_SEND_CONN": "Server=SQLHOST;Password=fakepass;",
        }

    def test_env_summary_never_leaks_secrets(self):
        summary = mfp.build_env_summary(
            FAKE_PROFILE, env=self._env(), vault_root="",
            launcher_state={"simpleGateDbFace": True})
        blob = json.dumps(summary, ensure_ascii=False)
        self.assertNotIn("fakepass", blob)
        self.assertNotIn("C:\\secret\\pwd.txt", blob)
        self.assertNotIn("vaultpw", blob)
        self.assertNotIn("vaultuser", blob)
        self.assertNotIn("hpcuser@", blob)
        self.assertNotIn("Password=", blob)

    def test_env_summary_reports_flags_not_values(self):
        summary = mfp.build_env_summary(
            FAKE_PROFILE, env=self._env(), vault_root="",
            launcher_state={"simpleGateDbFace": True})
        db = summary["db"]
        self.assertEqual(db["authMode"], "userpassword")
        self.assertTrue(db["passwordConfigured"])
        self.assertTrue(db["passwordFileConfigured"])
        self.assertTrue(db["connectionStringConfigured"])
        self.assertFalse(db["isProdDatabase"])  # MUPDB_sandbox 不是生产库
        self.assertEqual(db["backend"], "dotnet")
        self.assertEqual(summary["switches"]["dbFaceGate"], True)
        self.assertTrue(summary["hpc"]["urlHasUserinfo"])
        self.assertTrue(summary["vault"]["uriHasUserinfo"])

    def test_env_summary_marks_production_database(self):
        profile = json.loads(json.dumps(FAKE_PROFILE))
        profile["db"]["database"] = "MUPDB"
        summary = mfp.build_env_summary(profile, env={}, vault_root="")
        self.assertTrue(summary["db"]["isProdDatabase"])

    def test_env_summary_vault_root_reachability(self):
        with tempfile.TemporaryDirectory() as tmp:
            summary = mfp.build_env_summary(
                FAKE_PROFILE, env={}, vault_root=tmp)
            self.assertTrue(summary["vault"]["rootReachable"])
        summary = mfp.build_env_summary(
            FAKE_PROFILE, env={}, vault_root=os.path.join("X:", "nope"))
        self.assertFalse(summary["vault"]["rootReachable"])


class TestDbProbe(unittest.TestCase):
    def test_probe_db_returns_raw_result(self):
        query = _fake_query_factory()
        query = mock.Mock(side_effect=lambda db, sql: [
            ["MUPHOST\\MUP,57000", "MUPDB_sandbox", "DOMAIN\\mupuser"]])
        info = mfp.probe_db(query=query, db="MUPDB_sandbox")
        self.assertEqual(info["serverName"], "MUPHOST\\MUP,57000")
        self.assertEqual(info["databaseName"], "MUPDB_sandbox")
        self.assertEqual(info["loginName"], "DOMAIN\\mupuser")
        self.assertEqual(
            info["raw"], "MUPHOST\\MUP,57000|MUPDB_sandbox|DOMAIN\\mupuser")

    def test_probe_db_reads_the_expected_statement(self):
        seen = {}

        def query(db, sql):
            seen["db"] = db
            seen["sql"] = " ".join(sql.split())
            return [["srv", "db", "usr"]]

        mfp.probe_db(query=query, db="MUPDB_sandbox")
        self.assertEqual(seen["db"], "MUPDB_sandbox")
        self.assertIn("@@SERVERNAME", seen["sql"])
        self.assertIn("DB_NAME()", seen["sql"])
        self.assertIn("SUSER_SNAME()", seen["sql"])

    def test_probe_db_failure_raises_probe_error(self):
        def query(db, sql):
            raise RuntimeError("Login failed for user 'x'; Password=fakepass;")

        with self.assertRaises(mfp.ProbeError) as ctx:
            mfp.probe_db(query=query, db="MUPDB_sandbox")
        self.assertNotIn("fakepass", str(ctx.exception))

    def test_probe_db_requires_target_database(self):
        with self.assertRaises(mfp.ProbeError):
            mfp.probe_db(query=_fake_query_factory(), db="")


class TestCaseProbe(unittest.TestCase):
    CFD_ROWS = [
        # id, direction, stability, outputsRows, execStatus, errorCode, families
        [CFD_ID, "45", "2", "1", "2", "", "9"],
        ["bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb", "270", "1", "1", "0", "", "0"],
    ]
    SYN_ROWS = [
        # id, name, number, outputsRows, execStatus, errorCode
        [SYN_ID, "综合1", "1", "1", "2", ""],
    ]

    def test_case_counts_and_states(self):
        query = _fake_query_factory(
            case_rows=[[CASE_ID]], cfd_rows=self.CFD_ROWS, syn_rows=self.SYN_ROWS)
        info = mfp.probe_case(query=query, db="MUPDB_sandbox", token="SITE-A")
        self.assertEqual(info["caseId"], CASE_ID)
        self.assertEqual(info["cfd"]["objects"], 2)
        self.assertEqual(info["cfd"]["states"]["done"], 1)
        self.assertEqual(info["cfd"]["states"]["pending"], 1)
        self.assertEqual(info["synthesis"]["cards"], 1)
        self.assertEqual(info["synthesis"]["states"]["done"], 1)
        self.assertEqual(info["cfd"]["items"][0]["families"], 9)
        self.assertEqual(info["cfd"]["items"][0]["executionStatus"], 2)

    def test_case_states_flag_cancelled_and_bad_outputs(self):
        query = _fake_query_factory(
            case_rows=[[CASE_ID]],
            cfd_rows=[[CFD_ID, "45", "2", "1", "2", "1000#Cancelled", "0"]],
            syn_rows=[[SYN_ID, "综合1", "1", "0", "0", ""]])
        info = mfp.probe_case(query=query, db="MUPDB_sandbox", token="SITE-A")
        self.assertEqual(info["cfd"]["states"]["cancelled"], 1)
        self.assertEqual(info["synthesis"]["states"]["bad_outputs"], 1)

    def test_case_sql_uses_real_foreign_keys(self):
        query = _fake_query_factory(
            case_rows=[[CASE_ID]], cfd_rows=self.CFD_ROWS, syn_rows=self.SYN_ROWS)
        mfp.probe_case(query=query, db="MUPDB_sandbox", token="SITE-A")
        texts = [" ".join(sql.split()) for _db, sql in query.calls]
        cfd_sql = [t for t in texts if "DASCFDObject" in t]
        syn_sql = [t for t in texts if "FROM dbo.WRAAnalysis a" in t]
        self.assertTrue(cfd_sql)
        self.assertTrue(syn_sql)
        self.assertIn("dbo.CFDOutputs o WHERE o.CFD_Id=cfd.Id", cfd_sql[0])
        self.assertIn("dbo.CFDResultFiles crf", cfd_sql[0])
        self.assertIn("f.Id=crf.FileId", cfd_sql[0])
        self.assertIn("WHERE crf.CFDId=cfd.Id", cfd_sql[0])
        self.assertIn("dbo.WROutputs o WHERE o.WRAnalysis_Id=a.Id", syn_sql[0])

    def test_case_not_found_raises_clear_error(self):
        query = _fake_query_factory(case_rows=[])
        with self.assertRaises(mfp.ProbeError) as ctx:
            mfp.probe_case(query=query, db="MUPDB_sandbox", token="SITE-A")
        self.assertIn("Case 解析失败", str(ctx.exception))
        self.assertIn("站点不存在", str(ctx.exception))

    def test_case_ambiguous_raises_clear_error(self):
        query = _fake_query_factory(case_rows=[[CASE_ID], [CASE_ID_2]])
        with self.assertRaises(mfp.ProbeError) as ctx:
            mfp.probe_case(query=query, db="MUPDB_sandbox", token="SITE-A")
        message = str(ctx.exception)
        self.assertIn("无法唯一确定", message)
        self.assertIn("2", message)

    def test_case_requires_token(self):
        with self.assertRaises(mfp.ProbeError):
            mfp.probe_case(query=_fake_query_factory(), db="MUPDB_sandbox",
                           token="")


class TestCli(unittest.TestCase):
    def _patched_profile(self):
        return mock.patch.object(mfp.mup_profiles, "active_profile",
                                 return_value=FAKE_PROFILE)

    def test_cli_case_missing_returns_exit_code_two(self):
        query = _fake_query_factory(case_rows=[])
        with self._patched_profile(), \
                mock.patch.object(mfp, "_default_query", query):
            rc = mfp.main(["case", "SITE-A"])
        self.assertEqual(rc, mfp.EXIT_ERROR)
        self.assertEqual(rc, 2)

    def test_cli_case_ok_returns_zero(self):
        query = _fake_query_factory(
            case_rows=[[CASE_ID]], cfd_rows=TestCaseProbe.CFD_ROWS,
            syn_rows=TestCaseProbe.SYN_ROWS)
        with self._patched_profile(), \
                mock.patch.object(mfp, "_default_query", query):
            rc = mfp.main(["case", "SITE-A", "--db", "MUPDB_sandbox"])
        self.assertEqual(rc, 0)

    def test_cli_case_resolves_vault_root_inside_profile_env(self):
        """Vault 根必须在 temporary_env 内解析（--profile 的 MUP_VAULT_ROOT 才生效）。"""
        with tempfile.TemporaryDirectory() as tmp:
            os.makedirs(os.path.join(tmp, "SYNTHESIS_FILES"))

            @contextlib.contextmanager
            def fake_temporary_env(profile=None):
                saved = os.environ.get("MUP_VAULT_ROOT")
                os.environ["MUP_VAULT_ROOT"] = tmp
                try:
                    yield
                finally:
                    if saved is None:
                        os.environ.pop("MUP_VAULT_ROOT", None)
                    else:
                        os.environ["MUP_VAULT_ROOT"] = saved

            query = _fake_query_factory(
                case_rows=[[CASE_ID]], cfd_rows=TestCaseProbe.CFD_ROWS,
                syn_rows=TestCaseProbe.SYN_ROWS)
            with self._patched_profile(), \
                    mock.patch.object(mfp, "_default_query", query), \
                    mock.patch.object(mfp.mup_profiles, "temporary_env",
                                      fake_temporary_env):
                with mock.patch("sys.stdout") as out:
                    rc = mfp.main(["case", "SITE-A", "--db", "MUPDB_sandbox",
                                   "--json"])
            printed = "".join(call.args[0] for call in out.write.call_args_list)
            payload = json.loads(printed)
        self.assertEqual(rc, 0)
        self.assertEqual(payload["vault"]["root"], tmp)
        self.assertTrue(payload["vault"]["reachable"])

    def test_cli_unknown_profile_returns_exit_code_two(self):
        with mock.patch.object(mfp.mup_profiles, "get_profile", return_value=None):
            rc = mfp.main(["--profile", "NOPE", "env"])
        self.assertEqual(rc, 2)

    def test_cli_env_json_has_no_secret(self):
        with self._patched_profile():
            with mock.patch("sys.stdout") as out:
                rc = mfp.main(["env", "--json"])
        printed = "".join(call.args[0] for call in out.write.call_args_list)
        self.assertEqual(rc, 0)
        self.assertNotIn("vaultpw", printed)
        self.assertNotIn("Password=", printed)

    def test_cli_evidence_writes_redacted_json(self):
        query = _fake_query_factory(
            case_rows=[[CASE_ID]], cfd_rows=TestCaseProbe.CFD_ROWS,
            syn_rows=TestCaseProbe.SYN_ROWS)
        with tempfile.TemporaryDirectory() as tmp:
            out_path = Path(tmp) / "evidence.json"
            with self._patched_profile(), \
                    mock.patch.object(mfp, "_default_query", query):
                rc = mfp.main(["evidence", "--out", str(out_path),
                               "--case", "SITE-A", "--db", "MUPDB_sandbox"])
            self.assertEqual(rc, 0)
            payload = json.loads(out_path.read_text(encoding="utf-8"))
        self.assertTrue(payload["redacted"])
        self.assertEqual(payload["db"]["databaseName"], "MUPDB_sandbox")
        self.assertEqual(payload["case"]["cfd"]["objects"], 2)
        blob = json.dumps(payload, ensure_ascii=False)
        self.assertNotIn("vaultpw", blob)
        self.assertNotIn("SuperSecret", blob)


if __name__ == "__main__":
    unittest.main()
