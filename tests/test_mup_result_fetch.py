# encoding: utf-8
"""mup_result_fetch（服务器库结果文件下载 + 离线解析）契约测试。

全程零真实库、零真实 MUP、零真实宿主：
  · 元数据查询走按 SQL 形状路由的假读通道（只接受 SELECT）；
  · ``MupSendHost.exe`` 用 ``tests/fixtures/mup_result_fetch/fake_fetch_host.py``
    代替，按环境变量真的写文件并输出同形状 EVT；
  · 离线解析用 mock 的 ``mup_offline_export.export_case``，不碰真实 .wrp。

覆盖：
  · WRAnalysisResultFiles × Files 的 SQL 形状与元数据解析；
  · 显式 FileId 必须属于结果集合；vault RemoteStatus 非 Alive 时 fail-closed；
  · 下载后大小复核、MD5（Files.Hash，16 字节）复核与 --no-verify-hash 降级；
  · 宿主 fetch 事件逐文件核对、错误回传、退出码映射、超时、启动失败；
  · fetch 子进程剥离 HPC 与 SQL 源变量；SQL 口令与 vault 认证只经
    ``MUP_SEND_DB_CONN`` / ``MUP_SEND_VAULT_URI`` 交给宿主（与发送模式同一约定），
    receipt 不落明文；
  · --parse：无 .wrp 拒绝、站点名/综合号传参、输出目录与 receipt 结构；
  · receipt 固定键与脱敏（vault userinfo / 连接串口令）。
"""
import hashlib
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import mup_result_fetch as mrf  # noqa: E402
import mup_offline_export as offline  # noqa: E402

REPO = Path(__file__).resolve().parents[1]
FAKE_HOST = REPO / "tests" / "fixtures" / "mup_result_fetch" / "fake_fetch_host.py"

DB_NAME = "MUPDB"
WRA_ID = "8891298d-0000-0000-0000-000000000001"
FILE_ID = "e4b46570-0000-0000-0000-000000000002"
SITE_ID = "55555555-0000-0000-0000-000000000003"
SITE_NAME = "测试站"
WRA_NAME = "综合1"
WRP_NAME = "c3b8bc02-0000-0000-0000-000000000004_synthesis_1.wrp"
WRP_BYTES = b"fake wrp payload"
VAULT_URI = "ftp://ftpuser@vault.example:21"
SQL_CONN = "Server=db.example;Database=MUPDB;User ID=sa;Password={{dummy-sql-pw}};"


def _md5(data):
    return hashlib.md5(data).hexdigest()


class FakeDB(object):
    """按 SQL 形状路由的只读假库；行格式与 mup_weather_import._query_rows 一致。"""

    def __init__(self, result_rows, site_rows=None):
        self.result_rows = [list(r) for r in result_rows or []]
        self.site_rows = None if site_rows is None else \
            [list(r) for r in site_rows]
        self.sqls = []

    def query(self, db, sql):
        self.sqls.append(sql)
        lowered = sql.lower()
        for verb in ("insert ", "update ", "delete ", "merge ", "alter ",
                     "drop ", "grant "):
            if verb in lowered:
                raise AssertionError("假库只接受只读 SELECT: {}".format(sql))
        if "WRAnalysisResultFiles" in sql:
            return [list(r) for r in self.result_rows]
        if "FROM dbo.WRAAnalysis a" in sql:
            if self.site_rows is None:
                return [_site_row()]
            return [list(r) for r in self.site_rows]
        raise AssertionError("未预期的 SQL：{}".format(sql[:200]))


def _result_row(*, file_id=FILE_ID, name=WRP_NAME, size=None, status="0",
                hash_hex=None):
    if size is None:
        size = len(WRP_BYTES)
    if hash_hex is None:
        hash_hex = _md5(WRP_BYTES)
    return [file_id, name, "SYNTHESIS_FILES\\" + name, str(size), str(status),
            hash_hex]


def _site_row(*, synthesis="1", wra_name=WRA_NAME, site_id=SITE_ID,
              site_name=SITE_NAME):
    return [synthesis, wra_name, site_id, site_name]


class FetchTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.out = Path(self.tmp.name) / "out"
        self.env = {
            "MUP_SEND_VAULT_URI": VAULT_URI,
            "MUP_SB_CONN": SQL_CONN,
        }

    def run_fetch(self, rows, spec=None, site_rows=None, **kwargs):
        db = FakeDB(rows, site_rows=site_rows)
        env_extra = dict(self.env)
        env_extra["FAKE_FETCH_SPEC"] = json.dumps(spec or {})
        env_extra.update(kwargs.pop("env_extra", {}))
        with mock.patch.dict(os.environ, env_extra, clear=False):
            receipt = mrf.fetch_results(
                WRA_ID, db=DB_NAME, out_dir=str(self.out),
                query=db.query,
                host_cmd=[sys.executable, str(FAKE_HOST)],
                env_extra=env_extra,
                **kwargs)
        return receipt, db

    # ------------------------------------------------------------------
    # 元数据 / 选择
    # ------------------------------------------------------------------
    def test_list_result_files_sql_and_parse(self):
        db = FakeDB([_result_row(hash_hex="ABCDEF")],
                    site_rows=[_site_row()])
        files = mrf.list_result_files(db.query, DB_NAME, WRA_ID)
        self.assertEqual(len(files), 1)
        self.assertEqual(files[0].file_id, FILE_ID)
        self.assertEqual(files[0].display_name, WRP_NAME)
        self.assertEqual(files[0].size, len(WRP_BYTES))
        self.assertEqual(files[0].remote_status, 0)
        self.assertEqual(files[0].hash_hex, "abcdef")
        sql = db.sqls[0]
        self.assertIn("dbo.WRAnalysisResultFiles", sql)
        self.assertIn("JOIN dbo.Files", sql)
        self.assertIn("rf.WRId", sql)
        self.assertIn("CONVERT(varchar(64), f.Hash, 2)", sql)

    def test_unknown_file_id_is_rejected_before_host(self):
        receipt, db = self.run_fetch(
            [_result_row()], {"ignored": {"error": "would fail"}},
            file_ids=["00000000-0000-0000-0000-000000000099"])
        self.assertEqual(receipt["exitCode"], 2)
        self.assertEqual(receipt["reason"], "config_error")
        checks = {c["name"]: c for c in receipt["checks"]}
        self.assertFalse(checks["selection"]["ok"])
        self.assertEqual(receipt["files"], [])

    def test_remote_status_not_alive_is_rejected_before_host(self):
        receipt, _ = self.run_fetch([_result_row(status="2")])
        self.assertEqual(receipt["exitCode"], 2)
        checks = {c["name"]: c for c in receipt["checks"]}
        self.assertFalse(checks["files_alive"]["ok"])
        self.assertEqual(receipt["files"], [])

    def test_empty_result_set_is_config_error(self):
        receipt, _ = self.run_fetch([])
        self.assertEqual(receipt["exitCode"], 2)
        checks = {c["name"]: c for c in receipt["checks"]}
        self.assertFalse(checks["result_files_found"]["ok"])
        self.assertTrue(any("WRAnalysisResultFiles" in w
                            for w in receipt["warnings"]))

    # ------------------------------------------------------------------
    # 下载复核
    # ------------------------------------------------------------------
    def test_happy_path_downloads_and_verifies(self):
        receipt, _ = self.run_fetch(
            [_result_row()],
            {FILE_ID: {"name": WRP_NAME, "content": WRP_BYTES.decode("utf-8")}})
        self.assertEqual(receipt["exitCode"], 0)
        self.assertEqual(receipt["reason"], "success")
        self.assertTrue(receipt["ok"])
        self.assertEqual(len(receipt["files"]), 1)
        record = receipt["files"][0]
        self.assertEqual(record["status"], "ok")
        self.assertEqual(record["localSize"], len(WRP_BYTES))
        self.assertEqual(record["md5"], _md5(WRP_BYTES))
        self.assertEqual(record["hashStatus"], "match")
        self.assertEqual(Path(record["localPath"]).name, WRP_NAME)
        self.assertTrue(Path(record["localPath"]).is_file())

    def test_size_mismatch_fails_closed(self):
        receipt, _ = self.run_fetch(
            [_result_row(size=len(WRP_BYTES) + 10)],
            {FILE_ID: {"name": WRP_NAME, "content": WRP_BYTES.decode("utf-8")}})
        self.assertEqual(receipt["exitCode"], 1)
        self.assertEqual(receipt["reason"], "verify_failed")
        self.assertEqual(receipt["files"][0]["status"], "failed")
        self.assertIn("大小不一致", receipt["files"][0]["error"])

    def _fake_ftp_vault(self, payload=WRP_BYTES):
        outer = self

        class FakeVault(object):
            def __init__(self, target, password="", **kwargs):
                self.target = target
                self.password = password
                outer.seen_password = password

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def download(self, rel, dest):
                outer.seen_rel = rel
                Path(dest).write_bytes(payload)

        return FakeVault

    def test_transport_ftp_downloads_without_host(self):
        """B1 兜底：宿主 Resolve 报 550 时，纯 Python FTP 直连仍按 Size/Hash 复核。"""
        import mup_ftp_vault as mfv
        fake = self._fake_ftp_vault()
        with mock.patch.object(mfv, "FtpVault", fake):
            receipt, _ = self.run_fetch(
                [_result_row()], {}, transport="ftp",
                env_extra={"MUP_FTP_PW": "pw-secret"})
        self.assertEqual(receipt["exitCode"], 0, receipt["warnings"])
        self.assertTrue(receipt["ok"])
        self.assertEqual(receipt["files"][0]["status"], "ok")
        self.assertEqual(receipt["files"][0]["hashStatus"], "match")
        self.assertEqual(Path(receipt["files"][0]["localPath"]).name, WRP_NAME)
        self.assertEqual(self.seen_rel, "SYNTHESIS_FILES\\" + WRP_NAME)
        self.assertEqual(self.seen_password, "pw-secret")
        checks = {c["name"]: c for c in receipt["checks"]}
        self.assertTrue(checks["host_start"]["detail"].startswith("transport=ftp"))
        self.assertTrue(checks["ftp_fallback"]["ok"])
        self.assertNotIn("pw-secret", json.dumps(receipt, ensure_ascii=False))
        self.assertTrue(receipt["redacted"])

    def test_transport_auto_falls_back_when_host_fails(self):
        """宿主失败（B1 550）后自动改走 FTP 直连，并保留提示。"""
        import mup_ftp_vault as mfv
        fake = self._fake_ftp_vault()
        with mock.patch.object(mfv, "FtpVault", fake):
            receipt, _ = self.run_fetch(
                [_result_row()], {FILE_ID: {"error": "550 file unavailable"}},
                env_extra={"MUP_FTP_PW": "pw-secret", "FAKE_EXIT": "1"})
        self.assertEqual(receipt["exitCode"], 0, receipt["warnings"])
        self.assertEqual(receipt["files"][0]["status"], "ok")
        checks = {c["name"]: c for c in receipt["checks"]}
        self.assertTrue(checks["ftp_fallback"]["ok"])
        self.assertTrue(any("FTP 直连" in w for w in receipt["warnings"]))

    def test_transport_auto_does_not_flip_host_failure_when_nothing_downloaded(self):
        """宿主写了文件但非 0 退出、兜底又无需重下：不能把失败改写成成功。"""
        import mup_ftp_vault as mfv
        fake = self._fake_ftp_vault()
        spec = {FILE_ID: {"name": WRP_NAME, "content": WRP_BYTES.decode("utf-8")}}
        with mock.patch.object(mfv, "FtpVault", fake):
            receipt, _ = self.run_fetch(
                [_result_row()], spec,
                env_extra={"MUP_FTP_PW": "pw-secret", "FAKE_EXIT": "1"})
        self.assertNotEqual(receipt["exitCode"], 0,
                            "兜底没有下载任何文件，不得清零宿主失败")
        self.assertTrue(any("没有补齐任何文件" in w for w in receipt["warnings"]),
                        receipt["warnings"])
        self.assertEqual(receipt["host"]["hostOriginalExitCode"], 1)

    def test_transport_auto_keeps_host_failure_when_fallback_unavailable(self):
        """没有 FTP 口令时不假装成功：宿主失败如实返回。"""
        receipt, _ = self.run_fetch(
            [_result_row()], {}, env_extra={"FAKE_EXIT": "1"})
        self.assertNotEqual(receipt["exitCode"], 0)
        self.assertEqual(receipt["reason"], "fetch_failed")
        self.assertTrue(any("FTP 口令为空" in w for w in receipt["warnings"]))

    def test_hash_mismatch_fails_closed_then_can_be_downgraded(self):
        rows = [_result_row(hash_hex=_md5(b"other bytes"))]
        spec = {FILE_ID: {"name": WRP_NAME, "content": WRP_BYTES.decode("utf-8")}}
        receipt, _ = self.run_fetch(rows, spec)
        self.assertEqual(receipt["exitCode"], 1)
        self.assertEqual(receipt["reason"], "verify_failed")
        self.assertEqual(receipt["files"][0]["hashStatus"], "mismatch")

        receipt, _ = self.run_fetch(rows, spec, verify_hash=False)
        self.assertEqual(receipt["exitCode"], 0)
        self.assertEqual(receipt["files"][0]["hashStatus"], "mismatch")
        self.assertTrue(any("MD5" in w for w in receipt["warnings"]))

    def test_host_fetch_error_is_surfaced(self):
        receipt, _ = self.run_fetch(
            [_result_row()],
            {FILE_ID: {"error": "vault copy missing"}})
        self.assertEqual(receipt["exitCode"], 1)
        self.assertEqual(receipt["reason"], "fetch_failed")
        self.assertEqual(receipt["files"][0]["status"], "failed")
        self.assertIn("vault copy missing", receipt["files"][0]["error"])

    def test_host_config_exit_is_mapped_to_config_error(self):
        receipt, _ = self.run_fetch(
            [_result_row()],
            {FILE_ID: {"name": WRP_NAME,
                       "content": WRP_BYTES.decode("utf-8")}},
            env_extra={"FAKE_EXIT": "2"})
        self.assertEqual(receipt["exitCode"], 2)
        self.assertEqual(receipt["reason"], "config_error")
        # 文件本身下载成功，但宿主配置错误仍决定整体结果。
        self.assertEqual(receipt["files"][0]["status"], "ok")

    def test_missing_size_and_hash_are_reported_unverified(self):
        receipt, _ = self.run_fetch(
            [_result_row(size=-1, hash_hex="")],
            {FILE_ID: {"name": WRP_NAME, "content": WRP_BYTES.decode("utf-8")}})
        self.assertEqual(receipt["exitCode"], 0)
        record = receipt["files"][0]
        self.assertEqual(record["status"], "ok")
        self.assertEqual(record["sizeStatus"], "unavailable")
        self.assertEqual(record["hashStatus"], "unavailable")
        self.assertEqual(record["localSize"], len(WRP_BYTES))
        self.assertTrue(any("Size 缺失" in w for w in receipt["warnings"]))
        self.assertTrue(any("Hash 为空" in w for w in receipt["warnings"]))
        checks = {c["name"]: c for c in receipt["checks"]}
        self.assertIn("未核对项", checks["files_verified"]["detail"])

    def test_hash_with_32_non_hex_chars_is_unavailable(self):
        receipt, _ = self.run_fetch(
            [_result_row(hash_hex="z" * 32)],
            {FILE_ID: {"name": WRP_NAME, "content": WRP_BYTES.decode("utf-8")}})
        self.assertEqual(receipt["exitCode"], 0)
        self.assertEqual(receipt["files"][0]["hashStatus"], "unavailable")
        self.assertTrue(any("不是 16 字节 MD5" in w
                            for w in receipt["warnings"]))

    def test_host_reported_path_outside_out_dir_is_rejected(self):
        outside_dir = Path(self.tmp.name) / "outside"
        outside_dir.mkdir()
        outside = outside_dir / WRP_NAME
        receipt, _ = self.run_fetch(
            [_result_row()],
            {FILE_ID: {"name": WRP_NAME,
                       "content": WRP_BYTES.decode("utf-8"),
                       "path": str(outside)}})
        self.assertEqual(receipt["exitCode"], 1)
        self.assertEqual(receipt["reason"], "verify_failed")
        self.assertEqual(receipt["files"][0]["status"], "failed")
        self.assertIn("不在下载目录内", receipt["files"][0]["error"])
        self.assertTrue(outside.is_file())

    def test_host_timeout_maps_to_exit_7(self):
        receipt, _ = self.run_fetch(
            [_result_row()],
            {FILE_ID: {"name": WRP_NAME,
                       "content": WRP_BYTES.decode("utf-8")}},
            env_extra={"FAKE_SLEEP": "5"}, timeout_sec=0.5)
        self.assertEqual(receipt["exitCode"], 7)
        self.assertEqual(receipt["reason"], "timeout")
        checks = {c["name"]: c for c in receipt["checks"]}
        self.assertFalse(checks["host_exit"]["ok"])
        self.assertTrue(any("超进程预算" in w for w in receipt["warnings"]))

    def test_host_start_failure_is_config_error(self):
        missing = str(Path(self.tmp.name) / "no_such_host.exe")
        db = FakeDB([_result_row()])
        env_extra = dict(self.env)
        with mock.patch.dict(os.environ, env_extra, clear=False):
            receipt = mrf.fetch_results(
                WRA_ID, db=DB_NAME, out_dir=str(self.out), query=db.query,
                host_cmd=[missing], env_extra=env_extra)
        self.assertEqual(receipt["exitCode"], 2)
        self.assertEqual(receipt["reason"], "config_error")
        checks = {c["name"]: c for c in receipt["checks"]}
        self.assertFalse(checks["host_start"]["ok"])
        self.assertTrue(any("启动失败" in w for w in receipt["warnings"]))

    def test_string_file_ids_is_normalized(self):
        receipt, _ = self.run_fetch(
            [_result_row()],
            {FILE_ID: {"name": WRP_NAME, "content": WRP_BYTES.decode("utf-8")}},
            file_ids=FILE_ID)
        self.assertEqual(receipt["exitCode"], 0)
        self.assertEqual(len(receipt["files"]), 1)
        self.assertEqual(receipt["files"][0]["fileId"], FILE_ID)

    def test_explicit_file_id_selects_only_that_file(self):
        second_id = "e4b46570-0000-0000-0000-000000000006"
        rows = [_result_row(),
                _result_row(file_id=second_id,
                            name="other_synthesis_2.wrp")]
        spec = {second_id: {"name": "other_synthesis_2.wrp",
                            "content": WRP_BYTES.decode("utf-8")}}
        receipt, _ = self.run_fetch(rows, spec, file_ids=[second_id])
        self.assertEqual(receipt["exitCode"], 0)
        self.assertEqual(len(receipt["files"]), 1)
        self.assertEqual(receipt["files"][0]["fileId"], second_id)
        self.assertEqual(Path(receipt["files"][0]["localPath"]).name,
                         "other_synthesis_2.wrp")

    def test_fetch_host_env_strips_source_credentials(self):
        env_extra = {"MUP_HPC_PW": "hpc-secret-value",
                     "MUP_SQL_USER": "sa",
                     "MUP_SQL_PASSWORD_FILE": "C:/secret.txt",
                     "SQLCMDPASSWORD": "sqlcmd-env-secret",
                     "MUP_SETTINGS": "D:/cfg/MUPSmartClient.ini"}
        receipt, _ = self.run_fetch(
            [_result_row()],
            {FILE_ID: {"name": WRP_NAME, "content": WRP_BYTES.decode("utf-8")}},
            env_extra=env_extra)
        self.assertEqual(receipt["exitCode"], 0)
        # 假宿主在 result 事件里回传 envSeen（只记是否存在，不回显值）。
        env_seen = receipt["host"]["resultEvent"]["envSeen"]
        for key in ("MUP_HPC_PW", "MUP_SEND_HPC_PASSWORD", "MUP_SB_CONN",
                    "MUP_SEND_CONN", "MUP_SQL_USER", "MUP_SQL_PASSWORD_FILE",
                    "SQLCMDPASSWORD"):
            self.assertFalse(env_seen[key], key)
        # 宿主连接/下载必需的通道本身就是凭据载体，这是与发送模式一致的
        # 既定约定（口令不进 argv、不进日志/receipt），不是“无凭据”。
        self.assertTrue(env_seen["MUP_SEND_DB_CONN"])
        self.assertTrue(env_seen["MUP_SEND_VAULT_URI"])
        self.assertTrue(env_seen["MUP_SEND_SETTINGS"])
        text = json.dumps(receipt, ensure_ascii=False)
        self.assertNotIn("hpc-secret-value", text)
        self.assertNotIn("sqlcmd-env-secret", text)
        self.assertNotIn("{{dummy-vault-secret}}", text)
        self.assertNotIn("{{dummy-sql-pw}}", text)

    # ------------------------------------------------------------------
    # 解析
    # ------------------------------------------------------------------
    def _fake_export(self, target, **kwargs):
        target = Path(target)
        target.mkdir(parents=True, exist_ok=True)
        output = target / "fake_frequency.txt"
        output.write_text("x", encoding="utf-8")

        def _to_dict():
            return {
                "case": "case",
                "synthesis": kwargs.get("synthesis"),
                "name": kwargs.get("name"),
                "source_wrp": str(kwargs.get("wrp_path")),
                "output_dir": str(target),
                "files": {"frequency": str(output)},
                "manifest": str(target / "manifest.json"),
                "gate": {},
                "labels": [],
                "warnings": [],
            }

        return SimpleNamespace(to_dict=_to_dict, files={"frequency": output})

    def test_parse_is_invoked_with_site_name_and_synthesis(self):
        with mock.patch.object(offline, "export_case",
                               side_effect=self._fake_export) as patched:
            receipt, _ = self.run_fetch(
                [_result_row()],
                {FILE_ID: {"name": WRP_NAME,
                           "content": WRP_BYTES.decode("utf-8")}},
                parse=True)
        self.assertEqual(receipt["exitCode"], 0)
        self.assertTrue(receipt["parse"]["ok"])
        self.assertEqual(len(receipt["parse"]["items"]), 1)
        item = receipt["parse"]["items"][0]
        self.assertEqual(item["synthesis"], 1)
        self.assertEqual(item["name"], SITE_NAME)
        self.assertEqual(len(item["outputs"]), 1)
        kwargs = patched.call_args.kwargs
        self.assertEqual(kwargs["synthesis"], 1)
        self.assertEqual(kwargs["name"], SITE_NAME)
        self.assertTrue(kwargs["include_excel"])
        self.assertTrue(str(kwargs["wrp_path"]).endswith(WRP_NAME))

    def test_parse_without_wrp_fails(self):
        receipt, _ = self.run_fetch(
            [_result_row(name="case_synthesis_1.wri")],
            {FILE_ID: {"name": "case_synthesis_1.wri",
                       "content": WRP_BYTES.decode("utf-8")}},
            parse=True)
        self.assertEqual(receipt["exitCode"], 1)
        self.assertEqual(receipt["reason"], "parse_failed")
        checks = {c["name"]: c for c in receipt["checks"]}
        self.assertFalse(checks["parse_source_found"]["ok"])
        self.assertTrue(any("没有 .wrp" in w for w in receipt["warnings"]))

    def test_parse_synthesis_conflict_with_multiple_wrps(self):
        second_id = "e4b46570-0000-0000-0000-000000000005"
        rows = [_result_row(),
                _result_row(file_id=second_id,
                            name="c3b8bc02-0000-0000-0000-000000000004_synthesis_2.wrp")]
        spec = {
            FILE_ID: {"name": WRP_NAME,
                      "content": WRP_BYTES.decode("utf-8")},
            second_id: {"name": "c3b8bc02-0000-0000-0000-000000000004_synthesis_2.wrp",
                        "content": WRP_BYTES.decode("utf-8")},
        }
        receipt, _ = self.run_fetch(rows, spec, parse=True, synthesis=1)
        self.assertEqual(receipt["exitCode"], 2)
        checks = {c["name"]: c for c in receipt["checks"]}
        self.assertFalse(checks["parse_synthesis"]["ok"])

    # ------------------------------------------------------------------
    # FTP Vault 认证与凭据通道
    # ------------------------------------------------------------------
    def test_fetch_results_passes_ftp_password_and_redacts(self):
        dump_file = str(Path(self.tmp.name) / "child_env.json")
        pw_secret = "mup_s3cret_vault_pw_xyz"
        env_extra = {
            "MUP_FTP_PW": pw_secret,
            "MUP_FTP_PW_FILE": str(Path(self.tmp.name) / "ignored_pw_file.txt"),
            "FAKE_ENV_DUMP": dump_file,
        }
        receipt, _ = self.run_fetch(
            [_result_row()],
            {FILE_ID: {"name": WRP_NAME, "content": WRP_BYTES.decode("utf-8")}},
            env_extra=env_extra)
        self.assertEqual(receipt["exitCode"], 0)
        self.assertTrue(Path(dump_file).is_file())
        child_env = json.loads(Path(dump_file).read_text(encoding="utf-8"))
        # 断言 MUP_SEND_FTP_PASSWORD 等于环境里 MUP_FTP_PW 的值
        self.assertEqual(child_env.get("MUP_SEND_FTP_PASSWORD"), pw_secret)
        # 断言 MUP_FTP_PW / MUP_FTP_PW_FILE 没有传给子进程
        self.assertNotIn("MUP_FTP_PW", child_env)
        self.assertNotIn("MUP_FTP_PW_FILE", child_env)
        # 断言 receipt 的 JSON 文本里不含该口令明文
        receipt_json = json.dumps(receipt, ensure_ascii=False)
        self.assertNotIn(pw_secret, receipt_json)
        # 校验 ftp_auth 检查存在且为内联
        checks = {c["name"]: c for c in receipt["checks"]}
        self.assertTrue(checks["ftp_auth"]["ok"])
        self.assertIn("MUP_FTP_PW 内联", checks["ftp_auth"]["detail"])

    def test_fetch_results_password_file_missing_fails_closed(self):
        missing_file = str(Path(self.tmp.name) / "no_such_pw_file.txt")
        receipt, _ = self.run_fetch(
            [_result_row()],
            env_extra={"MUP_FTP_PW_FILE": missing_file})
        self.assertFalse(receipt["ok"])
        self.assertEqual(receipt["exitCode"], 2)
        self.assertEqual(receipt["reason"], "config_error")
        checks = {c["name"]: c for c in receipt["checks"]}
        self.assertFalse(checks["ftp_auth"]["ok"])
        self.assertIn("不存在", checks["ftp_auth"]["detail"])
        self.assertIsNone(receipt["host"]["startedAt"], "未拉起宿主")

    def test_fetch_results_password_file_empty_fails_closed(self):
        empty_file = Path(self.tmp.name) / "empty_pw_file.txt"
        empty_file.write_text("\r\nsecond line\r\n", encoding="utf-8")
        receipt, _ = self.run_fetch(
            [_result_row()],
            env_extra={"MUP_FTP_PW_FILE": str(empty_file)})
        self.assertFalse(receipt["ok"])
        self.assertEqual(receipt["exitCode"], 2)
        self.assertEqual(receipt["reason"], "config_error")
        checks = {c["name"]: c for c in receipt["checks"]}
        self.assertFalse(checks["ftp_auth"]["ok"])
        self.assertIn("首行为空", checks["ftp_auth"]["detail"])
        self.assertIsNone(receipt["host"]["startedAt"], "未拉起宿主")

    def test_fetch_results_password_with_no_username_fails_closed(self):
        pw_secret = "secret_pass_no_user_123"
        # URI 没有用户名
        no_user_uri = "ftp://10.102.96.50:21"
        receipt, _ = self.run_fetch(
            [_result_row()],
            env_extra={
                "MUP_FTP_PW": pw_secret,
                "MUP_SEND_VAULT_URI": no_user_uri,
            })
        self.assertFalse(receipt["ok"])
        self.assertEqual(receipt["exitCode"], 2)
        self.assertEqual(receipt["reason"], "config_error")
        checks = {c["name"]: c for c in receipt["checks"]}
        self.assertFalse(checks["ftp_user"]["ok"])
        self.assertIn("没有 FTP 用户名", checks["ftp_user"]["detail"])
        self.assertIn("MUP_FTP_USER", checks["ftp_user"]["detail"])
        self.assertIn("MUP_FTP_PW 内联", checks["ftp_user"]["detail"])
        receipt_json = json.dumps(receipt, ensure_ascii=False)
        self.assertNotIn(pw_secret, receipt_json)
        self.assertIsNone(receipt["host"]["startedAt"], "未拉起宿主")

    def test_fetch_results_uri_user_without_password_anonymous(self):
        dump_file = str(Path(self.tmp.name) / "child_env_anon.json")
        user_uri = "ftp://anonymous_user@10.102.96.50:21"
        receipt, _ = self.run_fetch(
            [_result_row()],
            {FILE_ID: {"name": WRP_NAME, "content": WRP_BYTES.decode("utf-8")}},
            env_extra={
                "MUP_SEND_VAULT_URI": user_uri,
                "FAKE_ENV_DUMP": dump_file,
            })
        self.assertTrue(receipt["ok"])
        self.assertEqual(receipt["exitCode"], 0)
        checks = {c["name"]: c for c in receipt["checks"]}
        self.assertTrue(checks["ftp_auth"]["ok"])
        self.assertIn("匿名", checks["ftp_auth"]["detail"])
        self.assertTrue(Path(dump_file).is_file())
        child_env = json.loads(Path(dump_file).read_text(encoding="utf-8"))
        self.assertNotIn("MUP_SEND_FTP_PASSWORD", child_env)

    def test_fetch_results_local_vault_ignores_ftp_password_env(self):
        # 本地/离线验收常见：profile 里残留了口令文件指向，但 vault 是 file://。
        # FTP 口令与本地读取无关，不能拿它把本地 fetch 拦死。
        dump_file = str(Path(self.tmp.name) / "child_env_local.json")
        receipt, _ = self.run_fetch(
            [_result_row()],
            {FILE_ID: {"name": WRP_NAME, "content": WRP_BYTES.decode("utf-8")}},
            env_extra={
                "MUP_SEND_VAULT_URI": "file:///C:/nonexistent_vault",
                "MUP_FTP_PW_FILE": str(Path(self.tmp.name) / "no_such_pw.txt"),
                "FAKE_ENV_DUMP": dump_file,
            })
        self.assertTrue(receipt["ok"], receipt.get("warnings"))
        checks = {c["name"]: c for c in receipt["checks"]}
        self.assertTrue(checks["ftp_auth"]["ok"])
        self.assertIn("本地 vault", checks["ftp_auth"]["detail"])
        child_env = json.loads(Path(dump_file).read_text(encoding="utf-8"))
        self.assertNotIn("MUP_SEND_FTP_PASSWORD", child_env)

    def test_fetch_results_honours_explicit_host_ftp_password(self):
        # 调用方按宿主契约直接给 MUP_SEND_FTP_PASSWORD；没有 MUP_FTP_PW/_FILE 时
        # 不能被 build_host_env 清掉。
        dump_file = str(Path(self.tmp.name) / "child_env_explicit.json")
        pw_secret = "{{SECRET_q7bn2z4m}}"
        receipt, _ = self.run_fetch(
            [_result_row()],
            {FILE_ID: {"name": WRP_NAME, "content": WRP_BYTES.decode("utf-8")}},
            env_extra={
                "MUP_FTP_PW": "",
                "MUP_FTP_PW_FILE": "",
                "MUP_SEND_FTP_PASSWORD": pw_secret,
                "FAKE_ENV_DUMP": dump_file,
            })
        self.assertTrue(receipt["ok"], receipt.get("warnings"))
        checks = {c["name"]: c for c in receipt["checks"]}
        self.assertIn("显式", checks["ftp_auth"]["detail"])
        child_env = json.loads(Path(dump_file).read_text(encoding="utf-8"))
        self.assertEqual(child_env.get("MUP_SEND_FTP_PASSWORD"), pw_secret)
        self.assertNotIn(pw_secret, json.dumps(receipt, ensure_ascii=False))

    def test_fetch_results_ftp_user_env_fallback(self):
        # MUP 原生 vault URI 只有 protocol://host[:port]；用户名分开给。
        dump_file = str(Path(self.tmp.name) / "child_env_user.json")
        pw_secret = "{{SECRET_ftpuser9}}"
        receipt, _ = self.run_fetch(
            [_result_row()],
            {FILE_ID: {"name": WRP_NAME, "content": WRP_BYTES.decode("utf-8")}},
            env_extra={
                "MUP_SEND_VAULT_URI": "ftp://10.102.96.50:21",
                "MUP_FTP_PW": pw_secret,
                "MUP_FTP_USER": "sandboxftp",
                "FAKE_ENV_DUMP": dump_file,
            })
        self.assertTrue(receipt["ok"], receipt.get("warnings"))
        checks = {c["name"]: c for c in receipt["checks"]}
        self.assertTrue(checks["ftp_user"]["ok"])
        self.assertIn("sandboxftp", checks["ftp_user"]["detail"])
        self.assertIn("MUP_FTP_USER", checks["ftp_user"]["detail"])
        child_env = json.loads(Path(dump_file).read_text(encoding="utf-8"))
        self.assertEqual(child_env.get("MUP_SEND_FTP_USER"), "sandboxftp")
        self.assertNotIn("MUP_FTP_USER", child_env, "通用变量不传给子进程")
        self.assertNotIn(pw_secret, json.dumps(receipt, ensure_ascii=False))

    def test_fetch_results_uri_user_wins_over_env_user(self):
        dump_file = str(Path(self.tmp.name) / "child_env_uri_user.json")
        receipt, _ = self.run_fetch(
            [_result_row()],
            {FILE_ID: {"name": WRP_NAME, "content": WRP_BYTES.decode("utf-8")}},
            env_extra={
                "MUP_FTP_PW": "{{SECRET_x1}}",
                "MUP_FTP_USER": "env_user",
                "FAKE_ENV_DUMP": dump_file,
            })
        self.assertTrue(receipt["ok"], receipt.get("warnings"))
        child_env = json.loads(Path(dump_file).read_text(encoding="utf-8"))
        self.assertEqual(child_env.get("MUP_SEND_FTP_USER"), "ftpuser")

    def test_fetch_results_rejects_uri_embedded_password(self):
        receipt, _ = self.run_fetch(
            [_result_row()],
            {FILE_ID: {"name": WRP_NAME, "content": WRP_BYTES.decode("utf-8")}},
            env_extra={
                "MUP_SEND_VAULT_URI": "ftp://ftpuser:{{SECRET_in_uri}}@vault.example:21",
                "MUP_FTP_PW": "{{SECRET_ok}}",
            })
        self.assertFalse(receipt["ok"])
        self.assertEqual(receipt["exitCode"], 2)
        self.assertEqual(receipt["reason"], "config_error")
        checks = {c["name"]: c for c in receipt["checks"]}
        self.assertFalse(checks["ftp_auth"]["ok"])
        self.assertIn("内嵌口令", checks["ftp_auth"]["detail"])
        self.assertIsNone(receipt["host"]["startedAt"], "未拉起宿主")
        self.assertNotIn("{{SECRET_in_uri}}", json.dumps(receipt, ensure_ascii=False))


if __name__ == "__main__":
    unittest.main()
