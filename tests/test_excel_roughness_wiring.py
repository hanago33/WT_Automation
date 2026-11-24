# encoding: utf-8
"""roughness 板块接入 Excel 编排链（Task D1）契约与装配测试。

覆盖：
  1. 列注册与 schema 约束：site(必填)、case、source(必填)、index-file、unit、density、
     info-type、file-order-index、use-rasterization、replace 列名与类型对齐；
  2. CHAIN 顺序（terrain 后、weather 前）、CONTAINER_CONSUMERS 挂 site、接口映射到 mup_roughness_import.py；
  3. chain_manifest 契约边界：sections 不含 roughness，excelOnlySections.roughness 就绪且 _load_manifest 合并后预检可用；
  4. build_argv 组装：空单元格不传 flag，必填缺失 fail-closed；
  5. 校验与 Excel 驱动：缺少必填列报 EXIT_INPUT (2)，工作簿解析与 sheet 归一。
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

import mup_excel_build as eb  # noqa: E402
import mup_environment_library as mel  # noqa: E402
import mup_input_contract as nic  # noqa: E402
import mup_section_readiness as sr  # noqa: E402


def _write_book(sheets: dict) -> Path:
    """写入临时工作簿（使用各 sheet 的官方 HEADERS 或自定义表头）。"""
    import openpyxl

    book = openpyxl.Workbook()
    book.remove(book.active)
    for sheet_name, rows in sheets.items():
        key = sheet_name.strip().lower().replace("_", "-")
        ws = book.create_sheet(title=sheet_name)
        headers = list(eb.SHEET_COLUMNS[key].keys()) if key in eb.SHEET_COLUMNS else []
        if headers:
            ws.append(headers)
        for row in rows:
            ws.append(row)
    handle = tempfile.NamedTemporaryFile(suffix=".xlsx", delete=False)
    book.save(handle.name)
    book.close()
    return Path(handle.name)


class TestRoughnessSchemaAndOrder(unittest.TestCase):
    def test_chain_order(self):
        """CHAIN 必须在 terrain 之后、weather 之前插入 roughness。"""
        sheets = [item[0] for item in eb.CHAIN]
        self.assertIn("roughness", sheets)
        idx_terrain = sheets.index("terrain")
        idx_rough = sheets.index("roughness")
        idx_weather = sheets.index("weather")
        self.assertEqual(idx_rough, idx_terrain + 1)
        self.assertEqual(idx_weather, idx_rough + 1)

        rough_entry = eb.CHAIN[idx_rough]
        self.assertEqual(rough_entry, ("roughness", "roughness", "roughness_mounted"))

    def test_container_consumers(self):
        """CONTAINER_CONSUMERS['roughness'] 必须为 ('site',)。"""
        self.assertEqual(eb.CONTAINER_CONSUMERS.get("roughness"), ("site",))

    def test_interface_scripts(self):
        """INTERFACE_SCRIPTS['roughness'] 指向 mup_roughness_import.py。"""
        self.assertEqual(eb.INTERFACE_SCRIPTS.get("roughness"), "mup_roughness_import.py")

    def test_roughness_columns_registered(self):
        """ROUGHNESS_COLUMNS 列名逐字对齐写者 CLI 参数。"""
        expected_cols = [
            "site", "case", "source", "index-file", "unit", "density",
            "info-type", "file-order-index", "use-rasterization", "replace",
            # 2026-11-15 P2 收口：新列一律追加在末尾，保持既有列序稳定。
            "allow-info-mismatch",
            # 2026-11-16 分幅（tile）：tiles 列是按名声明；要挂载走 geodata。
            "tiles", "tile-deg", "area-latlon",
            # 2026-11-23 资料库扫描/选择：GeoData 条目 + 多层叠加。
            "geodata", "stack",
            # 2026-11-25 W15-A：项目本地粗糙度 tif（登记+挂载一步完成）。
            "tif", "title", "target-epsg",
        ]
        self.assertEqual(list(eb.ROUGHNESS_COLUMNS.keys()), expected_cols)
        self.assertEqual(eb.SHEET_COLUMNS.get("roughness"), eb.ROUGHNESS_COLUMNS)

        # 必填项：site 不做列级必填（单站点由 default_site 兜底，多站点在
        # validate_tables 里按「site 或 default_site 缺一不可」fail-closed）
        self.assertFalse(eb.ROUGHNESS_COLUMNS["site"]["required"])
        # source / geodata / tif 三选一：列级都不强制，由 validate_tables 做 XOR 闸门。
        self.assertFalse(eb.ROUGHNESS_COLUMNS["source"]["required"])
        self.assertFalse(eb.ROUGHNESS_COLUMNS["geodata"]["required"])
        self.assertFalse(eb.ROUGHNESS_COLUMNS["case"]["required"])
        self.assertFalse(eb.ROUGHNESS_COLUMNS["index-file"]["required"])

        # 类型
        self.assertEqual(eb.ROUGHNESS_COLUMNS["site"]["type"], "str")
        self.assertEqual(eb.ROUGHNESS_COLUMNS["source"]["type"], "str")
        self.assertEqual(eb.ROUGHNESS_COLUMNS["file-order-index"]["type"], "int")
        self.assertEqual(eb.ROUGHNESS_COLUMNS["use-rasterization"]["type"], "bool")
        self.assertEqual(eb.ROUGHNESS_COLUMNS["replace"]["type"], "bool")
        self.assertEqual(eb.ROUGHNESS_COLUMNS["allow-info-mismatch"]["type"], "bool")
        self.assertEqual(eb.ROUGHNESS_COLUMNS["tiles"]["type"], "str")
        self.assertEqual(eb.ROUGHNESS_COLUMNS["tile-deg"]["type"], "int")
        self.assertEqual(eb.ROUGHNESS_COLUMNS["area-latlon"]["type"], "str")
        self.assertEqual(eb.ROUGHNESS_COLUMNS["tif"]["type"], "path")
        self.assertEqual(eb.ROUGHNESS_COLUMNS["title"]["type"], "str")
        self.assertEqual(eb.ROUGHNESS_COLUMNS["target-epsg"]["type"], "int")


class TestManifestContract(unittest.TestCase):
    def test_sections_does_not_contain_roughness_on_disk(self):
        """硬边界：sections 是 GUI 白名单，严禁写入 roughness（防致命未知板块）。"""
        raw = json.loads(eb.MANIFEST_PATH.read_text(encoding="utf-8"))
        self.assertNotIn("roughness", raw.get("sections", {}),
                         "roughness 绝不能写进 chain_manifest.sections（GUI 启动器会弹致命弹窗）")
        self.assertIn("roughness", raw.get("excelOnlySections", {}))

    def test_excel_only_sections_contract(self):
        """excelOnlySections.roughness 的契约形状与内容符合规范。"""
        raw = json.loads(eb.MANIFEST_PATH.read_text(encoding="utf-8"))
        spec = raw["excelOnlySections"]["roughness"]
        self.assertEqual(spec["dependsOn"], ["project"])
        self.assertEqual(spec["readyProbe"], "site_case_rows")
        self.assertEqual(spec["outputProbe"], "roughness_mounted")
        self.assertEqual(spec["interface"], "mup_roughness_import.py")

    def test_manifest_note_uses_the_same_roughness_family_as_the_probe(self):
        """manifest 的 outputProbe 说明必须与探针口径一致：两族判别值都算挂载。

        旧说明只写「即 MTDSiteRoughnessDataWithDatabase 判别值计数」，而探针已改成
        基类 + 带对照表子类两族一起数（2026-11-23 codebuddy P1-1）：文案与判据漂移会
        让人以为「只有带对照表的才算挂了粗糙度」。
        """
        raw = json.loads(eb.MANIFEST_PATH.read_text(encoding="utf-8"))
        note = raw["excelOnlySections"]["roughness"]["note"]
        for disc in mel.ROUGHNESS_ENV_DISCRIMINATORS:
            # 判别值名互为前缀（MTDSiteRoughnessData ⊂ MTDSiteRoughnessDataWithDatabase），
            # 所以要判「独立出现」：后面不接字母，否则基类名会被子类名顺带满足。
            self.assertIsNotNone(re.search(r"%s(?![A-Za-z])" % disc, note),
                                 "说明里没独立提到判别值 %s：%s" % (disc, note))
        # 探针的 SQL 与说明同源：两族都在 IN 列表里
        sql = sr._render_sql(sr.PROBES["roughness_mounted"], "DEMO")
        for disc in mel.ROUGHNESS_ENV_DISCRIMINATORS:
            self.assertIn("'" + disc + "'", sql)

    def test_gui_contract_validation_clean(self):
        """GUI 契约校验（validate_chain_manifest）不能报任何问题。"""
        raw = json.loads(eb.MANIFEST_PATH.read_text(encoding="utf-8"))
        gui_keys = ["terrain", "project", "weather", "turbine", "element", "cfd",
                    "comprehensive", "export_result"]
        problems = nic.validate_chain_manifest(raw, str(eb.BASE_DIR), section_keys=gui_keys)
        self.assertEqual(problems, [], problems)

    def test_load_manifest_merges_roughness_in_memory(self):
        """_load_manifest() 将 excelOnlySections.roughness 并入内存 sections 副本。"""
        manifest = eb._load_manifest()
        self.assertIn("roughness", manifest["sections"])
        spec = manifest["sections"]["roughness"]
        self.assertEqual(spec["dependsOn"], ["project"])
        self.assertEqual(spec["readyProbe"], "site_case_rows")
        self.assertEqual(spec["outputProbe"], "roughness_mounted")

    def test_preflight_sections_with_roughness(self):
        """预检行为：
        1. 队列内 project 在 roughness 之前时，前置缺失按正常生产者信任降级为 advisory；
        2. 目标库已有站点工况时，readyProbe 探针命中并报 ready；
        3. 队列无 project 且库无站点时，fail-closed blocking。
        """
        manifest = eb._load_manifest()

        # 场景 1：全链顺序预检（project 在前，库内为 0）
        def _query_empty(db, sql):
            return [["0"]]

        blocking, advisories = sr.preflight_sections(
            manifest, ["project", "roughness"], "MUPLocalDb_verify", "TestSite", _query_empty
        )
        # roughness 的 dependsOn 和 readyProbe 均因 project 在队列更早位置降级为 advisory，不 blocking
        rough_blocking = [b for b in blocking if b["section"] == "roughness"]
        self.assertEqual(rough_blocking, [])
        rough_adv = [a for a in advisories if a["section"] == "roughness"]
        self.assertTrue(len(rough_adv) > 0)

        # 场景 2：独立跑 roughness，库内已有 site_case_rows
        def _query_exists(db, sql):
            return [["1"]]

        blocking2, advisories2 = sr.preflight_sections(
            manifest, ["roughness"], "MUPLocalDb_verify", "TestSite", _query_exists
        )
        self.assertEqual(blocking2, [])
        self.assertEqual(advisories2, [])

        # 场景 3：独立跑 roughness，库内没有站点
        blocking3, advisories3 = sr.preflight_sections(
            manifest, ["roughness"], "MUPLocalDb_verify", "TestSite", _query_empty
        )
        self.assertTrue(any(b["section"] == "roughness" for b in blocking3))


class TestRoughnessArgvAssembly(unittest.TestCase):
    def test_build_argv_full_row(self):
        """所有参数均填写时，build_argv 完整组装。"""
        row = {
            "_row": 2,
            "site": "TestSite",
            "case": "WT",
            "source": "ESA10m_2020",
            "index-file": "ESA2020.txt",
            "unit": "meter",
            "density": "normal",
            "info-type": "index",
            "file-order-index": 0,
            "use-rasterization": True,
            "replace": True,
        }
        argv_list = eb.build_argv(
            "roughness", [row], db="MUPLocalDb_verify", apply=True,
            default_site=None, base_dirs=[Path(".")], vault_root=None, mup_dir=None
        )
        self.assertEqual(len(argv_list), 1)
        argv = argv_list[0]
        self.assertIn("--site", argv)
        self.assertEqual(argv[argv.index("--site") + 1], "TestSite")
        self.assertIn("--case", argv)
        self.assertEqual(argv[argv.index("--case") + 1], "WT")
        self.assertIn("--source", argv)
        self.assertEqual(argv[argv.index("--source") + 1], "ESA10m_2020")
        self.assertIn("--index-file", argv)
        self.assertEqual(argv[argv.index("--index-file") + 1], "ESA2020.txt")
        self.assertIn("--unit", argv)
        self.assertEqual(argv[argv.index("--unit") + 1], "meter")
        self.assertIn("--density", argv)
        self.assertEqual(argv[argv.index("--density") + 1], "normal")
        self.assertIn("--info-type", argv)
        self.assertEqual(argv[argv.index("--info-type") + 1], "index")
        self.assertIn("--file-order-index", argv)
        self.assertEqual(argv[argv.index("--file-order-index") + 1], "0")
        self.assertIn("--use-rasterization", argv)
        self.assertIn("--replace", argv)

    def test_build_argv_tif_mode(self):
        """tif 行 → --tif + --vault-root（登记+挂载一步）；不得再带 source/geodata。"""
        row = {
            "_row": 2,
            "site": "TestSite",
            "tif": r"D:\proj\03-WT输入\粗糙度\rough1.tif",
            "title": "ROUGH_LOCAL",
            "target-epsg": 4531,
            "info-type": "roughvalue",
            "file-order-index": 1,
            "stack": True,
        }
        argv_list = eb.build_argv(
            "roughness", [row], db="MUPLocalDb_verify", apply=True,
            default_site=None, base_dirs=[Path(".")],
            vault_root=r"D:\copy_vault", mup_dir=None
        )
        self.assertEqual(len(argv_list), 1)
        argv = argv_list[0]
        self.assertIn("--tif", argv)
        self.assertTrue(argv[argv.index("--tif") + 1].endswith("rough1.tif"))
        self.assertEqual(argv[argv.index("--vault-root") + 1], r"D:\copy_vault")
        self.assertEqual(argv[argv.index("--title") + 1], "ROUGH_LOCAL")
        self.assertEqual(argv[argv.index("--target-epsg") + 1], "4531")
        self.assertEqual(argv[argv.index("--info-type") + 1], "roughvalue")
        self.assertEqual(argv[argv.index("--file-order-index") + 1], "1")
        self.assertIn("--stack", argv)
        self.assertNotIn("--source", argv)
        self.assertNotIn("--geodata", argv)

    def test_roughness_uses_file_journal(self):
        """tif 模式会复制 vault 文件：roughness 必须在文件 journal 集合里。"""
        self.assertIn("roughness", eb.FILE_JOURNAL_SHEETS)

    def test_build_argv_empty_cells_omitted(self):
        """空单元格不传对应 flag，缺省值交由写者自身兜底。"""
        row = {
            "_row": 2,
            "site": "TestSite",
            "case": None,
            "source": "ESA10m_2020",
            "index-file": None,
            "unit": None,
            "density": None,
            "info-type": None,
            "file-order-index": None,
            "use-rasterization": False,
            "replace": False,
        }
        argv_list = eb.build_argv(
            "roughness", [row], db="MUPLocalDb_verify", apply=False,
            default_site=None, base_dirs=[Path(".")], vault_root=None, mup_dir=None
        )
        self.assertEqual(len(argv_list), 1)
        argv = argv_list[0]
        self.assertEqual(argv, ["--site", "TestSite", "--source", "ESA10m_2020"])

    def test_build_argv_site_defaulting(self):
        """当 row 中没有显式 site 时，回退到 default_site。"""
        row = {
            "_row": 2,
            "site": None,
            "source": "rough:WC10_2020",
        }
        argv_list = eb.build_argv(
            "roughness", [row], db="MUPLocalDb_verify", apply=False,
            default_site="FallbackSite", base_dirs=[Path(".")], vault_root=None, mup_dir=None
        )
        self.assertEqual(len(argv_list), 1)
        argv = argv_list[0]
        self.assertIn("--site", argv)
        self.assertEqual(argv[argv.index("--site") + 1], "FallbackSite")
        self.assertIn("--source", argv)
        self.assertEqual(argv[argv.index("--source") + 1], "rough:WC10_2020")


class TestRoughnessWorkbookValidation(unittest.TestCase):
    def test_missing_required_site_fails_closed(self):
        """缺少必填 site 时报 EXIT_INPUT。"""
        # site 留空，且没有 site sheet（无法 default_site）
        row = ["", None, "ESA10m_2020", None, None, None, None, None, None, None]
        path = _write_book({"roughness": [row]})
        try:
            tables, warnings, base_dirs = eb.parse_workbook(path)
            errors, _ = eb.validate_tables(tables, base_dirs, query_rows=None, db=None)
            self.assertTrue(any("必填列「site」为空" in e for e in errors), errors)
        finally:
            path.unlink(missing_ok=True)

    def test_missing_required_source_fails_closed(self):
        """source / geodata / tif 都没给 → EXIT_INPUT（三选一闸门）。"""
        row = ["SiteA", None, "", None, None, None, None, None, None, None]
        path = _write_book({"roughness": [row]})
        try:
            tables, warnings, base_dirs = eb.parse_workbook(path)
            errors, _ = eb.validate_tables(tables, base_dirs, query_rows=None, db=None)
            self.assertTrue(any("必须三选一" in e for e in errors), errors)
        finally:
            path.unlink(missing_ok=True)

    def _rough_row(self, **values):
        columns = list(eb.ROUGHNESS_COLUMNS)
        row = [None] * len(columns)
        for key, value in values.items():
            row[columns.index(key)] = value
        return row

    def test_source_xor_geodata(self):
        cases = (
            ({"site": "SiteA", "source": "ESA10m_2020", "geodata": "ROUGH_TILE_1"},
             True),
            ({"site": "SiteA", "geodata": "ROUGH_TILE_1"}, False),
            ({"site": "SiteA", "source": "ESA10m_2020"}, False),
            ({"site": "SiteA", "tif": r"D:\x\a.tif", "source": "ESA10m_2020"}, True),
        )
        for values, should_fail in cases:
            path = _write_book({"roughness": [self._rough_row(**values)]})
            try:
                tables, warnings, base_dirs = eb.parse_workbook(path)
                errors, _ = eb.validate_tables(tables, base_dirs,
                                               query_rows=None, db=None)
            finally:
                path.unlink(missing_ok=True)
            hit = any("必须三选一" in e for e in errors)
            self.assertEqual(hit, should_fail, (values, errors))
            if not should_fail:
                self.assertEqual(errors, [], values)

    def test_sheet_name_normalization(self):
        """sheet 名字大小写与空白归一。"""
        row = ["SiteA", "WT", "ESA10m_2020", None, None, None, None, None, None, None]
        path = _write_book({" Roughness ": [row]})
        try:
            tables, _, _ = eb.parse_workbook(path)
            self.assertIn("roughness", tables)
            self.assertEqual(len(tables["roughness"]), 1)
            self.assertEqual(tables["roughness"][0]["site"], "SiteA")
            self.assertEqual(tables["roughness"][0]["source"], "ESA10m_2020")
        finally:
            path.unlink(missing_ok=True)

    def test_cross_sheet_site_dependency_checked(self):
        """当 roughness 中的 site 不在 site sheet 中且在数据库缺失时报 missing 错误。"""
        row = ["NonExistentSite", "WT", "ESA10m_2020", None, None, None, None, None, None, None]
        path = _write_book({"roughness": [row]})
        try:
            tables, _, base_dirs = eb.parse_workbook(path)
            # mock 探针查询为 missing (0)
            errors, _ = eb.validate_tables(
                tables, base_dirs,
                query_rows=lambda db, sql: [["0"]],
                db="MUPLocalDb_verify"
            )
            self.assertTrue(any("不在 site sheet 且库内查不到" in e for e in errors), errors)
        finally:
            path.unlink(missing_ok=True)


if __name__ == "__main__":
    unittest.main()
