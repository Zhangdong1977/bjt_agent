"""靠「字体与正文主字体不同」认出没套样式的标题（任务 39 的遗留，PM 2026-12-18 补）。

左对齐、只靠黑体这类字体区分的标题（「投标人须知前附表」）以前被当成正文，会报正文字体违规。
规则：短行（2–40 字）、没有句读、独立成行、不带编号、整段用的是一种字体、那种字体不是正文主字体、
同一种字体至少出现在 3 条这样的短行上（或它正是本文档可靠标题用的字体）、前面是空行 / 分页 / 另一个标题、
后面紧跟正文或分页。纯单测。
"""

from __future__ import annotations

import pytest

from backend.services.blind_check_docx.classify import classify_document
from backend.services.blind_check_engine.scope import body_classes, suspect_heading_classes
from backend.tests import blind_check_docx_fixtures as fx
from backend.tests import blind_check_engine_fixtures as sx

pytestmark = pytest.mark.unit

TITLES = ["投标人须知前附表", "投标人须知正文部分", "评标办法前附表"]
BLANK = fx.p("")


def _hei(text: str, para_props: str = "") -> str:
    return fx.text_run_p(text, sx.FONT_HEI, para_props)


def _doc(tmp_path, *paragraphs: str):
    return sx.load(sx.sample("".join(paragraphs)), tmp_path)


def _suspect_indices(results) -> list[int]:
    return [c.index for c in suspect_heading_classes(results)]


def test_left_aligned_titles_in_another_font_are_suspect_headings(tmp_path):
    paragraphs = [fx.text_p(sx.LONG)]
    for title in TITLES:
        paragraphs += [BLANK, _hei(title), fx.text_p(sx.LONG)]
    document, results = _doc(tmp_path, *paragraphs)

    suspects = suspect_heading_classes(results)
    assert _suspect_indices(results) == [3, 6, 9]  # 每组三段：空行、标题、正文
    assert all(c.by_layout and c.category == "heading" and c.confidence == "low" for c in suspects)
    assert "与正文主字体「宋体」不同" in suspects[0].reason
    assert len(body_classes(results)) == 4  # 四段正文长句；标题不再在其中


def test_one_short_line_in_another_font_stays_body(tmp_path):
    """只出现一次的异体字体短句不认（正文里偶尔换个字体的短句很常见）。"""
    document, results = _doc(tmp_path, fx.text_p(sx.LONG), BLANK, _hei("特别说明"), fx.text_p(sx.LONG), fx.text_p(sx.LONG))

    assert _suspect_indices(results) == []
    assert len(body_classes(results)) == 4


def test_one_line_counts_when_it_matches_the_styled_headings_font(tmp_path):
    """文档另有可靠标题、且异体字体正是可靠标题用的字体：一条短行就算。"""
    styled = fx.text_run_p("第一章 总则", sx.FONT_HEI, '<w:pStyle w:val="Heading1"/>')
    document, results = _doc(tmp_path, styled, _hei("投标人须知前附表"), fx.text_p(sx.LONG))

    suspects = suspect_heading_classes(results)
    assert len(suspects) == 1 and "与正文主字体" in suspects[0].reason


def test_a_short_line_right_after_a_body_sentence_is_not_a_heading(tmp_path):
    """紧跟在正文句子后面（没有空行 / 分页隔开）的异体字体短行不认：标题通常另起一处。"""
    document, results = _doc(tmp_path, fx.text_p(sx.LONG), _hei(TITLES[0]), fx.text_p(sx.LONG), _hei(TITLES[1]), fx.text_p(sx.LONG))

    assert _suspect_indices(results) == []


def test_lines_with_punctuation_or_long_lines_in_another_font_stay_body(tmp_path):
    """硬条件不变：带句读的、超过 40 字的，即使字体不同也不算标题。"""
    long_line = _hei("本章说明的内容比较长，需要超过四十个字才能覆盖长度上限的判断逻辑，所以这里继续往后面写一些字，直到明显超过为止")
    document, results = _doc(
        tmp_path,
        fx.text_p(sx.LONG), BLANK, _hei("特别说明，请注意以下事项。"), BLANK, long_line, BLANK,
        _hei(TITLES[0]), _hei(TITLES[1]), _hei(TITLES[2]), fx.text_p(sx.LONG),
    )

    assert _suspect_indices(results) == [7, 8, 9]


def test_last_paragraph_is_never_a_suspect_heading(tmp_path):
    """文末的段落不算标题（它带着全文的节属性）；连着的几条里只有最后那一条被排除。"""
    document, results = _doc(tmp_path, fx.text_p(sx.LONG), BLANK, _hei(TITLES[0]), _hei(TITLES[1]), _hei(TITLES[2]))

    assert _suspect_indices(results) == [3, 4]


def test_body_font_is_learned_from_body_like_paragraphs_only(tmp_path):
    """标题行比正文多的时候，标题字体不能反过来被当成正文主字体。"""
    document, results = _doc(
        tmp_path, fx.text_p(sx.LONG), BLANK, *[_hei(title) for title in TITLES], _hei("评标办法正文部分"), fx.text_p(sx.LONG)
    )

    assert len(suspect_heading_classes(results)) == 4
    assert "与正文主字体「宋体」不同" in suspect_heading_classes(results)[0].reason


def test_mixed_font_paragraph_is_not_judged_by_font(tmp_path):
    """一段里两种字体各占一截：看不出它是「整段换了字体」，不认。"""
    half = "投标人须知前附表另外还有一半是宋体字"
    mixed = fx.p([fx.r(half[:8], sx.FONT_HEI), fx.r(half[8:], sx.FONT_SONG)])
    document, results = _doc(
        tmp_path, fx.text_p(sx.LONG), BLANK, mixed, BLANK, _hei(TITLES[1]), _hei(TITLES[2]), _hei(TITLES[0]), fx.text_p(sx.LONG)
    )

    assert _suspect_indices(results) == [5, 6, 7]
    assert len(body_classes(results)) == 3  # 两段正文长句 + 那个混合字体的段落
