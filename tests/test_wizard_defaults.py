# -*- coding: utf-8 -*-
"""W15-B 纯助手单测：风向生成、预览⑤有效值、目标库/vault 候选。

这些判据以前散在 WT_Launcher 的界面回调里，只能靠 Tk 夹具间接验证；
抽到 wt_wizard_defaults 后按纯函数覆盖，UI 测试只验证「控件确实用了这些值」。
"""
import unittest

import mup_project_excel_fill
import wt_wizard_defaults as wwd


class SectorDirectionTests(unittest.TestCase):

    def test_225_matches_mup_constant_exactly(self):
        expected = [int(token) for token in
                    mup_project_excel_fill.DEFAULT_CFD_DIRECTIONS.split(",")]
        self.assertEqual(wwd.generate_sector_directions(22.5), expected)
        self.assertEqual(len(wwd.generate_sector_directions(22.5)), 16)

    def test_standard_steps_counts_and_shape(self):
        for step, count in (("30", 12), ("45", 8), ("15", 24),
                            ("10", 36), ("5", 72)):
            directions = wwd.generate_sector_directions(step)
            self.assertEqual(len(directions), count, step)
            self.assertTrue(all(isinstance(item, int) for item in directions), step)
            self.assertEqual(directions[-1], 360, step)
            self.assertEqual(len(set(directions)), len(directions), step)
            self.assertEqual(directions, sorted(directions), step)

    def test_invalid_steps_raise(self):
        for step in (0, -5, "abc", None, 7, 360.5):
            with self.assertRaises(ValueError, msg=str(step)):
                wwd.generate_sector_directions(step)

    def test_direction_defaults_modes(self):
        step_default = wwd.direction_defaults()
        self.assertEqual(step_default["mode"], wwd.WIND_MODE_STEP)
        self.assertEqual(step_default["step"], 22.5)
        self.assertEqual(step_default["count"], 16)

        measured = wwd.direction_defaults(reference_directions=[22, 45])
        self.assertEqual(measured["mode"], wwd.WIND_MODE_MEASURED)
        self.assertEqual(measured["directions"], "22,45")

        saved_step = wwd.direction_defaults("30,60,90,120,150,180,210,240,270,300,330,360")
        self.assertEqual(saved_step["mode"], wwd.WIND_MODE_STEP)
        self.assertEqual(saved_step["step"], 30.0)

        manual = wwd.direction_defaults("10,20")
        self.assertEqual(manual["mode"], wwd.WIND_MODE_MANUAL)
        self.assertEqual(manual["directions"], "10,20")

        # 旧参数里的分号/空格分隔也要认得（不能被默认 16 风向覆盖）
        legacy = wwd.direction_defaults("10; 20;30")
        self.assertEqual(legacy["mode"], wwd.WIND_MODE_MANUAL)
        self.assertEqual(legacy["directions"], "10,20,30")


class PreviewDefaultTests(unittest.TestCase):

    def _summary(self, **overrides):
        summary = {
            "roughness_source": "project",
            "roughness_index": "ROUGH_IDX.txt",
            "terrain_name": "北区地形",
            "terrain_epsg": "4532",
            "turbine_type": "WT5000D220",
            "cp_version": "A.4-Cp0.409",
        }
        summary.update(overrides)
        return summary

    def test_defaults_fill_effective_values(self):
        values = wwd.preview_param_defaults(self._summary(), {})
        self.assertEqual(values["cfdThreads"]["value"], "4")
        self.assertEqual(values["synthesisParallelCore"]["value"], "1")
        self.assertEqual(values["mappingStep"]["value"], "100")
        self.assertEqual(values["roughnessSource"]["value"], "ESA10m_2020")
        self.assertEqual(values["roughnessIndexFile"]["value"], "ROUGH_IDX.txt")
        self.assertEqual(values["terrainName"]["value"], "北区地形")
        self.assertEqual(values["targetEpsg"]["value"], "4532")
        self.assertEqual(values["turbineType"]["value"], "WT5000D220")
        self.assertEqual(values["cpVersion"]["value"], "A.4-Cp0.409")
        self.assertIn("MUP 默认 1", values["cfdThreads"]["hint"])
        self.assertIn("解析值", values["terrainName"]["hint"])
        self.assertIn("tif GeoKeys", values["targetEpsg"]["hint"])

    def test_default_epsg_when_summary_has_none(self):
        values = wwd.preview_param_defaults({}, {})
        self.assertEqual(values["targetEpsg"]["value"], "4531")
        self.assertIn("4531", values["targetEpsg"]["hint"])

    def test_params_win_and_hint_says_clear_returns_to_default(self):
        params = {
            "cfdThreads": "8",
            "synthesisParallelCore": "4",
            "roughnessSource": "WC10_2020",
            "roughnessIndexFile": "CUSTOM.txt",
            "mappingStep": "50",
            "terrainName": "人工地形",
            "targetEpsg": "4540",
            "turbineType": "OVERRIDE",
            "cpVersion": "Cp9",
        }
        values = wwd.preview_param_defaults(self._summary(), params)
        for key, expected in (
                ("cfdThreads", "8"), ("synthesisParallelCore", "4"),
                ("roughnessSource", "WC10_2020"),
                ("roughnessIndexFile", "CUSTOM.txt"), ("mappingStep", "50"),
                ("terrainName", "人工地形"), ("targetEpsg", "4540"),
                ("turbineType", "OVERRIDE"), ("cpVersion", "Cp9")):
            self.assertEqual(values[key]["value"], expected, key)
        self.assertIn("清空回到", values["terrainName"]["hint"])

    def test_roughness_raster_hint_does_not_claim_no_files(self):
        summary = self._summary(roughness_raster_files=[r"D:\a.tif"])
        values = wwd.preview_param_defaults(summary, {})
        self.assertIn("②的挂载计划", values["roughnessSource"]["hint"])
        self.assertNotIn("项目无文件", values["roughnessSource"]["hint"])

    def test_library_roughness_does_not_show_unapplied_default_index(self):
        """库内粗糙度层：默认/解析索引不会自动套用，输入框不能显示成有效值。

        内网 2026-12-08：预览⑤显示 ESA2020.txt，但填充器的库内分支只认人工
        显式覆盖；用户没改 → 没落盘 → dry-run 放行、apply 才因缺 index-file
        失败。界面必须显示“空 + 人工确认”提示，手填后才作为覆盖落盘。
        """
        values = wwd.preview_param_defaults(
            self._summary(), {}, library_roughness=True)
        self.assertEqual(values["roughnessIndexFile"]["value"], "")
        self.assertIn("文件型", values["roughnessIndexFile"]["hint"])
        self.assertIn("不会自动套用", values["roughnessIndexFile"]["hint"])
        # 已保存的人工覆盖仍然优先（那是显式决定）
        saved = wwd.preview_param_defaults(
            self._summary(), {"roughnessIndexFile": "CLC2018.txt"},
            library_roughness=True)
        self.assertEqual(saved["roughnessIndexFile"]["value"], "CLC2018.txt")

    def test_merge_param_values_pops_blank(self):
        merged = wwd.merge_param_values(
            {"cfdThreads": "8", "turbineType": "X", "keep": "1"},
            {"cfdThreads": " ", "turbineType": "", "mappingStep": "100"})
        self.assertEqual(merged, {"keep": "1", "mappingStep": "100"})

    def test_untouched_parsed_values_are_not_frozen(self):
        """预填的解析值不落 project.params.json：换文件后必须能重新解析。"""
        entered = {"cfdThreads": "4", "roughnessSource": "ESA10m_2020",
                   "roughnessIndexFile": "ESA2020.txt", "terrainName": "北区地形",
                   "targetEpsg": "4531", "turbineType": "WT5000D220",
                   "cpVersion": "Cp0.4", "mappingStep": "100"}
        initial = dict(entered)
        baseline = dict(entered)
        changed = wwd.preview_override_values(entered, initial, baseline)
        # 操作项（核数/步长）所见即所用；解析值字段不冻结。
        self.assertEqual(changed, {"cfdThreads": "4", "mappingStep": "100"})

    def test_edited_parsed_value_persists_and_clear_deletes(self):
        entered = {"terrainName": "人工地形", "turbineType": "",
                   "roughnessSource": ""}
        initial = {"terrainName": "北区地形", "turbineType": "WT5000D220",
                   "roughnessSource": "ESA10m_2020"}
        baseline = dict(initial)
        changed = wwd.preview_override_values(entered, initial, baseline)
        self.assertEqual(changed, {"terrainName": "人工地形",
                                   "turbineType": "", "roughnessSource": ""})
        merged = wwd.merge_param_values(
            {"turbineType": "WT5000D220", "terrainName": "北区地形"},
            changed)
        self.assertEqual(merged, {"terrainName": "人工地形"})

    def test_untouched_saved_override_survives_save(self):
        """输入框显示的是已保存覆盖且用户没动：保持原值，不因等于解析值被删。"""
        entered = {"turbineType": "SAVED"}
        initial = {"turbineType": "SAVED"}
        baseline = {"turbineType": "PARSED"}
        self.assertEqual(
            wwd.preview_override_values(entered, initial, baseline), {})

    def test_edited_to_exact_default_deletes_override(self):
        entered = {"terrainName": "北区地形"}
        initial = {"terrainName": "人工地形"}
        baseline = {"terrainName": "北区地形"}
        self.assertEqual(
            wwd.preview_override_values(entered, initial, baseline),
            {"terrainName": ""})


class TargetDbTests(unittest.TestCase):

    def test_main_first_then_copies_then_users(self):
        rows = wwd.target_db_candidates(
            ["B_verify", "OtherDB", "MUPLocalDb", "master", "A_sandbox",
             "muplocaldb", "B_verify"],
            active_db="MUPLocalDb")
        self.assertEqual([row["name"] for row in rows],
                         ["MUPLocalDb", "A_sandbox", "B_verify", "OtherDB"])
        self.assertEqual([row["kind"] for row in rows],
                         ["main", "copy", "copy", "user"])

    def test_active_main_survives_empty_sql_result(self):
        rows = wwd.target_db_candidates([], active_db="PROD_PARK")
        self.assertEqual(rows, [{"name": "PROD_PARK", "kind": "main"}])

    def test_system_db_never_listed_even_as_active(self):
        rows = wwd.target_db_candidates(["master"], active_db="msdb")
        self.assertEqual(rows, [])

    def test_profile_active_copy_db_is_kept_but_marked_copy(self):
        rows = wwd.target_db_candidates([], active_db="Sandbox_verify")
        self.assertEqual(rows[0]["kind"], "copy")

    def test_hint_names_main(self):
        rows = wwd.target_db_candidates(["A_verify"], active_db="MUPLocalDb")
        self.assertIn("主库 MUPLocalDb", wwd.target_db_hint(rows))
        self.assertIn("副本库 1 个", wwd.target_db_hint(rows))


class VaultTests(unittest.TestCase):

    def _profiles(self):
        return [
            {"name": "本地", "db": {"database": "MUPLocalDb"},
             "vault": {"kind": "local", "root": r"D:\vaults\local"}},
            {"name": "共享", "db": {"database": "MUPShared"},
             "vault": {"kind": "shared", "root": r"\\server\share\MUPSQLFTP"}},
            {"name": "FTP", "db": {"database": "MUPRemote"},
             "vault": {"kind": "ftp", "uri": "ftp://server/MUP"}},
        ]

    def test_candidates_include_local_shared_and_ftp(self):
        profiles = self._profiles()
        rows = wwd.vault_candidates(
            profiles, profiles[0], prod_root=r"D:\prod", copy_default=r"D:\out\vault")
        values = [row["value"] for row in rows]
        self.assertEqual(values[0], r"D:\vaults\local")
        self.assertIn(r"\\server\share\MUPSQLFTP", values)
        self.assertIn("ftp://server/MUP", values)
        self.assertIn(r"D:\prod", values)
        self.assertIn(r"D:\out\vault", values)
        ftp_row = next(row for row in rows if row["value"] == "ftp://server/MUP")
        self.assertTrue(ftp_row["ftp"])

    def test_candidates_dedupe_same_path(self):
        profiles = [
            {"name": "A", "vault": {"kind": "local", "root": r"D:\vaults\local"}},
            {"name": "B", "vault": {"kind": "local", "root": r"D:\vaults\local\\"}},
        ]
        rows = wwd.vault_candidates(profiles, profiles[0])
        self.assertEqual(len(rows), 1)

    def test_target_db_picks_profile_vault_then_prod(self):
        profiles = self._profiles()
        self.assertEqual(
            wwd.vault_for_target_db("MUPLocalDb", profiles, prod_root=r"D:\prod",
                                    is_main=True),
            r"D:\vaults\local")
        # 配置声明了主库但没有 vault → 生产 vault
        empty = [{"name": "空", "db": {"database": "PROD_PARK"}, "vault": {}}]
        self.assertEqual(
            wwd.vault_for_target_db("PROD_PARK", empty, prod_root=r"D:\prod",
                                    is_main=True),
            r"D:\prod")

    def test_copy_db_shares_ftp_prod_vault_but_not_local_prod(self):
        profiles = self._profiles()
        ftp_profile = next(p for p in profiles
                           if wwd.profile_vault_value(p).startswith("ftp://"))
        # 2026-11-26 用户口径：内网只有一个共享 .50 FTP vault，主副库共用。
        self.assertEqual(
            wwd.vault_for_target_db("DEMO_verify", profiles, prod_root=r"D:\prod",
                                    is_main=False, active_profile=ftp_profile),
            "ftp://server/MUP")
        # 副本库自己的连接条目（内网「Sandbox SQL Server」）声明了 FTP vault：
        # 即使当前连接是本地库，也按该条目自动配对。
        local_only = [{"name": "A", "vault": {"kind": "local", "root": r"D:\vaults"}}]
        sandbox = {"name": "Sandbox SQL Server", "db": {"database": "MUPDB_sandbox"},
                   "vault": {"kind": "ftp", "uri": "ftp://newftpuser@10.102.96.50:21"}}
        self.assertEqual(
            wwd.vault_for_target_db("MUPDB_sandbox", [local_only[0], sandbox],
                                    prod_root="", is_main=False,
                                    active_profile=local_only[0]),
            "ftp://newftpuser@10.102.96.50:21")
        # 当前连接 vault 是本地/UNC、生产 vault 也是本地时，副本库仍不自动配对。
        self.assertIsNone(
            wwd.vault_for_target_db("DEMO_verify", local_only, prod_root=r"D:\prod",
                                    is_main=False, active_profile=local_only[0]))
        # 当前连接没有 FTP 时，生产 vault 本身是 FTP 也可共用（内网
        # MUP_PROD_VAULT_ROOT 指向 .50 的形态）。
        self.assertEqual(
            wwd.vault_for_target_db("DEMO_verify", [], prod_root="ftp://server/MUP",
                                    is_main=False, active_profile=None),
            "ftp://server/MUP")

    def test_ftp_detection(self):
        self.assertTrue(wwd.is_ftp_vault("ftp://server/MUP"))
        self.assertFalse(wwd.is_ftp_vault(r"D:\MUPSQLFTP"))

    def test_prod_db_env_append(self):
        self.assertEqual(wwd.prod_db_env_append("MUPLocalDb", "PROD_PARK"),
                         "MUPLocalDb;PROD_PARK")
        self.assertEqual(wwd.prod_db_env_append("MUPLocalDb;prod_park", "PROD_PARK"),
                         "MUPLocalDb;prod_park")
        self.assertEqual(wwd.prod_db_env_append("", "X"), "X")


class TurbineLibrarySelectionTests(unittest.TestCase):
    """W19：预览⑤「机型库直接选用」的键值与提示（纯函数，无 Tk）。"""

    def test_selection_params_from_names(self):
        params = wwd.library_selection_params(
            "WT6250D220-Test", "Cp0.429", db="MUPLocalDb_verify",
            type_id="type-1", version_id="ver-1")
        self.assertEqual(params, {
            "turbineSource": "library",
            "turbineType": "WT6250D220-Test",
            "cpVersion": "Cp0.429",
            "turbineTypeId": "type-1",
            "turbineVersionId": "ver-1",
            "turbineSourceDb": "MUPLocalDb_verify",
        })
        self.assertTrue(wwd.library_selection_active(params))
        self.assertIn("库内机型 WT6250D220-Test / Cp0.429",
                      wwd.library_selection_label(params))
        self.assertIn("MUPLocalDb_verify", wwd.library_selection_label(params))

    def test_selection_params_take_ids_from_library_objects(self):
        import mup_turbine_library as mtl
        entry = mtl.TurbineEntry(id="type-9", name="WT-Lib", source_db="db_verify",
                                 versions=[mtl.TurbineVersion(name="v9", id="ver-9")])
        params = wwd.library_selection_params(entry, entry.versions[0])
        self.assertEqual(params["turbineType"], "WT-Lib")
        self.assertEqual(params["cpVersion"], "v9")
        self.assertEqual(params["turbineTypeId"], "type-9")
        self.assertEqual(params["turbineVersionId"], "ver-9")
        self.assertEqual(params["turbineSourceDb"], "db_verify")

    def test_wtg_source_is_not_library(self):
        self.assertFalse(wwd.library_selection_active({"turbineSource": "wtg"}))
        self.assertFalse(wwd.library_selection_active({}))
        self.assertFalse(wwd.library_selection_active(None))
        self.assertEqual(wwd.library_selection_label({}), "")

    def test_preview_hint_marks_library_selection(self):
        params = wwd.library_selection_params("WT-Lib", "v1", db="db_verify")
        rows = wwd.preview_param_defaults({}, params)
        self.assertEqual(rows["turbineType"]["value"], "WT-Lib")
        self.assertEqual(rows["cpVersion"]["value"], "v1")
        self.assertIn("库内选择", rows["turbineType"]["hint"])
        self.assertIn("库内选择", rows["cpVersion"]["hint"])


if __name__ == "__main__":
    unittest.main()