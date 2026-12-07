# encoding: utf-8
"""verify_fullchain_e2e 单元测试（纯逻辑单测，不连数据库、不触 MUP GUI）。"""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import mup_excel_build as meb
from tools.verify_form_fill_datalayer import diff_fingerprint, guard
from tools.verify_fullchain_e2e import (
    CALC_RESULT_TABLES,
    DEFAULT_EXCEL,
    DEFAULT_PARK_GEOJSON,
    generate_gui_spotcheck_md,
    manual_gate_summary_lines,
    run_e2e_verification,
)


class TestVerifyFullchainE2ELogic(unittest.TestCase):
    def test_guard_whitelist_and_prod_rejection(self):
        """测试前置守卫：生产库硬拒，非白名单后缀硬拒，白名单后缀允许。"""
        self.assertTrue(bool(guard("MUPLocalDb")))
        self.assertTrue(bool(guard("muplocaldb")))
        self.assertTrue(bool(guard("MUPLocalDb_production")))
        self.assertTrue(bool(guard("RandomDatabase")))

        self.assertEqual(guard("MUPLocalDb_e2e_zcode_verify"), "")
        self.assertEqual(guard("MUPLocalDb_test"), "")
        self.assertEqual(guard("MUPLocalDb_sandbox"), "")

    def test_baseline_diff_logic(self):
        """测试基线指纹对比逻辑：完全等值 vs 行数变动 vs 校验和变动 vs 增删表。"""
        base_fp = {
            "Sites": ("10", "123456"),
            "CFD": ("5", "999999"),
            "WRAAnalysis": ("2", "888888"),
        }
        # 完全等值
        identical_fp = {
            "Sites": ("10", "123456"),
            "CFD": ("5", "999999"),
            "WRAAnalysis": ("2", "888888"),
        }
        self.assertEqual(diff_fingerprint(base_fp, identical_fp), [])

        # 行数变动
        row_diff_fp = {
            "Sites": ("11", "123456"),
            "CFD": ("5", "999999"),
            "WRAAnalysis": ("2", "888888"),
        }
        self.assertEqual(diff_fingerprint(base_fp, row_diff_fp), ["Sites"])

        # 校验和变动
        chk_diff_fp = {
            "Sites": ("10", "123456"),
            "CFD": ("5", "111111"),
            "WRAAnalysis": ("2", "888888"),
        }
        self.assertEqual(diff_fingerprint(base_fp, chk_diff_fp), ["CFD"])

        # 新增表
        add_tbl_fp = {
            "Sites": ("10", "123456"),
            "CFD": ("5", "999999"),
            "WRAAnalysis": ("2", "888888"),
            "ExtraTable": ("1", "0"),
        }
        self.assertEqual(diff_fingerprint(base_fp, add_tbl_fp), ["ExtraTable"])

    def test_gui_spotcheck_md_generation(self):
        """测试 GUI 抽查清单静态生成：含 11 板块且明确声明未执行 GUI。"""
        with tempfile.TemporaryDirectory() as td:
            md_path = Path(td) / "gui_spotcheck.md"
            generate_gui_spotcheck_md(
                md_path,
                {
                    "db": "MUPLocalDb_test_verify",
                    "project_name": "PROJ_TEST",
                    "site_name": "SITE_TEST",
                    "case_name": "CASE_TEST",
                    "synthesis_name": "SYNTH_TEST",
                    "park_name": "PARK_TEST",
                },
            )
            self.assertTrue(md_path.is_file())
            content = md_path.read_text(encoding="utf-8")

            # 必须包含未执行声明
            self.assertIn("GUI 抽查未由本脚本执行", content)
            self.assertIn("脚本不启动 MUP", content)

            # 必须覆盖 11 个板块
            sections = [
                "工程 (Project)",
                "站点 (Site)",
                "地形 (Terrain)",
                "气象 (Weather)",
                "机型 (Turbine)",
                "元素 (Element)",
                "绘图 (Mapping)",
                "CFD 计算 (CFD)",
                "综合 (Synthesis)",
                "限功率 (Curtailment)",
                "大风场尾流 (Large Park)",
            ]
            for sec in sections:
                self.assertIn(sec, content)

    def test_e2e_workbook_fixture_parse_and_order(self):
        """测试夹具工作簿能被 mup_excel_build 解析出 12 个 sheet 且顺序与依赖正确。"""
        self.assertTrue(DEFAULT_EXCEL.is_file(), f"Excel 夹具文件缺失: {DEFAULT_EXCEL}")
        self.assertTrue(DEFAULT_PARK_GEOJSON.is_file(), f"GeoJSON 夹具文件缺失: {DEFAULT_PARK_GEOJSON}")

        tables, warnings, base_dirs = meb.parse_workbook(DEFAULT_EXCEL)
        self.assertEqual(warnings, [])

        # 解析出的非空 sheet 恰好为 12 个
        non_empty_sheets = [s for s in meb.SHEET_ORDER if tables.get(s)]
        expected_12_sheets = [
            "project",
            "site",
            "terrain",
            "roughness",
            "weather",
            "turbine",
            "element",
            "mapping",
            "cfd",
            "synthesis",
            "curtailment",
            "large-park",
        ]
        self.assertEqual(non_empty_sheets, expected_12_sheets)

        # 依赖顺序验证：project 在 site 之前，site 在下游之前，synthesis 在 curtailment/large-park 之前
        order_indices = {name: expected_12_sheets.index(name) for name in expected_12_sheets}
        self.assertLess(order_indices["project"], order_indices["site"])
        self.assertLess(order_indices["site"], order_indices["terrain"])
        self.assertLess(order_indices["site"], order_indices["element"])
        self.assertLess(order_indices["element"], order_indices["mapping"])
        self.assertLess(order_indices["element"], order_indices["cfd"])
        self.assertLess(order_indices["cfd"], order_indices["synthesis"])
        self.assertLess(order_indices["synthesis"], order_indices["curtailment"])
        self.assertLess(order_indices["synthesis"], order_indices["large-park"])

        # 静态校验零报错
        errors, v_warnings = meb.validate_tables(tables, base_dirs=base_dirs)
        self.assertEqual(errors, [])
        # 2026-11-19（顺序依赖波 T4）：综合步新增一条**预期内**的静态告警——Excel 链
        # 只建对象、不发送计算，所以本步需要的「9 族齐套 CFD 结果」只能来自库内已算完
        # 的 CFD；夹具的 synthesis 行没豁免 ⇒ 这条告警必须在（豁免行是另一条文案）。
        self.assertEqual(len(v_warnings), 1, v_warnings)
        self.assertIn("9 族齐套 CFD 结果", v_warnings[0])
        self.assertIn("exit 7", v_warnings[0])

    def test_element_pcm_argv_forwarding(self):
        """测试 element sheet 的 PCM 与地面高程参数转发及校验拦截。"""
        # 1. 正常声明 pcm 与 ground-elevation
        rows_ok = [
            {"_row": 2, "kind": "mast", "label": "M1", "x": 100.0, "y": 200.0, "z": 80.0,
             "site": "SITE1", "pcm": True, "ground-elevation": 50.0},
            {"_row": 3, "kind": "turbine", "label": "T01", "x": 150.0, "y": 250.0, "z": 100.0,
             "site": "SITE1", "pcm": True, "ground-elevation": 52.5},
        ]
        argv_sets = meb.build_argv("element", rows_ok, "DB_verify", True, "SITE1", [Path(".")], None, None, None)
        self.assertEqual(len(argv_sets), 1)
        argv = argv_sets[0]
        self.assertIn("--pcm", argv)
        self.assertIn("M1=50", argv)
        self.assertIn("T01=52.5", argv)

        # 2. 缺失 ground-elevation 必须拦截
        rows_no_ge = [
            {"_row": 2, "kind": "mast", "label": "M1", "x": 100.0, "y": 200.0, "z": 80.0,
             "site": "SITE1", "pcm": True, "ground-elevation": None},
        ]
        tables_err = {"element": rows_no_ge}
        errs, _ = meb.validate_tables(tables_err, [Path(".")])
        self.assertTrue(any("必须填写 ground-elevation" in e for e in errs))
        with self.assertRaises(meb.BuildError):
            meb.build_argv("element", rows_no_ge, "DB_verify", True, "SITE1", [Path(".")], None, None, None)

        # 3. result 点不支持 pcm=true
        rows_result_pcm = [
            {"_row": 2, "kind": "result", "label": "R1", "x": 100.0, "y": 200.0, "z": 80.0,
             "site": "SITE1", "pcm": True, "ground-elevation": 50.0, "allow-unverified-result-point": True},
        ]
        errs_res, _ = meb.validate_tables({"element": rows_result_pcm}, [Path(".")])
        self.assertTrue(any("不支持 pcm=true" in e for e in errs_res))

    def test_preflight_seed_pcm_positive_and_negative(self):
        """测试预检分支：新站 seed + PCM 放行（降级为提示）；未声明 PCM 或非 seed 保持 blocking。"""
        blocking_input = [{
            "section": "comprehensive",
            "probe": "synthesis_seed_rows",
            "kind": "missing",
            "message": "同 Case 既有综合卡在库中查不到",
        }]

        # 正向：新站 + seed=true + element 均声明 pcm 与 ground-elevation -> 降级为提示
        tables_pos = {
            "site": [{"_row": 2, "name": "NEW_SITE"}],
            "element": [
                {"_row": 2, "kind": "mast", "label": "M1", "site": "NEW_SITE", "pcm": True, "ground-elevation": 50.0},
                {"_row": 3, "kind": "turbine", "label": "T1", "site": "NEW_SITE", "pcm": True, "ground-elevation": 50.0},
            ],
            "synthesis": [{"_row": 2, "site": "NEW_SITE", "seed": True}],
        }
        b_pos, a_pos = meb._downgrade_seed_pcm_blocking(tables_pos, blocking_input, [], "NEW_SITE")
        self.assertEqual(b_pos, [], "正向应成功撤销 blocking")
        self.assertEqual(len(a_pos), 1)
        self.assertIn("零综合 seed 将走 PCM 键源", a_pos[0]["message"])

        # 负向 1：非 seed（clone-from 综合）-> 保持 blocking
        tables_neg1 = {
            "site": [{"_row": 2, "name": "NEW_SITE"}],
            "element": [
                {"_row": 2, "kind": "mast", "label": "M1", "site": "NEW_SITE", "pcm": True, "ground-elevation": 50.0},
            ],
            "synthesis": [{"_row": 2, "site": "NEW_SITE", "seed": False, "clone-from": "综合5"}],
        }
        b_neg1, _ = meb._downgrade_seed_pcm_blocking(tables_neg1, blocking_input, [], "NEW_SITE")
        self.assertEqual(len(b_neg1), 1, "非 seed 模式必须保持 blocking")

        # 负向 2：element 缺 pcm=true -> 保持 blocking
        tables_neg2 = {
            "site": [{"_row": 2, "name": "NEW_SITE"}],
            "element": [
                {"_row": 2, "kind": "mast", "label": "M1", "site": "NEW_SITE", "pcm": False, "ground-elevation": 50.0},
            ],
            "synthesis": [{"_row": 2, "site": "NEW_SITE", "seed": True}],
        }
        b_neg2, _ = meb._downgrade_seed_pcm_blocking(tables_neg2, blocking_input, [], "NEW_SITE")
        self.assertEqual(len(b_neg2), 1, "element 缺 PCM 必须保持 blocking")
        # 保持 blocking 时必须说清缺什么：元素名 + pcm 未开，不能只留探针原话。
        self.assertIn("零综合首种子无法从零建卡", b_neg2[0]["message"])
        self.assertIn("M1", b_neg2[0]["message"])
        self.assertIn("pcm 未开", b_neg2[0]["message"])

        # 负向 3：element 有 pcm 但缺 ground-elevation -> 保持 blocking
        tables_neg3 = {
            "site": [{"_row": 2, "name": "NEW_SITE"}],
            "element": [
                {"_row": 2, "kind": "mast", "label": "M1", "site": "NEW_SITE", "pcm": True, "ground-elevation": None},
            ],
            "synthesis": [{"_row": 2, "site": "NEW_SITE", "seed": True}],
        }
        b_neg3, _ = meb._downgrade_seed_pcm_blocking(tables_neg3, blocking_input, [], "NEW_SITE")
        self.assertEqual(len(b_neg3), 1, "element 缺地面高程必须保持 blocking")
        self.assertIn("缺地面高程", b_neg3[0]["message"])
        self.assertIn("M1", b_neg3[0]["message"])

        # 负向 3b：标准版式有 -m1 与 -Mapping 两个 seed 行，同一站点的缺口清单
        # 只能出现一次（否则阻断文案整段重复，用户更难读）。
        tables_neg3_two = dict(tables_neg3)
        tables_neg3_two["synthesis"] = [
            {"_row": 2, "site": "NEW_SITE", "seed": True},
            {"_row": 5, "site": "NEW_SITE", "seed": True},
        ]
        b_two, _ = meb._downgrade_seed_pcm_blocking(
            tables_neg3_two, blocking_input, [], "NEW_SITE")
        self.assertEqual(len(b_two), 1)
        self.assertEqual(b_two[0]["message"].count("站点「NEW_SITE」"), 1,
                         b_two[0]["message"])

        # 负向 4：地形只有资料库条目（geodata）-> 必须点明生成器离线读不到像元，
        # 否则操作员会被一直引去改 CFT 高程，却始终采不到。
        tables_neg4 = dict(tables_neg3)
        tables_neg4["terrain"] = [{"_row": 2, "geodata": "地形分幅A"}]
        b_neg4, _ = meb._downgrade_seed_pcm_blocking(tables_neg4, blocking_input, [], "NEW_SITE")
        self.assertEqual(len(b_neg4), 1)
        self.assertIn("资料库条目", b_neg4[0]["message"])
        self.assertIn("只读取回", b_neg4[0]["message"])
        self.assertIn("本地 DEM", b_neg4[0]["message"])

        # 负向 5：完全没有地形行 -> 说明没有采样来源。
        tables_neg5 = dict(tables_neg3)
        tables_neg5["terrain"] = []
        b_neg5, _ = meb._downgrade_seed_pcm_blocking(tables_neg5, blocking_input, [], "NEW_SITE")
        self.assertIn("没有地形行", b_neg5[0]["message"])

    @patch("tools.verify_fullchain_e2e.build_copy_db")
    @patch("tools.verify_fullchain_e2e.fingerprint")
    @patch("tools.verify_fullchain_e2e.run_apply")
    @patch("tools.verify_fullchain_e2e.run_cascade_rollback")
    @patch("tools.verify_fullchain_e2e.count")
    @patch("mup_weather_import._query_rows")
    def test_run_e2e_verification_mock_success(
        self, mock_query, mock_count, mock_rollback, mock_apply, mock_fp, mock_build
    ):
        """测试完整回归逻辑流程（通过 Mock 模拟 apply 成功与各断言分支）。"""
        mock_build.return_value = (True, "mock_built")
        baseline = {tbl: ("0", "0") for tbl in CALC_RESULT_TABLES}
        baseline["Sites"] = ("1", "100")
        mock_fp.return_value = baseline  # before, after_rollback

        with tempfile.TemporaryDirectory() as td:
            out_dir = Path(td) / "out"
            out_dir.mkdir(parents=True, exist_ok=True)
            manifest_file = out_dir / "excel_build_manifest.json"
            manifest_file.write_text(json.dumps({"ok": True}), encoding="utf-8")

            # 创建模拟的大风场文件
            mock_vault = Path(td) / "vault"
            mock_lp_file = mock_vault / "DATAFILES" / "LARGEPARK" / "lp_123_largePark.json"
            mock_lp_file.parent.mkdir(parents=True, exist_ok=True)
            mock_lp_file.write_bytes(DEFAULT_PARK_GEOJSON.read_bytes())

            mock_apply.return_value = (True, {"ok": True}, "apply ok")

            # 回滚时模拟删除文件
            def fake_rollback(manifest, db):
                if mock_lp_file.exists():
                    mock_lp_file.unlink()
                return True, {"ok": True}, "rollback ok"

            mock_rollback.side_effect = fake_rollback

            # mock count 结果
            def fake_count(db, sql):
                if any(tbl in sql for tbl in CALC_RESULT_TABLES):
                    return 0
                if "PersistentComputationModel" in sql:
                    return 0
                return 1

            mock_count.side_effect = fake_count

            # mock _query_rows 针对不同表的分支
            def fake_query(db, sql):
                if "dbo.Sites" in sql:
                    return [["site-uuid-1"]]
                if "dbo.Cases" in sql:
                    return [["case-uuid-1"]]
                if "dbo.Configurations" in sql:
                    return [["config-uuid-1"]]
                if "dbo.EnvironmentData" in sql:
                    return [["env-uuid-1"]]
                if "dbo.Climatologies" in sql:
                    return [["clim-uuid-1"]]
                if "dbo.WTType" in sql:
                    return [["wt-uuid-1", "WT6250D220"]]
                if "dbo.Elements" in sql and "Discriminator" in sql:
                    return [
                        ["M1", "MTDElementMast"],
                        ["T01", "MTDElementWindTurbine"],
                        ["T02", "MTDElementWindTurbine"],
                    ]
                if "dbo.CFD c" in sql:
                    return [["cfd-uuid-1", "10.0"], ["cfd-uuid-2", "190.0"]]
                if "dbo.WRAAnalysis a" in sql:
                    return [["wra-uuid-1", "E2E_SYNTHESIS"]]
                if "dbo.CurtailmentConstraints" in sql:
                    return [["Rule_Shutdown", "0"]]
                if "dbo.WRAAnalysisParameters" in sql:
                    return [["1"]]
                if "dbo.WRAAnalysisLargeParkConfiguration" in sql:
                    return [["lp-uuid-1", "E2E_PARK"]]
                if "dbo.Files" in sql:
                    return [["file-uuid-1", "DATAFILES/LARGEPARK/lp_123_largePark.json"]]
                return []

            mock_query.side_effect = fake_query

            exit_code, report = run_e2e_verification(
                copy_db="MUPLocalDb_e2e_zcode_verify",
                excel_path=DEFAULT_EXCEL,
                mup_vault_root=mock_vault,
                out_dir=out_dir,
                skip_build=False,
                replace_copy=True,
            )

            self.assertEqual(exit_code, 0)
            self.assertTrue(report["ok"])
            self.assertEqual(len(report["checks"]), 32, f"断言总数应为 32 (7流程+25数据断言): {len(report['checks'])}")
            check_names = [c["name"] for c in report["checks"]]
            self.assertTrue(any("4.1 dbo.Projects" in name for name in check_names))
            self.assertTrue(any("4.6b 本 case 全部 mast/turbine 元素 PersistentComputationModel 非空" in name for name in check_names))
            self.assertTrue(any("4.11.3 大风场文件内容与输入 GeoJSON 字节完全一致" in name for name in check_names))
            self.assertTrue(any("6.2 级联回滚后所有表指纹与写前基线完全等值" in name for name in check_names))
            self.assertTrue(any("6.3 大风场工作区文件已被回滚删除" in name for name in check_names))

    @patch("tools.verify_fullchain_e2e.build_copy_db")
    @patch("tools.verify_fullchain_e2e.fingerprint")
    @patch("tools.verify_fullchain_e2e.run_apply")
    @patch("tools.verify_fullchain_e2e.run_cascade_rollback")
    @patch("tools.verify_fullchain_e2e.count")
    @patch("mup_weather_import._query_rows")
    def test_run_e2e_verification_file_not_deleted_fails(
        self, mock_query, mock_count, mock_rollback, mock_apply, mock_fp, mock_build
    ):
        """测试回滚时若物理文件残留未删，必须断言失败并返回 exit_code 1。"""
        mock_build.return_value = (True, "mock_built")
        baseline = {tbl: ("0", "0") for tbl in CALC_RESULT_TABLES}
        mock_fp.return_value = baseline

        with tempfile.TemporaryDirectory() as td:
            out_dir = Path(td) / "out"
            out_dir.mkdir(parents=True, exist_ok=True)
            manifest_file = out_dir / "excel_build_manifest.json"
            manifest_file.write_text(json.dumps({"ok": True}), encoding="utf-8")

            mock_vault = Path(td) / "vault"
            mock_lp_file = mock_vault / "DATAFILES" / "LARGEPARK" / "lp_123_largePark.json"
            mock_lp_file.parent.mkdir(parents=True, exist_ok=True)
            mock_lp_file.write_bytes(DEFAULT_PARK_GEOJSON.read_bytes())

            mock_apply.return_value = (True, {"ok": True}, "apply ok")
            # 回滚时不删除文件（残留）
            mock_rollback.return_value = (True, {"ok": True}, "rollback ok")

            def fake_count(db, sql):
                if any(tbl in sql for tbl in CALC_RESULT_TABLES):
                    return 0
                if "PersistentComputationModel" in sql:
                    return 0
                return 1

            mock_count.side_effect = fake_count

            def fake_query(db, sql):
                if "dbo.Sites" in sql:
                    return [["site-uuid-1"]]
                if "dbo.Cases" in sql:
                    return [["case-uuid-1"]]
                if "dbo.Configurations" in sql:
                    return [["config-uuid-1"]]
                if "dbo.EnvironmentData" in sql:
                    return [["env-uuid-1"]]
                if "dbo.Climatologies" in sql:
                    return [["clim-uuid-1"]]
                if "dbo.WTType" in sql:
                    return [["wt-uuid-1", "WT6250D220"]]
                if "dbo.Elements" in sql and "Discriminator" in sql:
                    return [
                        ["M1", "MTDElementMast"],
                        ["T01", "MTDElementWindTurbine"],
                        ["T02", "MTDElementWindTurbine"],
                    ]
                if "dbo.CFD c" in sql:
                    return [["cfd-uuid-1", "10.0"], ["cfd-uuid-2", "190.0"]]
                if "dbo.WRAAnalysis a" in sql:
                    return [["wra-uuid-1", "E2E_SYNTHESIS"]]
                if "dbo.CurtailmentConstraints" in sql:
                    return [["Rule_Shutdown", "0"]]
                if "dbo.WRAAnalysisParameters" in sql:
                    return [["1"]]
                if "dbo.WRAAnalysisLargeParkConfiguration" in sql:
                    return [["lp-uuid-1", "E2E_PARK"]]
                if "dbo.Files" in sql:
                    return [["file-uuid-1", "DATAFILES/LARGEPARK/lp_123_largePark.json"]]
                return []

            mock_query.side_effect = fake_query

            exit_code, report = run_e2e_verification(
                copy_db="MUPLocalDb_e2e_zcode_verify",
                excel_path=DEFAULT_EXCEL,
                mup_vault_root=mock_vault,
                out_dir=out_dir,
                skip_build=False,
                replace_copy=True,
            )

            self.assertEqual(exit_code, 1)
            self.assertFalse(report["ok"])
            failed_checks = [c for c in report["checks"] if not c["ok"]]
            self.assertTrue(any("6.3 大风场工作区文件已被回滚删除" in c["name"] for c in failed_checks))

    @patch("tools.verify_fullchain_e2e.build_copy_db")
    @patch("tools.verify_fullchain_e2e.fingerprint")
    @patch("tools.verify_fullchain_e2e.run_apply")
    @patch("tools.verify_fullchain_e2e.run_cascade_rollback")
    @patch("tools.verify_fullchain_e2e.count")
    @patch("mup_weather_import._query_rows")
    def test_run_e2e_verification_largepark_files_missing_fails_closed(
        self, mock_query, mock_count, mock_rollback, mock_apply, mock_fp, mock_build
    ):
        """测试 P1-1：大风场 Files 关联缺失时必须 fail-closed，且断言数不缩水（32/32）。"""
        mock_build.return_value = (True, "mock_built")
        baseline = {tbl: ("0", "0") for tbl in CALC_RESULT_TABLES}
        mock_fp.return_value = baseline

        with tempfile.TemporaryDirectory() as td:
            out_dir = Path(td) / "out"
            out_dir.mkdir(parents=True, exist_ok=True)
            manifest_file = out_dir / "excel_build_manifest.json"
            manifest_file.write_text(json.dumps({"ok": True}), encoding="utf-8")

            mock_vault = Path(td) / "vault"
            mock_vault.mkdir(parents=True, exist_ok=True)
            mock_apply.return_value = (True, {"ok": True}, "apply ok")
            mock_rollback.return_value = (True, {"ok": True}, "rollback ok")

            def fake_count(db, sql):
                if any(tbl in sql for tbl in CALC_RESULT_TABLES):
                    return 0
                if "PersistentComputationModel" in sql:
                    return 0
                return 1

            mock_count.side_effect = fake_count

            def fake_query(db, sql):
                if "dbo.Sites" in sql:
                    return [["site-uuid-1"]]
                if "dbo.Cases" in sql:
                    return [["case-uuid-1"]]
                if "dbo.Configurations" in sql:
                    return [["config-uuid-1"]]
                if "dbo.EnvironmentData" in sql:
                    return [["env-uuid-1"]]
                if "dbo.Climatologies" in sql:
                    return [["clim-uuid-1"]]
                if "dbo.WTType" in sql:
                    return [["wt-uuid-1", "WT6250D220"]]
                if "dbo.Elements" in sql and "Discriminator" in sql:
                    return [
                        ["M1", "MTDElementMast"],
                        ["T01", "MTDElementWindTurbine"],
                        ["T02", "MTDElementWindTurbine"],
                    ]
                if "dbo.CFD c" in sql:
                    return [["cfd-uuid-1", "10.0"], ["cfd-uuid-2", "190.0"]]
                if "dbo.WRAAnalysis a" in sql:
                    return [["wra-uuid-1", "E2E_SYNTHESIS"]]
                if "dbo.CurtailmentConstraints" in sql:
                    return [["Rule_Shutdown", "0"]]
                if "dbo.WRAAnalysisParameters" in sql:
                    return [["1"]]
                if "dbo.WRAAnalysisLargeParkConfiguration" in sql:
                    return [["lp-uuid-1", "E2E_PARK"]]
                if "dbo.Files" in sql:
                    # 模拟 Files 表查无此 LargeParkFile_Id 关联行
                    return []
                return []

            mock_query.side_effect = fake_query

            exit_code, report = run_e2e_verification(
                copy_db="MUPLocalDb_e2e_zcode_verify",
                excel_path=DEFAULT_EXCEL,
                mup_vault_root=mock_vault,
                out_dir=out_dir,
                skip_build=False,
                replace_copy=True,
            )

            self.assertEqual(exit_code, 1, "Files 缺失时整体必须失败 (exit_code 1)")
            self.assertFalse(report["ok"])
            # 断言数不缩水：依然是 32 条 check！
            self.assertEqual(len(report["checks"]), 32, f"断言数不得缩水: got {len(report['checks'])}")
            failed_map = {c["name"]: c for c in report["checks"] if not c["ok"]}
            self.assertIn("4.11.2 大风场工作区文件真实存在且可读", failed_map)
            self.assertIn("4.11.3 大风场文件内容与输入 GeoJSON 字节完全一致", failed_map)
            self.assertIn("6.3 大风场工作区文件已被回滚删除", failed_map)
            # 6.3 失败原因应明确标出回滚前未获取到 fileId
            self.assertIn("回滚前未获取到大风场文件路径", failed_map["6.3 大风场工作区文件已被回滚删除"]["detail"])

    @patch("tools.verify_fullchain_e2e.build_copy_db")
    @patch("tools.verify_fullchain_e2e.fingerprint")
    @patch("tools.verify_fullchain_e2e.run_apply")
    @patch("tools.verify_fullchain_e2e.run_cascade_rollback")
    @patch("tools.verify_fullchain_e2e.count")
    @patch("mup_weather_import._query_rows")
    def test_run_e2e_verification_missing_manifest_and_synthesis_keeps_check_count(
        self, mock_query, mock_count, mock_rollback, mock_apply, mock_fp, mock_build
    ):
        """P2 收口：综合对象与 manifest 同时缺失时，4.9.2 与 6.1/6.2/6.3 仍须落下失败项，断言数不得缩水。"""
        mock_build.return_value = (True, "mock_built")
        baseline = {tbl: ("0", "0") for tbl in CALC_RESULT_TABLES}
        mock_fp.return_value = baseline

        with tempfile.TemporaryDirectory() as td:
            out_dir = Path(td) / "out"
            out_dir.mkdir(parents=True, exist_ok=True)
            vault_dir = Path(td) / "vault"
            vault_dir.mkdir(parents=True, exist_ok=True)
            # 故意不写 manifest：apply 视为成功但未落盘 manifest。
            mock_apply.return_value = (True, {"ok": True}, "apply ok")
            mock_rollback.return_value = (True, {"ok": True}, "rollback ok")

            def fake_count(db, sql):
                if any(tbl in sql for tbl in CALC_RESULT_TABLES):
                    return 0
                if "PersistentComputationModel" in sql:
                    return 0
                return 1

            mock_count.side_effect = fake_count

            def fake_query(db, sql):
                if "dbo.Sites" in sql:
                    return [["site-uuid-1"]]
                if "dbo.Cases" in sql:
                    return [["case-uuid-1"]]
                if "dbo.Configurations" in sql:
                    return [["config-uuid-1"]]
                if "dbo.EnvironmentData" in sql:
                    return [["env-uuid-1"]]
                if "dbo.Climatologies" in sql:
                    return [["clim-uuid-1"]]
                if "dbo.WTType" in sql:
                    return [["wt-uuid-1", "WT6250D220"]]
                if "dbo.Elements" in sql and "Discriminator" in sql:
                    return [
                        ["M1", "MTDElementMast"],
                        ["T01", "MTDElementWindTurbine"],
                        ["T02", "MTDElementWindTurbine"],
                    ]
                if "dbo.CFD c" in sql:
                    return [["cfd-uuid-1", "10.0"], ["cfd-uuid-2", "190.0"]]
                if "dbo.WRAAnalysis a" in sql:
                    # 模拟综合对象缺失
                    return []
                return []

            mock_query.side_effect = fake_query

            exit_code, report = run_e2e_verification(
                copy_db="MUPLocalDb_e2e_zcode_verify",
                excel_path=DEFAULT_EXCEL,
                mup_vault_root=vault_dir,
                out_dir=out_dir,
                skip_build=False,
                replace_copy=True,
            )

            self.assertEqual(exit_code, 1)
            self.assertFalse(report["ok"])
            self.assertEqual(len(report["checks"]), 32, f"断言数不得缩水: got {len(report['checks'])}")
            failed_map = {c["name"]: c for c in report["checks"] if not c["ok"]}
            self.assertIn("4.9.2 WROutputs 存在恰 1 行未计算态占位 (ExecutionStatus=0)", failed_map)
            self.assertIn("6.1 级联回滚 CLI 执行成功", failed_map)
            self.assertIn("6.2 级联回滚后所有表指纹与写前基线完全等值 (零残留)", failed_map)
            self.assertIn("6.3 大风场工作区文件已被回滚删除", failed_map)

    @patch("tools.verify_fullchain_e2e.build_copy_db")
    @patch("tools.verify_fullchain_e2e.fingerprint")
    @patch("tools.verify_fullchain_e2e.run_apply")
    @patch("tools.verify_fullchain_e2e.run_cascade_rollback")
    @patch("tools.verify_fullchain_e2e.count")
    def test_run_e2e_verification_keyboard_interrupt_handles_rollback_and_leftovers(
        self, mock_count, mock_rollback, mock_apply, mock_fp, mock_build
    ):
        """测试 P1-3：apply 期间抛 KeyboardInterrupt 时，若 manifest 存在尝试回滚并写报告。"""
        mock_build.return_value = (True, "mock_built")
        mock_fp.return_value = {"Sites": ("1", "100")}
        mock_rollback.return_value = (True, {"ok": True}, "emergency rollback ok")
        mock_count.return_value = 1

        with tempfile.TemporaryDirectory() as td:
            out_dir = Path(td) / "out"
            out_dir.mkdir(parents=True, exist_ok=True)
            manifest_file = out_dir / "excel_build_manifest.json"
            # 模拟 apply 过程中落盘了 manifest 后抛出 KeyboardInterrupt
            manifest_file.write_text(json.dumps({
                "ok": False,
                "rollback_plan": [
                    {
                        "order": 1,
                        "sheet": "large-park",
                        "file_path": str(out_dir / "test_largePark.json"),
                        "file_id": "test-guid",
                    }
                ]
            }), encoding="utf-8")

            def raise_interrupt(*args, **kwargs):
                raise KeyboardInterrupt("Simulated Ctrl+C")

            mock_apply.side_effect = raise_interrupt

            with self.assertRaises(KeyboardInterrupt):
                run_e2e_verification(
                    copy_db="MUPLocalDb_e2e_zcode_verify",
                    excel_path=DEFAULT_EXCEL,
                    mup_vault_root=out_dir,
                    out_dir=out_dir,
                    skip_build=False,
                )

            # 验证 emergency rollback 被调用
            mock_rollback.assert_called_once()
            # 验证报告写盘且标记为 interrupted
            report_file = out_dir / "e2e_verification_report.json"
            self.assertTrue(report_file.is_file())
            rep_data = json.loads(report_file.read_text(encoding="utf-8"))
            self.assertFalse(rep_data["ok"])
            self.assertTrue(rep_data.get("interrupted"))
            self.assertTrue(rep_data.get("emergency_rollback", {}).get("attempted"))

    def test_scan_unrolled_largepark_leftovers_detects_without_deleting(self):
        """测试 P1-3：检测既有 manifest 的未回滚大风场遗留文件，仅提示列出，不自动删除。"""
        from tools.verify_fullchain_e2e import scan_unrolled_largepark_leftovers

        with tempfile.TemporaryDirectory() as td:
            root_dir = Path(td)
            run_dir = root_dir / "fullchain_interrupted_run"
            run_dir.mkdir(parents=True, exist_ok=True)

            leftover_file = run_dir / "dummy_largePark.json"
            leftover_file.write_text('{"type": "FeatureCollection"}', encoding="utf-8")

            manifest_file = run_dir / "excel_build_manifest.json"
            manifest_file.write_text(json.dumps({
                "ok": False,
                "rollback_plan": [
                    {
                        "order": 11,
                        "sheet": "large-park",
                        "file_path": str(leftover_file),
                        "file_id": "dummy-uuid",
                    }
                ]
            }), encoding="utf-8")

            found = scan_unrolled_largepark_leftovers([root_dir])
            self.assertEqual(len(found), 1)
            self.assertEqual(found[0]["file_path"], str(leftover_file))
            self.assertEqual(found[0]["file_id"], "dummy-uuid")
            # 严格验证：绝不自动删除文件！
            self.assertTrue(leftover_file.is_file(), "scan 函数绝不得删除遗留文件")

    def test_downgrade_seed_pcm_blocking_site_boundary(self):
        """测试 P1-4：预检降级站点边界。A 站全 PCM 放行，B 站无 PCM 必须保持 blocking。"""
        blocking_input = [{
            "section": "comprehensive",
            "probe": "synthesis_seed_rows",
            "kind": "missing",
            "message": "同 Case 既有综合卡在库中查不到",
        }]

        tables_two_sites = {
            "site": [
                {"_row": 2, "name": "SITE_A"},
                {"_row": 3, "name": "SITE_B"},
            ],
            "element": [
                {"_row": 2, "kind": "mast", "label": "M1", "site": "SITE_A", "pcm": True, "ground-elevation": 50.0},
                {"_row": 3, "kind": "turbine", "label": "T1", "site": "SITE_A", "pcm": True, "ground-elevation": 50.0},
                {"_row": 4, "kind": "mast", "label": "M2", "site": "SITE_B", "pcm": False, "ground-elevation": 50.0},
            ],
            "synthesis": [
                {"_row": 2, "site": "SITE_A", "seed": True},
                {"_row": 3, "site": "SITE_B", "seed": True},
            ],
        }

        # 针对 SITE_B 预检：必须保持 blocking！
        b_res_b, a_res_b = meb._downgrade_seed_pcm_blocking(
            tables_two_sites, blocking_input, [], default_site=None, probe_site="SITE_B"
        )
        self.assertEqual(len(b_res_b), 1, "无 PCM 的 SITE_B 必须保持 blocking")
        self.assertEqual(a_res_b, [])

        # 针对 SITE_A 预检：必须有界放行降级为提示！
        b_res_a, a_res_a = meb._downgrade_seed_pcm_blocking(
            tables_two_sites, blocking_input, [], default_site=None, probe_site="SITE_A"
        )
        self.assertEqual(b_res_a, [], "有 PCM 的 SITE_A 必须成功降级")
        self.assertEqual(len(a_res_a), 1)
        self.assertIn("SITE_A", a_res_a[0]["message"])

    def test_fixture_constants_match_e2e_assertions(self):
        """测试 P2-2：夹具关键值与 E2E 数据断言常量一致性，防止静默漂移。"""
        tables, warnings, _ = meb.parse_workbook(DEFAULT_EXCEL)
        self.assertEqual(warnings, [])

        # Project
        self.assertEqual(tables["project"][0]["name"], "E2E_FULLCHAIN")
        # Site & Case
        self.assertEqual(tables["site"][0]["name"], "E2E站")
        self.assertEqual(tables["site"][0]["case-name"], "WT")
        # Weather
        self.assertEqual(tables["weather"][0]["name"], "M1")
        # Turbine
        self.assertEqual(tables["turbine"][0]["name"], "WT6250D220-Sample")
        # Elements
        elem_labels = {r["label"] for r in tables["element"] if r.get("kind") in ("mast", "turbine")}
        self.assertEqual(elem_labels, {"M1", "T01", "T02"})
        # Mapping
        self.assertEqual(tables["mapping"][0]["label"], "Mapping1")
        # CFD directions
        cfd_dirs = sorted([float(x.strip()) for x in str(tables["cfd"][0]["directions"]).split(",")])
        self.assertEqual(cfd_dirs, [10.0, 190.0])
        # Synthesis
        self.assertEqual(tables["synthesis"][0]["name"], "E2E_SYNTHESIS")
        # Curtailment
        self.assertEqual(tables["curtailment"][0]["name"], "Rule_Shutdown")
        # Large Park
        self.assertEqual(tables["large-park"][0]["park-name"], "E2E_PARK")

        # P2 收口：断言侧常量也必须存在于脚本源码中，否则夹具与断言两侧可各自漂移。
        script_src = (Path(__file__).resolve().parents[1] / "tools" / "verify_fullchain_e2e.py").read_text(
            encoding="utf-8"
        )
        for literal in (
            "E2E_FULLCHAIN",
            "E2E站",
            "WT6250D220-Sample",
            "Mapping1",
            "E2E_SYNTHESIS",
            "Rule_Shutdown",
            "E2E_PARK",
            "M1",
            "T01",
            "T02",
        ):
            self.assertIn(literal, script_src, f"断言侧缺少或已漂移的常量: {literal}")

    @patch("tools.verify_fullchain_e2e.build_copy_db")
    @patch("tools.verify_fullchain_e2e.fingerprint")
    @patch("tools.verify_fullchain_e2e.run_apply")
    @patch("tools.verify_fullchain_e2e.run_cascade_rollback")
    @patch("tools.verify_fullchain_e2e.count")
    @patch("mup_weather_import._run_sql")
    @patch("mup_weather_import._query_rows")
    def test_run_e2e_verification_drop_copy(
        self, mock_query, mock_run_sql, mock_count, mock_rollback, mock_apply, mock_fp, mock_build
    ):
        """测试 P2-1：--drop-copy 显式删除副本库与幂等性声明。"""
        mock_build.return_value = (True, "mock_built")
        baseline = {tbl: ("0", "0") for tbl in CALC_RESULT_TABLES}
        mock_fp.return_value = baseline
        mock_run_sql.return_value = (True, "db dropped", "")

        with tempfile.TemporaryDirectory() as td:
            out_dir = Path(td) / "out"
            out_dir.mkdir(parents=True, exist_ok=True)
            manifest_file = out_dir / "excel_build_manifest.json"
            manifest_file.write_text(json.dumps({"ok": True}), encoding="utf-8")

            mock_vault = Path(td) / "vault"
            mock_lp_file = mock_vault / "DATAFILES" / "LARGEPARK" / "lp_123_largePark.json"
            mock_lp_file.parent.mkdir(parents=True, exist_ok=True)
            mock_lp_file.write_bytes(DEFAULT_PARK_GEOJSON.read_bytes())

            mock_apply.return_value = (True, {"ok": True}, "apply ok")
            def fake_rollback(manifest, db):
                if mock_lp_file.exists():
                    mock_lp_file.unlink()
                return True, {"ok": True}, "rollback ok"

            mock_rollback.side_effect = fake_rollback

            def fake_count(db, sql):
                if any(tbl in sql for tbl in CALC_RESULT_TABLES):
                    return 0
                if "PersistentComputationModel" in sql:
                    return 0
                return 1

            mock_count.side_effect = fake_count

            def fake_query(db, sql):
                if "dbo.Sites" in sql:
                    return [["site-uuid-1"]]
                if "dbo.Cases" in sql:
                    return [["case-uuid-1"]]
                if "dbo.Configurations" in sql:
                    return [["config-uuid-1"]]
                if "dbo.EnvironmentData" in sql:
                    return [["env-uuid-1"]]
                if "dbo.Climatologies" in sql:
                    return [["clim-uuid-1"]]
                if "dbo.WTType" in sql:
                    return [["wt-uuid-1", "WT6250D220"]]
                if "dbo.Elements" in sql and "Discriminator" in sql:
                    return [
                        ["M1", "MTDElementMast"],
                        ["T01", "MTDElementWindTurbine"],
                        ["T02", "MTDElementWindTurbine"],
                    ]
                if "dbo.CFD c" in sql:
                    return [["cfd-uuid-1", "10.0"], ["cfd-uuid-2", "190.0"]]
                if "dbo.WRAAnalysis a" in sql:
                    return [["wra-uuid-1", "E2E_SYNTHESIS"]]
                if "dbo.CurtailmentConstraints" in sql:
                    return [["Rule_Shutdown", "0"]]
                if "dbo.WRAAnalysisParameters" in sql:
                    return [["1"]]
                if "dbo.WRAAnalysisLargeParkConfiguration" in sql:
                    return [["lp-uuid-1", "E2E_PARK"]]
                if "dbo.Files" in sql:
                    return [["file-uuid-1", "DATAFILES/LARGEPARK/lp_123_largePark.json"]]
                return []

            mock_query.side_effect = fake_query

            exit_code, report = run_e2e_verification(
                copy_db="MUPLocalDb_e2e_zcode_verify",
                excel_path=DEFAULT_EXCEL,
                mup_vault_root=mock_vault,
                out_dir=out_dir,
                skip_build=False,
                drop_copy=True,
            )

            self.assertEqual(exit_code, 0)
            self.assertTrue(report["ok"])
            mock_run_sql.assert_called_once()
            self.assertIn("DROP DATABASE [MUPLocalDb_e2e_zcode_verify]", mock_run_sql.call_args[0][1])
            self.assertEqual(report["idempotency"]["copy_db_lifecycle"], "dropped")

    @patch("tools.verify_fullchain_e2e.mup_paths.vault_root", return_value="")
    @patch("tools.verify_fullchain_e2e.build_copy_db")
    def test_vault_root_default_empty_fails_closed(self, mock_build, _mock_vr):
        """缺省 vault 根且 mup_paths.vault_root() 返回空 → 任何写操作前 fail-closed。"""
        logs: list[str] = []
        with patch("tools.verify_fullchain_e2e.log", side_effect=logs.append):
            exit_code, report = run_e2e_verification(copy_db="MUPLocalDb_test_verify")
        self.assertEqual(exit_code, 2)
        self.assertFalse(report["ok"])
        self.assertIn("--mup-vault-root", report["error"])
        self.assertIn("--mup-vault-root", "\n".join(logs))
        mock_build.assert_not_called()

    @patch("tools.verify_fullchain_e2e.build_copy_db")
    @patch("tools.verify_fullchain_e2e.run_apply")
    def test_vault_root_nonexistent_dir_fails_closed(self, mock_apply, mock_build):
        """显式传入不存在的 vault 根目录 → fail-closed 且未调用 apply。"""
        with tempfile.TemporaryDirectory() as td:
            logs: list[str] = []
            with patch("tools.verify_fullchain_e2e.log", side_effect=logs.append):
                exit_code, report = run_e2e_verification(
                    copy_db="MUPLocalDb_test_verify",
                    mup_vault_root=Path(td) / "no_such_vault",
                )
        self.assertEqual(exit_code, 2)
        self.assertFalse(report["ok"])
        self.assertIn("--mup-vault-root", report["error"])
        self.assertIn("--mup-vault-root", "\n".join(logs))
        mock_apply.assert_not_called()
        mock_build.assert_not_called()

    @patch("tools.verify_fullchain_e2e.log")
    @patch("tools.verify_fullchain_e2e.mup_paths.vault_root")
    @patch("mup_weather_import._query_rows")
    @patch("tools.verify_fullchain_e2e.count")
    @patch("tools.verify_fullchain_e2e.run_cascade_rollback")
    @patch("tools.verify_fullchain_e2e.run_apply")
    @patch("tools.verify_fullchain_e2e.fingerprint")
    @patch("tools.verify_fullchain_e2e.build_copy_db")
    @patch("tools.verify_fullchain_e2e.meb.parse_workbook")
    def test_climatology_precheck_missing_and_present(
        self, mock_pw, mock_build, mock_fp, mock_apply, mock_rb,
        mock_count, mock_query, mock_vr, mock_log,
    ):
        """气象缺失 → apply 前 fail-closed 且列出缺失名；气象存在 → 继续执行。"""
        mock_pw.return_value = (
            {"synthesis": [{"_row": 2, "reference-climatology": "M1"}]},
            [],
            [],
        )
        mock_build.return_value = (True, "mock_built")
        mock_fp.return_value = {tbl: ("0", "0") for tbl in CALC_RESULT_TABLES}
        mock_apply.return_value = (True, {"ok": True}, "apply ok")
        mock_rb.return_value = (True, {"ok": True}, "rollback ok")

        with tempfile.TemporaryDirectory() as td:
            mock_vr.return_value = td
            out_dir = Path(td) / "out"

            # 缺失：count 对 Climatologies 查询返回 0 → apply 前 fail-closed。
            mock_count.return_value = 0
            exit_code, report = run_e2e_verification(
                copy_db="MUPLocalDb_test_verify", out_dir=out_dir
            )
            self.assertEqual(exit_code, 2)
            self.assertEqual(report["stage"], "climatology_precheck")
            self.assertIn("M1", report["error"])
            self.assertIn("先跑 seed 建气象", report["error"])
            mock_apply.assert_not_called()

            # 存在：count 返回 1 → 继续往下走（后续断言因空查询失败，退出码 1）。
            mock_count.side_effect = None
            mock_count.return_value = 1
            mock_query.return_value = []
            exit_code, report = run_e2e_verification(
                copy_db="MUPLocalDb_test_verify", out_dir=out_dir
            )
            self.assertEqual(exit_code, 1)
            self.assertNotEqual(report.get("stage"), "climatology_precheck")
            mock_apply.assert_called()

    def test_gui_spotcheck_contains_manual_gate_section(self):
        """抽查清单必须显式列出人工门（export-result 脚本不执行、不得算作通过）。"""
        with tempfile.TemporaryDirectory() as td:
            md_path = Path(td) / "gui_spotcheck.md"
            generate_gui_spotcheck_md(md_path, {"db": "MUPLocalDb_test_verify"})
            content = md_path.read_text(encoding="utf-8")
        self.assertIn("人工门（脚本不执行）", content)
        self.assertIn("export-result", content)
        self.assertIn("不得把它算作通过", content)

    def test_manual_gate_summary_lines(self):
        """最终汇总输出的人工门行与 all_assertions_passed 分开。"""
        self.assertIn("未验证（人工门）: export-result", manual_gate_summary_lines())

        # run_e2e_verification 汇总阶段真实输出人工门行（用最小 mock 走完整流程）。
        with tempfile.TemporaryDirectory() as td:
            out_dir = Path(td) / "out"
            out_dir.mkdir(parents=True, exist_ok=True)
            with patch("tools.verify_fullchain_e2e.mup_paths.vault_root", return_value=td), \
                 patch("tools.verify_fullchain_e2e.build_copy_db", return_value=(True, "b")), \
                 patch("tools.verify_fullchain_e2e.fingerprint", return_value={}), \
                 patch("tools.verify_fullchain_e2e.meb.parse_workbook", return_value=({"synthesis": []}, [], [])), \
                 patch("tools.verify_fullchain_e2e.count", return_value=1), \
                 patch("mup_weather_import._query_rows", return_value=[]), \
                 patch("tools.verify_fullchain_e2e.run_apply", return_value=(True, {"ok": True}, "ok")), \
                 patch("tools.verify_fullchain_e2e.run_cascade_rollback", return_value=(True, {"ok": True}, "rb")), \
                 patch("tools.verify_fullchain_e2e.log") as mock_log:
                exit_code, report = run_e2e_verification(
                    copy_db="MUPLocalDb_test_verify", out_dir=out_dir
                )
            logged = "\n".join(str(c.args[0]) for c in mock_log.call_args_list if c.args)
            self.assertIn("未验证（人工门）: export-result", logged)
            self.assertEqual(report["manual_gates"], ["export-result"])


if __name__ == "__main__":
    unittest.main()
