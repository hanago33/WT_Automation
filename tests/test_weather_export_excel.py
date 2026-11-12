# encoding: utf-8
"""Task D3: weather 独立湍流高度 + export 发电量口径接入 Excel 契约测试。

覆盖交付标准：
  1. weather:
     - WEATHER_COLUMNS 注册 ti-height / tisd-height（float, 选填）；
     - 空不传：build_argv 在列为空/None时不添加 --ti-height / --tisd-height；
     - 非空转发：build_argv 转换为 --ti-height / --tisd-height（格式化数值）；
     - 写者契约：高度校验归写者所有（不在编排器复刻）。
  2. export:
     - EXPORT_COLUMNS 注册 production-kind（enum, 规范词汇对齐 sorted(PRODUCTION_KINDS)）；
     - 空默认：留空时进入 job 为 with_wake（写者默认口径）；
     - 合法值：进入 job 并传给 runner（注入 fake runner 断言形参）；
     - 校验：解析期 enum（_coerce）与 _export_job_from_row 兜底双重拦截（EXIT_INPUT）；
     - dry-run 参数校验：_dry_run_export_check 对非法 production_kind 报错拦截；
     - _default_export_runner 透传 production_kind 给 export_case；
     - 真实产物验证（须显式设 MUP_VERIFY_WRP）：核验 without_wake_and_curtailment 的 manifest 与报表文本口径。
"""
import json
import os
import re
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import mup_excel_build as eb
import mup_matrix_expander as expander
import mup_offline_export as moe
import mup_weather_import as mwi

# 机器无关的案例令牌：只作 Vault 身份链字符串，不指向本机任何真实 Case/GUID。
GUID = "00000000-0000-4000-8000-0000000000d3"
# 真实 Vault 回归必须显式给路径（避免把本机用户工作区/真实 Case 身份写进仓库）。
VERIFY_WRP_ENV = "MUP_VERIFY_WRP"


class TestWeatherColumnsAndArgv(unittest.TestCase):
    """weather 板块 ti-height / tisd-height 列注册与 build_argv 转发测试。"""

    def test_weather_columns_registered(self):
        self.assertIn("ti-height", eb.WEATHER_COLUMNS)
        self.assertIn("tisd-height", eb.WEATHER_COLUMNS)
        ti_col = eb.WEATHER_COLUMNS["ti-height"]
        tisd_col = eb.WEATHER_COLUMNS["tisd-height"]
        self.assertEqual(ti_col["type"], "float")
        self.assertFalse(ti_col["required"])
        self.assertEqual(tisd_col["type"], "float")
        self.assertFalse(tisd_col["required"])

    def test_build_argv_omits_ti_heights_when_empty(self):
        rows = [{
            "name": "Mast1",
            "height": 100.0,
            "lat": 30.0,
            "lon": 120.0,
            "ti-height": None,
            "tisd-height": None,
        }]
        calls = eb.build_argv("weather", rows, db="test_db", apply=False,
                              default_site=None, base_dirs=[], vault_root=None,
                              mup_dir=None)
        self.assertEqual(len(calls), 1)
        argv = calls[0]
        self.assertNotIn("--ti-height", argv)
        self.assertNotIn("--tisd-height", argv)

    def test_build_argv_forwards_ti_heights_when_non_empty(self):
        rows = [{
            "name": "Mast1",
            "height": 100.0,
            "lat": 30.0,
            "lon": 120.0,
            "ti-height": 120.0,
            "tisd-height": 80.5,
        }]
        calls = eb.build_argv("weather", rows, db="test_db", apply=False,
                              default_site=None, base_dirs=[], vault_root=None,
                              mup_dir=None)
        self.assertEqual(len(calls), 1)
        argv = calls[0]
        self.assertIn("--ti-height", argv)
        idx_ti = argv.index("--ti-height")
        self.assertEqual(argv[idx_ti + 1], "120")
        self.assertIn("--tisd-height", argv)
        idx_tisd = argv.index("--tisd-height")
        self.assertEqual(argv[idx_tisd + 1], "80.5")

    def test_build_argv_forwards_single_ti_height(self):
        rows = [{
            "name": "Mast1",
            "height": 100.0,
            "lat": 30.0,
            "lon": 120.0,
            "ti-height": 100.0,
        }]
        calls = eb.build_argv("weather", rows, db="test_db", apply=False,
                              default_site=None, base_dirs=[], vault_root=None,
                              mup_dir=None)
        argv = calls[0]
        self.assertIn("--ti-height", argv)
        self.assertEqual(argv[argv.index("--ti-height") + 1], "100")
        self.assertNotIn("--tisd-height", argv)

    def test_weather_writer_owner_validates_ti_height_against_heights(self):
        """证明高度校验 owner 是写者：--ti-height / --tisd-height 必须是 --height 之一。"""
        parser = mwi._build_parser()
        args = parser.parse_args([
            "--name", "M1", "--height", "100", "--lat", "30", "--lon", "120",
            "--ti-height", "120", "--tisd-height", "80", "--source-db", "src_db",
            "--db", "MUPLocalDb_test_verify"
        ])
        self.assertEqual(args.ti_height, 120.0)
        self.assertEqual(args.tisd_height, 80.0)

        # 写者校验逻辑：当 ti-height 不在 heights 之一时，写者 fail-closed 拦截
        with tempfile.TemporaryDirectory() as tmp:
            ti_file = Path(tmp) / "ti.txt"
            ti_file.write_text("dummy")
            spec = mwi.MastSpec(name="M1", latitude=30.0, longitude=120.0,
                                elevation=50.0, height=100.0, extra_heights=[50.0])
            res = mwi.run(spec, mwi.SourceFiles(ti=ti_file), "MUPLocalDb_test_verify", apply=False,
                          out_dir=Path(tmp) / "out", ti_height=120.0)
            self.assertFalse(res.ok)
            self.assertEqual(res.code, mwi.ImportCode.INPUT)
            self.assertIn("--ti-height/--tisd-height 必须是 --height 之一", res.message)


    def test_weather_columns_registered_for_multi_height(self):
        self.assertEqual(eb.WEATHER_COLUMNS["extra-heights"]["type"], "heights")
        self.assertEqual(eb.WEATHER_COLUMNS["mast-txt"]["type"], "path")
        self.assertEqual(eb.WEATHER_COLUMNS["config-xml"]["type"], "path")
        self.assertEqual(eb.WEATHER_COLUMNS["missing"]["choices"], ("fail", "skip-record"))

    def test_coerce_heights_parses_mixed_separators(self):
        spec = eb.WEATHER_COLUMNS["extra-heights"]
        got = eb._coerce("extra-heights", spec, "100; 120，80", "weather 第 2 行")
        self.assertEqual(got, [100.0, 120.0, 80.0])

    def test_coerce_heights_rejects_non_numeric(self):
        spec = eb.WEATHER_COLUMNS["extra-heights"]
        with self.assertRaises(eb.BuildError) as ctx:
            eb._coerce("extra-heights", spec, "100;abc", "weather 第 2 行")
        self.assertIn("非数值高度", str(ctx.exception))

    def test_build_argv_forwards_all_heights_and_mast_txt(self):
        with tempfile.TemporaryDirectory() as tmp:
            mast = Path(tmp) / "mast.txt"
            mast.write_text("x", encoding="utf-8")
            cfg = Path(tmp) / "cfg.xml"
            cfg.write_text("<x/>", encoding="utf-8")
            rows = [{
                "name": "Mast1", "height": 180.0, "extra-heights": [200.0, 80.5],
                "lat": 46.3, "lon": 129.7, "mast-txt": str(mast),
                "config-xml": str(cfg), "missing": "skip-record",
                "encoding": "gb18030", "date-format": "%Y/%m/%d %H:%M",
            }]
            calls = eb.build_argv("weather", rows, db="test_db", apply=False,
                                  default_site=None, base_dirs=[Path(tmp)],
                                  vault_root=None, mup_dir=None)
        argv = calls[0]
        heights = [argv[i + 1] for i, value in enumerate(argv) if value == "--height"]
        self.assertEqual(heights, ["180", "200", "80.5"])
        self.assertIn("--mast-txt", argv)
        self.assertIn("--config-xml", argv)
        self.assertEqual(argv[argv.index("--missing") + 1], "skip-record")
        self.assertEqual(argv[argv.index("--encoding") + 1], "gb18030")
        self.assertEqual(argv[argv.index("--date-format") + 1], "%Y/%m/%d %H:%M")
        self.assertNotIn("--tim", argv)

    def _weather_validation_errors(self, tmp: Path, **values) -> list[str]:
        row = {"_row": 2, "_errors": [], "name": "M1", "height": 180.0,
               "lat": 30.0, "lon": 120.0}
        row.update(values)
        errors, _ = eb.validate_tables({"weather": [row]}, [tmp])
        return errors

    def test_validate_accepts_mast_txt_as_source(self):
        with tempfile.TemporaryDirectory() as tmp:
            mast = Path(tmp) / "mast.txt"
            mast.write_text("x", encoding="utf-8")
            errors = self._weather_validation_errors(Path(tmp), **{"mast-txt": str(mast)})
        self.assertFalse([item for item in errors if "至少提供" in item])

    def test_validate_rejects_mast_txt_with_tim(self):
        with tempfile.TemporaryDirectory() as tmp:
            mast = Path(tmp) / "mast.txt"
            tim = Path(tmp) / "m.tim"
            mast.write_text("x", encoding="utf-8")
            tim.write_text("x", encoding="utf-8")
            errors = self._weather_validation_errors(
                Path(tmp), **{"mast-txt": str(mast), "tim": str(tim)})
        self.assertTrue(any("只能有一个时序来源" in item for item in errors))

    def test_validate_rejects_extra_heights_with_internal_tim(self):
        with tempfile.TemporaryDirectory() as tmp:
            tim = Path(tmp) / "m.tim"
            tim.write_text("x", encoding="utf-8")
            errors = self._weather_validation_errors(
                Path(tmp), tim=str(tim), **{"extra-heights": [200.0]})
        self.assertTrue(any("多高度时序必须用 mast-txt" in item for item in errors))

    def test_validate_rejects_conversion_options_without_mast_txt(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "cfg.xml"
            cfg.write_text("<x/>", encoding="utf-8")
            errors = self._weather_validation_errors(
                Path(tmp), **{"config-xml": str(cfg), "missing": "fail",
                              "encoding": "utf-8"})
        self.assertTrue(any("只在 mast-txt 行有效" in item for item in errors))


class TestExportResultProductionKind(unittest.TestCase):
    """export_result 板块 production-kind 列注册、校验与 runner 透传测试。"""

    def test_export_columns_registered(self):
        self.assertIn("production-kind", eb.EXPORT_COLUMNS)
        col = eb.EXPORT_COLUMNS["production-kind"]
        self.assertEqual(col["type"], "enum")
        self.assertFalse(col["required"])
        expected_choices = tuple(sorted(expander.PRODUCTION_KINDS))
        self.assertEqual(col["choices"], expected_choices)

    def test_export_job_defaults_to_with_wake_when_empty(self):
        base_dirs = [Path(tempfile.mkdtemp()), Path(tempfile.mkdtemp())]
        row = {
            "case": GUID,
            "synthesis": 2,
            "output-dir": str(Path(tempfile.mkdtemp()) / "out"),
            "name": "DEMO",
            "_row": 2,
        }
        job, err = eb._export_job_from_row(row, None, base_dirs)
        self.assertIsNone(err)
        self.assertEqual(job["production_kind"], "with_wake")

    def test_export_job_carries_valid_production_kinds(self):
        base_dirs = [Path(tempfile.mkdtemp()), Path(tempfile.mkdtemp())]
        for kind in expander.PRODUCTION_KINDS:
            row = {
                "case": GUID,
                "synthesis": 2,
                "output-dir": str(Path(tempfile.mkdtemp()) / "out"),
                "name": "DEMO",
                "production-kind": kind,
                "_row": 2,
            }
            job, err = eb._export_job_from_row(row, None, base_dirs)
            self.assertIsNone(err)
            self.assertEqual(job["production_kind"], kind)

    def test_export_job_rejects_illegal_production_kind(self):
        base_dirs = [Path(tempfile.mkdtemp()), Path(tempfile.mkdtemp())]
        # 协调者裁定 C：写者无 'without_wake' 别名，必须用规范词汇 'without_wake_and_curtailment'
        for bad_kind in ("without_wake", "invalid_mode", "with_noise"):
            row = {
                "case": GUID,
                "synthesis": 2,
                "output-dir": str(Path(tempfile.mkdtemp()) / "out"),
                "name": "DEMO",
                "production-kind": bad_kind,
                "_row": 2,
            }
            job, err = eb._export_job_from_row(row, None, base_dirs)
            self.assertEqual(job, {})
            self.assertIn("production-kind", err)
            self.assertIn("不在允许集合", err)

    def test_coerce_rejects_illegal_production_kind(self):
        """解析期是第一道门：enum 列的 choices 在 _coerce 就 fail-closed。"""
        spec = eb.EXPORT_COLUMNS["production-kind"]
        with self.assertRaises(eb.BuildError) as ctx:
            eb._coerce("production-kind", spec, "invalid_kind", "export-result 第 2 行")
        self.assertIn("不在允许集合", str(ctx.exception))

    def test_runner_receives_production_kind_via_step(self):
        """注入 fake runner，断言 runner 接收到的形参含生效的 production_kind。"""
        step = {
            "sheet": "export-result",
            "section": "export_result",
            "rows": 1,
            "status": "pending",
            "calls": [],
            "probes": {},
        }
        out_dir = str(Path(tempfile.mkdtemp()) / "out")
        row = {
            "case": GUID,
            "synthesis": 2,
            "output-dir": out_dir,
            "name": "DEMO",
            "production-kind": "without_wake_and_curtailment",
            "_row": 2,
        }
        called_jobs: list[dict] = []

        def _fake_runner(job: dict) -> dict:
            called_jobs.append(dict(job))
            return {"ok": True, "exit_code": 0, "message": "done"}

        def _fake_resolver(token, vault_root):
            return token, "resolved"

        eb._run_export_result_step(
            step, [row], db="MUPLocalDb_x_verify", apply=False, default_site=None,
            base_dirs=[Path(tempfile.mkdtemp())], vault_root=None,
            reader=lambda db, sql: [], output_probe="export_result_outputs",
            call_index=0, export_runner=_fake_runner, case_resolver=_fake_resolver,
        )
        self.assertEqual(len(called_jobs), 1)
        self.assertEqual(called_jobs[0]["production_kind"], "without_wake_and_curtailment")
        self.assertEqual(step["calls"][0]["job"]["production_kind"], "without_wake_and_curtailment")

    def test_dry_run_check_validates_production_kind(self):
        bad_job = {
            "case": GUID,
            "synthesis": 2,
            "output_dir": str(Path(tempfile.mkdtemp()) / "out"),
            "name": "DEMO",
            "production_kind": "not_a_valid_kind",
        }
        res = eb._dry_run_export_check(bad_job)
        self.assertFalse(res["ok"])
        self.assertEqual(res["exit_code"], 2)
        self.assertIn("production_kind='not_a_valid_kind' 非法", res["message"])

    def test_default_export_runner_passes_production_kind_to_export_case(self):
        """mock export_case 验证 _default_export_runner 真实调用签名。"""
        fake_result = mock.Mock()
        fake_result.files = {"manifest": "demo_manifest.json"}
        fake_result.warnings = []

        with mock.patch("mup_offline_export.export_case", return_value=fake_result) as mock_export:
            job = {
                "case": GUID,
                "synthesis": 2,
                "name": "DEMO",
                "output_dir": str(Path(tempfile.mkdtemp()) / "out"),
                "context_path": None,
                "production_kind": "without_wake_and_curtailment",
                "overwrite": False,
                "vault_root": None,
                "dry_run": False,
            }
            res = eb._default_export_runner(job)
            self.assertTrue(res["ok"])
            mock_export.assert_called_once()
            self.assertEqual(mock_export.call_args.kwargs.get("production_kind"),
                             "without_wake_and_curtailment")


class TestRealVaultExportVerification(unittest.TestCase):
    """实测边界：利用本机已有的 Vault DEMO .wrp 实跑 without_wake_and_curtailment 导出。"""

    def test_real_wrp_export_without_wake_and_curtailment(self):
        raw = os.environ.get(VERIFY_WRP_ENV)
        if not raw:
            self.skipTest(f"未设置 {VERIFY_WRP_ENV}（指向本机真实 _synthesis_<n>.wrp）")
        wrp = Path(raw)
        if not wrp.is_file():
            self.skipTest(f"{VERIFY_WRP_ENV} 指向的文件不存在: {wrp}")
        match = re.search(r"_synthesis_(\d+)\.wrp$", wrp.name)
        if not match:
            self.skipTest(f"{VERIFY_WRP_ENV} 文件名不含 _synthesis_<n>.wrp: {wrp.name}")

        with tempfile.TemporaryDirectory() as td:
            res = moe.export_case(
                td, wrp_path=wrp, synthesis=int(match.group(1)), name="D3_VERIFY",
                production_kind="without_wake_and_curtailment", overwrite=True,
            )
            self.assertIn("manifest", res.files)
            self.assertIn("production", res.files)

            # 1. 验证 manifest 中的 production_kind
            manifest_path = Path(res.files["manifest"])
            man = json.loads(manifest_path.read_text(encoding="utf-8"))
            self.assertEqual(man.get("production_kind"), "without_wake_and_curtailment")

            # 2. 验证 Production txt 报表中的口径说明
            prod_path = Path(res.files["production"])
            prod_text = prod_path.read_text(encoding="utf-8-sig")
            self.assertIn(
                "Annual energy production without wake effect and curtailment (MWh/year) =",
                prod_text,
            )


if __name__ == "__main__":
    unittest.main()
