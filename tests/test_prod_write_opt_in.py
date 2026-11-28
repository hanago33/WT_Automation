# -*- coding: utf-8 -*-
"""生产库写入的显式放行开关（--danger-write-prod）在各写者内部的契约。

缺省行为不变：生产库一律 DB_GUARD，连 SQL 都不发起。显式 allow_prod=True 后，
同一参数必须真正穿过 run/apply_plan 到达 _run_sql —— 不是只改报文的假开关
（mup_synthesis_import 的历史侧审 S-P2-1 就删过一个永不生效的假开关）。

全程 mock：_run_sql 与写后校验都注入替身，不连库、不起子进程。
"""
import os
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import mup_cfd_import as cfd  # noqa: E402
import mup_element_import as element  # noqa: E402
import mup_largepark_import as largepark  # noqa: E402
import mup_mapping_import as mapping  # noqa: E402
import mup_project_import as project  # noqa: E402
import mup_site_import as site  # noqa: E402
import mup_synthesis_import as synthesis  # noqa: E402
import mup_weather_import as mw  # noqa: E402

PROD = "MUPLocalDb"


def _ok():
    return mw.ImportResult(True, mw.ImportCode.OK, "写入并校验通过（桩）", data={})


class WriterProdOptInTests(unittest.TestCase):
    """每个写者：默认拒绝且不发 SQL；显式 allow_prod 才真正走到 _run_sql。"""

    def _exercise(self, module, plan, verify_name="_verify"):
        calls = []

        def _fake_sql(db, sql, **kwargs):
            calls.append((db, sql))
            return (True, "", "")

        with patch.object(module.mw, "_run_sql", side_effect=_fake_sql), \
                patch.object(module, verify_name, return_value=_ok()):
            denied = module.apply_plan(PROD, plan)
            self.assertFalse(denied.ok)
            self.assertEqual(denied.code, mw.ImportCode.DB_GUARD)
            self.assertIn("--danger-write-prod", denied.message)
            self.assertEqual(calls, [], "默认拒绝却发起了写库 SQL")

            allowed = module.apply_plan(PROD, plan, allow_prod=True)
            self.assertTrue(allowed.ok, allowed.message)
            self.assertEqual(len(calls), 1)
            self.assertEqual(calls[0][0], PROD)

    def test_project(self):
        self._exercise(project, SimpleNamespace(sql="-- project", rollback_sql="-- rb"))

    def test_site(self):
        self._exercise(site, SimpleNamespace(sql="-- site", rollback_sql="-- rb"))

    def test_synthesis(self):
        self._exercise(synthesis, SimpleNamespace(sql="-- synthesis", rollback_sql="-- rb"))

    def test_element(self):
        self._exercise(element, SimpleNamespace(sql="-- element", rollback_sql="-- rb"))

    def test_mapping(self):
        self._exercise(mapping, SimpleNamespace(sql="-- mapping", rollback_sql="-- rb"))

    def test_cfd(self):
        self._exercise(cfd, SimpleNamespace(sql="-- cfd", rollback_sql="-- rb"))

    def test_largepark(self):
        plan = SimpleNamespace(sql="-- largepark", rollback_sql="-- rb",
                               file_plan=None, wra_name="综合1",
                               spec=SimpleNamespace(park_name="PARK"),
                               notes=[], to_dict=lambda: {})
        self._exercise(largepark, plan)

    def test_non_prod_still_requires_whitelist(self):
        """开关不能顺带放开副本库白名单：非生产库仍要求 *_{verify,test,sandbox}。"""
        result = project.apply_plan("MUPLocalDb_copycat",
                                    SimpleNamespace(sql="-- x", rollback_sql="-- rb"),
                                    allow_prod=True)
        self.assertFalse(result.ok)
        self.assertEqual(result.code, mw.ImportCode.DB_GUARD)
        self.assertIn("允许列表", result.message)

    def test_cli_flags_exist_and_reach_the_gate(self):
        """CLI 面必须真收 --danger-write-prod（否则编排器透传会 exit 2）。"""
        parsers = [
            project._build_parser(), site._build_parser(),
            mapping._build_parser(), cfd._build_parser(),
            synthesis._build_parser(), largepark._build_arg_parser(),
        ]
        for parser in parsers:
            action = next((a for a in parser._actions
                           if "--danger-write-prod" in a.option_strings), None)
            self.assertIsNotNone(action, parser.prog)

    def test_element_cli_no_longer_rejects_the_flag_for_element_path(self):
        """元素写入路径现在与建配置路径一样吃同一开关（旧实现直接 INPUT 拒绝）。"""
        parser = element._build_parser()
        args = parser.parse_args(["--db", PROD, "--apply", "--danger-write-prod",
                                  "--mast", "M1=1,2,80"])
        self.assertTrue(args.danger_write_prod)


if __name__ == "__main__":
    unittest.main()
