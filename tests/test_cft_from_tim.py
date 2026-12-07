# -*- coding: utf-8 -*-
"""无 CFT信息.txt 时由 TIM 表头合成 mastEntries + 显式写盘。

覆盖：
  1. TIM 头（经纬度/海拔）+ 测量高度 → summary["masts"] / runtime_config；
  2. 两种 TIM 表头（Windographer 通道名 / 可读 Speed 180 m）；
  3. 缺经纬度时保留条目、notes 说明，由下游 fail-closed；
  4. 项目已有 CFT信息.txt 时文件优先，不合成的 TIM 覆盖；
  5. write_cft_info_file 的默认不覆盖、覆盖前备份、回读一致。
"""
import os
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import wt_project_workdir_parser as P  # noqa: E402


def _write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(text)


def _make_project():
    tmp = tempfile.mkdtemp(prefix="mup_cft_tim_")
    input_dir = os.path.join(tmp, "03-WT输入")
    os.makedirs(os.path.join(input_dir, "01-测风塔及机位点坐标"), exist_ok=True)
    os.makedirs(os.path.join(input_dir, "03-测风塔数据"), exist_ok=True)
    return tmp, input_dir


def _tim_text(lat="39.20", lon="121.50", elev="1250.0", channel=None):
    lines = []
    if lat:
        lines.append("Latitude = N {}".format(lat))
    if lon:
        lines.append("Longitude = E {}".format(lon))
    if elev:
        lines.append("Elevation = {}".format(elev))
    lines.append("Date/Time,{}".format(
        channel or "Ch2_Anem_180.00m_SE_Avg_m/s"))
    lines.append("2024-01-01 00:00,1.0")
    return "\n".join(lines) + "\n"


def _add_tim(input_dir, mast, text=None):
    _write(os.path.join(input_dir, "03-测风塔数据", mast,
                        "{}_20240101-tim.txt".format(mast)),
           text if text is not None else _tim_text())


class CftFromTimSynthesisTests(unittest.TestCase):

    def setUp(self):
        self.tmp, self.input_dir = _make_project()
        self.addCleanup(lambda: shutil.rmtree(self.tmp, ignore_errors=True))

    def test_summary_synthesizes_lat_lon_elev_and_measure_height(self):
        _add_tim(self.input_dir, "C2536")
        summary = P.summarize_project_work_dir(self.tmp)
        self.assertIsNotNone(summary)
        self.assertEqual(summary["cft_info_source"], "tim")
        self.assertEqual(summary["cft_info_file"], "")
        masts = summary["masts"]
        self.assertEqual([m["mastName"] for m in masts], ["C2536"])
        entry = masts[0]
        self.assertEqual(entry["latitude"], "39.20")
        self.assertEqual(entry["longitude"], "121.50")
        self.assertEqual(entry["elevation"], "1250.0")
        self.assertEqual(entry["hubHeight"], "180")
        self.assertEqual(entry["sourceKind"], "tim")
        # mast_data 也应按合成后的塔名找到 tim
        self.assertEqual(os.path.basename(summary["mast_data"][0]["tim"]),
                         "C2536_20240101-tim.txt")

    def test_runtime_config_gets_same_entry_set(self):
        _add_tim(self.input_dir, "C2536")
        result = P.parse_project_work_dir(self.tmp)
        rc = result["runtime_config"]
        self.assertEqual(rc.get("cftInfoSource"), "tim")
        self.assertEqual(rc.get("cftInfoPath", ""), "")
        self.assertEqual(len(rc.get("mastEntries") or []), 1)
        self.assertEqual(rc.get("latitude"), "39.20")
        self.assertEqual(rc.get("hubHeight"), "180")
        self.assertEqual(rc.get("meteoName"), "C2536_180_Auto")

    def test_readable_speed_header_height(self):
        _add_tim(self.input_dir, "CS1802", _tim_text(
            lat="30.10", lon="110.20", elev="800",
            channel="Speed 180 m Synthesized Revised [m/s]"))
        summary = P.summarize_project_work_dir(self.tmp)
        self.assertEqual(summary["masts"][0]["hubHeight"], "180")

    def test_multiple_masts_keep_their_own_headers(self):
        _add_tim(self.input_dir, "C2536")
        _add_tim(self.input_dir, "W2512960", _tim_text(
            lat="39.30", lon="121.60", elev="1260.0",
            channel="Ch2_Anem_140.00m_SE_Avg_m/s"))
        summary = P.summarize_project_work_dir(self.tmp)
        heights = {m["mastName"]: m["hubHeight"] for m in summary["masts"]}
        self.assertEqual(heights, {"C2536": "180", "W2512960": "140"})
        self.assertEqual(len(summary["mast_data"]), 2)

    def test_missing_lat_lon_keeps_entry_and_note(self):
        _add_tim(self.input_dir, "C2536", _tim_text(lat="", lon=""))
        summary = P.summarize_project_work_dir(self.tmp)
        entry = summary["masts"][0]
        self.assertEqual(entry["latitude"], "")
        self.assertEqual(entry["longitude"], "")
        self.assertTrue(any("经纬度" in note for note in summary["cft_info_notes"]))

    def test_multi_height_files_use_highest_for_cft_but_low_for_weather(self):
        # 多高度导出：气象数据文件沿用 A4 的最低高度（10m 参考风），但 CFT 塔高
        # 必须取最高测量高度（塔顶 100m），否则会把 10m 写成塔高。
        mast_dir = os.path.join(self.input_dir, "03-测风塔数据", "C2536")
        _write(os.path.join(mast_dir, "C2536-10m-tim.txt"),
               _tim_text(channel="Ch2_Anem_10.00m_SE_Avg_m/s"))
        _write(os.path.join(mast_dir, "C2536-100m-tim.txt"),
               _tim_text(channel="Ch2_Anem_100.00m_SE_Avg_m/s"))
        summary = P.summarize_project_work_dir(self.tmp)
        entry = summary["masts"][0]
        self.assertEqual(entry["hubHeight"], "100")
        self.assertTrue(entry["source"].endswith("100m-tim.txt"))
        self.assertTrue(summary["mast_data"][0]["tim"].endswith("10m-tim.txt"))

    def test_no_tim_does_not_invent_masts(self):
        _write(os.path.join(self.input_dir, "01-测风塔及机位点坐标",
                            "JWD_CGCS2000 40.txt"),
               "140_F01 40531472.003122 4970291.071674 140\n")
        summary = P.summarize_project_work_dir(self.tmp)
        self.assertEqual(summary["cft_info_source"], "")
        self.assertEqual(summary["masts"], [])

    def test_existing_cft_file_wins_over_tim(self):
        _write(os.path.join(self.input_dir, "01-测风塔及机位点坐标",
                            "CFT信息.txt"),
               "C2536 120.00 38.00 1000 140 40530000.0 4972000.0\n")
        _add_tim(self.input_dir, "C2536")
        summary = P.summarize_project_work_dir(self.tmp)
        self.assertEqual(summary["cft_info_source"], "file")
        self.assertTrue(summary["cft_info_file"].endswith("CFT信息.txt"))
        self.assertEqual(summary["masts"][0]["longitude"], "120.00")
        self.assertEqual(summary["masts"][0]["hubHeight"], "140")


class WriteCftInfoFileTests(unittest.TestCase):

    def setUp(self):
        self.tmp, self.input_dir = _make_project()
        self.addCleanup(lambda: shutil.rmtree(self.tmp, ignore_errors=True))
        _add_tim(self.input_dir, "C2536")

    def _entries(self):
        summary = P.summarize_project_work_dir(self.tmp)
        return summary["masts"]

    def test_write_roundtrip(self):
        result = P.write_cft_info_file(self.tmp, entries=self._entries())
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["entries"], 1)
        self.assertTrue(os.path.isfile(result["path"]))
        parsed = P._parse_cft_info_file(result["path"])
        self.assertEqual(parsed[0]["mastName"], "C2536")
        self.assertEqual(parsed[0]["longitude"], "121.50")
        self.assertEqual(parsed[0]["latitude"], "39.20")
        self.assertEqual(parsed[0]["elevation"], "1250.0")
        self.assertEqual(parsed[0]["hubHeight"], "180")

    def test_refuses_overwrite_by_default(self):
        first = P.write_cft_info_file(self.tmp, entries=self._entries())
        with open(first["path"], "rb") as handle:
            before = handle.read()
        again = P.write_cft_info_file(self.tmp, entries=self._entries())
        self.assertFalse(again["ok"])
        self.assertEqual(again["reason"], "exists")
        with open(first["path"], "rb") as handle:
            self.assertEqual(handle.read(), before)

    def test_overwrite_makes_backup(self):
        first = P.write_cft_info_file(self.tmp, entries=self._entries())
        again = P.write_cft_info_file(self.tmp, entries=self._entries(),
                                      overwrite=True)
        self.assertTrue(again["ok"], again)
        self.assertTrue(again["backup"])
        self.assertTrue(os.path.isfile(again["backup"]))
        self.assertEqual(again["path"], first["path"])

    def test_writer_can_synthesize_from_project(self):
        result = P.write_cft_info_file(self.tmp)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["entries"], 1)
        self.assertTrue(result["path"].endswith("CFT信息.txt"))


if __name__ == "__main__":
    unittest.main()