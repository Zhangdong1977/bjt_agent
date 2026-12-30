"""「二级及以下标题按正文口径检测」开启时，标题的通用格式项只检查一级标题（PM 2026-12-18 在调度器里实现）。

开关关闭（或没有这一项）时，标题通用字体 / 字号 / 对齐等仍判所有级别的标题——行为与任务 07 / 12 / 15 交付时一致。
纯单测，不连库。
"""

from __future__ import annotations

import pytest

from backend.services.blind_check_engine import runner
from backend.services.blind_check_engine.types import FAILED, PASSED
from backend.tests import blind_check_docx_fixtures as fx
from backend.tests import blind_check_engine_fixtures as sx

pytestmark = pytest.mark.unit

H1 = "第一章 总则"
H2 = "第一节 项目概况"


def heading(level: int, text: str) -> str:
    return fx.text_run_p(text, "", '<w:pStyle w:val="Heading%d"/>' % level)


def _switch(value=True, **overrides):
    return sx.item("heading", "sub_levels_follow_body", value, raw="是", **overrides)


@pytest.fixture
def two_level_document(tmp_path):
    """一级标题（标题 1 样式：黑体三号）+ 二级标题（标题 2 样式：宋体四号）+ 正文。"""
    document, results = sx.load(sx.sample("".join([heading(1, H1), heading(2, H2), fx.text_p(sx.LONG)])), tmp_path)
    assert results.indices_of("heading") == (1, 2)
    return document, results


@pytest.mark.parametrize("key, expected_value", [("font_names", ["黑体"]), ("size_half_points", 32)])
def test_switch_off_keeps_judging_every_heading_level(tmp_path, two_level_document, key, expected_value):
    document, results = two_level_document
    item = sx.item("heading", key, expected_value, raw="示例要求")

    judged = runner.evaluate_item(document, results, item, items=(item, _switch(False)))

    assert judged.outcome.status == FAILED and judged.outcome.violation_count == 1  # 二级标题被报出来
    assert "只检查一级标题" not in judged.outcome.coverage_note


@pytest.mark.parametrize("key, expected_value", [("font_names", ["黑体"]), ("size_half_points", 32)])
def test_switch_on_limits_generic_heading_items_to_level_one(tmp_path, two_level_document, key, expected_value):
    document, results = two_level_document
    item = sx.item("heading", key, expected_value, raw="示例要求")
    switch = _switch(True)

    judged = runner.evaluate_item(document, results, item, items=(item, switch))

    assert judged.outcome.status == PASSED and judged.outcome.violations == ()
    assert "本项只检查一级标题" in judged.outcome.coverage_note


def test_switch_on_but_disabled_or_off_does_not_narrow_the_scope(tmp_path, two_level_document):
    document, results = two_level_document
    item = sx.item("heading", "font_names", ["黑体"], raw="示例要求")

    disabled = runner.evaluate_item(document, results, item, items=(item, _switch(True, enabled=False)))
    switched_off = runner.evaluate_item(document, results, item, items=(item, _switch(False)))
    without_switch = runner.evaluate_item(document, results, item, items=(item,))

    for judged in (disabled, switched_off, without_switch):
        assert judged.outcome.status == FAILED


def test_level_specific_items_are_not_narrowed():
    """分级项、级别类与编号类的项不收窄：它们本来就要看全部标题。"""
    narrowed = {key for key in runner._HEADING_FORMAT_KEYS}
    assert {"font_names", "size_half_points", "align", "indent_chars", "line_spacing_pt"} <= narrowed
    assert not {"max_levels", "min_outline_levels", "number_style", "sub_levels_follow_body", "lv2_size", "no_word_heading_style"} & narrowed


def test_view_keeps_everything_except_sub_level_headings(tmp_path, two_level_document):
    _document, results = two_level_document
    view = runner._HeadingsUpToLevelOne(results)

    assert [item.index for item in view.main if item.category == "heading"] == [1]
    assert view.main is not results.main and len(view.main) == len(results.main) - 1
    # 其余属性原样透传
    assert getattr(view, "notes", None) == getattr(results, "notes", None)
