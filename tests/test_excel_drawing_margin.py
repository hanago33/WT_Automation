# encoding: utf-8
"""绘图框四角到站点内圆的余量预检（2026-12-03）契约。

背景：内网综合4 现场余量只有 19 m（计算域正方形按步长内缩取整产生），排障时
反复被怀疑。用户口径：默认推导留 ≥200 m；输入期对旧/手改工作簿提前提示。

判定：余量 = site 页 Radius − max(四角到站点中心的距离)，取该站所有 mapping
行并集。**只 warning，不拦链**——余量为正时 MUP 的 IsInsideCircle 判据完全
合法；负余量仍由写者/高程硬拒。
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import mup_excel_build as eb  # noqa: E402

SITE = "站点A"
CENTER_X = 40533200.0
CENTER_Y = 4971260.0
HALF = 5200.0          # 10400 m 正方形 → 四角到中心 7353.911 m
FAR = (HALF ** 2 + HALF ** 2) ** 0.5


def _site(radius, cx=CENTER_X, cy=CENTER_Y):
    return {"name": SITE, "_row": 2, "center-x": cx, "center-y": cy,
            "radius": radius}


def _mapping(nw_x=CENTER_X - HALF, nw_y=CENTER_Y + HALF,
             se_x=CENTER_X + HALF, se_y=CENTER_Y - HALF, site=SITE):
    return {"_row": 2, "site": site, "nw-x": nw_x, "nw-y": nw_y,
            "se-x": se_x, "se-y": se_y}


def _tables(site_row, mapping=None):
    return {"site": [site_row], "mapping": [mapping or _mapping()]}


class DrawingMarginTest(unittest.TestCase):
    def test_19m_margin_warns_with_site_and_recommended_value(self):
        warnings = []
        eb.validate_drawing_margin(
            _tables(_site(FAR + 19.0)), warnings)
        self.assertEqual(len(warnings), 1, warnings)
        self.assertIn(SITE, warnings[0])
        self.assertIn("19.0 m", warnings[0])
        self.assertIn("200", warnings[0])
        self.assertIn("建议", warnings[0])
        # 必须写明几何仍合法，避免把提示误读成失败判据
        self.assertIn("几何仍合法", warnings[0])

    def test_200m_margin_is_quiet(self):
        warnings = []
        eb.validate_drawing_margin(_tables(_site(FAR + 200.0)), warnings)
        self.assertEqual(warnings, [])

    def test_negative_margin_warns_engine_will_reject(self):
        warnings = []
        eb.validate_drawing_margin(_tables(_site(FAR - 10.0)), warnings)
        self.assertEqual(len(warnings), 1, warnings)
        self.assertIn("四角已超出", warnings[0])
        self.assertIn("IsInsideCircle", warnings[0])

    def test_missing_site_geometry_is_unknown_not_judged(self):
        """既有站点重跑只写名字：输入期不猜，交给派发前的 Sites.Radius 证据面。"""
        warnings = []
        eb.validate_drawing_margin(
            _tables({"name": SITE, "_row": 2}), warnings)
        self.assertEqual(warnings, [])

    def test_no_mapping_row_is_quiet(self):
        warnings = []
        eb.validate_drawing_margin({"site": [_site(FAR + 19.0)]}, warnings)
        self.assertEqual(warnings, [])

    def test_margin_is_computed_from_mapping_union(self):
        """多张绘图取并集：最大的那张决定四角最远距离。"""
        tables = _tables(_site(FAR + 200.0), _mapping())
        # 外扩 50 m（四角距离 7424.6 m）；半径 7553.9 m → 余量 129.3 m < 200
        tables["mapping"].append(_mapping(
            site=SITE, nw_x=CENTER_X - HALF - 50, nw_y=CENTER_Y + HALF + 50,
            se_x=CENTER_X + HALF + 50, se_y=CENTER_Y - HALF - 50))
        warnings = []
        eb.validate_drawing_margin(tables, warnings)
        self.assertEqual(len(warnings), 1, warnings)
        self.assertIn("四角离内圆仅", warnings[0])


if __name__ == "__main__":
    unittest.main()
