# -*- coding: utf-8 -*-
"""P1-9：Excel 链崩溃恢复测试——增量 manifest + 残留检测。

覆盖点：
1. 第一调用成功后抛出不被捕获的异常（自定义 BaseException 子类或 SystemExit）：
   磁盘上 manifest 存在，status=="running"，含第一段 rollback_plan 与被杀调用的 in_flight（argv + journal 路径）。
2. 再次 --apply 同一 out_dir → 在任何 runner 调用前 fail-closed，消息含旧 run_id 与 --rollback-manifest 指引。
3. 已有 completed manifest → 新运行把它改名为带旧 run_id 的文件，新 manifest 不覆盖旧内容。
4. 正常完成 → status=="completed"、finished_at、in_flight is None，且原有键与值集合不回退。
5. 同目录无残留 .tmp 文件（原子写）。
6. 既有中断路径与 dry-run 行为（dry-run 只 warn 不拒跑、不写 manifest）。
7. P1-9 收口回归：归档失败 fail-closed 不覆盖旧 manifest；回滚后 manifest 状态更新
   失败可见（WARN + manifest_status_updated 字段），成功时字段为 true。
8. 恢复指引判别与 fail-closed 收口：likely_completed=true 不引导回滚；failed step /
   in_flight 维持回滚指引且 in_flight 不在自动回滚范围（[ALERT] + in_flight_recovery）；
   初始 manifest 写失败 fail-closed；不可解析旧 manifest 警告+归档；时间字段带时区偏移。
9. P1-9 收口（2026-11-14）：每步终态后补 running 落盘——链成功仅终态写失败时磁盘
   最后一步是 ok、judge 判 completed 引导不回滚；中步硬杀 pending 形态（含多调用
   步骤 calls 全 ok）与空 steps 仍判 false 引导回滚；dry-run warning 复用 in_flight
   gap 文案；null journal 不给 rollback_journal(...) 函数调用外形。
10. P1-12 方案 C（2026-11-14）：--recover-stale 只自动清理「上次自己建的一半」——
   硬杀残留（无 in_flight、每段有回滚条目、同库）+ apply 自动回滚→置 rolled_back→
   归档→重跑继续；likely_completed / in_flight / 无回滚条目（gap）/ 库不一致一律拒绝
   （零回滚调用）；回滚失败 fail-closed 旧 manifest 保持 running；不带开关行为不变；
   无残留时开关为空操作；dry-run 只预告不执行；CLI 接线传参。
"""
from __future__ import annotations

import json
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime
from io import StringIO
from pathlib import Path
from unittest.mock import patch

import mup_excel_build as eb
from tests.test_excel_build_gaps import (
    SAMPLE_PROJECT,
    SAMPLE_SITE,
    SAMPLE_TERRAIN,
    _fake_rows,
    _ok_sql,
    _rollback_runner,
    _write_book,
)


class CustomKillException(BaseException):
    """模拟外部 SIGKILL 或不可捕获的极端异常（继承自 BaseException，不被 except Exception 拦截）。"""


class TestExcelBuildCrashRecovery(unittest.TestCase):
    """P1-9 增量 manifest 与残留检测全套覆盖。"""

    def setUp(self):
        # 准备一个包含 project (不带 journal) 和 terrain (带 journal) 的两步工作簿
        self.book_path = _write_book({
            "project": [SAMPLE_PROJECT],
            "site": [SAMPLE_SITE],
            "terrain": [SAMPLE_TERRAIN],
        })

    def test_01_uncaught_exception_persists_running_manifest_with_in_flight(self):
        """1. 第一调用成功后抛出不被捕获的异常：
        磁盘上 manifest 存在，status=='running'，含第一段 rollback_plan 与被杀调用的 in_flight（argv + journal 路径）。
        """
        out_dir = Path(tempfile.mkdtemp())
        manifest_file = out_dir / "excel_build_manifest.json"

        calls = []

        def _crashing_runner(script, command, work_dir):
            calls.append((script, list(command), Path(work_dir)))
            # 第一调用（project）成功并写 rollback.sql
            if "project" in script:
                work_dir = Path(work_dir)
                work_dir.mkdir(parents=True, exist_ok=True)
                (work_dir / "rollback.sql").write_text(
                    "DELETE FROM Projects WHERE id=1;\n", encoding="utf-8"
                )
                return {"exit_code": 0, "ok": True, "message": "project ok", "code": "ok", "data": {}}
            # 站点也放行，模拟到达 terrain (FILE_JOURNAL_SHEETS) 时被杀
            if "site" in script:
                work_dir = Path(work_dir)
                work_dir.mkdir(parents=True, exist_ok=True)
                (work_dir / "rollback.sql").write_text(
                    "DELETE FROM Sites WHERE id=1;\n", encoding="utf-8"
                )
                return {"exit_code": 0, "ok": True, "message": "site ok", "code": "ok", "data": {}}
            if "terrain" in script:
                # 抛出不继承自 Exception 的 BaseException，模拟被强杀
                raise CustomKillException("Simulated SIGKILL during terrain execution")
            return {"exit_code": 0, "ok": True, "message": "ok", "code": "ok", "data": {}}

        with self.assertRaises(CustomKillException):
            eb.run_chain(
                self.book_path,
                "MUPLocalDb_x_verify",
                apply=True,
                out_dir=out_dir,
                query_rows=_fake_rows(1),
                runner=_crashing_runner,
                sql_runner=_ok_sql,
            )

        # 磁盘上 manifest 必须存在
        self.assertTrue(manifest_file.is_file(), "强杀时磁盘上必须已原子落盘 manifest")
        manifest = json.loads(manifest_file.read_text(encoding="utf-8"))

        # 校验状态为 running
        self.assertEqual(manifest["status"], "running")
        self.assertIn("run_id", manifest)
        self.assertIn("started_at", manifest)
        self.assertNotIn("finished_at", manifest)

        # 校验 rollback_plan 包含已被确认的前置步骤（project, site）
        plan = manifest["rollback_plan"]
        self.assertGreaterEqual(len(plan), 1)
        self.assertEqual(plan[0]["sheet"], "project")
        self.assertTrue(plan[0]["sql_path"])

        # 校验 in_flight 记录了被杀调用的完整上下文
        in_flight = manifest["in_flight"]
        self.assertIsNotNone(in_flight, "被杀调用的 in_flight 必须在落盘 manifest 中")
        self.assertEqual(in_flight["sheet"], "terrain")
        self.assertIn("--file-journal", in_flight["argv"])
        self.assertIsNotNone(in_flight["file_journal"])
        self.assertTrue(in_flight["file_journal"].endswith(".json"))
        self.assertIn("files_journal-", in_flight["file_journal"])

        # 校验同目录无任何 .tmp 残留
        tmp_files = list(out_dir.glob("*.tmp*"))
        self.assertEqual(tmp_files, [], "原子写不应在目录内遗留 .tmp 文件")

    def test_02_stale_running_manifest_fails_closed_before_any_runner_call(self):
        """2. 再次 --apply 同一 out_dir → 在任何 runner 调用前 fail-closed，消息含旧 run_id 与 --rollback-manifest 指引。"""
        out_dir = Path(tempfile.mkdtemp())
        manifest_file = out_dir / "excel_build_manifest.json"

        old_run_id = "stale_9876"
        old_started = "2026-11-13T10:00:00"
        old_in_flight = {
            "order": 2,
            "sheet": "terrain",
            "section": "terrain",
            "argv": ["python", "mup_terrain_import.py", "--file-journal", "C:/tmp/fj.json"],
            "work_dir": str(out_dir / "apply" / "terrain-2"),
            "file_journal": "C:/tmp/fj.json",
        }
        manifest_file.write_text(json.dumps({
            "status": "running",
            "run_id": old_run_id,
            "started_at": old_started,
            "mode": "apply",
            "db": "MUPLocalDb_x_verify",
            "excel": str(self.book_path),
            "out_dir": str(out_dir),
            "steps": [],
            "rollback_plan": [{"order": 1, "sheet": "project", "mode": "apply", "db": "MUPLocalDb_x_verify", "sql_path": "x.sql"}],
            "rollback_gaps": [],
            "file_journals": [],
            "in_flight": old_in_flight,
        }, ensure_ascii=False, indent=2), encoding="utf-8")

        def _unreachable_runner(*args, **kwargs):
            raise AssertionError("fail-closed 守卫必须在任何 runner 调用前触发！")

        # 1) run_chain 直接调用验证
        report = eb.run_chain(
            self.book_path,
            "MUPLocalDb_x_verify",
            apply=True,
            out_dir=out_dir,
            query_rows=_fake_rows(1),
            runner=_unreachable_runner,
        )

        self.assertFalse(report["ok"])
        self.assertEqual(report["status"], "failed")
        self.assertIn("stale_manifest", report)
        self.assertEqual(report["stale_manifest"]["run_id"], old_run_id)
        self.assertEqual(report["stale_manifest"]["started_at"], old_started)
        self.assertEqual(report["stale_manifest"]["in_flight"], old_in_flight)

        # 检查错误报文必须含旧 run_id 和 --rollback-manifest 指引
        stopped_msg = report["stopped"]
        self.assertIn(old_run_id, stopped_msg)
        self.assertIn("--rollback-manifest", stopped_msg)
        self.assertIn(str(manifest_file), stopped_msg)

        # 磁盘上原 manifest 未被修改覆盖
        disk_manifest = json.loads(manifest_file.read_text(encoding="utf-8"))
        self.assertEqual(disk_manifest["run_id"], old_run_id, "fail-closed 不得修改旧 manifest")

        # 2) main() 入口调用验证：不写任何东西并返回 EXIT_CHAIN
        with redirect_stdout(StringIO()) as stdout:
            rc = eb.main([
                "--excel", str(self.book_path),
                "--db", "MUPLocalDb_x_verify",
                "--apply",
                "--out-dir", str(out_dir),
                "--json",
            ])
        self.assertEqual(rc, eb.EXIT_CHAIN)
        out_json = json.loads(stdout.getvalue())
        self.assertFalse(out_json["ok"])
        self.assertEqual(out_json["stale_manifest"]["run_id"], old_run_id)

    def test_03_existing_completed_manifest_is_archived_with_old_run_id(self):
        """3. 已有 completed manifest → 新运行把它改名为带旧 run_id 的文件，新 manifest 不覆盖旧内容。"""
        out_dir = Path(tempfile.mkdtemp())
        manifest_file = out_dir / "excel_build_manifest.json"

        old_run_id = "comp_5566"
        manifest_file.write_text(json.dumps({
            "status": "completed",
            "run_id": old_run_id,
            "started_at": "2026-11-13T08:00:00",
            "finished_at": "2026-11-13T08:05:00",
            "mode": "apply",
            "db": "MUPLocalDb_x_verify",
            "excel": str(self.book_path),
            "out_dir": str(out_dir),
            "ok": True,
            "steps": [],
            "rollback_plan": [],
            "rollback_gaps": [],
            "file_journals": [],
            "in_flight": None,
        }, ensure_ascii=False, indent=2), encoding="utf-8")

        calls = []
        report = eb.run_chain(
            self.book_path,
            "MUPLocalDb_x_verify",
            apply=True,
            out_dir=out_dir,
            query_rows=_fake_rows(1),
            runner=_rollback_runner(calls, written_sheets=("project", "site", "terrain")),
            sql_runner=_ok_sql,
        )

        self.assertTrue(report["ok"])
        new_run_id = report["run_id"]
        self.assertNotEqual(new_run_id, old_run_id)

        # 检查旧 manifest 已被原子重命名为带旧 run_id 的备份文件
        archived_file = out_dir / f"excel_build_manifest.{old_run_id}.json"
        self.assertTrue(archived_file.is_file(), f"旧 manifest 必须被重命名为 {archived_file.name}")
        archived_data = json.loads(archived_file.read_text(encoding="utf-8"))
        self.assertEqual(archived_data["run_id"], old_run_id)
        self.assertEqual(archived_data["status"], "completed")

        # 检查新 manifest 存在且包含当前 run_id
        new_data = json.loads(manifest_file.read_text(encoding="utf-8"))
        self.assertEqual(new_data["run_id"], new_run_id)
        self.assertEqual(new_data["status"], "completed")

    def test_03b_legacy_manifest_without_run_id_archived_with_utc_timestamp(self):
        """3b. 旧格式无 run_id / 无 status manifest → 原子改名为 excel_build_manifest.legacy-<UTC>.json。"""
        out_dir = Path(tempfile.mkdtemp())
        manifest_file = out_dir / "excel_build_manifest.json"

        manifest_file.write_text(json.dumps({
            "ok": True,
            "mode": "apply",
            "db": "MUPLocalDb_x_verify",
            "steps": [],
            "rollback_plan": [],
        }, ensure_ascii=False, indent=2), encoding="utf-8")

        calls = []
        report = eb.run_chain(
            self.book_path,
            "MUPLocalDb_x_verify",
            apply=True,
            out_dir=out_dir,
            query_rows=_fake_rows(1),
            runner=_rollback_runner(calls, written_sheets=("project", "site", "terrain")),
            sql_runner=_ok_sql,
        )
        self.assertTrue(report["ok"])

        # 确认存在 legacy 归档文件
        legacy_files = list(out_dir.glob("excel_build_manifest.legacy-*.json"))
        self.assertEqual(len(legacy_files), 1, "必须生成带 legacy-UTC 时间戳的旧文件归档")
        legacy_data = json.loads(legacy_files[0].read_text(encoding="utf-8"))
        self.assertNotIn("status", legacy_data)

    def test_04_normal_completion_records_status_completed_and_finished_at(self):
        """4. 正常完成 → status=='completed'、finished_at、in_flight is None，且原有键与值集合不回退。"""
        out_dir = Path(tempfile.mkdtemp())
        manifest_file = out_dir / "excel_build_manifest.json"

        calls = []
        report = eb.run_chain(
            self.book_path,
            "MUPLocalDb_x_verify",
            apply=True,
            out_dir=out_dir,
            query_rows=_fake_rows(1),
            runner=_rollback_runner(calls, written_sheets=("project", "site", "terrain")),
            sql_runner=_ok_sql,
        )

        self.assertTrue(report["ok"])
        self.assertEqual(report["status"], "completed")
        self.assertIsNotNone(report.get("finished_at"))
        self.assertIsNone(report.get("in_flight"))

        # 原有键值集合齐全无回退
        required_keys = {
            "ok", "mode", "db", "excel", "run_id", "errors", "warnings",
            "steps", "stopped", "interrupted", "journal_finalize_failed",
            "rollback_plan", "rollback_gaps", "file_journals",
        }
        for k in required_keys:
            self.assertIn(k, report, f"原有字段 {k} 必须保留")

        # 校验落盘文件
        self.assertTrue(manifest_file.is_file())
        disk_data = json.loads(manifest_file.read_text(encoding="utf-8"))
        self.assertEqual(disk_data["status"], "completed")
        self.assertEqual(disk_data["finished_at"], report["finished_at"])
        self.assertIsNone(disk_data["in_flight"])

    def test_05_atomic_write_leaves_no_temp_files(self):
        """5. 同目录无残留 .tmp 文件（无论成功还是发生异常）。"""
        out_dir = Path(tempfile.mkdtemp())
        calls = []
        report = eb.run_chain(
            self.book_path,
            "MUPLocalDb_x_verify",
            apply=True,
            out_dir=out_dir,
            query_rows=_fake_rows(1),
            runner=_rollback_runner(calls, written_sheets=("project", "site", "terrain")),
            sql_runner=_ok_sql,
        )
        self.assertTrue(report["ok"])

        # 检查 out_dir 及其所有子目录，不应有任何 .tmp 临时文件
        all_tmps = list(out_dir.rglob("*.tmp*"))
        self.assertEqual(all_tmps, [], f"目录树下不应有残留 .tmp 文件: {all_tmps}")

    def test_06_dry_run_warns_on_stale_manifest_without_refusing_or_writing(self):
        """6. dry-run 行为：遇到残留 running manifest 只输出 warning，不拒绝，且不写/不改 manifest。"""
        out_dir = Path(tempfile.mkdtemp())
        manifest_file = out_dir / "excel_build_manifest.json"

        stale_content = json.dumps({
            "status": "running",
            "run_id": "stale_dry_111",
            "started_at": "2026-11-13T09:00:00",
            "mode": "apply",
            "in_flight": {"sheet": "site"},
        })
        manifest_file.write_text(stale_content, encoding="utf-8")

        calls = []
        report = eb.run_chain(
            self.book_path,
            "MUPLocalDb_x_verify",
            apply=False,  # dry-run
            out_dir=out_dir,
            query_rows=_fake_rows(1),
            runner=_rollback_runner(calls, written_sheets=("project", "site", "terrain")),
        )

        # dry-run 整体依然 ok，并包含警告
        self.assertTrue(report["ok"])
        self.assertEqual(report["mode"], "dry-run")
        warn_match = any("stale_dry_111" in w and "dry-run 不拦截" in w for w in report["warnings"])
        self.assertTrue(warn_match, f"dry-run 遇到残留应产生 warning，当前 warnings: {report['warnings']}")

        # dry-run 不得改写或重命名原文件
        self.assertEqual(manifest_file.read_text(encoding="utf-8"), stale_content)
        archived = list(out_dir.glob("excel_build_manifest.*.json"))
        self.assertEqual(archived, [], "dry-run 不得生成归档备份文件")

    def test_07_rollback_manifest_works_seamlessly_with_running_manifest(self):
        """7. 兼容：rollback_sequence / run_rollback 对 running manifest 新增键无感，可正常解析与回滚。"""
        out_dir = Path(tempfile.mkdtemp())
        manifest_file = out_dir / "excel_build_manifest.json"

        sql_file = out_dir / "project_rollback.sql"
        sql_file.write_text("DELETE FROM Projects WHERE id=1;\n", encoding="utf-8")

        running_manifest = {
            "status": "running",
            "run_id": "run_test_777",
            "started_at": "2026-11-13T12:00:00",
            "mode": "apply",
            "db": "MUPLocalDb_x_verify",
            "excel": "fake.xlsx",
            "out_dir": str(out_dir),
            "steps": [],
            "rollback_plan": [
                {
                    "order": 1,
                    "sheet": "project",
                    "section": "project",
                    "mode": "apply",
                    "db": "MUPLocalDb_x_verify",
                    "sql_path": str(sql_file),
                    "exists": True,
                    "interface_ok": True,
                    "auto_rollback": None,
                }
            ],
            "rollback_gaps": [],
            "file_journals": [],
            "in_flight": {
                "order": 2,
                "sheet": "terrain",
                "argv": ["python", "mup_terrain_import.py"],
                "work_dir": str(out_dir / "terrain-2"),
                "file_journal": None,
            },
        }
        manifest_file.write_text(json.dumps(running_manifest, ensure_ascii=False, indent=2), encoding="utf-8")

        # 验证 rollback_sequence 对 running manifest 新键无感
        segments, gaps = eb.rollback_sequence(running_manifest)
        self.assertEqual(gaps, [])
        self.assertEqual(len(segments), 1)
        self.assertEqual(segments[0]["sheet"], "project")
        self.assertEqual(segments[0]["sql_path"], str(sql_file))

        # 验证 run_rollback 能够执行回滚
        rolled_back_sql = []

        def _fake_sql(db, sql):
            rolled_back_sql.append((db, sql))
            return {"exit_code": 0, "ok": True, "message": "ok"}

        res = eb.run_rollback(manifest_file, sql_runner=_fake_sql, db="MUPLocalDb_x_verify")
        self.assertTrue(res["ok"])
        self.assertEqual(len(res["segments"]), 1)
        self.assertEqual(res["segments"][0]["status"], "ok")
        self.assertEqual(len(rolled_back_sql), 1)

    def test_08_rollback_manifest_apply_updates_manifest_status_to_rolled_back(self):
        """P1 回归 1 & 2：
        1) running manifest + 假 sql_runner 成功回滚 → 磁盘 status=="rolled_back"、含 rolled_back_at 与 rollback_report；
        2) 随后同目录再跑一次（且 _detect_stale_manifest 为 None）→ 不被拒，旧 manifest 被正常归档。
        """
        out_dir = Path(tempfile.mkdtemp())
        manifest_file = out_dir / "excel_build_manifest.json"
        sql_file = out_dir / "test_rb.sql"
        sql_file.write_text("DELETE FROM T;\n", encoding="utf-8")

        old_run_id = "crash_7890"
        running_manifest = {
            "status": "running",
            "run_id": old_run_id,
            "started_at": "2026-11-13T10:00:00",
            "mode": "apply",
            "db": "MUPLocalDb_x_verify",
            "excel": str(self.book_path),
            "out_dir": str(out_dir),
            "steps": [],
            "rollback_plan": [
                {
                    "order": 1, "sheet": "project", "section": "project",
                    "mode": "apply", "db": "MUPLocalDb_x_verify",
                    "sql_path": str(sql_file), "exists": True, "interface_ok": True,
                }
            ],
            "rollback_gaps": [],
            "file_journals": [],
            "in_flight": {"order": 2, "sheet": "site", "argv": []},
        }
        manifest_file.write_text(json.dumps(running_manifest, ensure_ascii=False, indent=2), encoding="utf-8")

        def _ok_sql_runner(db, sql):
            return {"exit_code": 0, "ok": True, "message": "ok"}

        # 1) 执行 --rollback-manifest --apply 回滚入口
        rc = eb._rollback_entry(manifest_file, apply=True, db="MUPLocalDb_x_verify", sql_runner=_ok_sql_runner)
        self.assertEqual(rc, eb.EXIT_OK)

        # 验证 manifest 已原地更新为 rolled_back
        updated_data = json.loads(manifest_file.read_text(encoding="utf-8"))
        self.assertEqual(updated_data["status"], "rolled_back")
        self.assertIn("rolled_back_at", updated_data)
        self.assertTrue(updated_data["rolled_back_at"])
        self.assertIn("rollback_report", updated_data)
        self.assertTrue(Path(updated_data["rollback_report"]).is_file())

        # 2) 验证 _detect_stale_manifest 不再拦截
        stale = eb._detect_stale_manifest(manifest_file, "new_run_111")
        self.assertIsNone(stale, "rolled_back 状态不得被判为 stale 运行中")

        # 随后同目录再跑一次 run_chain：不被拒绝，且旧 rolled_back manifest 被原子归档
        calls = []
        report = eb.run_chain(
            self.book_path,
            "MUPLocalDb_x_verify",
            apply=True,
            out_dir=out_dir,
            query_rows=_fake_rows(1),
            runner=_rollback_runner(calls, written_sheets=("project", "site", "terrain")),
            sql_runner=_ok_sql,
        )
        self.assertTrue(report["ok"])
        archived_file = out_dir / f"excel_build_manifest.{old_run_id}.json"
        self.assertTrue(archived_file.is_file(), "旧 rolled_back manifest 必须被重命名归档")
        archived_data = json.loads(archived_file.read_text(encoding="utf-8"))
        self.assertEqual(archived_data["status"], "rolled_back")

    def test_09_rollback_manifest_apply_failure_keeps_running_status(self):
        """P1 回归 3：回滚失败（segment ok=False）→ status 仍为 'running'，保持 fail-closed 阻断。"""
        out_dir = Path(tempfile.mkdtemp())
        manifest_file = out_dir / "excel_build_manifest.json"
        sql_file = out_dir / "fail_rb.sql"
        sql_file.write_text("DELETE FROM T;\n", encoding="utf-8")

        running_manifest = {
            "status": "running",
            "run_id": "crash_fail_111",
            "started_at": "2026-11-13T10:00:00",
            "mode": "apply",
            "db": "MUPLocalDb_x_verify",
            "excel": str(self.book_path),
            "out_dir": str(out_dir),
            "steps": [],
            "rollback_plan": [
                {
                    "order": 1, "sheet": "project", "section": "project",
                    "mode": "apply", "db": "MUPLocalDb_x_verify",
                    "sql_path": str(sql_file), "exists": True, "interface_ok": True,
                }
            ],
            "rollback_gaps": [],
            "file_journals": [],
            "in_flight": None,
        }
        manifest_file.write_text(json.dumps(running_manifest, ensure_ascii=False, indent=2), encoding="utf-8")

        def _failing_sql_runner(db, sql):
            return {"exit_code": 1, "ok": False, "message": "SQL deadlocked"}

        rc = eb._rollback_entry(manifest_file, apply=True, db="MUPLocalDb_x_verify", sql_runner=_failing_sql_runner)
        self.assertEqual(rc, eb.EXIT_CHAIN)

        # 状态依然必须是 running
        current_data = json.loads(manifest_file.read_text(encoding="utf-8"))
        self.assertEqual(current_data["status"], "running", "回滚未完全成功时必须保持 running")
        self.assertNotIn("rolled_back_at", current_data)

        # 再次执行依然 fail-closed 阻断
        stale = eb._detect_stale_manifest(manifest_file, "new_run_222")
        self.assertIsNotNone(stale, "未回滚成功的残留仍需阻断重跑")

    def test_10_serialize_steps_for_manifest_degrades_gracefully(self):
        """P2-2 回归：_serialize_steps_for_manifest 异常时记录 warning 并返回降级表示，不静默丢弃证据。"""
        warnings = []
        step = {"sheet": "site", "status": "ok", "custom_obj": object()}

        from unittest.mock import patch
        with patch("json.dumps", side_effect=TypeError("Non-serializable object")):
            degraded = eb._serialize_steps_for_manifest([step], warnings=warnings)

        self.assertEqual(len(degraded), 1)
        self.assertEqual(degraded[0]["sheet"], "site")
        self.assertIn("raw", degraded[0])
        self.assertTrue(any("steps 序列化降级" in w for w in warnings))

    # ---- P1-9 收口回归：归档失败 fail-closed / 回滚状态更新可见 ----

    def _write_running_manifest(self, out_dir: Path, run_id: str, sql_file: Path) -> Path:
        """造一个含单段 rollback_plan 的 running manifest（回滚入口测试的公共输入）。"""
        manifest_file = out_dir / "excel_build_manifest.json"
        manifest_file.write_text(json.dumps({
            "status": "running",
            "run_id": run_id,
            "started_at": "2026-11-13T10:00:00",
            "mode": "apply",
            "db": "MUPLocalDb_x_verify",
            "excel": str(self.book_path),
            "out_dir": str(out_dir),
            "steps": [],
            "rollback_plan": [
                {
                    "order": 1, "sheet": "project", "section": "project",
                    "mode": "apply", "db": "MUPLocalDb_x_verify",
                    "sql_path": str(sql_file), "exists": True, "interface_ok": True,
                }
            ],
            "rollback_gaps": [],
            "file_journals": [],
            "in_flight": None,
        }, ensure_ascii=False, indent=2), encoding="utf-8")
        return manifest_file

    def test_11_archive_failure_fails_closed_keeps_old_manifest_untouched(self):
        """P1-9 收口回归 1：旧终态 manifest 改名归档失败（os.replace 抛 OSError）→
        run_chain fail-closed：ok=False、stopped/errors 含「无法归档」与路径；
        旧 manifest 逐字未变，不产生备份文件，也不调用任何接口。
        """
        out_dir = Path(tempfile.mkdtemp())
        manifest_file = out_dir / "excel_build_manifest.json"
        old_payload = json.dumps({
            "status": "completed",
            "run_id": "arch_0011",
            "started_at": "2026-11-13T08:00:00",
            "finished_at": "2026-11-13T08:05:00",
            "mode": "apply",
            "db": "MUPLocalDb_x_verify",
            "excel": str(self.book_path),
            "out_dir": str(out_dir),
            "ok": True,
            "steps": [],
            "rollback_plan": [],
            "rollback_gaps": [],
            "file_journals": [],
            "in_flight": None,
        }, ensure_ascii=False, indent=2)
        manifest_file.write_text(old_payload, encoding="utf-8")

        calls = []
        with patch("mup_excel_build.os.replace", side_effect=OSError("mocked: 目录只读/句柄占用")):
            report = eb.run_chain(
                self.book_path,
                "MUPLocalDb_x_verify",
                apply=True,
                out_dir=out_dir,
                query_rows=_fake_rows(1),
                runner=_rollback_runner(calls, written_sheets=("project", "site", "terrain")),
                sql_runner=_ok_sql,
            )

        self.assertFalse(report["ok"])
        self.assertEqual(report["status"], "failed")
        self.assertIn("无法归档", report["stopped"])
        self.assertIn(str(manifest_file), report["stopped"])
        self.assertIn(report["stopped"], report["errors"])
        self.assertTrue(report.get("manifest_archive_failure"))
        self.assertEqual(report["manifest_archive_failure"]["path"], str(manifest_file))
        self.assertTrue(report["manifest_archive_failure"]["recovery_hint"])

        # 旧 manifest 逐字未变（不得被新 running manifest 覆盖）；也没有改名出的备份
        self.assertEqual(manifest_file.read_text(encoding="utf-8"), old_payload)
        self.assertEqual(list(out_dir.glob("excel_build_manifest.*.json")), [])
        # fail-closed 必须发生在任何接口调用之前
        self.assertEqual(calls, [])

    def test_12_rollback_update_failure_warns_and_reports_field_false(self):
        """P1-9 收口回归 2：回滚成功但 manifest 状态更新失败（atomic_write_json 抛错）→
        退出码仍为成功；JSON 负载带 manifest_status_updated=false（stdout 仍是单一 JSON，
        无 WARN 泄漏）；文本模式打 [WARN] 提示手工处理；manifest 磁盘上仍为 running。
        """
        out_dir = Path(tempfile.mkdtemp())
        sql_file = out_dir / "test_rb.sql"
        sql_file.write_text("DELETE FROM T;\n", encoding="utf-8")
        manifest_file = self._write_running_manifest(out_dir, "upd_0012", sql_file)

        def _ok_sql_runner(db, sql):
            return {"exit_code": 0, "ok": True, "message": "ok"}

        # JSON 模式：字段为 false，stdout 无 WARN 污染
        buf = StringIO()
        with patch.object(eb.mup_file_journal, "atomic_write_json",
                          side_effect=OSError("mocked: 磁盘只读")):
            with redirect_stdout(buf):
                rc = eb._rollback_entry(manifest_file, apply=True,
                                        db="MUPLocalDb_x_verify", as_json=True,
                                        sql_runner=_ok_sql_runner)
        self.assertEqual(rc, eb.EXIT_OK)
        payload = json.loads(buf.getvalue())
        self.assertTrue(payload["ok"])
        self.assertIs(payload["manifest_status_updated"], False)

        # 文本模式：[WARN] 可见，退出码不变
        buf2 = StringIO()
        with patch.object(eb.mup_file_journal, "atomic_write_json",
                          side_effect=OSError("mocked: 磁盘只读")):
            with redirect_stdout(buf2):
                rc2 = eb._rollback_entry(manifest_file, apply=True,
                                         db="MUPLocalDb_x_verify",
                                         sql_runner=_ok_sql_runner)
        self.assertEqual(rc2, eb.EXIT_OK)
        self.assertIn("[WARN] manifest 状态更新失败", buf2.getvalue())
        self.assertIn("仍为 running", buf2.getvalue())
        self.assertIn("重跑前请手工处理", buf2.getvalue())

        # 两次更新都失败：manifest 磁盘状态仍为 running
        self.assertEqual(
            json.loads(manifest_file.read_text(encoding="utf-8"))["status"], "running")

    def test_13_rollback_update_success_reports_field_true(self):
        """P1-9 收口回归 3：回滚成功且 manifest 更新成功 → JSON 负载
        manifest_status_updated=true、磁盘 status 变为 rolled_back；
        落盘 rollback_report.json 与 stdout 同形，同样含该字段。
        """
        out_dir = Path(tempfile.mkdtemp())
        sql_file = out_dir / "test_rb.sql"
        sql_file.write_text("DELETE FROM T;\n", encoding="utf-8")
        manifest_file = self._write_running_manifest(out_dir, "upd_0013", sql_file)

        def _ok_sql_runner(db, sql):
            return {"exit_code": 0, "ok": True, "message": "ok"}

        buf = StringIO()
        with redirect_stdout(buf):
            rc = eb._rollback_entry(manifest_file, apply=True,
                                    db="MUPLocalDb_x_verify", as_json=True,
                                    sql_runner=_ok_sql_runner)
        self.assertEqual(rc, eb.EXIT_OK)
        payload = json.loads(buf.getvalue())
        self.assertTrue(payload["ok"])
        self.assertIs(payload["manifest_status_updated"], True)

        updated = json.loads(manifest_file.read_text(encoding="utf-8"))
        self.assertEqual(updated["status"], "rolled_back")
        self.assertIn("rolled_back_at", updated)

        persisted = json.loads(Path(payload["report_path"]).read_text(encoding="utf-8"))
        self.assertIs(persisted["manifest_status_updated"], True)

    # ---- P1-1/P1-2/P2-1/P2-3/P2-5：恢复指引判别与 fail-closed 收口 ----

    def _write_manifest(self, out_dir: Path, payload: dict) -> Path:
        manifest_file = out_dir / "excel_build_manifest.json"
        manifest_file.write_text(json.dumps(payload, ensure_ascii=False, indent=2),
                                 encoding="utf-8")
        return manifest_file

    def test_14_likely_completed_running_manifest_hints_no_rollback(self):
        """P1-1 测试 1：steps 全部 ok + in_flight=None 的 running manifest →
        重跑被拦，hint 含「不要回滚/确认成功」且 likely_completed=true；实验不执行 rollback。
        """
        out_dir = Path(tempfile.mkdtemp())
        manifest_file = self._write_manifest(out_dir, {
            "status": "running",
            "run_id": "done_0014",
            "started_at": "2026-11-13T15:00:00",
            "mode": "apply",
            "db": "MUPLocalDb_x_verify",
            "excel": str(self.book_path),
            "out_dir": str(out_dir),
            "steps": [
                {"sheet": "project", "status": "ok"},
                {"sheet": "site", "status": "ok"},
                {"sheet": "terrain", "status": "ok"},
            ],
            "rollback_plan": [],
            "rollback_gaps": [],
            "file_journals": [],
            "in_flight": None,
        })
        original_text = manifest_file.read_text(encoding="utf-8")

        def _unreachable_runner(*args, **kwargs):
            raise AssertionError("likely_completed 判别仍必须 fail-closed，不调任何接口")

        report = eb.run_chain(
            self.book_path, "MUPLocalDb_x_verify", apply=True, out_dir=out_dir,
            query_rows=_fake_rows(1), runner=_unreachable_runner)

        self.assertFalse(report["ok"])
        stale = report["stale_manifest"]
        self.assertIs(stale["likely_completed"], True)
        self.assertTrue(stale["likely_completed_reason"])
        # hint 含「不要回滚/确认成功」，且不含「确认后加 --apply」的回滚引导
        for phrase in ("不要回滚", "确认成功", "dry-run"):
            self.assertIn(phrase, stale["recovery_hint"])
        self.assertIn("不要回滚", report["stopped"])
        self.assertIn("确认成功", report["stopped"])
        self.assertNotIn("确认后加", stale["recovery_hint"])
        self.assertNotIn("确认后加", report["stopped"])

        # 实验：未执行任何回滚——旧 manifest 原样在场、磁盘未被改动
        self.assertEqual(manifest_file.read_text(encoding="utf-8"), original_text)
        self.assertEqual(list(out_dir.glob("excel_build_manifest.*.json")), [])

    def test_15_failed_step_keeps_rollback_hint(self):
        """P1-1 测试 2a：steps 存在 failed → likely_completed=false，hint 仍引导
        `--rollback-manifest ... --apply` 回滚。
        """
        out_dir = Path(tempfile.mkdtemp())
        self._write_manifest(out_dir, {
            "status": "running",
            "run_id": "fail_0015",
            "started_at": "2026-11-13T15:00:00",
            "mode": "apply",
            "db": "MUPLocalDb_x_verify",
            "excel": str(self.book_path),
            "out_dir": str(out_dir),
            "steps": [
                {"sheet": "project", "status": "ok"},
                {"sheet": "terrain", "status": "failed"},
            ],
            "rollback_plan": [],
            "rollback_gaps": [],
            "file_journals": [],
            "in_flight": None,
        })

        def _unreachable_runner(*args, **kwargs):
            raise AssertionError("fail-closed 守卫必须在任何 runner 调用前触发")

        report = eb.run_chain(
            self.book_path, "MUPLocalDb_x_verify", apply=True, out_dir=out_dir,
            query_rows=_fake_rows(1), runner=_unreachable_runner)

        self.assertFalse(report["ok"])
        stale = report["stale_manifest"]
        self.assertIs(stale["likely_completed"], False)
        self.assertIn("steps", stale["likely_completed_reason"])
        for phrase in ("--rollback-manifest", "--apply"):
            self.assertIn(phrase, stale["recovery_hint"])
            self.assertIn(phrase, report["stopped"])
        self.assertNotIn("不要回滚", report["stopped"])

    def test_16_in_flight_call_not_covered_by_auto_rollback(self):
        """P1-2 测试 2b：in_flight 非空 → hint 含「不在自动回滚范围」与 journal 提示，
        stale_manifest 带 in_flight_recovery（covered=false）；文本模式补 [ALERT] 一行，
        JSON 模式 stdout 仍是单一负载。
        """
        out_dir = Path(tempfile.mkdtemp())
        journal_path = str(out_dir / "apply" / "terrain-2" / "files_journal-abc.json")
        self._write_manifest(out_dir, {
            "status": "running",
            "run_id": "kill_0016",
            "started_at": "2026-11-13T15:00:00",
            "mode": "apply",
            "db": "MUPLocalDb_x_verify",
            "excel": str(self.book_path),
            "out_dir": str(out_dir),
            "steps": [{"sheet": "project", "status": "ok"}],
            "rollback_plan": [],
            "rollback_gaps": [],
            "file_journals": [],
            "in_flight": {
                "order": 2, "sheet": "terrain", "section": "terrain",
                "argv": ["python", "mup_terrain_import.py"],
                "work_dir": str(out_dir / "apply" / "terrain-2"),
                "file_journal": journal_path,
            },
        })

        def _unreachable_runner(*args, **kwargs):
            raise AssertionError("fail-closed 守卫必须在任何 runner 调用前触发")

        # 1) run_chain 直接调用：hint 与 in_flight_recovery 结构
        report = eb.run_chain(
            self.book_path, "MUPLocalDb_x_verify", apply=True, out_dir=out_dir,
            query_rows=_fake_rows(1), runner=_unreachable_runner)
        self.assertFalse(report["ok"])
        stale = report["stale_manifest"]
        self.assertIs(stale["likely_completed"], False)
        self.assertIn("不在自动回滚范围", stale["recovery_hint"])
        self.assertIn("rollback_journal", stale["recovery_hint"])
        self.assertIn("不在自动回滚范围", report["stopped"])
        recovery = stale["in_flight_recovery"]
        self.assertEqual(recovery["work_dir"], str(out_dir / "apply" / "terrain-2"))
        self.assertEqual(recovery["journal"], journal_path)
        self.assertIs(recovery["covered"], False)
        for phrase in ("--rollback-manifest", "--apply"):
            self.assertIn(phrase, stale["recovery_hint"])

        # 2) main 文本模式：[ALERT] 单独一行
        buf = StringIO()
        with redirect_stdout(buf):
            rc = eb.main(["--excel", str(self.book_path), "--db", "MUPLocalDb_x_verify",
                          "--apply", "--out-dir", str(out_dir)])
        self.assertEqual(rc, eb.EXIT_CHAIN)
        self.assertIn("[ALERT] in_flight 的那次调用不在自动回滚范围", buf.getvalue())
        self.assertIn(journal_path, buf.getvalue())

        # 3) main JSON 模式：stdout 是单一 JSON，无 [ALERT] 泄漏
        buf2 = StringIO()
        with redirect_stdout(buf2):
            eb.main(["--excel", str(self.book_path), "--db", "MUPLocalDb_x_verify",
                     "--apply", "--out-dir", str(out_dir), "--json"])
        payload = json.loads(buf2.getvalue())
        self.assertIs(payload["stale_manifest"]["in_flight_recovery"]["covered"], False)
        self.assertNotIn("[ALERT]", buf2.getvalue())

    def test_17_initial_manifest_write_failure_fails_closed(self):
        """P2-1 测试 3：初始 running manifest 写失败（atomic_write_json 抛错）→
        ok=False、stopped 含「无法建立运行 manifest，崩溃恢复不可用」+ 异常信息，
        未调用任何 runner。
        """
        out_dir = Path(tempfile.mkdtemp())
        calls = []

        def _recording_runner(script, command, work_dir):
            calls.append((script, list(command)))
            return {"exit_code": 0, "ok": True, "message": "ok", "code": "ok", "data": {}}

        with patch.object(eb.mup_file_journal, "atomic_write_json",
                          side_effect=OSError("mocked: out_dir 只读")):
            report = eb.run_chain(
                self.book_path, "MUPLocalDb_x_verify", apply=True, out_dir=out_dir,
                query_rows=_fake_rows(1), runner=_recording_runner, sql_runner=_ok_sql)

        self.assertFalse(report["ok"])
        self.assertEqual(report["status"], "failed")
        self.assertIn("无法建立运行 manifest", report["stopped"])
        self.assertIn("崩溃恢复不可用", report["stopped"])
        self.assertIn("mocked: out_dir 只读", report["stopped"])
        self.assertIn(report["stopped"], report["errors"])
        self.assertEqual(report.get("manifest_write_failure", {}).get("path"),
                         str(out_dir / "excel_build_manifest.json"))
        # fail-closed 必须发生在任何接口调用之前
        self.assertEqual(calls, [])

    def test_18_unparseable_manifest_warns_and_archives(self):
        """P2-5 测试 4：不可解析旧 manifest → warning 含「不可解析/人工确认」，
        旧文件被改名归档（不丢弃），新运行正常完成。
        """
        out_dir = Path(tempfile.mkdtemp())
        manifest_file = out_dir / "excel_build_manifest.json"
        garbage = "这不是 JSON {{{ 残缺内容"
        manifest_file.write_text(garbage, encoding="utf-8")

        calls = []
        report = eb.run_chain(
            self.book_path, "MUPLocalDb_x_verify", apply=True, out_dir=out_dir,
            query_rows=_fake_rows(1),
            runner=_rollback_runner(calls, written_sheets=("project", "site", "terrain")),
            sql_runner=_ok_sql)

        self.assertTrue(report["ok"])
        warn_match = any("不可解析" in w and "人工确认" in w for w in report["warnings"])
        self.assertTrue(warn_match, f"warnings 应含不可解析提示: {report['warnings']}")

        # 旧文件被归档（legacy 名，内容逐字保留），新 manifest 是本轮的
        legacy = list(out_dir.glob("excel_build_manifest.legacy-*.json"))
        self.assertEqual(len(legacy), 1, "不可解析旧文件必须被改名归档而不是丢弃/覆盖")
        self.assertEqual(legacy[0].read_text(encoding="utf-8"), garbage)
        new_data = json.loads(manifest_file.read_text(encoding="utf-8"))
        self.assertEqual(new_data["status"], "completed")
        self.assertNotEqual(new_data.get("run_id"), "")
        # 判别结果可从检测函数直接拿到：不可解析 → unparseable 标记；新 completed manifest → None
        detected_garbage = eb._detect_stale_manifest(legacy[0], "whatever_run_id")
        self.assertTrue(isinstance(detected_garbage, dict) and detected_garbage.get("unparseable"))
        self.assertIsNone(eb._detect_stale_manifest(manifest_file, "whatever_run_id"))

    def test_19_time_fields_carry_utc_offset(self):
        """P2-3 测试 5：started_at/finished_at/rolled_back_at 均带时区偏移。"""
        out_dir = Path(tempfile.mkdtemp())
        calls = []
        report = eb.run_chain(
            self.book_path, "MUPLocalDb_x_verify", apply=True, out_dir=out_dir,
            query_rows=_fake_rows(1),
            runner=_rollback_runner(calls, written_sheets=("project", "site", "terrain")),
            sql_runner=_ok_sql)
        self.assertTrue(report["ok"])
        for field in ("started_at", "finished_at"):
            parsed = datetime.fromisoformat(report[field])
            self.assertIsNotNone(parsed.utcoffset(),
                                 f"{field}={report[field]!r} 必须带时区偏移")

        # rolled_back_at 同口径
        sql_file = out_dir / "tz_rb.sql"
        sql_file.write_text("DELETE FROM T;\n", encoding="utf-8")
        out_dir2 = Path(tempfile.mkdtemp())
        manifest_file = self._write_manifest(out_dir2, {
            "status": "running", "run_id": "tz_0019",
            "started_at": "2026-11-13T15:00:00", "mode": "apply",
            "db": "MUPLocalDb_x_verify", "excel": str(self.book_path),
            "out_dir": str(out_dir2), "steps": [],
            "rollback_plan": [{"order": 1, "sheet": "project", "section": "project",
                               "mode": "apply", "db": "MUPLocalDb_x_verify",
                               "sql_path": str(sql_file), "exists": True,
                               "interface_ok": True}],
            "rollback_gaps": [], "file_journals": [], "in_flight": None,
        })
        rc = eb._rollback_entry(manifest_file, apply=True, db="MUPLocalDb_x_verify",
                                sql_runner=lambda db, sql: {"exit_code": 0, "ok": True, "message": "ok"})
        self.assertEqual(rc, eb.EXIT_OK)
        updated = json.loads(manifest_file.read_text(encoding="utf-8"))
        parsed = datetime.fromisoformat(updated["rolled_back_at"])
        self.assertIsNotNone(parsed.utcoffset(),
                             f"rolled_back_at={updated['rolled_back_at']!r} 必须带时区偏移")

    # ---- P1-9 收口（2026-11-14）：步终态 running 落盘 + 三个 P2 ----

    def test_20_chain_success_with_terminal_write_failure_judges_completed(self):
        """P1 收口旗舰场景：真实链成功、仅终态 manifest 落盘失败 → 磁盘最后一步是
        ok（不再是 pending）、in_flight=None，judge 判 likely_completed=true，
        重跑 hint 引导「不要回滚」而不是破坏性回滚。
        """
        book_path = _write_book({"project": [SAMPLE_PROJECT], "site": [SAMPLE_SITE]})
        out_dir = Path(tempfile.mkdtemp())
        manifest_file = out_dir / "excel_build_manifest.json"

        real_atomic = eb.mup_file_journal.atomic_write_json

        def _terminal_write_fails(path, payload):
            # running 落盘照常；只有终态写失败（status 已定，payload 一眼可辨）
            if payload.get("status") != "running":
                raise OSError("mocked: 终态落盘失败（磁盘满）")
            return real_atomic(path, payload)

        calls = []
        with patch.object(eb.mup_file_journal, "atomic_write_json",
                          side_effect=_terminal_write_fails):
            report = eb.run_chain(
                book_path, "MUPLocalDb_x_verify", apply=True, out_dir=out_dir,
                query_rows=_fake_rows(1),
                runner=_rollback_runner(calls, written_sheets=("project", "site")),
                sql_runner=_ok_sql)

        # 写盘失败不得误杀成功链：链照常交付，仅降级 warning
        self.assertTrue(report["ok"], report["stopped"])
        self.assertEqual(report["status"], "completed")
        self.assertTrue(any("manifest 落盘失败" in w for w in report["warnings"]),
                        report["warnings"])

        # 磁盘 manifest：最后一次 running 落盘发生在步终态确定之后
        self.assertTrue(manifest_file.is_file())
        disk = json.loads(manifest_file.read_text(encoding="utf-8"))
        self.assertEqual(disk["status"], "running")
        # CHAIN 遍历全部 sheet：project/site 执行为 ok，空 sheet 记 skipped——
        # 关键是**不再有任何 pending**（修复前磁盘最后一步停在 pending）。
        statuses = [s["status"] for s in disk["steps"]]
        self.assertEqual(statuses[:2], ["ok", "ok"], f"磁盘 steps 前 2 步应为 ok: {disk['steps']}")
        self.assertNotIn("pending", statuses,
                         f"步终态落盘后磁盘不得再出现 pending: {statuses}")
        self.assertIsNone(disk["in_flight"])

        completed, reason = eb._judge_likely_completed(disk)
        self.assertTrue(completed, reason)

        # 重跑同一 out_dir：fail-closed，hint 引导不要回滚
        def _unreachable_runner(*args, **kwargs):
            raise AssertionError("likely_completed 判别仍必须 fail-closed，不调任何接口")

        report2 = eb.run_chain(
            book_path, "MUPLocalDb_x_verify", apply=True, out_dir=out_dir,
            query_rows=_fake_rows(1), runner=_unreachable_runner, sql_runner=_ok_sql)
        self.assertFalse(report2["ok"])
        stale = report2["stale_manifest"]
        self.assertIs(stale["likely_completed"], True)
        self.assertIn("不要回滚", stale["recovery_hint"])
        self.assertIn("不要回滚", report2["stopped"])

    def test_21_mid_chain_hard_kill_pending_step_keeps_rollback_hint(self):
        """P1 负例：中步硬杀形态（前步 ok + 当前步 pending + in_flight=None）仍判
        false 并引导回滚。多调用步骤「末步 pending 但 calls 全 ok」同样不得误判
        completed——两次调用之间磁盘就该是 pending 形态。
        """
        out_dir = Path(tempfile.mkdtemp())
        manifest_file = out_dir / "excel_build_manifest.json"

        def _unreachable_runner(*args, **kwargs):
            raise AssertionError("fail-closed 守卫必须在任何 runner 调用前触发")

        # 形态 A：中步硬杀（当前步 pending，无 calls 记录）
        self._write_manifest(out_dir, {
            "status": "running", "run_id": "kill_0021",
            "started_at": "2026-11-14T10:00:00", "mode": "apply",
            "db": "MUPLocalDb_x_verify", "excel": str(self.book_path),
            "out_dir": str(out_dir),
            "steps": [
                {"sheet": "project", "status": "ok"},
                {"sheet": "terrain", "status": "pending"},
            ],
            "rollback_plan": [], "rollback_gaps": [], "file_journals": [],
            "in_flight": None,
        })
        report = eb.run_chain(
            self.book_path, "MUPLocalDb_x_verify", apply=True, out_dir=out_dir,
            query_rows=_fake_rows(1), runner=_unreachable_runner, sql_runner=_ok_sql)
        self.assertFalse(report["ok"])
        stale = report["stale_manifest"]
        self.assertIs(stale["likely_completed"], False)
        self.assertIn("pending", stale["likely_completed_reason"])
        for phrase in ("--rollback-manifest", "--apply"):
            self.assertIn(phrase, stale["recovery_hint"])
            self.assertIn(phrase, report["stopped"])
        self.assertNotIn("不要回滚", report["stopped"])

        # 形态 B：多调用步骤两次调用之间被杀——末步 pending 但 calls 全 ok，仍判 false
        self._write_manifest(out_dir, {
            "status": "running", "run_id": "kill_0021b",
            "started_at": "2026-11-14T10:00:00", "mode": "apply",
            "db": "MUPLocalDb_x_verify", "excel": str(self.book_path),
            "out_dir": str(out_dir),
            "steps": [
                {"sheet": "project", "status": "ok"},
                {"sheet": "terrain", "status": "pending",
                 "calls": [{"argv": ["python", "mup_terrain_import.py"],
                            "exit_code": 0, "ok": True, "message": "ok", "code": "ok"}]},
            ],
            "rollback_plan": [], "rollback_gaps": [], "file_journals": [],
            "in_flight": None,
        })
        report_b = eb.run_chain(
            self.book_path, "MUPLocalDb_x_verify", apply=True, out_dir=out_dir,
            query_rows=_fake_rows(1), runner=_unreachable_runner, sql_runner=_ok_sql)
        self.assertFalse(report_b["ok"])
        self.assertIs(report_b["stale_manifest"]["likely_completed"], False)
        self.assertNotIn("不要回滚", report_b["stopped"])

    def test_22_empty_steps_not_judged_likely_completed(self):
        """P2 #2：steps 为空（初始 running 落盘后、任何步执行前被杀）→ 判 false，
        维持回滚指引；判别函数直接调用同样 false。
        """
        completed, reason = eb._judge_likely_completed({
            "status": "running", "steps": [], "in_flight": None, "stopped": None,
        })
        self.assertFalse(completed)
        self.assertIn("steps 为空", reason)
        self.assertIn("尚未执行任何步骤", reason)

        # run_chain 回归：磁盘上只有初始 running manifest（steps=[]）→ 引导回滚
        out_dir = Path(tempfile.mkdtemp())
        self._write_manifest(out_dir, {
            "status": "running", "run_id": "early_0022",
            "started_at": "2026-11-14T10:00:00", "mode": "apply",
            "db": "MUPLocalDb_x_verify", "excel": str(self.book_path),
            "out_dir": str(out_dir),
            "steps": [], "rollback_plan": [], "rollback_gaps": [],
            "file_journals": [], "in_flight": None,
        })

        def _unreachable_runner(*args, **kwargs):
            raise AssertionError("fail-closed 守卫必须在任何 runner 调用前触发")

        report = eb.run_chain(
            self.book_path, "MUPLocalDb_x_verify", apply=True, out_dir=out_dir,
            query_rows=_fake_rows(1), runner=_unreachable_runner, sql_runner=_ok_sql)
        self.assertFalse(report["ok"])
        stale = report["stale_manifest"]
        self.assertIs(stale["likely_completed"], False)
        self.assertIn("steps 为空", stale["likely_completed_reason"])
        self.assertIn("--rollback-manifest", stale["recovery_hint"])
        self.assertNotIn("不要回滚", report["stopped"])

    def test_23_dry_run_warning_covers_in_flight_gap(self):
        """P2 #3：dry-run 遇残留 in_flight → warning 复用 apply 路径的文案，
        含「不在自动回滚范围」与 work_dir/journal 入口，两端口径一致。
        """
        out_dir = Path(tempfile.mkdtemp())
        work_dir = out_dir / "apply" / "terrain-2"
        journal_path = str(work_dir / "files_journal-abc.json")
        self._write_manifest(out_dir, {
            "status": "running", "run_id": "dry_0023",
            "started_at": "2026-11-14T10:00:00", "mode": "apply",
            "db": "MUPLocalDb_x_verify", "excel": str(self.book_path),
            "out_dir": str(out_dir),
            "steps": [{"sheet": "project", "status": "ok"}],
            "rollback_plan": [], "rollback_gaps": [], "file_journals": [],
            "in_flight": {
                "order": 2, "sheet": "terrain", "section": "terrain",
                "argv": ["python", "mup_terrain_import.py"],
                "work_dir": str(work_dir), "file_journal": journal_path,
            },
        })

        calls = []
        report = eb.run_chain(
            self.book_path, "MUPLocalDb_x_verify", apply=False, out_dir=out_dir,
            query_rows=_fake_rows(1),
            runner=_rollback_runner(calls, written_sheets=("project", "site", "terrain")))
        self.assertTrue(report["ok"], "dry-run 不拦截")
        gap_warnings = [w for w in report["warnings"] if "不在自动回滚范围" in w]
        self.assertTrue(gap_warnings, f"warning 应含 in_flight gap 提示: {report['warnings']}")
        self.assertIn(str(work_dir), gap_warnings[0])
        self.assertIn(journal_path, gap_warnings[0])
        self.assertIn("rollback_journal", gap_warnings[0],
                      "journal 非空时保持函数调用提示")
        self.assertIn("若该文件不存在", gap_warnings[0],
                      "写者未起跑时 journal 可能尚未落盘，提示不能只给函数调用")

    def test_24_null_journal_hint_has_no_rollback_journal_call_shape(self):
        """P2 #4：in_flight.file_journal 为空 → hint 不给 `rollback_journal(...)`
        函数调用外形，改说「manifest 未记 journal 路径，文件面无从手工撤销」；
        dry-run warning 同口径。
        """
        out_dir = Path(tempfile.mkdtemp())
        self._write_manifest(out_dir, {
            "status": "running", "run_id": "nullj_0024",
            "started_at": "2026-11-14T10:00:00", "mode": "apply",
            "db": "MUPLocalDb_x_verify", "excel": str(self.book_path),
            "out_dir": str(out_dir),
            "steps": [{"sheet": "project", "status": "ok"}],
            "rollback_plan": [], "rollback_gaps": [], "file_journals": [],
            "in_flight": {
                "order": 2, "sheet": "terrain", "section": "terrain",
                "argv": ["python", "mup_terrain_import.py"],
                "work_dir": str(out_dir / "apply" / "terrain-2"),
                "file_journal": None,
            },
        })

        def _unreachable_runner(*args, **kwargs):
            raise AssertionError("fail-closed 守卫必须在任何 runner 调用前触发")

        # apply 端
        report = eb.run_chain(
            self.book_path, "MUPLocalDb_x_verify", apply=True, out_dir=out_dir,
            query_rows=_fake_rows(1), runner=_unreachable_runner, sql_runner=_ok_sql)
        self.assertFalse(report["ok"])
        stale = report["stale_manifest"]
        self.assertIn("不在自动回滚范围", stale["recovery_hint"])
        self.assertIn("manifest 未记 journal 路径，文件面无从手工撤销",
                      stale["recovery_hint"])
        self.assertNotIn("rollback_journal(", stale["recovery_hint"])

        # dry-run 端同口径（dry-run 不改写 manifest，可共用同一残留）
        calls = []
        report_dry = eb.run_chain(
            self.book_path, "MUPLocalDb_x_verify", apply=False, out_dir=out_dir,
            query_rows=_fake_rows(1),
            runner=_rollback_runner(calls, written_sheets=("project", "site", "terrain")))
        self.assertTrue(report_dry["ok"])
        dry_gap = [w for w in report_dry["warnings"] if "不在自动回滚范围" in w]
        self.assertTrue(dry_gap, report_dry["warnings"])
        self.assertIn("manifest 未记 journal 路径，文件面无从手工撤销", dry_gap[0])
        self.assertNotIn("rollback_journal(", dry_gap[0])


class TestRecoverStaleAutoRecovery(unittest.TestCase):
    """P1-12 方案 C：--recover-stale 只自动清理「上次自己建的一半」。

    所有权只来自旧 manifest 的 rollback_plan/file_journals/in_flight：四道前置门
    （likely_completed=false、无 in_flight、同库、rollback_sequence 无 gaps）任一
    不满足即拒绝恢复、零回滚调用、旧 manifest 逐字未动。
    """

    DB = "MUPLocalDb_x_verify"

    def setUp(self):
        self.book_path = _write_book({
            "project": [SAMPLE_PROJECT],
            "site": [SAMPLE_SITE],
            "terrain": [SAMPLE_TERRAIN],
        })

    # ---- 造残留与公共桩 -------------------------------------------------

    def _write_stale_manifest(self, out_dir: Path, run_id: str, *, steps,
                              rollback_plan, in_flight=None,
                              rollback_gaps=None) -> Path:
        manifest_file = out_dir / "excel_build_manifest.json"
        manifest_file.write_text(json.dumps({
            "status": "running",
            "run_id": run_id,
            "started_at": "2026-11-14T09:00:00+08:00",
            "mode": "apply",
            "db": self.DB,
            "excel": str(self.book_path),
            "out_dir": str(out_dir),
            "steps": steps,
            "rollback_plan": rollback_plan,
            "rollback_gaps": rollback_gaps or [],
            "file_journals": [],
            "in_flight": in_flight,
        }, ensure_ascii=False, indent=2), encoding="utf-8")
        return manifest_file

    def _write_rollback_sql(self, out_dir: Path) -> Path:
        sql_file = out_dir / "apply" / "project-1" / "rollback.sql"
        sql_file.parent.mkdir(parents=True, exist_ok=True)
        sql_file.write_text("SET NOCOUNT ON;\n-- rollback of project\nDELETE x;\n",
                            encoding="utf-8")
        return sql_file

    def _plan_item(self, out_dir: Path) -> dict:
        return {"order": 1, "sheet": "project", "section": "project",
                "mode": "apply", "db": self.DB,
                "sql_path": str(out_dir / "apply" / "project-1" / "rollback.sql"),
                "exists": True, "interface_ok": True}

    @staticmethod
    def _recording_sql(calls: list):
        def _run(db, sql):
            calls.append((db, sql))
            return {"ok": True, "exit_code": 0, "message": ""}
        return _run

    @staticmethod
    def _unreachable_iface(*args, **kwargs):
        raise AssertionError("本次运行不应调用任何接口（fail-closed 必须在任何接口调用前）！")

    def _hard_kill_steps(self) -> list:
        """硬杀残留的 steps 形态：前一步 ok、后一步停在 running（judge 判 false）。"""
        return [{"sheet": "project", "status": "ok"},
                {"sheet": "site", "status": "running"}]

    # ---- 1. 硬杀残留 + --recover-stale --apply → 回滚→归档→重跑继续 ----

    def test_01_recover_stale_rolls_back_then_rerun_continues(self):
        out_dir = Path(tempfile.mkdtemp())
        self._write_rollback_sql(out_dir)
        manifest_file = self._write_stale_manifest(
            out_dir, "stale_rec_001", steps=self._hard_kill_steps(),
            rollback_plan=[self._plan_item(out_dir)])

        rollback_calls = []
        iface_calls = []
        report = eb.run_chain(
            self.book_path, self.DB, apply=True, out_dir=out_dir,
            query_rows=_fake_rows(1),
            runner=_rollback_runner(iface_calls,
                                    written_sheets=("project", "site", "terrain")),
            sql_runner=self._recording_sql(rollback_calls),
            recover_stale=True)

        self.assertTrue(report["ok"], report.get("stopped"))
        self.assertEqual(report["status"], "completed")
        # 回滚被调用：恰好 1 段，跑的是旧 manifest 登记的那份 rollback.sql
        self.assertEqual(len(rollback_calls), 1, rollback_calls)
        self.assertEqual(rollback_calls[0][0], self.DB)
        self.assertIn("rollback of project", rollback_calls[0][1])
        # 报告带恢复负载，且 [recover-stale] INFO 进 warnings（日志与报告同源）
        recovery = report["stale_manifest_recovery"]
        self.assertTrue(recovery["executed"])
        self.assertTrue(recovery["ok"])
        self.assertEqual(recovery["run_id"], "stale_rec_001")
        self.assertEqual(len(recovery["segments"]), 1)
        self.assertTrue(any("[recover-stale]" in w for w in report["warnings"]))
        # 旧 manifest 置 rolled_back 并按旧 run_id 归档
        archive = Path(recovery["archive_path"])
        self.assertEqual(archive.name, "excel_build_manifest.stale_rec_001.json")
        archived = json.loads(archive.read_text(encoding="utf-8"))
        self.assertEqual(archived["status"], "rolled_back")
        self.assertTrue(archived.get("rolled_back_at"))
        self.assertEqual(archived["run_id"], "stale_rec_001")
        # 本次运行继续：3 步接口都被调、新 manifest 收口 completed
        self.assertEqual(len(iface_calls), 3)
        new_manifest = json.loads(manifest_file.read_text(encoding="utf-8"))
        self.assertEqual(new_manifest["status"], "completed")
        self.assertNotEqual(new_manifest["run_id"], "stale_rec_001")

    # ---- 2. likely_completed=true → 拒绝，提示先人工核对 ----

    def test_02_recover_stale_refuses_likely_completed(self):
        out_dir = Path(tempfile.mkdtemp())
        self._write_rollback_sql(out_dir)
        manifest_file = self._write_stale_manifest(
            out_dir, "stale_done_002",
            steps=[{"sheet": "project", "status": "ok"}],
            rollback_plan=[self._plan_item(out_dir)])
        original_text = manifest_file.read_text(encoding="utf-8")

        rollback_calls = []
        report = eb.run_chain(
            self.book_path, self.DB, apply=True, out_dir=out_dir,
            query_rows=_fake_rows(1), runner=self._unreachable_iface,
            sql_runner=self._recording_sql(rollback_calls),
            recover_stale=True)

        self.assertFalse(report["ok"])
        self.assertEqual(report["status"], "failed")
        stale = report["stale_manifest"]
        self.assertIs(stale["likely_completed"], True)
        recover = stale["recover_stale"]
        self.assertIs(recover["executed"], False)
        self.assertIn("likely_completed", recover["declined_reason"])
        self.assertIn("先人工核对", recover["declined_reason"])
        self.assertIn("先核对", stale["recovery_hint"])
        self.assertEqual(rollback_calls, [], "疑似已交付的链不得自动回滚")
        # 旧 manifest 逐字未动
        self.assertEqual(manifest_file.read_text(encoding="utf-8"), original_text)

    # ---- 3. in_flight 非空 → 拒绝，不在自动回滚范围 ----

    def test_03_recover_stale_refuses_in_flight(self):
        out_dir = Path(tempfile.mkdtemp())
        self._write_rollback_sql(out_dir)
        old_in_flight = {
            "order": 2, "sheet": "terrain", "section": "terrain",
            "argv": ["python", "mup_terrain_import.py", "--apply", "--json"],
            "work_dir": str(out_dir / "apply" / "terrain-2"),
            "file_journal": "C:/tmp/fj_terrain.json",
        }
        manifest_file = self._write_stale_manifest(
            out_dir, "stale_inf_003", steps=self._hard_kill_steps(),
            rollback_plan=[self._plan_item(out_dir)], in_flight=old_in_flight)
        original_text = manifest_file.read_text(encoding="utf-8")

        rollback_calls = []
        report = eb.run_chain(
            self.book_path, self.DB, apply=True, out_dir=out_dir,
            query_rows=_fake_rows(1), runner=self._unreachable_iface,
            sql_runner=self._recording_sql(rollback_calls),
            recover_stale=True)

        self.assertFalse(report["ok"])
        stale = report["stale_manifest"]
        self.assertIs(stale["likely_completed"], False)
        self.assertIs(stale["recover_stale"]["executed"], False)
        self.assertIn("不在自动回滚范围", stale["recover_stale"]["declined_reason"])
        self.assertIn("不在自动回滚范围", stale["recovery_hint"])
        self.assertIs(stale["in_flight_recovery"]["covered"], False)
        self.assertEqual(rollback_calls, [], "in_flight 的调用不在自动回滚范围，不得执行")
        self.assertEqual(manifest_file.read_text(encoding="utf-8"), original_text)

    # ---- 4. 回滚执行失败 → fail-closed，旧 manifest 保持 running ----

    def test_04_recover_stale_rollback_failure_fails_closed(self):
        out_dir = Path(tempfile.mkdtemp())
        self._write_rollback_sql(out_dir)
        manifest_file = self._write_stale_manifest(
            out_dir, "stale_fail_004", steps=self._hard_kill_steps(),
            rollback_plan=[self._plan_item(out_dir)])
        original_text = manifest_file.read_text(encoding="utf-8")

        def _failing_sql(db, sql):
            return {"ok": False, "exit_code": 1, "message": "boom（桩）"}

        report = eb.run_chain(
            self.book_path, self.DB, apply=True, out_dir=out_dir,
            query_rows=_fake_rows(1), runner=self._unreachable_iface,
            sql_runner=_failing_sql, recover_stale=True)

        self.assertFalse(report["ok"])
        self.assertEqual(report["status"], "failed")
        self.assertIn("--recover-stale 自动回滚未完全成功", report["stopped"])
        recovery = report["stale_manifest_recovery"]
        self.assertIs(recovery["executed"], True)
        self.assertIs(recovery["ok"], False)
        # fail-closed：旧 manifest 保持 running、未归档，本次未写任何新 manifest
        disk = json.loads(manifest_file.read_text(encoding="utf-8"))
        self.assertEqual(disk["status"], "running")
        self.assertEqual(disk["run_id"], "stale_fail_004")
        self.assertEqual(manifest_file.read_text(encoding="utf-8"), original_text)
        self.assertFalse(
            (out_dir / "excel_build_manifest.stale_fail_004.json").exists(),
            "回滚失败不得归档旧 manifest")

    # ---- 5. 不带开关 → 与现状一致（fail-closed + 指引，零回滚调用） ----

    def test_05_without_flag_behavior_unchanged(self):
        out_dir = Path(tempfile.mkdtemp())
        self._write_rollback_sql(out_dir)
        manifest_file = self._write_stale_manifest(
            out_dir, "stale_old_005", steps=self._hard_kill_steps(),
            rollback_plan=[self._plan_item(out_dir)])
        original_text = manifest_file.read_text(encoding="utf-8")

        rollback_calls = []
        report = eb.run_chain(
            self.book_path, self.DB, apply=True, out_dir=out_dir,
            query_rows=_fake_rows(1), runner=self._unreachable_iface,
            sql_runner=self._recording_sql(rollback_calls))

        self.assertFalse(report["ok"])
        self.assertIn("--rollback-manifest", report["stopped"])
        self.assertIn("stale_old_005", report["stopped"])
        self.assertNotIn("recover_stale", report["stale_manifest"],
                         "不带开关时报告不得出现 recover_stale 字段")
        self.assertEqual(rollback_calls, [])
        self.assertEqual(manifest_file.read_text(encoding="utf-8"), original_text)

    # ---- 6. 无残留 manifest → 开关为空操作 ----

    def test_06_no_stale_manifest_flag_is_noop(self):
        out_dir = Path(tempfile.mkdtemp())
        rollback_calls = []
        iface_calls = []
        report = eb.run_chain(
            self.book_path, self.DB, apply=True, out_dir=out_dir,
            query_rows=_fake_rows(1),
            runner=_rollback_runner(iface_calls,
                                    written_sheets=("project", "site", "terrain")),
            sql_runner=self._recording_sql(rollback_calls),
            recover_stale=True)

        self.assertTrue(report["ok"], report.get("stopped"))
        self.assertEqual(report["status"], "completed")
        self.assertNotIn("stale_manifest_recovery", report)
        self.assertEqual(rollback_calls, [], "无残留时开关必须是空操作（零回滚调用）")
        self.assertEqual(len(iface_calls), 3)
        manifest = json.loads((out_dir / "excel_build_manifest.json")
                              .read_text(encoding="utf-8"))
        self.assertEqual(manifest["status"], "completed")

    # ---- 7. dry-run + 开关 → 只预告、零回滚调用、旧 manifest 未动 ----

    def test_07_dry_run_with_flag_only_warns(self):
        out_dir = Path(tempfile.mkdtemp())
        self._write_rollback_sql(out_dir)
        manifest_file = self._write_stale_manifest(
            out_dir, "stale_dry_007", steps=self._hard_kill_steps(),
            rollback_plan=[self._plan_item(out_dir)])
        original_text = manifest_file.read_text(encoding="utf-8")

        rollback_calls = []
        report = eb.run_chain(
            self.book_path, self.DB, apply=False, out_dir=out_dir,
            query_rows=_fake_rows(1),
            runner=_rollback_runner([]),
            sql_runner=self._recording_sql(rollback_calls),
            recover_stale=True)

        self.assertTrue(report["ok"], report.get("stopped"))
        preview = [w for w in report["warnings"] if "dry-run 预告" in w]
        self.assertTrue(preview, report["warnings"])
        self.assertIn("第 1 段 sheet=project", preview[0])
        self.assertIn("不执行任何回滚", preview[0])
        self.assertEqual(rollback_calls, [])
        self.assertEqual(manifest_file.read_text(encoding="utf-8"), original_text)

    # ---- 8.（需求 3）有段没有回滚条目（gap）→ 拒绝自动恢复，gap 进日志与报告 ----

    def test_08_step_without_rollback_entry_declines_recovery(self):
        out_dir = Path(tempfile.mkdtemp())
        # 造一个「写了库却没有 rollback.sql 路径」的段：rollback_sequence 会转成 gap
        gap_item = {"order": 1, "sheet": "project", "section": "project",
                    "mode": "apply", "db": self.DB, "sql_path": None,
                    "exists": False, "interface_ok": True}
        manifest_file = self._write_stale_manifest(
            out_dir, "stale_gap_008", steps=self._hard_kill_steps(),
            rollback_plan=[gap_item])
        original_text = manifest_file.read_text(encoding="utf-8")

        rollback_calls = []
        report = eb.run_chain(
            self.book_path, self.DB, apply=True, out_dir=out_dir,
            query_rows=_fake_rows(1), runner=self._unreachable_iface,
            sql_runner=self._recording_sql(rollback_calls),
            recover_stale=True)

        self.assertFalse(report["ok"])
        recover = report["stale_manifest"]["recover_stale"]
        self.assertIs(recover["executed"], False)
        self.assertIn("本次不自动恢复", recover["declined_reason"])
        self.assertTrue(recover["declined_gaps"])
        # gap 逐条进 stopped（errors 同源），日志与报告都能看见
        self.assertIn("写了库却没有 rollback.sql 路径", report["stopped"])
        self.assertIn("写了库却没有 rollback.sql 路径", recover["declined_gaps"][0])
        self.assertEqual(rollback_calls, [])
        self.assertEqual(manifest_file.read_text(encoding="utf-8"), original_text)

    # ---- 9.（安全门）旧 manifest 目标库与本次 --db 不一致 → 拒绝 ----

    def test_09_db_mismatch_declines_recovery(self):
        out_dir = Path(tempfile.mkdtemp())
        self._write_rollback_sql(out_dir)
        manifest_file = self._write_stale_manifest(
            out_dir, "stale_db_009", steps=self._hard_kill_steps(),
            rollback_plan=[self._plan_item(out_dir)])
        original_text = manifest_file.read_text(encoding="utf-8")

        rollback_calls = []
        report = eb.run_chain(
            self.book_path, "MUPLocalDb_y_verify", apply=True, out_dir=out_dir,
            query_rows=_fake_rows(1), runner=self._unreachable_iface,
            sql_runner=self._recording_sql(rollback_calls),
            recover_stale=True)

        self.assertFalse(report["ok"])
        recover = report["stale_manifest"]["recover_stale"]
        self.assertIs(recover["executed"], False)
        self.assertIn("不一致", recover["declined_reason"])
        self.assertIn("不在自动回滚范围", recover["declined_reason"])
        self.assertEqual(rollback_calls, [])
        self.assertEqual(manifest_file.read_text(encoding="utf-8"), original_text)

    # ---- 10. CLI 接线：--recover-stale 传进 run_chain ----

    def test_10_cli_wiring_passes_flag_to_run_chain(self):
        fake_report = {"ok": True, "mode": "apply", "status": "completed",
                       "run_id": "wiring", "errors": [], "warnings": [],
                       "steps": [], "stopped": None, "rollback_plan": [],
                       "rollback_gaps": [], "file_journals": [],
                       "in_flight": None, "interrupted": False}
        with patch.object(eb, "run_chain", return_value=fake_report) as mock_chain, \
                redirect_stdout(StringIO()):
            rc = eb.main(["--excel", str(self.book_path), "--db", self.DB,
                          "--apply", "--out-dir", str(Path(tempfile.mkdtemp())),
                          "--recover-stale", "--json"])
        self.assertEqual(rc, eb.EXIT_OK)
        self.assertIs(mock_chain.call_args.kwargs.get("recover_stale"), True)

        with patch.object(eb, "run_chain", return_value=fake_report) as mock_chain2, \
                redirect_stdout(StringIO()):
            eb.main(["--excel", str(self.book_path), "--db", self.DB,
                     "--apply", "--out-dir", str(Path(tempfile.mkdtemp())), "--json"])
        self.assertIs(mock_chain2.call_args.kwargs.get("recover_stale"), False)


if __name__ == "__main__":
    unittest.main()
