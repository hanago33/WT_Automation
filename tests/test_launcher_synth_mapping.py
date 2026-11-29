# encoding: utf-8
"""Launcher 综合数据层「高级映射」接线测试（2026-11-13，分支 hanago33/mup-excel-synth-wiring）。

对应 docs/09-规范与手册/综合写者三态与多塔.md §6.3：WT_Launcher.parse_synthesis_advanced_mapping
把输入解析成写者 SynthesisSpec 的关键字实参；整体留空 = 全不传（继承写者语义）；
非法格式 ValueError（GUI 在 spec.validate() 之前弹 showerror，不进写库路径）。
2026-11-13 整改起另测「新建方式 → kwargs」纯函数 build_synthesis_spec_kwargs
（克隆不带映射、seed 带映射与参考气象、重复段键拒绝）；GUI 对话框只做桩验证，不自动化。
"""
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import mup_synthesis_import as msi  # noqa: E402
import WT_Launcher  # noqa: E402


def test_parse_empty_input_means_no_mapping():
    assert WT_Launcher.parse_synthesis_advanced_mapping(None) == {}
    assert WT_Launcher.parse_synthesis_advanced_mapping("") == {}
    assert WT_Launcher.parse_synthesis_advanced_mapping("   ") == {}


def test_parse_segments_into_spec_kwargs():
    text = ("element-types=W1=WT_A;W2=WT_B | element-climatology=M1=M1_80m | "
            "element-height=M1=80 | element-use-turbulence=M1=false | "
            "temporal-elements=M1;M2")
    kwargs = WT_Launcher.parse_synthesis_advanced_mapping(text)
    assert kwargs == {
        "element_type": ["W1=WT_A", "W2=WT_B"],
        "element_climatology": ["M1=M1_80m"],
        "element_height": ["M1=80"],
        "element_use_turbulence": ["M1=false"],
        "temporal_element": ["M1", "M2"],
    }


def test_kwargs_fit_writer_signature():
    """解析结果必须能按关键字实参塞进写者 SynthesisSpec（参数名以写者签名为准）。"""
    kwargs = WT_Launcher.parse_synthesis_advanced_mapping(
        "element-types=W1=WT_A;W2=WT_B | temporal-elements=M1")
    spec = msi.SynthesisSpec(site="DEMO", **kwargs)
    assert spec.element_type == ["W1=WT_A", "W2=WT_B"]
    assert spec.temporal_element == ["M1"]
    assert spec.element_climatology == []  # 未填 = 写者缺省，不发明默认值


@pytest.mark.parametrize("bad", [
    "wind-turbine-type=WT_A",          # 未知键
    "element-types",                   # 缺 =
    "element-types=",                  # 值为空（拆分后空项）
    "element-types=W1=WT_A;;W2=WT_B",  # 拆分后空项
    "element-types=W1=WT_A | | temporal-elements=M1",  # 空段
])
def test_parse_illegal_format_raises(bad):
    with pytest.raises(ValueError):
        WT_Launcher.parse_synthesis_advanced_mapping(bad)


# --- P2-1（2026-11-13）：同一映射键出现第二次即拒（不允许后写覆盖先写） --------

@pytest.mark.parametrize("dup", [
    "element-types=W1=WT_A | element-types=W2=WT_B",   # 审核报告原始触发样本
    "temporal-elements=M1 | temporal-elements=M2",
    "element-climatology=M1=M1_80m | element-climatology=M2=M2_80m",
])
def test_duplicate_segment_key_raises(dup):
    with pytest.raises(ValueError, match="重复的映射键"):
        WT_Launcher.parse_synthesis_advanced_mapping(dup)


# --- P1-1（2026-11-13）：新建方式 + 输入 → SynthesisSpec 关键字实参（纯函数） ----

def test_clone_mode_kwargs_carry_only_clone_from():
    """克隆通道：只传 clone_from；不询问也不转发任何 seed-only 输入。"""
    kwargs = WT_Launcher.build_synthesis_spec_kwargs(
        "clone", clone_from=" 综合5 ")
    assert kwargs == {"clone_from": "综合5"}
    assert not (set(kwargs) & WT_Launcher.SYNTHESIS_MAPPING_KWARGS)
    # 空克隆源 = 写者自动选源，键保留、值由写者归一成 None
    assert WT_Launcher.build_synthesis_spec_kwargs("clone") == {"clone_from": ""}


@pytest.mark.parametrize("seed_only", [
    {"reference_climatology": "testMESO"},
    {"reference_element": "M1"},
    {"height_text": "80"},
    {"mapping_text": "element-types=W1=WT_A"},
])
def test_clone_mode_rejects_seed_only_inputs(seed_only):
    """克隆分支带任何 seed-only 输入即 ValueError（写者在克隆路径会 INPUT 拒，提前拦）。"""
    with pytest.raises(ValueError, match="克隆通道不支持"):
        WT_Launcher.build_synthesis_spec_kwargs("clone", **seed_only)


def test_seed_mode_kwargs_full_shape():
    """seed 通道：seed=True + 必填参考气象 + 可选参考塔元素/高度/时序开关 + 高级映射。"""
    kwargs = WT_Launcher.build_synthesis_spec_kwargs(
        "seed",
        reference_climatology=" testMESO ",
        reference_element=" M1 ",
        height_text="80",
        mapping_text="element-types=W1=WT_A;W2=WT_B | temporal-elements=M1",
        compute_temporal_text=" y ")
    assert kwargs["seed"] is True
    assert kwargs["reference_climatology"] == "testMESO"
    assert kwargs["reference_element"] == "M1"
    assert kwargs["height"] == 80.0
    assert kwargs["compute_temporal"] is True
    assert kwargs["element_type"] == ["W1=WT_A", "W2=WT_B"]
    assert kwargs["temporal_element"] == ["M1"]


@pytest.mark.parametrize("answer", ["", "n", "no", "false", "0", "否"])
def test_seed_temporal_elements_require_compute_temporal(answer):
    """temporal-elements 未同时打开时序合成即 ValueError（写者 INPUT 同口径）。

    留空与显式 n 在 seed 下等价（写者 seed_compute_temporal = bool(...)）。
    """
    with pytest.raises(ValueError, match="temporal-elements"):
        WT_Launcher.build_synthesis_spec_kwargs(
            "seed", reference_climatology="testMESO",
            mapping_text="temporal-elements=M1", compute_temporal_text=answer)


def test_seed_compute_temporal_off_is_forwarded_explicitly():
    """显式 n 会写进 kwargs（False），与留空（不传 = 写者缺省 False）区分开。"""
    kwargs = WT_Launcher.build_synthesis_spec_kwargs(
        "seed", reference_climatology="testMESO", compute_temporal_text="n")
    assert kwargs["compute_temporal"] is False
    assert "temporal_element" not in kwargs


@pytest.mark.parametrize("bad", ["maybe", "打开", "y/n"])
def test_seed_compute_temporal_only_accepts_yes_no(bad):
    with pytest.raises(ValueError, match="时序合成开关"):
        WT_Launcher.build_synthesis_spec_kwargs(
            "seed", reference_climatology="testMESO", compute_temporal_text=bad)


def test_clone_mode_compute_temporal_is_forwarded_when_given():
    """compute_temporal 不是 seed-only（写者三态），纯函数照传；GUI 克隆路径不提问。"""
    kwargs = WT_Launcher.build_synthesis_spec_kwargs(
        "clone", clone_from="综合5", compute_temporal_text="y")
    assert kwargs == {"clone_from": "综合5", "compute_temporal": True}


def test_seed_mode_minimal_kwargs_omit_optionals():
    """可选输入留空 = 相关键不出现（height 交给写者判定，不发明默认值）。"""
    kwargs = WT_Launcher.build_synthesis_spec_kwargs(
        "seed", reference_climatology="testMESO")
    assert kwargs == {"seed": True, "reference_climatology": "testMESO"}


def test_seed_mode_requires_reference_climatology():
    with pytest.raises(ValueError, match="参考气象"):
        WT_Launcher.build_synthesis_spec_kwargs("seed")


@pytest.mark.parametrize("bad_height", ["abc", "80米"])
def test_seed_mode_height_must_be_numeric(bad_height):
    """高度非数值在这里拦下（写者 float 的报错不可读）；负数留给写者 validate 判。"""
    with pytest.raises(ValueError, match="气象高度"):
        WT_Launcher.build_synthesis_spec_kwargs(
            "seed", reference_climatology="testMESO", height_text=bad_height)


def test_seed_mode_mapping_format_errors_surface():
    with pytest.raises(ValueError):
        WT_Launcher.build_synthesis_spec_kwargs(
            "seed", reference_climatology="testMESO",
            mapping_text="element-types=W1=WT_A | element-types=W1=WT_B")  # 重复段键


def test_unknown_mode_raises():
    with pytest.raises(ValueError, match="新建方式"):
        WT_Launcher.build_synthesis_spec_kwargs("3")


def test_seed_kwargs_fit_writer_signature_and_validate_clean():
    """seed 关键字实参必须能直接塞进写者 SynthesisSpec 且 validate() 零 issue
    （temporal-element 未配 --compute-temporal 会报 issue，本样例不带 temporal）。"""
    kwargs = WT_Launcher.build_synthesis_spec_kwargs(
        "seed", reference_climatology="testMESO", height_text="80",
        mapping_text="element-types=W1=WT_A;W2=WT_B")
    spec = msi.SynthesisSpec(site="DEMO", case="WT", name="seed样例", **kwargs)
    assert spec.seed is True
    assert spec.clone_from is None  # seed 不克隆（--seed 与 --clone-from 互斥由写者判）
    assert spec.reference_climatology == "testMESO"
    assert spec.validate() == []


def test_seed_temporal_kwargs_fit_writer_signature_and_validate_clean():
    """时序开关 + temporal-elements 组合在写者侧零 issue（Launcher 不再问必被拒的组合）。"""
    kwargs = WT_Launcher.build_synthesis_spec_kwargs(
        "seed", reference_climatology="testMESO", compute_temporal_text="y",
        mapping_text="temporal-elements=M1")
    spec = msi.SynthesisSpec(site="DEMO", case="WT", name="seed时序", **kwargs)
    assert spec.compute_temporal is True
    assert spec.validate() == []
    # temporal_elements 由 validate() 归一（原始 --temporal-element 在 self.temporal_element）
    assert spec.temporal_elements == ["M1"]


# --- P1-5 极风忽略方向 / P1-4 信任系数权重区（2026-11-13 接线） ----------------

def test_parse_new_mapping_keys_into_spec_kwargs():
    text = ("ignore-dirs=22.5;45 | zone-name=第一组 | "
            "zone-weights=M1=1;M2=0 | zone-elements=WT1;WT2")
    kwargs = WT_Launcher.parse_synthesis_advanced_mapping(text)
    assert kwargs == {
        "extreme_wind_ignore_dirs": ["22.5", "45"],
        # zone-name 是单值字符串（不是 list）；分号不是组名分隔符
        "weighting_zone_name": "第一组",
        "weighting_zone_weights": ["M1=1", "M2=0"],
        "weighting_zone_elements": ["WT1", "WT2"],
    }


def test_new_mapping_keys_fit_writer_signature_and_validate():
    """4 个键直接塞进 SynthesisSpec；写者 validate() 解析出方向/权重/元素。"""
    kwargs = WT_Launcher.parse_synthesis_advanced_mapping(
        "ignore-dirs=22.5,45 | zone-name=第一组 | "
        "zone-weights=M1=1,M2=0 | zone-elements=WT1,WT2")
    spec = msi.SynthesisSpec(site="DEMO", seed=True, compute_extreme_wind=1,
                             reference_climatology="testMESO", **kwargs)
    assert spec.validate() == []
    assert spec.extreme_wind_ignore_dirs == [22.5, 45.0]
    assert spec.weighting_zone_name == "第一组"
    assert spec.weighting_zone_weights == {"M1": 1.0, "M2": 0.0}
    assert spec.weighting_zone_elements == ["WT1", "WT2"]


@pytest.mark.parametrize("bad", [
    "ignore-dirs=",        # 值内空项
    "zone-name=",          # 标量键空值
    "zone-name=   ",
    "zone-weights=;M1=1",  # 值内空项
])
def test_new_mapping_keys_reject_empty_values(bad):
    with pytest.raises(ValueError):
        WT_Launcher.parse_synthesis_advanced_mapping(bad)


def test_new_mapping_keys_unknown_key_still_rejected():
    with pytest.raises(ValueError, match="未知映射键"):
        WT_Launcher.parse_synthesis_advanced_mapping("ignore-direction=22.5")


def test_seed_mode_ignore_dirs_prompt_is_forwarded_verbatim():
    kwargs = WT_Launcher.build_synthesis_spec_kwargs(
        "seed", reference_climatology="testMESO", ignore_dirs_text=" 22.5;45 ")
    assert kwargs["extreme_wind_ignore_dirs"] == "22.5;45"


def test_ignore_dirs_given_twice_is_rejected():
    with pytest.raises(ValueError, match="指定了两次"):
        WT_Launcher.build_synthesis_spec_kwargs(
            "seed", reference_climatology="testMESO",
            ignore_dirs_text="22.5", mapping_text="ignore-dirs=45")


def test_clone_mode_forwards_new_keys_but_rejects_seed_only_keys():
    """克隆流程不主动询问这 4 键；显式给出时照常转发（语义归写者）。"""
    kwargs = WT_Launcher.build_synthesis_spec_kwargs(
        "clone", clone_from="综合5",
        mapping_text="ignore-dirs=22.5 | zone-name=组 | "
                     "zone-weights=M1=1 | zone-elements=W1")
    assert kwargs["clone_from"] == "综合5"
    assert kwargs["extreme_wind_ignore_dirs"] == ["22.5"]
    assert kwargs["weighting_zone_name"] == "组"
    assert kwargs["weighting_zone_weights"] == ["M1=1"]
    assert kwargs["weighting_zone_elements"] == ["W1"]

    with pytest.raises(ValueError, match="克隆通道不支持高级映射键"):
        WT_Launcher.build_synthesis_spec_kwargs(
            "clone", mapping_text="zone-name=组 | element-types=W1=WT_A")


def test_clone_mode_ignore_dirs_prompt_forwarded_when_given():
    """GUI 克隆路径不提问，但纯函数对显式给的专用输入照常转发（写者做并集）。"""
    kwargs = WT_Launcher.build_synthesis_spec_kwargs(
        "clone", clone_from="综合5", ignore_dirs_text="22.5,45")
    assert kwargs["extreme_wind_ignore_dirs"] == "22.5,45"


# --- 2026-11-24（W12 综合绘图默认机型）：mapping-types 高级映射键 ----------------

def test_parse_mapping_types_into_mapping_type_kwarg():
    """`mapping-types=Mapping(1)=WT_A;Mapping(2)=WT_B` → mapping_type 两项（顺序保留）。"""
    kwargs = WT_Launcher.parse_synthesis_advanced_mapping(
        "mapping-types=Mapping(1)=WT_A;Mapping(2)=WT_B")
    assert kwargs == {"mapping_type": ["Mapping(1)=WT_A", "Mapping(2)=WT_B"]}


def test_mapping_types_key_is_seed_only_and_registered():
    assert WT_Launcher.SYNTHESIS_ADVANCED_MAPPING_KEYS["mapping-types"] == "mapping_type"
    assert "mapping_type" in WT_Launcher.SYNTHESIS_SEED_ONLY_MAPPING_KWARGS
    assert "mapping_type" in WT_Launcher.SYNTHESIS_MAPPING_KWARGS


@pytest.mark.parametrize("bad", [
    "mapping-types=",                        # 值为空
    "mapping-types=Mapping(1)=WT_A;;x=WT_B",  # 值内空项
    "mapping-types=Mapping(1)=WT_A | mapping-types=Mapping(2)=WT_B",  # 重复段键
])
def test_mapping_types_illegal_forms_raise(bad):
    with pytest.raises(ValueError):
        WT_Launcher.parse_synthesis_advanced_mapping(bad)


def test_seed_mode_forwards_mapping_type_list():
    kwargs = WT_Launcher.build_synthesis_spec_kwargs(
        "seed", reference_climatology="testMESO",
        mapping_text="mapping-types=Mapping(1)=WT_A;Mapping(2)=WT_B")
    assert kwargs["mapping_type"] == ["Mapping(1)=WT_A", "Mapping(2)=WT_B"]
    # 单机型可留空：不给键 = 不传，写者自动挂唯一机型
    minimal = WT_Launcher.build_synthesis_spec_kwargs(
        "seed", reference_climatology="testMESO")
    assert "mapping_type" not in minimal


def test_clone_mode_rejects_mapping_types():
    """克隆通道给 mapping-types → ValueError（写者克隆路径也 INPUT 拒）。"""
    with pytest.raises(ValueError, match="克隆通道不支持高级映射键"):
        WT_Launcher.build_synthesis_spec_kwargs(
            "clone", clone_from="综合5",
            mapping_text="mapping-types=Mapping(1)=WT_A")


def test_mapping_type_kwarg_matches_writer_signature_contract():
    """契约假设（W11 落写者 flag）：`mapping_type` 是 SynthesisSpec 的 list[str] 参数。

    本波（W12）只接线、不改写者，所以写者签名未落地时跳过——合并 W11 后本测试生效，
    防止两侧参数名漂移（Excel 列 mapping-types / Launcher 键 mapping-types /
    写者 flag --mapping-type 三处同名契约）。
    """
    import inspect
    parameters = inspect.signature(msi.SynthesisSpec.__init__).parameters
    if "mapping_type" not in parameters:
        pytest.skip("W11 尚未落地写者 --mapping-type（本测试在其合并后自动生效）")
    kwargs = WT_Launcher.build_synthesis_spec_kwargs(
        "seed", reference_climatology="testMESO",
        mapping_text="mapping-types=Mapping(1)=WT_A")
    spec = msi.SynthesisSpec(site="DEMO", case="WT", name="绘图机型", **kwargs)
    assert list(spec.mapping_type) == ["Mapping(1)=WT_A"]


# --- 2026-11-29（W29-A4）：element-versions / mapping-versions 高级映射键 ---------

def test_parse_element_and_mapping_versions_into_kwargs():
    kwargs = WT_Launcher.parse_synthesis_advanced_mapping(
        "element-versions=W1=Cp0.429;W2=Cp0.500 | "
        "mapping-versions=Mapping(1)=Cp0.429")
    assert kwargs == {
        "element_version": ["W1=Cp0.429", "W2=Cp0.500"],
        "mapping_version": ["Mapping(1)=Cp0.429"],
    }
    spec = msi.SynthesisSpec(site="DEMO", **kwargs)
    assert spec.element_version == ["W1=Cp0.429", "W2=Cp0.500"]
    assert spec.mapping_version == ["Mapping(1)=Cp0.429"]


def test_version_keys_registered_seed_only():
    assert WT_Launcher.SYNTHESIS_ADVANCED_MAPPING_KEYS["element-versions"] == "element_version"
    assert WT_Launcher.SYNTHESIS_ADVANCED_MAPPING_KEYS["mapping-versions"] == "mapping_version"
    assert "element_version" in WT_Launcher.SYNTHESIS_SEED_ONLY_MAPPING_KWARGS
    assert "mapping_version" in WT_Launcher.SYNTHESIS_SEED_ONLY_MAPPING_KWARGS


def test_clone_mode_rejects_version_keys():
    with pytest.raises(ValueError, match="克隆通道不支持高级映射键"):
        WT_Launcher.build_synthesis_spec_kwargs(
            "clone", mapping_text="element-versions=W1=Cp0.429")
    with pytest.raises(ValueError, match="克隆通道不支持高级映射键"):
        WT_Launcher.build_synthesis_spec_kwargs(
            "clone", mapping_text="mapping-versions=Mapping(1)=Cp0.429")


def test_seed_mode_forwards_version_keys():
    kwargs = WT_Launcher.build_synthesis_spec_kwargs(
        "seed", reference_climatology="testMESO",
        mapping_text="element-versions=W1=Cp0.429;W2=Cp0.500")
    assert kwargs["element_version"] == ["W1=Cp0.429", "W2=Cp0.500"]
