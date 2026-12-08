# -*- coding: utf-8 -*-
"""预览②「vault 未入库文件」一键登记：纯逻辑与面板单测。

覆盖：
  1. 命令构建：地形 / 粗糙度两条写者 argv（--adopt-vault-file --apply --json）；
  2. 扫描结果分类：库内条目 vs vault 未入库条目；
  3. 登记批次：假 subprocess（不连库、不起窗口），成功/失败汇总与脱敏；
  4. EPSG 缺省（项目解析 → 4531）；
  5. 面板：第三个列表与「登记选中到资料库」按钮存在，且与资料库列表分开。

测试里不出现任何密码/连接串（凭据只从环境继承，界面与日志一律脱敏）。
"""
import json
import os
import shutil
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock
from unittest.mock import MagicMock

try:
    from tests._tk_support import shared_tk_root
except ImportError:
    from _tk_support import shared_tk_root

import tkinter as tk

import wt_theme
import WT_Launcher


def _entry(kind="vault", title="tile", file_name="tile.tif",
           rel="terrain\\tile.tif",
           absolute=None, note=""):
    """合成一条扫描条目（字段与 mup_environment_library.LibraryEntry 对齐）。"""
    if absolute is None:
        absolute = "D:\\vault\\" + rel
    return SimpleNamespace(
        id="vault:" + rel, title=title, nature=1, kind=kind, source="vault",
        ogc_stream_id="", idogc="", ogc_display_name="", file_id="",
        file_name=file_name, file_extension="tif", file_path=rel,
        absolute_path=absolute, epsg=4531, size=1, discriminator="",
        registered=False, note=note, label=lambda: "[仓库]地形 " + title)


class RegisterCommandTests(unittest.TestCase):
    """命令构建（纯函数）。"""

    def test_terrain_command_shape(self):
        argv = WT_Launcher._build_register_command(
            WT_Launcher.REGISTER_CATEGORY_TERRAIN,
            r"D:\vault\terrain\tile.tif", "MUPLocalDb_demo_verify",
            r"D:\vault", 4531)
        self.assertTrue(argv[1].endswith("mup_terrain_import.py"), argv)
        self.assertIn("--adopt-vault-file", argv)
        self.assertEqual(argv[argv.index("--adopt-vault-file") + 1],
                         r"D:\vault\terrain\tile.tif")
        self.assertEqual(argv[argv.index("--db") + 1], "MUPLocalDb_demo_verify")
        self.assertEqual(argv[argv.index("--vault-root") + 1], r"D:\vault")
        self.assertEqual(argv[argv.index("--target-epsg") + 1], "4531")
        self.assertIn("--apply", argv)
        self.assertIn("--json", argv)
        # 名称默认用文件主名 → 不传 --terrain-name
        self.assertNotIn("--terrain-name", argv)

    def test_roughness_command_shape(self):
        argv = WT_Launcher._build_register_command(
            WT_Launcher.REGISTER_CATEGORY_ROUGHNESS,
            r"D:\vault\rough\r.tif", "MUPLocalDb_demo_verify", r"D:\vault", 4547)
        self.assertTrue(argv[1].endswith("mup_roughness_import.py"), argv)
        self.assertEqual(argv[argv.index("--target-epsg") + 1], "4547")
        self.assertNotIn("--title", argv)

    def test_optional_name_flags(self):
        terrain = WT_Launcher._build_register_command(
            WT_Launcher.REGISTER_CATEGORY_TERRAIN, "a.tif", "db", "root", 4531,
            name="我的地形")
        self.assertEqual(terrain[terrain.index("--terrain-name") + 1], "我的地形")
        rough = WT_Launcher._build_register_command(
            WT_Launcher.REGISTER_CATEGORY_ROUGHNESS, "a.tif", "db", "root", 4531,
            name="我的粗糙度")
        self.assertEqual(rough[rough.index("--title") + 1], "我的粗糙度")

    def test_unknown_category_rejected(self):
        with self.assertRaises(ValueError):
            WT_Launcher._build_register_command(
                "windspeed", "a.tif", "db", "root", 4531)

    def test_command_has_no_credentials(self):
        argv = WT_Launcher._build_register_command(
            WT_Launcher.REGISTER_CATEGORY_TERRAIN, "a.tif",
            "MUPLocalDb_demo_verify", r"D:\vault", 4531)
        joined = " ".join(argv).lower()
        for token in ("password", "pwd=", "user id=", "uid=", "server="):
            self.assertNotIn(token, joined)


class ScanClassificationTests(unittest.TestCase):
    """扫描结果分类（库内条目 vs vault 未入库条目）。"""

    def test_split_scan_entries(self):
        db_entry = _entry(kind="file")
        db_entry.id = "g-1"
        vault_entry = _entry(kind="vault")
        ogc_entry = _entry(kind="ogc")
        ogc_entry.id = "g-2"
        db_entries, vault_entries = WT_Launcher._split_scan_entries(
            [db_entry, vault_entry, ogc_entry])
        self.assertEqual([e.id for e in db_entries], ["g-1", "g-2"])
        self.assertEqual([e.id for e in vault_entries],
                         ["vault:terrain\\tile.tif"])

    def test_split_scan_entries_handles_empty(self):
        self.assertEqual(WT_Launcher._split_scan_entries(None), ([], []))

    def test_vault_rows_grouped_by_category(self):
        rows = WT_Launcher._vault_rows_for_scan(
            [_entry(kind="vault", file_name="t.tif", rel="terrain\\t.tif")],
            [_entry(kind="vault", file_name="r.tif", rel="rough\\r.tif")])
        self.assertEqual(len(rows), 2)
        self.assertEqual([row["category"] for row in rows],
                         ["terrain", "roughness"])
        self.assertIn("[地形]", rows[0]["label"])
        self.assertIn("t.tif", rows[0]["label"])
        self.assertIn("terrain", rows[0]["label"])
        self.assertIn("[粗糙度]", rows[1]["label"])
        self.assertEqual(rows[0]["title"], "t")
        self.assertEqual(rows[0]["absolute_path"],
                         "D:\\vault\\terrain\\t.tif")

    def test_vault_rows_skip_db_entries(self):
        rows = WT_Launcher._vault_rows_for_scan(
            [_entry(kind="file")], [_entry(kind="ogc")])
        self.assertEqual(rows, [])

    def test_rows_from_fake_scan(self):
        """假 scan 的返回（按类别分好的条目）→ 列表行。"""

        def fake_scan(nature):
            if nature == 1:
                return [_entry(kind="vault", file_name="t.tif",
                               rel="DATAFILES\\OROGRAPHY\\t.tif")]
            return [_entry(kind="vault", file_name="r.tif",
                           rel="DATAFILES\\ROUGHNESS\\r.tif")]

        rows = WT_Launcher._vault_rows_for_scan(fake_scan(1), fake_scan(2))
        self.assertEqual([row["category"] for row in rows],
                         ["terrain", "roughness"])
        self.assertIn("DATAFILES\\OROGRAPHY", rows[0]["label"])
        self.assertIn("DATAFILES\\ROUGHNESS", rows[1]["label"])

    def test_non_geotiff_row_is_flagged(self):
        """非 GeoTIFF 的 vault 文件要先标出来（写者只收 GeoTIFF）。"""
        rows = WT_Launcher._vault_rows_for_scan(
            [_entry(kind="vault", file_name="t.asc", rel="terrain\\t.asc")], [])
        self.assertIn("非 GeoTIFF", rows[0]["label"])
        rows = WT_Launcher._vault_rows_for_scan(
            [_entry(kind="vault", file_name="t.tif", rel="terrain\\t.tif")], [])
        self.assertNotIn("非 GeoTIFF", rows[0]["label"])

    def test_vault_note_copy_replaced(self):
        """库里的「需先在 MUP 资料库导入」换成本仓口径，截断提示原样保留。"""
        note = WT_Launcher._vault_entry_note(_entry(
            note="vault 中已存在但 GeoData 目录未登记（需先在 MUP 资料库导入）"
                 "；扫描只显示前 500 个文件"))
        self.assertNotIn("需先在 MUP 资料库导入", note)
        self.assertIn("可在这里登记", note)
        self.assertIn("扫描只显示前 500 个文件", note)
        self.assertIn("不复制", note)
        self.assertIn("不删除", note)

    def test_scan_notes_mention_register(self):
        notes = WT_Launcher._library_scan_notes([_entry(kind="vault")], [])
        self.assertIn("可在这里登记", notes)
        self.assertIn("不复制", notes)


class RegisterBatchTests(unittest.TestCase):
    """登记批次（假 subprocess，不连库）。"""

    def _rows(self):
        return WT_Launcher._vault_rows_for_scan(
            [_entry(kind="vault", file_name="t.tif", rel="terrain\\t.tif")],
            [_entry(kind="vault", file_name="r.tif", rel="rough\\r.tif")])

    def test_batch_runs_each_file_and_summarizes(self):
        seen = []
        fail = {"ok": False, "code": "input", "message": "不是 GeoTIFF"}
        good = {"ok": True, "code": "ok", "message": "写后校验通过"}

        def runner(argv):
            seen.append(list(argv))
            if "r.tif" in " ".join(argv):
                return 2, json.dumps(fail, ensure_ascii=False)
            return 0, json.dumps(good, ensure_ascii=False)

        progress = []
        results = WT_Launcher._register_vault_files(
            self._rows(), "MUPLocalDb_demo_verify", r"D:\vault", 4531,
            runner=runner,
            on_progress=lambda done, total, row, record: progress.append(
                (done, total)))
        self.assertEqual(len(seen), 2)
        self.assertTrue(seen[0][1].endswith("mup_terrain_import.py"))
        self.assertTrue(seen[1][1].endswith("mup_roughness_import.py"))
        self.assertEqual(progress, [(1, 2), (2, 2)])

        summary = WT_Launcher._summarize_register_results(results)
        self.assertEqual(summary["total"], 2)
        self.assertEqual(summary["ok_count"], 1)
        self.assertEqual(summary["fail_count"], 1)
        self.assertEqual(summary["ok"][0]["title"], "t")
        self.assertEqual(summary["failed"][0]["code"], "input")
        self.assertIn("不是 GeoTIFF", summary["failed"][0]["message"])

    def test_prod_batch_passes_danger_flag_to_writer(self):
        """批次里 allow_prod=True → 每条写者 argv 都带 --danger-write-prod。"""
        seen = []

        def runner(argv):
            seen.append(list(argv))
            return 0, json.dumps({"ok": True, "code": "ok"}, ensure_ascii=False)

        WT_Launcher._register_vault_files(
            self._rows()[:1], "MUPLocalDb", r"D:\vault", 4531, runner=runner,
            allow_prod=True)
        self.assertIn("--danger-write-prod", seen[0])

    def test_failure_does_not_stop_rest(self):
        bad = {"ok": False, "code": "db_guard", "message": "拒绝写生产库"}
        good = {"ok": True, "code": "ok", "message": "好"}

        def runner(argv):
            if "t.tif" in " ".join(argv):
                return 1, json.dumps(bad, ensure_ascii=False)
            return 0, json.dumps(good, ensure_ascii=False)

        results = WT_Launcher._register_vault_files(
            self._rows(), "MUPLocalDb_demo_verify", r"D:\vault", 4531,
            runner=runner)
        self.assertEqual(len(results), 2)
        self.assertFalse(results[0]["ok"])
        self.assertTrue(results[1]["ok"])

    def test_message_redacted(self):
        secret = {"ok": False, "code": "db_write",
                  "message": "写库失败 password=SECRET; user id=admin"}

        def runner(argv):
            return 1, json.dumps(secret, ensure_ascii=False)

        results = WT_Launcher._register_vault_files(
            self._rows(), "MUPLocalDb_demo_verify", r"D:\vault", 4531,
            runner=runner)
        for record in results:
            self.assertNotIn("SECRET", record["message"])
            self.assertIn("<REDACTED>", record["message"])

    def test_run_writer_json_parses_payload(self):
        payload = '{"ok": true, "code": "ok"}'
        result = WT_Launcher._run_writer_json(
            ["py", "-c", "pass"], runner=lambda argv: (0, payload))
        self.assertTrue(result["ok"])
        self.assertEqual(result["code"], "ok")
        self.assertEqual(result["exit_code"], 0)

    def test_run_writer_json_handles_noise(self):
        payload = 'warning...\n{"ok": false, "code": "input"}\n'
        result = WT_Launcher._run_writer_json(
            ["py"], runner=lambda argv: (1, payload))
        self.assertFalse(result["ok"])
        self.assertEqual(result["code"], "input")

    def test_run_writer_json_survives_runner_error(self):
        def runner(argv):
            raise OSError("boom")

        result = WT_Launcher._run_writer_json(["py"], runner=runner)
        self.assertFalse(result["ok"])
        self.assertEqual(result["code"], "launcher")

    def test_confirm_message_mentions_everything(self):
        text = WT_Launcher._register_confirm_message(
            self._rows(), "MUPLocalDb_demo_verify", r"D:\vault", 4531)
        self.assertIn("2", text)
        self.assertIn("地形", text)
        self.assertIn("粗糙度", text)
        self.assertIn("MUPLocalDb_demo_verify", text)
        self.assertIn(r"D:\vault", text)
        self.assertIn("4531", text)
        self.assertIn("不复制", text)
        self.assertIn("不删除", text)

    def test_copy_db_allowed_and_prod_requires_opt_in(self):
        """写库白名单：副本库直接放行；主库只在显式授权（allow_prod）时放行。"""
        self.assertTrue(
            WT_Launcher._register_db_allowed("MUPLocalDb_demo_verify"))
        self.assertTrue(WT_Launcher._register_db_allowed("demo_test"))
        self.assertTrue(WT_Launcher._register_db_allowed("demo_sandbox"))
        self.assertFalse(WT_Launcher._register_db_allowed("MUPLocalDb"))
        self.assertFalse(WT_Launcher._register_db_allowed(""))
        self.assertTrue(
            WT_Launcher._register_db_allowed("MUPLocalDb", allow_prod=True))
        self.assertFalse(WT_Launcher._register_db_allowed(
            "some_random_db", allow_prod=True))

    def test_prod_opt_in_adds_danger_flag(self):
        """主库授权后才把 --danger-write-prod 传给写者；默认绝不带。"""
        argv = WT_Launcher._build_register_command(
            WT_Launcher.REGISTER_CATEGORY_TERRAIN, "a.tif", "MUPLocalDb",
            r"D:\vault", 4531, allow_prod=True)
        self.assertIn("--danger-write-prod", argv)
        self.assertEqual(argv[-1], "--json")
        default = WT_Launcher._build_register_command(
            WT_Launcher.REGISTER_CATEGORY_TERRAIN, "a.tif", "MUPLocalDb",
            r"D:\vault", 4531)
        self.assertNotIn("--danger-write-prod", default)

    def test_prod_confirm_message_flags_main_db(self):
        text = WT_Launcher._register_confirm_message(
            self._rows(), "MUPLocalDb", r"D:\vault", 4531, allow_prod=True)
        self.assertIn("主库", text)
        self.assertIn("MUPLocalDb", text)

    def test_warnings_from_string_list(self):
        """粗糙度写者口径：data.warnings = list[str] → record/summary 保留。"""
        payload = {
            "ok": True, "code": "ok", "message": "写入并校验通过",
            "data": {"warnings": [
                "采用文件保留了子目录，MUP 扁平解析口径未经 GUI 验收",
                "vault 复制守卫提示：password=SECRET; user id=admin",
            ]},
        }

        def runner(argv):
            return 0, json.dumps(payload, ensure_ascii=False)

        results = WT_Launcher._register_vault_files(
            self._rows(), "MUPLocalDb_demo_verify", r"D:\vault", 4531,
            runner=runner)
        self.assertTrue(results)
        warnings = results[0]["warnings"]
        self.assertEqual(len(warnings), 2)
        self.assertIn("扁平解析口径", warnings[0])
        self.assertIn("<REDACTED>", warnings[1])
        self.assertNotIn("SECRET", " ".join(warnings))

        summary = WT_Launcher._summarize_register_results(results)
        self.assertEqual(summary["ok_warn_count"], len(results))
        self.assertEqual(len(summary["ok"]), 0)
        self.assertEqual(len(summary["ok_warn"]), len(results))
        self.assertIn("扁平解析口径",
                      " ".join(summary["ok_warn"][0]["warnings"]))

    def test_warnings_from_dict_list_and_truncated(self):
        """地形写者口径：list[dict]（取 message），单条截断、空 message 丢弃。"""
        long_text = "子目录" * 200
        payload = {
            "ok": True, "code": "ok", "message": "写入并校验通过",
            "data": {"warnings": [
                {"code": "input", "message": "采用文件保留了子目录"},
                {"code": "input", "message": long_text},
                {"code": "input", "message": ""},
            ]},
        }

        def runner(argv):
            return 0, json.dumps(payload, ensure_ascii=False)

        results = WT_Launcher._register_vault_files(
            self._rows()[:1], "MUPLocalDb_demo_verify", r"D:\vault", 4531,
            runner=runner)
        warnings = results[0]["warnings"]
        self.assertEqual(len(warnings), 2)
        self.assertEqual(warnings[0], "采用文件保留了子目录")
        self.assertTrue(warnings[1].endswith("…"))
        self.assertLessEqual(len(warnings[1]), 301)

    def test_no_warnings_keeps_old_shape(self):
        """无 warnings：record 为空列表，summary 不产生 ok_warn。"""
        good = {"ok": True, "code": "ok", "message": "好"}

        def runner(argv):
            return 0, json.dumps(good, ensure_ascii=False)

        results = WT_Launcher._register_vault_files(
            self._rows()[:1], "MUPLocalDb_demo_verify", r"D:\vault", 4531,
            runner=runner)
        self.assertEqual(results[0]["warnings"], [])
        summary = WT_Launcher._summarize_register_results(results)
        self.assertEqual(summary["ok_count"], 1)
        self.assertEqual(summary["ok_warn_count"], 0)
        self.assertEqual(len(summary["ok"]), 1)
        self.assertEqual(summary["ok_warn"], [])

    def test_summary_separates_success_with_warnings(self):
        """成功有告警与干净成功分列；失败仍带 code/message（含其 warnings）。"""
        results = [
            {"name": "clean.tif", "title": "clean", "category": "terrain",
             "ok": True, "code": "ok", "message": "", "warnings": []},
            {"name": "warn.tif", "title": "warn", "category": "roughness",
             "ok": True, "code": "ok", "message": "",
             "warnings": ["采用文件保留了子目录"]},
            {"name": "bad.tif", "title": "bad", "category": "terrain",
             "ok": False, "code": "input", "message": "不是 GeoTIFF",
             "warnings": [{"code": "input", "message": "附带提示"}]},
        ]
        summary = WT_Launcher._summarize_register_results(results)
        self.assertEqual(summary["total"], 3)
        self.assertEqual(summary["ok_count"], 2)
        self.assertEqual(summary["ok_warn_count"], 1)
        self.assertEqual(summary["fail_count"], 1)
        self.assertEqual([item["name"] for item in summary["ok"]], ["clean.tif"])
        self.assertEqual([item["name"] for item in summary["ok_warn"]],
                         ["warn.tif"])
        self.assertIn("保留了子目录", " ".join(
            summary["ok_warn"][0]["warnings"]))
        self.assertEqual(summary["failed"][0]["code"], "input")
        self.assertIn("不是 GeoTIFF", summary["failed"][0]["message"])
        self.assertEqual(summary["failed"][0]["warnings"], ["附带提示"])

    def test_warning_display_limits_three(self):
        """对话框每文件最多 3 条，其余折成「…共 N 条」。"""
        warnings = ["提示{}".format(i) for i in range(1, 6)]
        lines = WT_Launcher._register_warning_lines(warnings)
        self.assertEqual(len(lines), 4, lines)
        self.assertIn("提示1", lines[0])
        self.assertIn("提示3", lines[2])
        self.assertNotIn("提示4", " ".join(lines))
        self.assertIn("…共 5 条", lines[3])


class TargetEpsgTests(unittest.TestCase):
    """EPSG 缺省：显式值/tif 声明 > 中心坐标带号前缀 > 4531。"""

    def test_from_summary(self):
        self.assertEqual(
            WT_Launcher._project_target_epsg({"target_epsg": 4547}), 4547)
        self.assertEqual(
            WT_Launcher._project_target_epsg({"terrain_epsg": 4547}), 4547)

    def test_from_crs_reader(self):
        epsg = WT_Launcher._project_target_epsg(
            {"terrain_file": "x.tif"}, crs_reader=lambda path: {"epsg": 4490})
        self.assertEqual(epsg, 4490)

    def test_user_defined_falls_back(self):
        epsg = WT_Launcher._project_target_epsg(
            {"terrain_file": "x.tif"}, crs_reader=lambda path: {"epsg": 32767})
        self.assertEqual(epsg, 4531)

    def test_default_when_unknown(self):
        self.assertEqual(WT_Launcher._project_target_epsg({}), 4531)
        self.assertEqual(WT_Launcher._project_target_epsg(None), 4531)

    def test_center_band_prefix_infers_zone(self):
        # 解析不到投影时按中心 X 的带号前缀兜底：40 带 → 4528（不再无条件 4531）
        self.assertEqual(
            WT_Launcher._project_target_epsg({"domain_center_x": "40533190.0"}), 4528)
        self.assertEqual(
            WT_Launcher._project_target_epsg({"domain_center_x": 43552948.938}), 4531)

    def test_explicit_epsg_beats_center_inference(self):
        # 显式声明永远优先（错带由写者的带校验拦，不在这里静默改写）
        self.assertEqual(
            WT_Launcher._project_target_epsg(
                {"target_epsg": 4531, "domain_center_x": "40533190.0"}), 4531)


class RegisterTargetEpsgTests(unittest.TestCase):
    """登记 EPSG 是「文件自身投影」，不能拿工程投影顶替（NASADEM 4326）。"""

    def test_geographic_terrain_keeps_file_epsg(self):
        summary = {"terrain_epsg": 4326, "domain_center_x": 40390100}
        self.assertEqual(
            WT_Launcher._register_target_epsg(summary), 4326)
        # 同一份 summary，工程预览口径按 40 带推断为 4528 —— 两者刻意分开
        self.assertEqual(
            WT_Launcher._project_target_epsg(summary), 4528)

    def test_explicit_target_still_wins_for_registration(self):
        self.assertEqual(
            WT_Launcher._register_target_epsg(
                {"target_epsg": 4490, "terrain_epsg": 4326}), 4490)

    def test_tif_crs_used_when_summary_has_no_epsg(self):
        self.assertEqual(
            WT_Launcher._register_target_epsg(
                {"terrain_file": "x.tif"},
                crs_reader=lambda path: {"epsg": 4326}), 4326)


class _SyncThread:
    """把 threading.Thread(...).start() 变成同步执行（测试里不启真线程）。"""

    def __init__(self, target=None, daemon=None, **kwargs):
        self._target = target

    def start(self):
        if self._target is not None:
            self._target()


class PreviewRegisterPanelTests(unittest.TestCase):
    """预览②面板：第三个列表 + 登记按钮（不连库、不起 MUP）。"""

    @classmethod
    def setUpClass(cls):
        cls.tk, cls.root = shared_tk_root()

    def setUp(self):
        self.app = object.__new__(WT_Launcher.LauncherApp)
        self.app.root = self.root
        self.app.theme = wt_theme.get_palette()
        self.app.project_work_dir = ""
        self.app.project_params = {}
        self.app.mup_profile_var = tk.StringVar(value="")
        self.app._datalayer_dlg = MagicMock()
        self.app._append_log = MagicMock()
        self.app._simple_set_status_safe = MagicMock()
        self.app.open_mup_profile_dialog = MagicMock()
        self.app._simple_select_work_dir = MagicMock()
        self.app._simple_pick_directory = MagicMock(return_value="")
        self.app._switch_ui_mode = MagicMock()
        self.app._excel_chain_start = MagicMock()
        self.app._wizard_refresh_db_list_async = MagicMock()
        self.container = tk.Frame(self.root)
        self.container.pack()
        self.app._build_wizard_panel(self.container)

    def tearDown(self):
        container = getattr(self, "container", None)
        if container is not None:
            try:
                getattr(container, "destroy")()
            except Exception:
                pass

    def _summary(self, tmp):
        return {
            "project_name": "DEMO",
            "work_dir": tmp,
            "terrain_file": os.path.join(tmp, "terrain.tif"),
            "terrain_selection": "crs_4531",
            "cft_info_file": os.path.join(tmp, "CFT信息.txt"),
            "masts": [{"mastName": "M1"}],
            "mast_data": [{"mastName": "M1", "tim": "m1-tim.txt"}],
            "turbines": [{"name": "J1"}],
            "turbine_curve": "wtg.wtg",
            "roughness_source": "builtin",
            "roughness_index": "ESA2020.txt",
            "utm_x": "1", "utm_y": "2", "domain_radius_r": "3",
        }

    def _open_preview(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        self.app.project_work_dir = tmp
        self.app._wizard_project_summary_or_none = MagicMock(
            return_value=self._summary(tmp))
        self.app._wizard_open_project_preview()
        dialogs = [w for w in self.root.winfo_children()
                   if isinstance(w, tk.Toplevel)]
        self.assertTrue(dialogs)
        return dialogs[-1]

    def _close(self, dialog):
        try:
            dialog.grab_release()
        except Exception:
            pass
        getattr(dialog, "destroy")()

    def _walk(self, widget):
        for child in widget.winfo_children():
            yield child
            for sub in self._walk(child):
                yield sub

    def _messages(self):
        parts = []
        for call in self.app._datalayer_dlg.call_args_list:
            if len(call.args) > 2:
                parts.append(str(call.args[2]))
        return " ".join(parts)

    def test_vault_list_and_register_button_exist(self):
        dialog = self._open_preview()
        widgets = list(self._walk(dialog))
        labels = [str(w.cget("text")) for w in widgets
                  if isinstance(w, tk.Label)]
        self.assertTrue(any("vault 未入库文件" in text for text in labels),
                        labels)
        buttons = [str(w.cget("text")) for w in widgets
                   if isinstance(w, tk.Button)]
        self.assertTrue(any("登记选中到资料库" in text for text in buttons),
                        buttons)
        # 四个列表彼此独立：地形 / 粗糙度 / 本地地形 / vault 未入库
        listboxes = [w for w in widgets if isinstance(w, tk.Listbox)]
        self.assertGreaterEqual(len(listboxes), 4)
        self._close(dialog)

    def test_vault_list_is_separate_from_library_lists(self):
        """vault 列表挂在自己的标题下，不与资料库多选列表共用控件。"""
        dialog = self._open_preview()
        widgets = list(self._walk(dialog))
        titles = [w for w in widgets if isinstance(w, tk.Label)
                  and str(w.cget("text")) == "vault 未入库文件（地形/粗糙度）"]
        self.assertTrue(titles)
        owned = [w for w in self._walk(titles[0].master)
                 if isinstance(w, tk.Listbox)]
        self.assertEqual(len(owned), 1)
        listboxes = [w for w in widgets if isinstance(w, tk.Listbox)]
        self.assertIn(owned[0], listboxes)
        self._close(dialog)

    def test_register_epsg_defaults_to_project_epsg(self):
        dialog = self._open_preview()
        widgets = list(self._walk(dialog))
        epsg_labels = [w for w in widgets if isinstance(w, tk.Label)
                       and str(w.cget("text")) == "登记 EPSG"]
        self.assertTrue(epsg_labels)
        entries = [w for w in self._walk(epsg_labels[0].master)
                   if isinstance(w, tk.Entry)]
        self.assertTrue(entries)
        self.assertEqual(str(entries[0].get()).strip(), "4531")
        self._close(dialog)

    def test_register_vault_follows_wizard_selection(self):
        """资料库扫描的 vault 跟随第 2 步选择（含 FTP URI），不是本机默认根。"""
        self.app.wizard_vault_var.set("ftp://svc@ftp.example:21")
        dialog = self._open_preview()
        entries = [w for w in self._walk(dialog) if isinstance(w, tk.Entry)
                   and str(w.cget("width")) == "58"]
        self.assertTrue(entries)
        self.assertEqual(str(entries[0].get()).strip(),
                         "ftp://svc@ftp.example:21")
        self._close(dialog)

    def test_register_without_db_prompts_step2(self):
        """没填目标库时点登记：只提示去第 2 步，不起子进程。"""
        dialog = self._open_preview()
        self.app.wizard_db_var.set("")
        widgets = list(self._walk(dialog))
        buttons = [w for w in widgets if isinstance(w, tk.Button)
                   and "登记选中到资料库" in str(w.cget("text"))]
        self.assertTrue(buttons)
        buttons[0].invoke()
        kinds = [call.args[0] for call in self.app._datalayer_dlg.call_args_list]
        self.assertIn("showinfo", kinds)
        self.assertIn("第 2 步", self._messages())
        self._close(dialog)

    def _vault_listbox(self, dialog):
        widgets = list(self._walk(dialog))
        titles = [w for w in widgets if isinstance(w, tk.Label)
                  and str(w.cget("text")) == "vault 未入库文件（地形/粗糙度）"]
        self.assertTrue(titles)
        boxes = [w for w in self._walk(titles[0].master)
                 if isinstance(w, tk.Listbox)]
        self.assertEqual(len(boxes), 1)
        return boxes[0]

    def _seed_vault_rows(self, dialog):
        """模拟一次「扫描资料库」把 vault 未入库条目填进列表（不连真库）。

        `Thread` 换成同步执行：`_work` 在测试线程里跑完，`after(0, _apply)`
        由随后的 `update()` 派发——不起真线程也就不需要 mainloop。
        """
        import mup_environment_library as mel

        self.app.wizard_db_var.set("MUPLocalDb_demo_verify")
        widgets = list(self._walk(dialog))
        vault_entries = [w for w in widgets if isinstance(w, tk.Entry)
                         and str(w.cget("width")) == "58"]
        self.assertTrue(vault_entries)
        vault_entries[0].delete(0, tk.END)
        vault_entries[0].insert(0, r"D:\vault")
        terrain = [_entry(kind="vault", title="tile", file_name="tile.tif",
                          rel="terrain\\tile.tif")]

        def fake_scan(db, nature, vault_root=None):
            return terrain if int(nature) == 1 else []

        scan_buttons = [w for w in widgets if isinstance(w, tk.Button)
                        and "扫描资料库" in str(w.cget("text"))]
        self.assertTrue(scan_buttons)
        with mock.patch.object(mel, "scan", side_effect=fake_scan), \
                mock.patch.object(WT_Launcher.threading, "Thread", _SyncThread):
            scan_buttons[0].invoke()
            self.root.update()
        self.assertTrue(self._vault_listbox(dialog).size(), "扫描结果没有回填列表")
        return self._vault_listbox(dialog)

    def _epsg_entry(self, dialog):
        widgets = list(self._walk(dialog))
        labels = [w for w in widgets if isinstance(w, tk.Label)
                  and str(w.cget("text")) == "登记 EPSG"]
        self.assertTrue(labels)
        entries = [w for w in self._walk(labels[0].master)
                   if isinstance(w, tk.Entry)]
        self.assertTrue(entries)
        return entries[0]

    def _register_button(self, dialog):
        buttons = [w for w in self._walk(dialog) if isinstance(w, tk.Button)
                   and "登记选中到资料库" in str(w.cget("text"))]
        self.assertTrue(buttons)
        return buttons[0]

    def test_register_invalid_epsg_aborts_with_error_and_no_subprocess(self):
        """P2-4：EPSG 非空且非法 → showerror 并中止，绝不起写者子进程。"""
        dialog = self._open_preview()
        box = self._seed_vault_rows(dialog)
        box.selection_set(0)
        entry = self._epsg_entry(dialog)
        entry.delete(0, tk.END)
        entry.insert(0, "abc")
        with mock.patch.object(WT_Launcher, "_register_vault_files") as register:
            self._register_button(dialog).invoke()
        kinds = [call.args[0] for call in self.app._datalayer_dlg.call_args_list]
        self.assertIn("showerror", kinds)
        self.assertIn("EPSG", self._messages())
        self.assertEqual(register.call_count, 0)
        self._close(dialog)

    def test_register_empty_epsg_uses_default(self):
        """P2-4：EPSG 留空 → 用默认 4531（保持现状）。"""
        dialog = self._open_preview()
        box = self._seed_vault_rows(dialog)
        box.selection_set(0)
        entry = self._epsg_entry(dialog)
        entry.delete(0, tk.END)
        with mock.patch.object(WT_Launcher, "_register_vault_files",
                               return_value=[]) as register, \
                mock.patch.object(WT_Launcher.threading, "Thread", _SyncThread):
            self._register_button(dialog).invoke()
            self.root.update()
        self.assertEqual(register.call_count, 1)
        self.assertEqual(register.call_args.args[3], WT_Launcher.DEFAULT_REGISTER_EPSG)
        self._close(dialog)

    def test_register_main_db_requires_prod_opt_in(self):
        """主库未勾选「允许写入主库」：只提示，不起写者。"""
        dialog = self._open_preview()
        box = self._seed_vault_rows(dialog)
        self.app.wizard_db_var.set("MUPLocalDb")
        box.selection_set(0)
        with mock.patch.object(WT_Launcher, "_register_vault_files") as register:
            self._register_button(dialog).invoke()
        self.assertEqual(register.call_count, 0)
        self.assertIn("允许写入主库", self._messages())
        self._close(dialog)

    def test_register_main_db_opted_in_and_confirmed_writes(self):
        """勾选授权 + 输入库名确认后，主库登记按 allow_prod 跑写者。"""
        dialog = self._open_preview()
        box = self._seed_vault_rows(dialog)
        self.app.wizard_db_var.set("MUPLocalDb")
        self.app.wizard_prod_var.set(True)
        box.selection_set(0)
        # P0-A 起主库确认走 DangerConfirmDialog 同步模态（不再用 simpledialog）；
        # 这里替身化对话框类，避免真开模态窗把测试挂死。
        # 主库确认 PySide6 优先；本用例替身的是 Tk 对话框，显式关掉 Qt 分支。
        mock_dlg_cls = MagicMock()
        mock_dlg_cls.return_value.show.return_value = True
        with mock.patch.object(WT_Launcher, "_register_vault_files",
                               return_value=[]) as register, \
                mock.patch.object(WT_Launcher.LauncherApp,
                                  "_register_vault_pairing_problem",
                                  return_value=None), \
                mock.patch("wt_wizard_dialogs.DangerConfirmDialog",
                           mock_dlg_cls), \
                mock.patch("wt_wizard_dialogs_qt.is_qt_available",
                           return_value=False), \
                mock.patch.object(WT_Launcher.threading, "Thread", _SyncThread):
            self._register_button(dialog).invoke()
            self.root.update()
        self.assertEqual(mock_dlg_cls.call_count, 1)
        kwargs = mock_dlg_cls.call_args.kwargs
        args = mock_dlg_cls.call_args.args
        self.assertEqual(kwargs.get("db_name") or args[1], "MUPLocalDb")
        self.assertEqual(register.call_count, 1)
        self.assertTrue(register.call_args.kwargs.get("allow_prod"))
        self._close(dialog)

    def test_register_main_db_vault_mismatch_aborts(self):
        """主库 + 不匹配的 vault（配对守卫）→ 中止，不起写者。"""
        dialog = self._open_preview()
        box = self._seed_vault_rows(dialog)
        self.app.wizard_db_var.set("MUPLocalDb")
        self.app.wizard_prod_var.set(True)
        box.selection_set(0)
        with mock.patch.object(WT_Launcher, "_register_vault_files") as register, \
                mock.patch.object(WT_Launcher.LauncherApp,
                                  "_register_vault_pairing_problem",
                                  return_value="vault 不是生产 vault"):
            self._register_button(dialog).invoke()
        self.assertEqual(register.call_count, 0)
        self.assertIn("vault 不匹配", self._messages())
        self._close(dialog)

    def _register_result_calls(self):
        """「登记到资料库」标题下的对话框调用（确认 + 结果）。"""
        return [call for call in self.app._datalayer_dlg.call_args_list
                if len(call.args) > 2
                and str(call.args[1]) == "登记到资料库"]

    def _invoke_register_with_result(self, dialog, record):
        """选中一条 vault 行 → 用给定 record 跑完登记（不连库）。"""
        import mup_environment_library as mel

        box = self._seed_vault_rows(dialog)
        box.selection_set(0)

        def fake_scan(db, nature, vault_root=None):
            entries = [_entry(kind="vault", title="tile", file_name="tile.tif",
                              rel="terrain\\tile.tif")]
            return entries if int(nature) == 1 else []

        with mock.patch.object(mel, "scan", side_effect=fake_scan), \
                mock.patch.object(WT_Launcher, "_register_vault_files",
                                  return_value=[record]), \
                mock.patch.object(WT_Launcher.threading, "Thread", _SyncThread):
            self._register_button(dialog).invoke()
            self.root.update()
        return self._register_result_calls()

    def test_register_result_dialog_shows_warnings(self):
        """成功带 warning：结果对话框直接展示（不是只进日志），并标明有告警。"""
        dialog = self._open_preview()
        record = {
            "name": "tile.tif", "title": "tile", "category": "terrain",
            "ok": True, "code": "ok", "message": "",
            "warnings": ["采用文件保留了子目录，MUP 扁平解析口径未经 GUI 验收"],
        }
        calls = self._invoke_register_with_result(dialog, record)
        self.assertTrue(calls)
        result = calls[-1]
        self.assertEqual(result.args[0], "showinfo")
        text = str(result.args[2])
        self.assertIn("有告警", text)
        self.assertIn("扁平解析口径", text)
        self.assertIn("tile.tif", text)
        self._close(dialog)

    def test_register_result_dialog_without_warnings_unchanged(self):
        """无 warnings：结果文案保持旧格式（不多出告警行/后缀）。"""
        dialog = self._open_preview()
        record = {
            "name": "tile.tif", "title": "tile", "category": "terrain",
            "ok": True, "code": "ok", "message": "", "warnings": [],
        }
        calls = self._invoke_register_with_result(dialog, record)
        self.assertTrue(calls)
        result = calls[-1]
        self.assertEqual(result.args[0], "showinfo")
        self.assertEqual(
            str(result.args[2]),
            "共 1 个，成功 1 个，失败 0 个。\n  ✓ [地形] tile.tif")
        self._close(dialog)

    def test_register_without_vault_root_prompts(self):
        """没填 vault 根时点登记：提示先填 vault 根。"""
        dialog = self._open_preview()
        self.app.wizard_db_var.set("MUPLocalDb_demo_verify")
        widgets = list(self._walk(dialog))
        entries = [w for w in widgets if isinstance(w, tk.Entry)]
        # 扫描栏的 vault 根输入框（宽 58）
        vault_entries = [w for w in entries if str(w.cget("width")) == "58"]
        self.assertTrue(vault_entries)
        vault_entries[0].delete(0, tk.END)
        buttons = [w for w in widgets if isinstance(w, tk.Button)
                   and "登记选中到资料库" in str(w.cget("text"))]
        buttons[0].invoke()
        self.assertIn("vault 根", self._messages())
        self._close(dialog)


if __name__ == "__main__":
    unittest.main()
