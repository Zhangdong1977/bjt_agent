"""检查引擎的正文 / 标题范围排除封面区段落（services/blind_check_engine/scope.py，任务 38）。

封面上的标题字号大、常用黑体：封面区的段落（归类标了 in_cover 或类别是「封面」）不参与正文字体 / 字号 / 颜色 / 行距
和标题项的判定。纯内存拼 XML，不连库、不联网。
"""

from __future__ import annotations

import pytest

from backend.services.blind_check_docx.classify import ClassificationResults, ParagraphClass
from backend.services.blind_check_engine.scope import body_classes, heading_classes, in_scope
from backend.services.blind_check_engine.types import PASSED
from backend.tests import blind_check_docx_fixtures as fx
from backend.tests import blind_check_engine_fixtures as sx

pytestmark = pytest.mark.unit

PAGE_BREAK = fx.p(fx.run('<w:br w:type="page"/>'))
BIG_HEI = '<w:rFonts w:ascii="Times New Roman" w:hAnsi="Times New Roman" w:eastAsia="黑体"/><w:sz w:val="72"/><w:szCs w:val="72"/>'
COVER = (fx.text_run_p("招 标 文 件", BIG_HEI, '<w:jc w:val="center"/>')
         + fx.text_run_p("（项目名称）", BIG_HEI, '<w:jc w:val="center"/>') + PAGE_BREAK)


def test_cover_paragraphs_do_not_show_up_as_body_violations(tmp_path):
    """封面上的两行黑体 36 磅大字：正文字体 / 字号 / 颜色 / 行距与标题项都只看正文和标题，不看封面。"""
    document, results = sx.load(sx.sample(body=COVER + sx.structured_body(fx.text_p(sx.LONG))), tmp_path)
    assert [c.index for c in results.main if c.in_cover] == [1, 2, 3]
    assert [c.index for c in body_classes(results)] == [5]  # 封面（第 1–3 段）之后才是正文：第 4 段是标题
    items = (("font_names", ["宋体"]), ("size_half_points", 28), ("standard_black", True), ("line_spacing", {"rule": "exact", "pt": 25}))
    for key, value in items:
        outcome = sx.judge(document, results, sx.item("body" if key != "line_spacing" else "paragraph", key, value)).outcome
        assert outcome.status == PASSED and outcome.violations == (), key
    # 标题类检查项（这里的标题 1 是黑体、标题 2 是宋体，按宋体判会违规）：违规里不能出现封面上的段落
    heading = sx.judge(document, results, sx.item("heading", "font_names", ["宋体"])).outcome
    assert heading.violations and all(record.paragraph_index not in (1, 2, 3) for record in heading.violations)


def test_same_big_line_outside_a_cover_is_a_font_heading_not_body(tmp_path):
    """对照：同样的大字不在封面里（后面没有分页符、只有一行，够不成封面）。
    2026-12-18 起它也不再算正文：这一行整段是黑体、与正文主字体不同，又正是本文档可靠标题用的字体，
    按「字体证据」认成低置信的疑似标题（不在封面区），不参与正文字号检查——文档标题不该按正文字号报违规。"""
    document, results = sx.load(sx.sample(body=fx.text_run_p("招 标 文 件", BIG_HEI) + sx.structured_body(fx.text_p(sx.LONG))), tmp_path)
    first = results.main[0]
    assert first.index == 1 and first.in_cover is False and first.category == "heading" and first.by_layout is True
    assert [c.index for c in body_classes(results)] == [3]
    one = sx.judge(document, results, sx.item("body", "size_half_points", 28)).outcome
    assert one.status == PASSED and one.violations == ()


def test_in_scope_ignores_cover_region_and_cover_category():
    """范围判断只看三件事：高 / 中置信、不在封面区、类别不是「封面」。"""
    assert in_scope(ParagraphClass(category="body", index=1))
    assert not in_scope(ParagraphClass(category="body", index=1, in_cover=True))
    assert not in_scope(ParagraphClass(category="cover", index=1))
    assert not in_scope(ParagraphClass(category="body", index=1, confidence="low"))
    assert not in_scope(ParagraphClass(category="heading", index=1, in_cover=True))


def test_scope_functions_drop_paragraphs_flagged_in_cover():
    """按归类结果取范围时，in_cover 为真的段落（哪怕类别是正文 / 标题）被排除。"""
    main = (
        ParagraphClass(category="cover", index=1, in_cover=True),
        ParagraphClass(category="heading", index=2, level=1, in_cover=True),
        ParagraphClass(category="body", index=3, in_cover=True),
        ParagraphClass(category="heading", index=4, level=1),
        ParagraphClass(category="body", index=5),
    )
    results = ClassificationResults(main=main, others=(), cover_end=3)
    assert [c.index for c in body_classes(results)] == [5]
    assert [c.index for c in heading_classes(results)] == [4]
