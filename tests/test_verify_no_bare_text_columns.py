# encoding: utf-8
"""P0-5 同族防回归：写后校验（_verify）的 SELECT 不得取裸用户文本列。

防的模式：用户可输文本（Name/Label/Description/Title/DisplayName/FileName/Path/
GroupName/ValueName 等）以裸列形式进 sqlcmd 的 `|` 分列输出通道 → 值里的 `|` 把
一行拆成多段 → 后续列全体错位 → 数值解析炸掉或判等假失败 → 假校验/误自动回滚。

判等证据必须改走两条安全通道之一（P0-5 原则）：
  · 库内判等回 0/1：`mw._sql_text_eq(column, value)`；
  · hex 通道：`CONVERT(varbinary(max), col)` + `DATALENGTH` 完整性断言。

检测器设计（刻意保守，避免对合法 SQL 误报）：
  · 只检查**最外层 SELECT 的列清单**（按顶层逗号切分、顶层 FROM 截断、跳过字符串
    字面量）——WHERE 里的 `IN (SELECT Label FROM ...)` 之类输入侧子查询不算裸列；
  · 列项先剥掉全部括号组再判：`CASE WHEN Label = ... THEN 1 ELSE 0 END`（_sql_text_eq
    展开形状）与 `CONVERT(varbinary(max), Label)`（hex 通道）都剥不出裸列名；
  · 只有「剥完括号后整个列项恰好是一个裸列名」才判裸列，显式登记模块清单见
    REGISTERED_VERIFIES（新写后校验实现必须在此登记）。
"""
import os
import re
import sys
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import mup_weather_import as mw
import mup_element_import as el
import mup_mapping_import as mp
import mup_site_import as si
import mup_project_import as pj
import mup_lu_import as lu
import mup_turbine_import as tb
import mup_cfd_import as cfd
import mup_terrain_import as tn
import mup_synthesis_import as sy
import mup_excel_build as eb


DB = "MUPLocalDb_verify_shape"

USER_TEXT_COLUMNS = {"name", "label", "description", "title", "displayname",
                     "filename", "path", "groupname", "valuename"}


def _strip_parenthesized(text: str) -> str:
    out: list[str] = []
    depth = 0
    for ch in text:
        if ch == "(":
            depth += 1
        elif ch == ")":
            if depth:
                depth -= 1
        elif depth == 0:
            out.append(ch)
    return "".join(out)


def _outer_select_items(sql: str) -> list[str]:
    m = None
    for m in __import__("re").finditer(r"\bSELECT\b", sql, __import__("re").I):
        break
    if m is None:
        return []
    i, n = m.end(), len(sql)
    items: list[str] = []
    buf: list[str] = []
    depth = 0
    while i < n:
        ch = sql[i]
        if ch == "'":                       # 字符串字面量整体跳过（含 '' 转义）
            j = i + 1
            while j < n:
                if sql[j] == "'":
                    if j + 1 < n and sql[j + 1] == "'":
                        j += 2
                        continue
                    break
                j += 1
            buf.append(sql[i:j + 1])
            i = j + 1
            continue
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        elif depth == 0:
            if ch == ",":
                items.append("".join(buf))
                buf = []
                i += 1
                continue
            tail = sql[i:i + 5]
            if tail[:4].upper() == "FROM" and (len(tail) == 4 or tail[4].isspace()):
                break
        buf.append(ch)
        i += 1
    items.append("".join(buf))
    return items


def bare_user_text_columns(sql: str) -> list[str]:
    """返回最外层 SELECT 里裸选出的用户文本列项（应为空）。"""
    flagged = []
    for item in _outer_select_items(sql):
        residue = _strip_parenthesized(item).strip()
        m = re.fullmatch(r"(?:\w+\.)?(\w+)", residue, re.I)
        if m and m.group(1).lower() in USER_TEXT_COLUMNS:
            flagged.append(" ".join(item.split()))
        # ISNULL/COALESCE(col, …) 同样是**裸文本列**（只是套了个函数壳）：
        # 值里的 `|` 照样会把 sqlcmd 的输出行拆成多段 → 后续列全体错位。
        # 只有经过 REPLACE(…,'|','¦') 净化通道的列项才安全（净化后不再按 `|` 分列）。
        m2 = re.match(r"^\s*(?:ISNULL|COALESCE)\s*\(\s*(?:\w+\.)?(\w+)\s*,",
                      item, re.I)
        if m2 and m2.group(1).lower() in USER_TEXT_COLUMNS:
            flagged.append(" ".join(item.split()))
        # CAST/CONVERT 转回文本类型仍要过输出文本通道（P0-5 同族）：hex 通道只允许
        # CONVERT(varbinary(max), col)，其余文本类型转换里出现用户文本列也算裸列。
        if re.match(r"^(CAST|CONVERT)\b", residue, re.I):
            goes_to_text = bool(
                re.search(r"AS\s+(n?varchar|nchar|char|text)\b", item, re.I)
                or re.match(r"CONVERT\s*\(\s*(n?varchar|nchar|char|text)\b",
                            item.strip()[8:], re.I))
            has_user_col = re.search(
                r"\b(?:\w+\.)?(%s)\b" % "|".join(sorted(USER_TEXT_COLUMNS)),
                item, re.I)
            if goes_to_text and has_user_col:
                flagged.append(" ".join(item.split()))
    return flagged


def _capture_sqls(owner, rows=None, attr="_query_rows"):
    """把 owner 模块的 _query_rows/_rows 换成「记录 SQL + 按序吐预设行」的假读通道。"""
    captured: list[str] = []
    seq = list(rows or [])

    def fake(db, sql, *args, **kwargs):
        captured.append(sql)
        return seq.pop(0) if seq else []

    return mock.patch.object(owner, attr, side_effect=fake), captured


def _run(verify, plan, pats, captured):
    with pats:
        try:
            verify(DB, plan)
        except Exception:
            # 防回归断言只钉 SQL 形状；回读行是假的，verify 半途失败/异常都无所谓。
            pass


def _terrain_verify_with_vault():
    # tn._verify 的签名带 vault_root：包一层，让登记表里的调用形状统一成 (db, plan)。
    vault = Path(os.environ.get("TEMP", ".")) / "no_such_vault_dir_xyz"
    return lambda db, plan: tn._verify(db, plan, vault)


class TestDetector(unittest.TestCase):
    """检测器自证：既不能漏（裸列必报），也不能误报（判等/hex/子查询不报）。"""

    def test_flags_bare_columns(self):
        for sql in ("SELECT Label, Discriminator FROM t;",
                    "SELECT e.Label, e.State FROM dbo.Elements e;",
                    "SELECT Name , Description FROM dbo.Sites;",
                    "SELECT CAST(Label AS varchar(50)) FROM t;"):
            self.assertTrue(bare_user_text_columns(sql), sql)

    def test_does_not_flag_safe_shapes(self):
        eq = "SELECT State, CASE WHEN Label = N'x' THEN 1 ELSE 0 END FROM t;"
        self.assertFalse(bare_user_text_columns(eq))
        hexed = ("SELECT CONVERT(varbinary(max), Label), DATALENGTH(Label) FROM t;")
        self.assertFalse(bare_user_text_columns(hexed))
        subq = ("SELECT Id, CenterX FROM dbo.Sites WHERE Name IN "
                "(SELECT Label FROM dbo.Elements WHERE Parent_Id=N'x');")
        self.assertFalse(bare_user_text_columns(subq))


class TestRegisteredVerifiesSelectNoBareTextColumns(unittest.TestCase):
    """显式登记清单：每个写后校验实现传给读通道的 SQL 都不得含裸用户文本列。

    mup_synthesis_import 的两条 verify 也已登记；mup_terrain_import._verify_stream
    同样登记（其 ParentName/AttributName 走 CAST 且写入端恒 NULL，非用户可输通道，
    剥括号后不判裸列）。
    """

    def _element_plan(self):
        return el.ElementPlan(
            site_id="site-1", site_name="test", case_id="case-1", config_id="cfg-1",
            config_name="CaseElementConfiguration",
            elements=[
                {"id": "e1", "kind": "mast", "label": "塔|甲", "x": 1.0, "y": 2.0,
                 "z": 3.0, "discriminator": el.DISC_MAST, "vp_id": None, "vp": None},
                {"id": "e2", "kind": "turbine", "label": "机|乙", "x": 4.0, "y": 5.0,
                 "z": 6.0, "discriminator": el.DISC_TURBINE, "vp_id": "vp1",
                 "vp": (20.0, 200.0, 20.0)},
            ])

    def _mapping_plan(self):
        return mp.MappingPlan(
            spec=mp.MappingSpec(site="站点|甲", nw_x=1.0, nw_y=2.0, se_x=3.0, se_y=4.0,
                                height=125.0),
            element_id="el-1", site_id="site-1", case_id="case-1",
            configuration_id="cfg-1", label="绘图|乙", nb_step_x=3, nb_step_y=2,
            origin_x=1.0, origin_y=4.0, link_configuration=True)

    def _site_plan(self):
        return si.SitePlan(spec=si.SiteSpec(name="站点|甲", description="描述|乙"),
                           site_id="site-1", case_id="case-1", config_id="cfg-1",
                           owner_id="owner-1", sql="", rollback_sql="")

    def _project_plan(self):
        return pj.ProjectPlan(spec=pj.ProjectSpec(name="工程|甲"),
                              project_id="p-1", owner_id="owner-1",
                              sql="", rollback_sql="")

    def _lu_plan(self):
        return lu.WritePlan(
            spec=lu.LUSpec(template_name="模板|甲"), parameters_id="p-1",
            analysis_id=None,
            items=[lu.LUItem(group_name="组|甲", group_position=1, value_name="值|乙",
                             value_position=1, value_type=lu.VALUE_TYPE_PRODUCTION,
                             value=1.0, is_computed=True, item_id="i-1")],
            sql="", rollback_sql="")

    def _weather_plan(self):
        return mw.WritePlan(
            spec=None, climatology_id="cl-1", height_id="h-1", stability_id="s-1",
            freq_id="f-1", turb_id="t-1", tisd_id="d-1", ts_id="ts-1", file_id="f-1",
            blobs=mw.MatrixBlobs(), tim_path=None, tim_bytes=None, owner_id="o-1",
            period_begin=datetime(2026, 1, 1), period_end=datetime(2026, 2, 1))

    def _weather_multi_plan(self):
        return mw.MultiWritePlan(
            spec=None, climatology_id="cl-1", owner_id="o-1", height_plans=[],
            period_begin=datetime(2026, 1, 1), period_end=datetime(2026, 2, 1))

    def _turbine_plan(self):
        return tb.WritePlan(
            spec=None, wtg=None, derived=None, air_density=1.0,
            wttype_id="w-1", design_id="d-1", cert_id="c-1", version_id="v-1",
            hub_collection_id="hc-1", document_collection_id="dc-1",
            power_coll_id="pc-1", thrust_coll_id="tc-1", noise_freq_coll_id="nf-1",
            noise_ws_coll_id="nw-1",
            # P1-11：WritePlan 改为 curves 列表（单表 = 一条），旧单数视图是只读属性。
            curves=[tb.PlannedCurve(
                air_density=1.0, version="v-1", power_curve_id="p-1",
                thrust_curve_id="t-1", power_blob=b"AB", thrust_blob=b"CD")],
            owner_id="o-1")

    def _curtailment_plan(self):
        rule = tb.CurtailmentRule(
            name="限|甲", condition=tb.CurtailmentCondition(datasense=44, operator=4,
                                                            value_min=5.0),
            rule_id="r-1", condition_id="c-1", operation_mode_id="o-1")
        return tb.CurtailmentPlan(analysis_id="a-1", element_ids=["e-1"],
                                  rules=[rule], sql="", rollback_sql="")

    def _cfd_plan(self):
        return cfd.CfdPlan(
            spec=None, site_id="site-1", case_id="case-1",
            rows=[{"cfd_id": "cfd-1", "direction": 1, "stability": 2,
                   "computation_id": "co-1"}],
            atlas_rows=[], blob=b"x", blob_sha="S", template_source="",
            template_cfd_id="", stability=2)

    def _terrain_plan(self):
        meta = tn.GeoTiffMeta(path=Path("样例|甲.tif"), size_bytes=1, md5=b"\0" * 16,
                              width=1, height=1, bits_per_sample=None,
                              sample_format=None, compression=None, is_tiled=False)
        return tn.WritePlan(spec=tn.TerrainSpec(terrain_name="地形|甲"),
                            meta=meta, file_id="f-1", geodata_id="g-1",
                            display_name="样例.tif", vault_rel_path="Orography\\样例.tif",
                            footprint="{}", epsg=4531, owner_id="o-1")

    def _stream_plan(self):
        return tn.StreamMountPlan(
            spec=tn.StreamMountSpec(site="DEMO", stream="NASADEM30m"),
            env_id="env-1", ds_id="ds-1", site_id="site-1", site_name="DEMO",
            case_id="case-1", case_name="WT", ogc_stream_id="og-1",
            ogc_idogc="", ogc_display_name="NASADEM30m")

    def _synthesis_plan(self):
        return SimpleNamespace(
            analysis_id="a-1", computation_object_id="co-1", case_id="case-1",
            climato_config_ids=[], climato_config_id="cc-1", name="综合|甲",
            synthesis_number=1, element_count=0, cpm_insert_count=0, cfd_count=0,
            wt_type_count=0, temporal_config_ids=[], extreme_wind_ignore_cfd_ids=[],
            surface_zone_ids=[], configuration_id="cfg-1", climatology_rows=[],
            spec=None, mode="clone")

    def _cases(self):
        return [
            ("mup_element_import._verify", el._verify, self._element_plan(),
             mw, "_query_rows", []),
            ("mup_mapping_import._verify", mp._verify, self._mapping_plan(),
             mw, "_query_rows", []),
            ("mup_site_import._verify", si._verify, self._site_plan(),
             mw, "_query_rows", []),
            ("mup_project_import._verify", pj._verify, self._project_plan(),
             mw, "_query_rows", []),
            ("mup_lu_import._verify", lu._verify, self._lu_plan(),
             lu, "_query_rows", []),
            ("mup_weather_import._verify", mw._verify, self._weather_plan(),
             mw, "_query_rows", []),
            ("mup_weather_import._verify_multi", mw._verify_multi,
             self._weather_multi_plan(), mw, "_query_rows", []),
            ("mup_turbine_import._verify", tb._verify, self._turbine_plan(),
             tb, "_query_rows", [[[1, 1, 1, 1, 1, 1, 4, 2, 2, 2]], [["1", "1"]]]),
            ("mup_turbine_import._verify_curtailment", tb._verify_curtailment,
             self._curtailment_plan(), tb, "_query_rows", []),
            ("mup_cfd_import._verify", cfd._verify, self._cfd_plan(),
             mw, "_query_rows", []),
            ("mup_terrain_import._verify", _terrain_verify_with_vault(),
             self._terrain_plan(), mw, "_query_rows",
             [[[1, 1, 1, 16, 1, 1, 1, 1, 1, 1, 1]]]),
            ("mup_terrain_import._verify_stream", tn._verify_stream,
             self._stream_plan(), mw, "_query_rows", []),
            ("mup_synthesis_import._verify", sy._verify, self._synthesis_plan(),
             sy, "_rows", []),
            ("mup_synthesis_import._verify_seed", sy._verify_seed,
             self._synthesis_plan(), sy, "_rows", []),
        ]

    def test_no_registered_verify_selects_bare_user_text_columns(self):
        checked = 0
        for name, verify, plan, owner, attr, rows in self._cases():
            pats, captured = _capture_sqls(owner, rows=rows, attr=attr)
            if attr == "_rows":
                # _rows 的假实现同样「记录 SQL + 按序吐行」
                with pats:
                    try:
                        verify(DB, plan)
                    except Exception:
                        pass
            else:
                _run(verify, plan, pats, captured)
            self.assertTrue(captured, "%s 没有发出任何 SQL（登记形状漂移？）" % name)
            for sql in captured:
                flagged = bare_user_text_columns(sql)
                self.assertEqual(
                    flagged, [],
                    "%s 的 verify SELECT 取了裸用户文本列（`|` 拆行 → 列错位 → "
                    "假校验/误回滚）：%s" % (name, flagged))
            checked += 1
        self.assertEqual(checked, 14)   # 登记清单形状漂移时立刻暴露

    def test_terrain_golden_rows_no_longer_carry_bare_text(self):
        """terrain 金样块（第二/三条查询）删列后行形状与消费端索引保持一致。"""
        plan = self._terrain_plan()
        vault = Path(os.environ.get("TEMP", ".")) / "no_such_vault_dir_xyz"
        pats, cap = _capture_sqls(mw, rows=[[[1, 1, 1, 16, 1, 1, 1, 1, 1, 1, 1]]])
        with pats:
            try:
                tn._verify(DB, plan, vault)
            except Exception:
                pass
        self.assertGreaterEqual(len(cap), 3)
        self.assertIn("SELECT RemoteStatus, Size", cap[1])
        self.assertIn("SELECT FileExtension, Nature", cap[2])
        for col in ("Path", "DisplayName", "Title", "FileName", "Description"):
            self.assertNotIn("SELECT %s, " % col, cap[1])
            self.assertNotIn("SELECT %s, " % col, cap[2])


class TestGeodataCatalogSql(unittest.TestCase):
    """资料库目录校验 SQL（W6 复审 P2-2）：Title 是用户可输文本，必须走净化通道。

    旧形状 `SELECT ..., ISNULL(g.Title,''), ...` 走 sqlcmd 的 `|` 分列通道：
    标题里的 `|` 会把一行拆成多段 → 后续列全体错位 → 目录条目解析成
    「标题只剩前半截 + 来源列串位」。净化口径与 mup_environment_library
    .sql_text_expr 同源（`|` → `¦`、去 CR/LF）。
    """

    TITLE = "TILE|A"

    def _fake_sqlcmd(self, captured, title):
        """模拟 sqlcmd 的 `|` 分列：净化过的 SQL 才会把 `|` 换成 `¦`。"""

        def _query(db, sql, *args, **kwargs):
            captured.append(sql)
            value = title.replace("|", "¦") if "N'|'" in sql else title
            return [["g-tile-a", value, "s-oro-1", ""]]

        return _query

    def test_catalog_sql_has_no_bare_text_column(self):
        sql = eb._geodata_catalog_sql(eb.GEODATA_NATURE_TERRAIN)
        self.assertEqual(bare_user_text_columns(sql), [], sql)
        # 旧形状（裸 ISNULL(g.Title,'')）必须被检测器抓住
        self.assertTrue(bare_user_text_columns(
            "SELECT ISNULL(g.Title,'') FROM dbo.GeoData g;"))

    def test_catalog_entry_with_pipe_in_title_keeps_whole_title(self):
        captured: list[str] = []
        catalog = eb.geodata_catalog(
            self._fake_sqlcmd(captured, self.TITLE),
            "MUPLocalDb_verify_shape", eb.GEODATA_NATURE_TERRAIN)
        self.assertEqual(len(catalog), 1)
        entry = catalog[0]
        self.assertEqual(entry["id"], "g-tile-a")
        # 标题被净化成 `¦`，但**整条标题仍是一个整体**（没被 `|` 拆列）
        self.assertEqual(entry["title"], "TILE¦A")
        self.assertEqual(entry["ogc_stream_id"], "s-oro-1")
        self.assertEqual(entry["file_id"], "")
        status, hit, count = eb.resolve_geodata_selector(catalog, "TILE¦A")
        self.assertEqual(status, "ok")
        self.assertEqual(count, 1)
        self.assertEqual(hit["id"], "g-tile-a")
        # 人工在 Excel 里写原始标题（含 `|`）也要命中同一条目录条目
        status, hit, count = eb.resolve_geodata_selector(catalog, "TILE|A")
        self.assertEqual(status, "ok")
        self.assertEqual(count, 1)
        self.assertEqual(hit["id"], "g-tile-a")

    def test_unsanitized_row_shape_would_break_the_catalog(self):
        """反证：未净化时 sqlcmd 把标题拆列 → 目录条目解析成错值。"""
        raw = [["g-tile-a", "TILE", "A", ""]]
        catalog = []
        for row in raw:
            cells = [eb._geodata_text(cell) for cell in list(row)]
            cells += [""] * (4 - len(cells))
            catalog.append({"id": cells[0], "title": cells[1],
                            "ogc_stream_id": cells[2], "file_id": cells[3]})
        self.assertEqual(catalog[0]["title"], "TILE")
        self.assertEqual(catalog[0]["ogc_stream_id"], "A")
        status, _hit, _count = eb.resolve_geodata_selector(catalog, "TILE¦A")
        self.assertEqual(status, "missing")


if __name__ == "__main__":
    unittest.main()
