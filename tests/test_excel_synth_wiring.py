# encoding: utf-8
"""综合写者新参数的 Excel/Launcher 接线测试（2026-11-13，分支 hanago33/mup-excel-synth-wiring）。

覆盖（对应 docs/09-规范与手册/综合写者三态与多塔.md §6.1/§6.2）：
1. 三态布尔：true/false/空 → --x / --no-x / 不传（_flag_tristate + build_argv + parse_workbook）；
2. 每塔映射列：单条/多条/空项 BuildError/空单元格不传，argv 顺序=单元格顺序，
   值保留原样文本；编排器不复制写者的重复/存在性校验。

全程 mock：不起子进程、不连库、不触 GUI/HASP、不实跑计算；工作簿用 openpyxl 现造。
"""
import os
import sys
import tempfile
from pathlib import Path

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import mup_excel_build as eb  # noqa: E402


TRISTATE_COLUMNS = eb.TRISTATE_BOOL_COLUMNS


def _synth_argv(row):
    return eb.build_argv("synthesis", [row], "MUPLocalDb_verify", False, None,
                         [Path(".")], None, None)[0]


# --- 三态布尔 -----------------------------------------------------------------

def test_flag_tristate_three_values():
    for name in TRISTATE_COLUMNS:
        on, off = [], []
        eb._flag_tristate(on, name, True)
        eb._flag_tristate(off, name, False)
        assert on == ["--" + name]
        assert off == ["--no-" + name]
        for empty in (None, ""):
            argv = []
            eb._flag_tristate(argv, name, empty)
            assert argv == []


def test_build_argv_tristate_true_false_and_omitted():
    # 三个开关给满三种取值；argv 里分别出现 --x / --no-x / 两者皆无。
    row = {
        "site": "DEMO", "name": "三态样例",
        "use-turbulence": True, "compute-profiles": False,
        "compute-temporal": None,
    }
    argv = _synth_argv(row)
    assert "--use-turbulence" in argv and "--no-use-turbulence" not in argv
    assert "--no-compute-profiles" in argv and "--compute-profiles" not in argv
    assert "--compute-temporal" not in argv and "--no-compute-temporal" not in argv


def test_build_argv_all_five_tristate_false_keeps_no_flag():
    # 5 个开关全部显式 false → 各发 --no-*（true / 留空 的代表性组合见上）。
    row = {"site": "DEMO", "name": "全关样例"}
    row.update({column: False for column in TRISTATE_COLUMNS})
    argv = _synth_argv(row)
    for column in TRISTATE_COLUMNS:
        assert "--no-" + column in argv
        assert "--" + column not in argv


def test_parse_workbook_bool_distinguishes_false_from_empty():
    """parse_workbook 的 bool 列必须 false→False、空→None（三态依赖这一层）。"""
    headers = list(eb.SYNTHESIS_COLUMNS)
    values = [None] * len(headers)
    values[headers.index("site")] = "DEMO"
    values[headers.index("name")] = "解析样例"
    values[headers.index("seed")] = True
    values[headers.index("use-turbulence")] = "true"
    values[headers.index("compute-profiles")] = "false"
    # compute-wake 留空（None）
    import openpyxl
    book = openpyxl.Workbook()
    ws = book.create_sheet(title="synthesis")
    ws.append(headers)
    ws.append(values)
    fd, path = tempfile.mkstemp(suffix=".xlsx")
    os.close(fd)
    book.save(path)
    book.close()
    try:
        tables, _warnings, _base_dirs = eb.parse_workbook(Path(path))
    finally:
        os.unlink(path)
    row = tables["synthesis"][0]
    assert row["use-turbulence"] is True
    assert row["compute-profiles"] is False
    assert row["compute-wake"] is None
    argv = _synth_argv(row)
    assert "--use-turbulence" in argv
    assert "--no-compute-profiles" in argv
    assert "--compute-wake" not in argv and "--no-compute-wake" not in argv


def test_legacy_bool_flags_keep_flag_bool_semantics():
    """replace 等没有 --no-* 的旗仍走 _flag_bool：false/空 都不发旗，绝不发 --no-*。"""
    row = {"name": "PROJ", "replace": False}
    argv = eb.build_argv("project", [row], "MUPLocalDb_verify", False, None,
                         [Path(".")], None, None)[0]
    assert "--replace" not in argv and "--no-replace" not in argv


# --- 每塔映射列 ----------------------------------------------------------------

def test_element_types_single_and_multiple_in_cell_order():
    single = _synth_argv({"element-types": "W1=WT_A"})
    assert single.count("--element-type") == 1
    assert single[single.index("--element-type") + 1] == "W1=WT_A"

    multi = _synth_argv({"element-types": "W1=WT_A;W2=WT_B"})
    first = multi.index("--element-type")
    assert multi[first + 1] == "W1=WT_A"
    assert multi[first + 2] == "--element-type"
    assert multi[first + 3] == "W2=WT_B"
    assert multi.count("--element-type") == 2


def test_all_five_mapping_columns_repeat_flags_in_order():
    row = {
        "element-types": "W1=WT_A;W2=WT_B",
        "element-climatology": "W1=M1_80m;W2=M2_80m",
        "element-height": "W1=80;W2=100",
        "element-use-turbulence": "W1=true;W2=false",
        "temporal-elements": "W1;W2",
    }
    argv = _synth_argv(row)
    # 每列的重复 flag 按单元格从左到右出现，值保留原样文本（true/false 不做布尔归一）。
    assert argv[argv.index("--element-type") + 1:][0] == "W1=WT_A"
    assert argv[argv.index("--element-type") + 3] == "W2=WT_B"
    assert argv[argv.index("--element-climatology") + 1] == "W1=M1_80m"
    assert argv[argv.index("--element-climatology") + 3] == "W2=M2_80m"
    assert argv[argv.index("--element-height") + 1] == "W1=80"
    assert argv[argv.index("--element-height") + 3] == "W2=100"
    assert argv[argv.index("--element-use-turbulence") + 1] == "W1=true"
    assert argv[argv.index("--element-use-turbulence") + 3] == "W2=false"
    assert argv[argv.index("--temporal-element") + 1] == "W1"
    assert argv[argv.index("--temporal-element") + 3] == "W2"


def test_empty_mapping_cells_send_no_flags():
    argv = _synth_argv({"site": "DEMO", "name": "空映射样例"})
    for flag in ("--element-type", "--element-climatology", "--element-height",
                 "--element-use-turbulence", "--temporal-element"):
        assert flag not in argv


@pytest.mark.parametrize("raw", ["W1=WT_A;;W2=WT_B", "W1=WT_A; ;W2=WT_B", ";", " ;; "])
def test_blank_item_is_build_error(raw):
    with pytest.raises(eb.BuildError, match="element-types"):
        _synth_argv({"element-types": raw})
    with pytest.raises(eb.BuildError, match="temporal-elements"):
        _synth_argv({"temporal-elements": raw})


def test_mapping_validation_left_to_writer():
    """重复/未知选择器/缺 = 都是写者 owner：编排器原样搬运，不复制第二套判定。"""
    row = {"element-types": "W1=WT_A;W1=WT_A", "element-height": "W1=not-a-number",
           "element-use-turbulence": "W1=maybe"}
    argv = _synth_argv(row)
    assert argv.count("--element-type") == 2
    assert argv[argv.index("--element-height") + 1] == "W1=not-a-number"
    assert argv[argv.index("--element-use-turbulence") + 1] == "W1=maybe"


# Launcher 侧「高级映射」解析的测试见 tests/test_launcher_synth_mapping.py（§6.3）。
