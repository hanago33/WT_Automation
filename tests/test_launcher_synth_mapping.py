# encoding: utf-8
"""Launcher 综合数据层「高级映射」接线测试（2026-11-13，分支 hanago33/mup-excel-synth-wiring）。

对应 docs/09-规范与手册/综合写者三态与多塔.md §6.3：WT_Launcher.parse_synthesis_advanced_mapping
把输入解析成写者 SynthesisSpec 的关键字实参；整体留空 = 全不传（继承写者语义）；
非法格式 ValueError（GUI 在 spec.validate() 之前弹 showerror，不进写库路径）。
只测模块级解析函数，不自动化 GUI 对话框（对话框流程已做静态验证）。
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
