# encoding: utf-8
"""综合写者新参数的 Excel/Launcher 接线测试（2026-11-13，分支 hanago33/mup-excel-synth-wiring）。

覆盖（对应 docs/09-规范与手册/综合写者三态与多塔.md §6.1/§6.2）：
1. 三态布尔：true/false/空 → --x / --no-x / 不传（_flag_tristate + build_argv + parse_workbook）；
2. 每塔映射列：单条/多条/空项 BuildError/空单元格不传，argv 顺序=单元格顺序，
   值保留原样文本；编排器不复制写者的重复/存在性校验；
3. 克隆行填 seed-only 列 → validate_tables 静态即报（P2-2，2026-11-13），不拖到写者。

2026-11-24（W12 综合绘图默认机型）追加：
4. `mapping-types` 列（→ 逐项 `--mapping-type`）、seed-only 归属、末列约定；
5. 跨 sheet 配置名对账**告警**（不拦链）：一致不报、不一致点名两行两配置、跨站点不误报、
   no-link 行不计入、wake-mapping-computation=1 且无 mapping 行提示、fill 生成物不触发。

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


# --- 克隆行不能填 seed-only 列（P2-2，validate_tables 静态拦） ------------------

def _validate_synthesis_row(row):
    errors, _warnings = eb.validate_tables({"synthesis": [row]}, [Path(".")])
    return errors


def test_clone_row_with_seed_only_column_is_static_error():
    """审核报告原始触发样本：clone-from + element-types 必须在 validate 阶段报行号。"""
    row = {"_row": 2, "site": "DEMO", "clone-from": "综合5",
           "element-types": "W1=WT_A;W2=WT_B"}
    errors = _validate_synthesis_row(row)
    assert any("第 2 行" in e and "只在 seed 行有效" in e and "element-types" in e
               for e in errors), errors


@pytest.mark.parametrize("column", eb.SEED_ONLY_MAPPING_COLUMNS)
def test_clone_row_with_any_seed_only_column_is_named(column):
    row = {"_row": 3, "site": "DEMO", "clone-from": "综合5", column: "M1=x"}
    errors = _validate_synthesis_row(row)
    assert any(column in e and "只在 seed 行有效" in e for e in errors), (column, errors)


def test_clone_row_without_mapping_columns_has_no_seed_only_error():
    row = {"_row": 2, "site": "DEMO", "clone-from": "综合5"}
    errors = _validate_synthesis_row(row)
    assert not any("只在 seed 行有效" in e for e in errors), errors


def test_seed_row_with_mapping_columns_passes_validate():
    """seed 行用满 5 列是合法形状（seed-only 拦截只针对克隆行）。"""
    row = {"_row": 2, "site": "DEMO", "seed": True,
           "reference-climatology": "testMESO",
           "element-types": "W1=WT_A", "element-climatology": "M1=M1_80m",
           "element-height": "M1=80", "element-use-turbulence": "M1=true",
           "temporal-elements": "M1"}
    errors = _validate_synthesis_row(row)
    assert not any("只在 seed 行有效" in e for e in errors), errors


# --- P1-5 极风忽略方向 / P1-4 信任系数权重区（2026-11-13 接线） ----------------

NEW_COLUMNS = ("extreme-wind-ignore-dirs", "weighting-zone-name",
               "weighting-zone-weights", "weighting-zone-elements")


def test_new_columns_declared_as_plain_text_and_not_seed_only():
    for column in NEW_COLUMNS:
        assert column in eb.SYNTHESIS_COLUMNS
        assert eb.SYNTHESIS_COLUMNS[column]["type"] == "str"
        assert column not in eb.SEED_ONLY_MAPPING_COLUMNS


def test_extreme_wind_ignore_dirs_forwards_raw_text():
    argv = _synth_argv({"site": "DEMO", "name": "极风",
                        "extreme-wind-ignore-dirs": "22.5;45,67.5"})
    assert argv[argv.index("--extreme-wind-ignore-dirs") + 1] == "22.5;45,67.5"
    assert argv.count("--extreme-wind-ignore-dirs") == 1


def test_weighting_zone_columns_forward_raw_text_as_single_flags():
    row = {"site": "DEMO", "name": "权重区",
           "weighting-zone-name": "第一组",
           "weighting-zone-weights": "M1=1,M2=0",
           "weighting-zone-elements": "WT1,WT2"}
    argv = _synth_argv(row)
    assert argv[argv.index("--weighting-zone-name") + 1] == "第一组"
    # 写者的 --weighting-zone-* 是 append 语义、值内再按逗号/分号拆；编排器只发
    # 一条整串，不改写也不预先拆分。
    assert argv[argv.index("--weighting-zone-weights") + 1] == "M1=1,M2=0"
    assert argv[argv.index("--weighting-zone-elements") + 1] == "WT1,WT2"
    assert argv.count("--weighting-zone-weights") == 1
    assert argv.count("--weighting-zone-elements") == 1


def test_empty_new_columns_send_no_flags():
    argv = _synth_argv({"site": "DEMO", "name": "空权重"})
    for column in NEW_COLUMNS:
        assert "--" + column not in argv


def test_new_columns_survive_parse_workbook_without_rewriting():
    """raw 文本经 parse_workbook 原样落到行 dict（只 trim 首尾，内部标点不动）。"""
    import openpyxl
    headers = list(eb.SYNTHESIS_COLUMNS)
    values = [None] * len(headers)
    values[headers.index("site")] = "DEMO"
    values[headers.index("name")] = "原样转发"
    expected = {
        "extreme-wind-ignore-dirs": "22.5;45,67.5",
        "weighting-zone-name": "第一组",
        "weighting-zone-weights": "M1=1,M2=0",
        "weighting-zone-elements": "WT1, WT2",
    }
    for column, text in expected.items():
        values[headers.index(column)] = text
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
    for column, text in expected.items():
        assert row[column] == text
    argv = _synth_argv(row)
    for column, text in expected.items():
        assert argv[argv.index("--" + column) + 1] == text


def test_clone_row_with_new_columns_passes_seed_only_gate():
    """4 列不是 seed-only：克隆行填它们不触发「只在 seed 行有效」静态拦截。

    真正的语义（clone 源有组时禁显式权重区、开关关闭时禁非空忽略方向）归写者
    spec.validate()/build，编排器不复制第二套判定。
    """
    row = {"_row": 2, "site": "DEMO", "clone-from": "综合5",
           "extreme-wind-ignore-dirs": "22.5",
           "weighting-zone-name": "第一组",
           "weighting-zone-weights": "M1=1",
           "weighting-zone-elements": "W1"}
    errors = _validate_synthesis_row(row)
    assert not any("只在 seed 行有效" in e for e in errors), errors


# Launcher 侧「高级映射」解析与「新建方式→kwargs」的测试
# 见 tests/test_launcher_synth_mapping.py（§6.3）。


# --- 2026-11-24（W12）：mapping-types 列 ---------------------------------------

def test_mapping_types_repeats_mapping_type_flag_in_cell_order():
    argv = _synth_argv({"mapping-types": "Mapping(1)=WT_A;Mapping(2)=WT_B"})
    first = argv.index("--mapping-type")
    assert argv[first + 1] == "Mapping(1)=WT_A"
    assert argv[first + 2] == "--mapping-type"
    assert argv[first + 3] == "Mapping(2)=WT_B"
    assert argv.count("--mapping-type") == 2


def test_empty_mapping_types_sends_no_flag():
    argv = _synth_argv({"site": "DEMO", "name": "空绘图映射"})
    assert "--mapping-type" not in argv


@pytest.mark.parametrize("raw", ["Mapping(1)=WT_A;;Mapping(2)=WT_B", ";", " ;; "])
def test_mapping_types_blank_item_is_build_error(raw):
    with pytest.raises(eb.BuildError, match="mapping-types"):
        _synth_argv({"mapping-types": raw})


def test_mapping_types_declared_seed_only_and_appended_last():
    """列名=复数（写者 flag 单数）、仅 seed 生效、「新列只追加不回退」= 末段。

    2026-11-24 综合细节波在其后追加了 wohler-exponent（seed/clone 都生效），
    W14 追加 wt-type-version（seed-only），W29-A4 再追加 element-versions /
    mapping-versions（seed-only）；四列都在表尾、谁也没被插回前面。
    """
    assert eb.SYNTHESIS_COLUMNS["mapping-types"]["type"] == "str"
    assert "mapping-types" in eb.SEED_ONLY_MAPPING_COLUMNS
    assert list(eb.SYNTHESIS_COLUMNS)[-4:] == [
        "wohler-exponent", "wt-type-version", "element-versions", "mapping-versions"]
    assert "wohler-exponent" not in eb.SEED_ONLY_MAPPING_COLUMNS


# --- 2026-11-24（W14）：wt-type-version 列 ------------------------------------

def test_wt_type_version_declared_optional_str_and_seed_only():
    spec = eb.SYNTHESIS_COLUMNS["wt-type-version"]
    assert spec["type"] == "str"
    assert "wt-type-version" in eb.SEED_ONLY_MAPPING_COLUMNS
    note = spec["note"]
    assert "TOP1" in note and "--seed" in note
    assert "clone" in note
    # 不是必填列（validate_tables 不新增必填）
    assert spec["required"] is False


def test_wt_type_version_forwards_single_flag():
    argv = _synth_argv({"site": "DEMO", "name": "版本", "seed": True,
                        "wt-type-version": "华润-0.429"})
    assert argv[argv.index("--wt-type-version") + 1] == "华润-0.429"
    assert argv.count("--wt-type-version") == 1


def test_empty_wt_type_version_sends_no_flag():
    argv = _synth_argv({"site": "DEMO", "name": "空版本", "seed": True})
    assert "--wt-type-version" not in argv
    argv = _synth_argv({"site": "DEMO", "name": "空串", "seed": True,
                        "wt-type-version": ""})
    assert "--wt-type-version" not in argv


def test_clone_row_with_wt_type_version_is_static_error():
    row = {"_row": 4, "site": "DEMO", "clone-from": "综合5",
           "wt-type-version": "华润-0.429"}
    errors = _validate_synthesis_row(row)
    assert any("wt-type-version" in e and "只在 seed 行有效" in e
               for e in errors), errors


def test_default_configuration_constant_matches_writer():
    """跨 sheet 对账用的默认配置名必须与写者 DEFAULT_CONFIGURATION 同值（防漂移）。"""
    import mup_synthesis_import as msi

    assert eb.SYNTHESIS_DEFAULT_CONFIGURATION == msi.DEFAULT_CONFIGURATION


def test_mapping_types_forwarded_verbatim_writer_owns_semantics():
    """绘图元素/机型是否存在、多机型是否给全都是写者 owner：编排器原样搬运。"""
    argv = _synth_argv({"mapping-types": "Mapping(1)=NotExist;Mapping(1)=WT_A"})
    assert argv.count("--mapping-type") == 2
    assert "Mapping(1)=NotExist" in argv


# --- 2026-12-01（内网综合4）：绘图机型对齐风机元素机型 -------------------------

def _seed_mapping_argv(extra):
    row = {"_row": 2, "site": "DEMO", "name": "综合1", "seed": True,
           "reference-climatology": "testMESO"}
    row.update(extra)
    return _synth_argv(row)


def test_mapping_type_aligned_to_single_element_type():
    """旧工作簿的 mapping 机型是库内同名搜索匹配的裸名：种子行按元素唯一机型对齐。"""
    argv = _seed_mapping_argv({
        "element-types": "W1=WT5000D220CS;W2=WT5000D220CS",
        "mapping-types": "Mapping(1)=WT5000D220"})
    idx = [i for i, token in enumerate(argv) if token == "--mapping-type"]
    assert [argv[i + 1] for i in idx] == ["Mapping(1)=WT5000D220CS"]


def test_mapping_type_aligned_repeats_all_drawings():
    argv = _seed_mapping_argv({
        "element-types": "W1=WT_A",
        "mapping-types": "Mapping(1)=WT_B;Mapping(2)=WT_C"})
    values = [argv[i + 1] for i, token in enumerate(argv)
              if token == "--mapping-type"]
    assert values == ["Mapping(1)=WT_A", "Mapping(2)=WT_A"]


def test_mapping_type_untouched_when_already_aligned():
    argv = _seed_mapping_argv({
        "element-types": "W1=WT_A", "mapping-types": "Mapping(1)=WT_A"})
    assert "--mapping-type" in argv
    assert "Mapping(1)=WT_A" in argv


def test_mapping_type_manual_choice_kept_for_mixed_elements():
    """混排（元素机型不唯一）不自动对齐：人工逐绘图指定，编排器原样搬运。"""
    argv = _seed_mapping_argv({
        "element-types": "W1=WT_A;W2=WT_B",
        "mapping-types": "Mapping(1)=WT_A"})
    values = [argv[i + 1] for i, token in enumerate(argv)
              if token == "--mapping-type"]
    assert values == ["Mapping(1)=WT_A"]


def test_mapping_version_aligned_to_single_element_version():
    argv = _seed_mapping_argv({
        "element-types": "W1=WT_A", "wt-type-version": "V2",
        "mapping-types": "Mapping(1)=WT_B",
        "mapping-versions": "Mapping(1)=V1"})
    assert "Mapping(1)=V2" in argv


def test_mapping_version_dropped_when_element_versions_differ():
    """元素版本不唯一时不能猜绘图版本：不传，写者按对齐后的机型取版本。"""
    argv = _seed_mapping_argv({
        "element-types": "W1=WT_A;W2=WT_A",
        "element-versions": "W1=V1;W2=V2",
        "mapping-types": "Mapping(1)=WT_B",
        "mapping-versions": "Mapping(1)=V1"})
    assert "--mapping-version" not in argv
    assert "Mapping(1)=V1" not in argv


def test_validate_warns_on_mapping_type_mismatch():
    errors, warnings = eb.validate_tables(
        {"synthesis": [_seed_row(**{"element-types": "W1=WT_A",
                                    "mapping-types": "Mapping(1)=WT_B"})]},
        [Path(".")])
    assert not any("mapping-types" in e for e in errors), errors
    assert any("mapping-types" in w and "Mapping(1)=WT_B" in w
               and "WT_A" in w for w in warnings), warnings


def test_validate_silent_when_mapping_type_aligned():
    _errors, warnings = eb.validate_tables(
        {"synthesis": [_seed_row(**{"element-types": "W1=WT_A",
                                    "mapping-types": "Mapping(1)=WT_A"})]},
        [Path(".")])
    assert not any("mapping-types" in w for w in warnings), warnings


# --- 2026-11-24（W12）：跨 sheet 配置名对账（告警，不拦链） ---------------------

MAPPING_MISMATCH_MARK = "对不上"
MAPPING_ABSENT_MARK = "没有该站点的 mapping 绘图行"


def _validate_with_mapping(synthesis_rows, mapping_rows):
    return eb.validate_tables({"synthesis": synthesis_rows,
                               "mapping": mapping_rows}, [Path(".")])


def _seed_row(**extra):
    row = {"_row": 2, "site": "DEMO", "seed": True,
           "reference-climatology": "testMESO"}
    row.update(extra)
    return row


def test_matching_config_produces_no_mapping_warning():
    _errors, warnings = _validate_with_mapping(
        [_seed_row(configuration="CaseElementConfiguration",
                   **{"wake-mapping-computation": 1})],
        [{"_row": 3, "site": "DEMO", "config-name": "CaseElementConfiguration",
          "nw-x": 0, "nw-y": 1, "se-x": 1, "se-y": 0}])
    assert not any(MAPPING_MISMATCH_MARK in item or MAPPING_ABSENT_MARK in item
                   for item in warnings), warnings


def test_matching_default_config_both_sides_produces_no_warning():
    """两侧都留空 = 都落到写者默认配置 CaseElementConfiguration。"""
    _errors, warnings = _validate_with_mapping(
        [_seed_row(**{"wake-mapping-computation": 1})],
        [{"_row": 3, "site": "DEMO", "nw-x": 0, "nw-y": 1, "se-x": 1, "se-y": 0}])
    assert not any(MAPPING_MISMATCH_MARK in item for item in warnings), warnings


def test_config_mismatch_names_both_rows_and_both_configs():
    _errors, warnings = _validate_with_mapping(
        [_seed_row(configuration="Config_B",
                   **{"wake-mapping-computation": 1})],
        [{"_row": 5, "site": "DEMO", "config-name": "Config_A",
          "nw-x": 0, "nw-y": 1, "se-x": 1, "se-y": 0}])
    hits = [item for item in warnings if MAPPING_MISMATCH_MARK in item]
    assert len(hits) == 1, warnings
    message = hits[0]
    assert "synthesis 第 2 行" in message
    assert "第 5 行" in message
    assert "Config_B" in message and "Config_A" in message
    assert "fail-closed" in message
    # 是告警：errors 里没有它（编排器不替写者判定库内是否已有绘图）
    errors, _warnings = _validate_with_mapping(
        [_seed_row(configuration="Config_B",
                   **{"wake-mapping-computation": 1})],
        [{"_row": 5, "site": "DEMO", "config-name": "Config_A",
          "nw-x": 0, "nw-y": 1, "se-x": 1, "se-y": 0}])
    assert not any(MAPPING_MISMATCH_MARK in item for item in errors), errors


def test_nomapping_row_without_wake_is_silent_even_if_config_differs():
    """Nomapping 行的配置本来就不含绘图：wake=0 时配置名不同不该报噪声。

    这条对齐生产版式：3×Nomapping（wake=0）与 1×Mapping（wake=1）共用同一张
    mapping 行；若对 wake=0 也做对账，Nomapping 会各报一条假告警。
    """
    _errors, warnings = _validate_with_mapping(
        [_seed_row(name="综合-m4", configuration="Nomapping")],
        [{"_row": 5, "site": "DEMO", "config-name": "Mapping",
          "nw-x": 0, "nw-y": 1, "se-x": 1, "se-y": 0}])
    assert not any(MAPPING_MISMATCH_MARK in item or MAPPING_ABSENT_MARK in item
                   for item in warnings), warnings


def test_cross_site_mapping_rows_do_not_false_positive():
    """A 站的绘图行不能算到 B 站头上：B 站有自己的同配置行时不该报不一致。"""
    _errors, warnings = _validate_with_mapping(
        [{"_row": 2, "site": "SITE_B", "seed": True,
          "reference-climatology": "testMESO", "configuration": "Config_A",
          "wake-mapping-computation": 1}],
        [{"_row": 3, "site": "SITE_A", "config-name": "Config_B",
          "nw-x": 0, "nw-y": 1, "se-x": 1, "se-y": 0},
         {"_row": 4, "site": "SITE_B", "config-name": "Config_A",
          "nw-x": 0, "nw-y": 1, "se-x": 1, "se-y": 0}])
    assert not any(MAPPING_MISMATCH_MARK in item for item in warnings), warnings


def test_no_link_mapping_rows_are_not_counted():
    """no-link=true = 这次不把绘图挂进配置元素，不算承载绘图。"""
    _errors, warnings = _validate_with_mapping(
        [_seed_row(configuration="Config_A")],
        [{"_row": 3, "site": "DEMO", "config-name": "Config_A", "no-link": True,
          "nw-x": 0, "nw-y": 1, "se-x": 1, "se-y": 0}])
    # 该行被排除后等同「本工作簿没有绘图行」；未开绘图尾流 ⇒ 静默
    assert not any(MAPPING_MISMATCH_MARK in item or MAPPING_ABSENT_MARK in item
                   for item in warnings), warnings

    # 打开绘图尾流时转为「本工作簿没有绘图行」提示（仍不是错误）
    errors, warnings = _validate_with_mapping(
        [_seed_row(configuration="Config_A", **{"wake-mapping-computation": 1})],
        [{"_row": 3, "site": "DEMO", "config-name": "Config_A", "no-link": True,
          "nw-x": 0, "nw-y": 1, "se-x": 1, "se-y": 0}])
    assert any(MAPPING_ABSENT_MARK in item for item in warnings), warnings
    assert not any(MAPPING_ABSENT_MARK in item for item in errors), errors


def test_wake_mapping_without_any_mapping_row_warns_when_site_resolves():
    _errors, warnings = _validate_with_mapping(
        [_seed_row(**{"wake-mapping-computation": 1})], [])
    hits = [item for item in warnings if MAPPING_ABSENT_MARK in item]
    assert len(hits) == 1, warnings
    assert "synthesis 第 2 行" in hits[0] and "DEMO" in hits[0]
    assert "PRECONDITION" in hits[0]


def test_wake_mapping_without_mapping_row_silent_when_site_unresolvable():
    """多站点且行未填 site ⇒ 站点解析不出，不猜归属也不提示。"""
    _errors, warnings = _validate_with_mapping(
        [{"_row": 2, "seed": True, "reference-climatology": "testMESO",
          "wake-mapping-computation": 1}], [])
    assert not any(MAPPING_ABSENT_MARK in item for item in warnings), warnings


def test_clone_row_skips_cross_sheet_mapping_check():
    """克隆通道不吃本工作簿的绘图行（源综合自带元素快照），不产生该提示。"""
    _errors, warnings = _validate_with_mapping(
        [{"_row": 2, "site": "DEMO", "clone-from": "综合5",
          "wake-mapping-computation": 1}], [])
    assert not any(MAPPING_ABSENT_MARK in item for item in warnings), warnings


def test_project_excel_fill_default_config_does_not_trigger_warning():
    """`mup_project_excel_fill` 生成的版式（config 页带绘图 label）→ 不触发告警。

    2026-11-26 起生成器把绘图 label 写进 Mapping 布局的 elements（不再给 mapping 行
    写 config-name），所以这里必须把 config 页一起喂进去——这正是新渠道的契约。
    """
    import mup_project_excel_fill as fill

    summary = {
        "project_name": "SYNTH",
        "masts": [{"mastName": "M1", "hubHeight": "125",
                   "meteoName": "M1_125_Auto"}],
        "mast_data": [{"mastName": "M1", "tim": ""}],
        "domain_center_x": "0", "domain_center_y": "0", "domain_radius_r": "100",
        "domain_nw_x": "0", "domain_nw_y": "100",
        "domain_se_x": "100", "domain_se_y": "0",
        "turbine_type": "WT_A",
    }
    points = [{"name": "M1", "category": "CFT", "x": 0.0, "y": 0.0, "z": 125.0},
              {"name": "T1", "category": "JWD", "x": 1.0, "y": 1.0, "z": 125.0}]
    rows, _warnings, _missing, _errors = fill.build_rows(summary, points)
    # 这里只关心 mapping/synthesis 两行；fill 对缺失输入报的 errors 与本判据无关。
    # `_row` 由 parse_workbook 在解析时补（这里手工补成落盘后的行号，等价于真通道）。
    def _numbered(items):
        return [dict(item, _row=index + 2) for index, item in enumerate(items)]

    errors, warnings = eb.validate_tables(
        {"synthesis": _numbered(rows["synthesis"]),
         "mapping": _numbered(rows["mapping"]),
         "config": _numbered(rows["config"])}, [Path(".")])
    assert not any(MAPPING_MISMATCH_MARK in item or MAPPING_ABSENT_MARK in item
                   for item in warnings), warnings


# --- 2026-11-26 元素配置顺序波：config 页的绘图 label 也算「承载绘图」 -------------

def test_drawing_label_in_config_elements_counts_as_carrying_the_drawing():
    """新写法不再靠 mapping.config-name：Mapping 布局的 elements 带绘图 label 即可。

    这是生成器 2026-11-26 起产出的版式（config 步排在 mapping 之后）。
    """
    _errors, warnings = eb.validate_tables(
        {"synthesis": [_seed_row(configuration="Mapping",
                                 **{"wake-mapping-computation": 1})],
         "mapping": [{"_row": 3, "site": "DEMO", "label": "Mapping(1)",
                      "nw-x": 0, "nw-y": 1, "se-x": 1, "se-y": 0}],
         "config": [{"_row": 4, "site": "DEMO", "name": "Mapping",
                     "elements": "M1,M2,Mapping(1)"}]},
        [Path(".")])
    assert not any(MAPPING_MISMATCH_MARK in item or MAPPING_ABSENT_MARK in item
                   for item in warnings), warnings


def test_config_row_without_the_drawing_label_still_warns():
    """配置清单没带绘图 label ⇒ 老告警照旧（只提示，不拦链）。"""
    _errors, warnings = eb.validate_tables(
        {"synthesis": [_seed_row(configuration="Mapping",
                                 **{"wake-mapping-computation": 1})],
         "mapping": [{"_row": 3, "site": "DEMO", "label": "Mapping(1)",
                      "nw-x": 0, "nw-y": 1, "se-x": 1, "se-y": 0}],
         "config": [{"_row": 4, "site": "DEMO", "name": "Mapping",
                     "elements": "M1,M2"}]},
        [Path(".")])
    hits = [item for item in warnings if MAPPING_MISMATCH_MARK in item]
    assert len(hits) == 1, warnings


# --- 2026-11-29（W29-A4）：element-versions / mapping-versions 列 ---------------

def test_element_versions_columns_forward_repeatable_flags():
    argv = _synth_argv({
        "site": "DEMO", "name": "逐元素版本", "seed": True,
        "element-versions": "W1=Cp0.429;W2=Cp0.500",
        "mapping-versions": "Mapping(1)=Cp0.429",
    })
    first = argv.index("--element-version")
    assert argv[first + 1] == "W1=Cp0.429"
    assert argv[first + 2] == "--element-version"
    assert argv[first + 3] == "W2=Cp0.500"
    assert argv.count("--element-version") == 2
    assert argv[argv.index("--mapping-version") + 1] == "Mapping(1)=Cp0.429"
    assert argv.count("--mapping-version") == 1


def test_element_versions_declared_seed_only():
    for column in ("element-versions", "mapping-versions"):
        assert column in eb.SYNTHESIS_COLUMNS
        assert eb.SYNTHESIS_COLUMNS[column]["type"] == "str"
        assert column in eb.SEED_ONLY_MAPPING_COLUMNS


def test_empty_element_versions_send_no_flag():
    argv = _synth_argv({"site": "DEMO", "name": "空逐元素版本", "seed": True})
    assert "--element-version" not in argv
    assert "--mapping-version" not in argv


@pytest.mark.parametrize("column", ["element-versions", "mapping-versions"])
def test_clone_row_with_version_columns_is_static_error(column):
    row = {"_row": 5, "site": "DEMO", "clone-from": "综合5",
           column: "W1=Cp0.429"}
    errors = _validate_synthesis_row(row)
    assert any(column in e and "只在 seed 行有效" in e for e in errors), errors
