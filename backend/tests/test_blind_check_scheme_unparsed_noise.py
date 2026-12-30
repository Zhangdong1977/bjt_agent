"""解析「未解析」清单降噪（任务 37；49 号文档 §七「未解析清单噪音大」）。

查漏逻辑（模型没提到、又像是格式要求的分句）只列带有「要求」迹象的分句，并排除操作步骤、表单字段与
检测工具自己的规则名；已进列表的检查项的取值出现在分句里时，说明这句要求已经识别过，不再列。
样本取自任务 10 的真实回放（西藏 / 青海 / 广西），纯单测，不调模型。
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from backend.services.blind_check_scheme_parse import (
    UNCOVERED_REASON,
    _Paragraphs,
    _covered_value_forms,
    _fold_requirement_text,
)

pytestmark = pytest.mark.unit


def _unparsed(lines: list[str], covered_values: tuple[str, ...] = ()) -> list[str]:
    return [text for text, _position in _Paragraphs("\n".join(lines)).uncovered_clauses([], covered_values)]


def test_headings_subject_halves_and_object_lists_are_not_requirements():
    """只有格式关键词、没有要求迹象的句子：章节标题、枚举的主语半句、对象的罗列、检测工具的规则名——不列。"""
    noise = [
        "A4.1 详细评审的程序",
        "评标办法（经评审的合理低价法）正文部分",
        "大纲级别设置为标题的内容",
        "所有图片表格及表格内文字",
        "标题检查规则：检查暗标文档中",
        "目录章节内容",
        "包括附件或附表标题",
    ]

    assert _unparsed(noise) == []


def test_operation_steps_and_form_lines_are_not_requirements():
    """对制作软件的操作步骤与表单字段：不列。"""
    noise = [
        "将光标定位在需要插入目录的位置",
        "在“字体”选项中",
        "选择“三号”、“黑体”",
        "关闭编辑框后软件自动将编辑内容转换成PDF格式文档",
        "选中需要设置的段落",
        "“设置值”为“26磅”",
        "招标项目名称：                            招标项目编号：                        开标时间：           年      月      日",
    ]

    assert _unparsed(noise) == []


@pytest.mark.parametrize(
    "clause",
    [
        "正文行距固定值28磅",  # 真漏的格式要求：模型没提到，必须仍在「未解析」里
        "所附图表均需添加至附件或附表章节内",  # 目录里没有的要求
        "目录页脚不编制页码",
        "无涂色、无着重号、无下划线",
        "一级标题序号需使用中文数字加顿号形式（如一、二、等）",
        "页数放在最后一列",
    ],
)
def test_real_requirements_are_still_listed(clause):
    listed = _unparsed(["7. 暗标格式要求", clause])

    assert listed == [clause]


def test_clauses_restating_a_parsed_item_value_are_not_listed_again():
    """原文在别处换了个说法重写同一条要求（模型引用的是另一处）：取值与对象都对得上已进列表的检查项，不再列。"""
    covered = (
        ("2.54厘米", frozenset({"页边距"})),
        ("固定值26磅", frozenset({"行距"})),
        ("26磅", frozenset({"行距"})),
        ("四号", frozenset({"正文", "字号"})),
        ("宋体", frozenset({"正文", "字体"})),
    )
    restated = ["上页边距2.54cm", "行距为“固定值26磅”", "正文文字采用四号宋体字体"]

    assert _unparsed(restated, covered) == []
    # 没有取值对得上时照常列出
    assert _unparsed(["上页边距3cm"], covered) == ["上页边距3cm"]


def test_same_value_about_another_object_is_still_listed():
    """取值相同、说的却是另一个对象：「表格内文字采用宋体五号字」的取值与正文字体 / 字号一样，但它是表格的要求，
    模型漏了就必须还在「未解析」里。"""
    covered = (("宋体", frozenset({"正文", "字体"})), ("五号", frozenset({"正文", "字号"})))

    assert _unparsed(["表格内文字采用宋体五号字"], covered) == ["表格内文字采用宋体五号字"]
    # 名称里没有格式关键词的检查项比不出对象：不抑制
    assert _unparsed(["正文采用宋体"], (("宋体", frozenset()),)) == ["正文采用宋体"]


def test_fold_requirement_text_normalizes_quotes_spaces_units_and_case():
    assert _fold_requirement_text("2.54 cm") == "2.54厘米"
    assert _fold_requirement_text("固定值 26 磅") == "固定值26磅"
    assert _fold_requirement_text("“小四”") == "小四"
    assert _fold_requirement_text("Times New Roman") == "timesnewroman"


def test_covered_value_forms_skip_generic_values_and_split_number_units():
    specific = SimpleNamespace(
        raw="四号", normalized=SimpleNamespace(display="四号（14磅）"), entry=SimpleNamespace(label="正文字号")
    )
    generic = SimpleNamespace(raw="是", normalized=SimpleNamespace(display="是"), entry=SimpleNamespace(label="须用Word编写"))

    forms = _covered_value_forms(specific)
    values = [value for value, _hints in forms]

    assert "四号" in values and "四号（14磅）" in values and "14磅" in values
    assert all(hints == frozenset({"正文", "字号"}) for _value, hints in forms)
    # 太泛的取值不进表；名称里没有格式关键词的，关键词为空（调用方不抑制）
    assert _covered_value_forms(generic) == []


def test_uncovered_reason_is_the_catch_all_wording():
    assert UNCOVERED_REASON == "未识别成检查项，请确认是否需要加入"
