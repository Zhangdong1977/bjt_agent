"""检查引擎的标题编号检查（services/blind_check_engine/checks_numbering.py，任务 16）：标题序号规则的 8 个写法选项、
校验编号格式、编号连续性、编号不得跳级、标题必须编号、不允许自动编号、各部分独立编号、附件序号。
每项都用构造样本判：合规文档通过、违规文档报出且要求值与实际值正确。纯内存拼 XML，不连库、不联网。"""

from __future__ import annotations

import pytest

from backend.services.blind_check_engine import checks_numbering as cn
from backend.services.blind_check_engine.types import (
    FAILED,
    NEEDS_CONFIRMATION,
    NOT_APPLICABLE,
    NOT_SUPPORTED,
    PASSED,
    finalize,
)
from backend.tests import blind_check_docx_fixtures as fx
from backend.tests import blind_check_engine_fixtures as sx

pytestmark = pytest.mark.unit


def heading(level: int, text: str, extra: str = "") -> str:
    """套「标题 N」样式的段落（高置信标题）。"""
    return fx.text_p(text, '<w:pStyle w:val="Heading%d"/>%s' % (level, extra))


def para(text: str = sx.LONG) -> str:
    return fx.text_p(text)


#: 标题 1–7 都有定义（夹具默认只带标题 1 / 2，没定义的样式会按默认段落样式解析、认不出标题）
ALL_HEADING_STYLES = sx.HEADING_STYLES + "".join(sx.heading_style(n) for n in range(3, 8))


def build(tmp_path, *paragraphs: str, numbering: str = "", styles: str = ALL_HEADING_STYLES, doc_defaults: str = sx.DEFAULTS):
    builder = sx.sample("".join(paragraphs), styles=styles, doc_defaults=doc_defaults)
    if numbering:
        builder.numbering(numbering)
    return sx.load(builder, tmp_path)


def numbered(text: str, num_id: int, ilvl: int = 0, style: int = 1) -> str:
    """挂了自动编号的标题段。"""
    return heading(style, text, '<w:numPr><w:ilvl w:val="%d"/><w:numId w:val="%d"/></w:numPr>' % (ilvl, num_id))


def level(ilvl: int, num_fmt: str, lvl_text: str, start: int = 1) -> str:
    return ('<w:lvl w:ilvl="%d"><w:start w:val="%d"/><w:numFmt w:val="%s"/><w:lvlText w:val="%s"/></w:lvl>'
            % (ilvl, start, num_fmt, lvl_text))


def abstract(abstract_id: int, num_id: int, *levels: str) -> str:
    return ('<w:abstractNum w:abstractNumId="%d"><w:multiLevelType w:val="multilevel"/>%s</w:abstractNum>'
            '<w:num w:numId="%d"><w:abstractNumId w:val="%d"/></w:num>' % (abstract_id, "".join(levels), num_id, abstract_id))


#: 三级多级列表：一、 / （一） / 1.
STD7_AUTO = abstract(
    10, 1,
    level(0, "chineseCounting", "%1、"),
    level(1, "decimal", "（%2）"),
    level(2, "decimal", "%3."),
)
#: 一级从 3 起
START3 = abstract(11, 2, level(0, "chineseCounting", "%1、", start=3))


def part_break(break_type: str = "nextPage") -> str:
    """一个只带节属性的空段：到这里是一节的结束（连续分节符传 ``continuous``）。"""
    return "<w:p><w:pPr>%s</w:pPr></w:p>" % fx.sect_pr(margins=(1417, 1417, 1417, 1417, 851, 992, 0), break_type=break_type)


# ---------------------------------------------------------------------------
# 编号识别
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("text,expected", [
    ("一、总则", ("cn", (1,), "、", "")),
    ("（一）投标函", ("cn", (1,), "", "paren")),
    ("(一)投标函", ("cn", (1,), "", "paren")),
    ("1.概述", ("decimal", (1,), ".", "")),
    ("1.1 概述", ("decimal", (1, 1), " ", "")),
    ("1.1.1、范围", ("decimal", (1, 1, 1), "、", "")),
    ("1、总则", ("decimal", (1,), "、", "")),
    ("1）第五", ("decimal", (1,), "", "paren_right")),
    ("a.说明", ("letter", (1,), ".", "")),
    ("a）说明", ("letter", (1,), "", "paren_right")),
    ("第1章 总则", ("chapter", (1,), " ", "")),
    ("第一章总则", ("chapter", (1,), "", "")),
    ("第二十一章附表", ("chapter", (21,), "", "")),
    ("附件一、投标函", ("attachment", (1,), "、", "")),
    ("附表二 格式", ("attachment", (2,), " ", "")),
    ("附件1：说明", ("attachment", (1,), "：", "")),
    ("１、全角数字", ("decimal", (1,), "、", "")),
])
def test_parse_number_recognises_forms(text, expected):
    number = cn.parse_number(text)

    assert number is not None and number.uncertain == ""
    assert (number.kind, number.values, number.tail, number.wrapper) == expected
    assert text.startswith(number.text) and len(number.text) == number.length


@pytest.mark.parametrize("text", ["总则", "一体化解决方案", "十五五规划", "100MW光伏方案", "2024年度计划", "附件要求", "二〇二六年计划"])
def test_parse_number_rejects_plain_words(text):
    assert cn.parse_number(text) is None


def test_attachment_without_number_is_uncertain():
    number = cn.parse_number("附件：说明")

    assert number.kind == "attachment" and number.values == () and number.uncertain == "「附件」后面没有序号"


@pytest.mark.parametrize("text,value", [("一", 1), ("十", 10), ("十一", 11), ("二十", 20), ("二十一", 21), ("一百", 100), ("一百零一", 101),
                                        ("一百一十", 110), ("一百一十一", 111), ("二百五十五", 255)])
def test_chinese_numerals_to_int(text, value):
    assert cn.cn_to_int(text) == value


@pytest.mark.parametrize("text", ["二〇二六", "一二", "十百"])
def test_unrecognisable_chinese_numerals_are_none(text):
    assert cn.cn_to_int(text) is None


# ---------------------------------------------------------------------------
# 写法表
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("style,examples", [
    ("std7", ("一、", "（一）", "1.", "（1）")),
    ("arabic", ("1.", "1.1", "1.1.1", "1.1.1.1")),
    ("arabic_dun", ("1、", "1.1", "1.1.1", "1.1.1.1")),
    ("chapter", ("第1章", "2.1", "2.1.1", "2.1.1.1")),
    ("hybrid", ("一、", "1、", "1.1", "1.1.1")),
    ("hybrid_dun", ("一、", "1、", "1.1、", "1.1.1、")),
    ("hybrid_dot_dun", ("一、", "1.1、", "1.1.1、", "1.1.1.1、")),
    ("hybrid_dot", ("一、", "1.1", "1.1.1", "1.1.1.1")),
])
def test_every_style_has_eight_options_and_examples(style, examples):
    assert set(cn.STYLE_FORMS) == {"std7", "arabic", "arabic_dun", "chapter", "hybrid", "hybrid_dun", "hybrid_dot_dun", "hybrid_dot"}

    assert cn.STYLE_FORMS[style][2] == examples


def test_examples_follow_the_form_for_deep_levels():
    assert cn.form_example("std7", 5) == "1）" and cn.form_example("std7", 6) == "a." and cn.form_example("std7", 7) == "a）"
    assert cn.level_form("std7", 8) is None and cn.level_form("std7", 0) is None
    assert cn.form_example("hybrid", 5) == "1.1.1.1" and cn.form_example("chapter", 5) == "1.1.1.1.1"


# ---------------------------------------------------------------------------
# 标题序号规则：8 个写法选项
# ---------------------------------------------------------------------------

#: (选项, [(级别, 合规标题)], [(级别, 违规标题, 违规处实际的编号)])
STYLES = [
    ("std7", [(1, "一、总则"), (2, "（一）投标函"), (3, "1.格式"), (4, "（1）内容"), (5, "1）第五级"), (6, "a.说明"), (7, "a）说明")],
     [(2, "一、投标函", "一、"), (3, "1、格式", "1、")]),
    ("arabic", [(1, "1.总则"), (2, "1.1范围"), (3, "1.1.1细则"), (1, "2.附则"), (1, "3、其它写法也认")],
     [(1, "一、总则", "一、"), (2, "（一）范围", "（一）"), (2, "1.1.1段数不对", "1.1.1")]),
    ("arabic_dun", [(1, "1、总则"), (2, "1.1范围"), (3, "1.1.1细则")], [(1, "1.总则", "1."), (3, "1.1.1、细则", "1.1.1、")]),
    ("chapter", [(1, "第1章 总则"), (2, "2.1范围"), (3, "2.1.1细则"), (1, "第2章 附则")],
     [(1, "第一章 总则", "第一章"), (1, "一、总则", "一、"), (2, "1、范围", "1、")]),
    ("hybrid", [(1, "一、总则"), (2, "1、范围"), (3, "1.1细则"), (4, "1.1.1再细")],
     [(2, "（一）范围", "（一）"), (3, "1.1、细则", "1.1、"), (2, "1.1段数不对", "1.1")]),
    ("hybrid_dun", [(1, "一、总则"), (2, "1、范围"), (3, "1.1、细则"), (4, "1.1.1、再细")],
     [(3, "1.1细则", "1.1"), (2, "1.1、范围", "1.1、")]),
    ("hybrid_dot_dun", [(1, "一、总则"), (2, "1.1、范围"), (3, "1.1.1、细则")], [(2, "1、范围", "1、"), (2, "1.1范围", "1.1")]),
    ("hybrid_dot", [(1, "一、总则"), (2, "1.1范围"), (3, "1.1.1细则")], [(2, "1.1、范围", "1.1、"), (2, "1、范围", "1、")]),
]


def style_document(paragraphs) -> str:
    """按 (级别, 文字) 列表拼标题，每两个标题之间放一段正文。"""
    pieces = []
    for level, text in paragraphs:
        pieces += [heading(level, text), para()]
    return "".join(pieces)


@pytest.mark.parametrize("style,good,_bad", STYLES, ids=[row[0] for row in STYLES])
def test_number_style_passes_headings_written_as_the_option_describes(tmp_path, style, good, _bad):
    document, results = build(tmp_path, style_document(good))

    result = cn.check_number_style(document, results, style)

    assert result.violations == () and result.undetermined == 0 and result.unsupported is None
    assert result.actual_summary == "共 %d 段带编号的标题：写法符合的 %d 段、不符合的 0 段" % (len(good), len(good))


@pytest.mark.parametrize("style,_good,bad", STYLES, ids=[row[0] for row in STYLES])
@pytest.mark.parametrize("which", [0, 1], ids=["写法不同的那一处", "另一处写法不同的"])
def test_number_style_reports_headings_written_differently(tmp_path, style, _good, bad, which):
    level, text, actual = bad[which]
    first = STYLES[[row[0] for row in STYLES].index(style)][1][0][1]
    document, results = build(tmp_path, style_document([(1, first), (level, text)]))

    result = cn.check_number_style(document, results, style)
    outcome = finalize(result)

    assert outcome.status == FAILED and outcome.violation_count == 1
    violation = outcome.violations[0]
    assert violation.paragraph_index == 3 and violation.excerpt == text  # 第 1 段标题、第 2 段正文、第 3 段是它
    assert violation.actual_display == actual
    parsed = cn.parse_number(text)
    assert violation.actual_value == {
        "source": "manual", "number": actual, "level": level, "kind": parsed.kind,
        "values": list(parsed.values), "tail": parsed.tail, "wrapper": parsed.wrapper,
    }
    assert violation.char_start == 0 and violation.char_end == parsed.length
    assert violation.location_label == "第 3 段" and violation.story == "main"
    assert violation.detail.startswith("要求%s编号写成「%s」" % (cn._level_name(level), cn.form_example(style, level)))
    assert violation.detail.endswith("本段实际是「%s」" % actual)
    assert result.actual_summary == "共 2 段带编号的标题：写法符合的 1 段、不符合的 1 段"


def test_number_style_none_option_is_not_applicable(tmp_path):
    document, results = build(tmp_path, heading(1, "随便什么标题"))

    result = cn.check_number_style(document, results, "none")

    assert finalize(result).status == NOT_APPLICABLE


def test_number_style_with_unknown_option_is_not_supported(tmp_path):
    document, results = build(tmp_path, heading(1, "一、总则"))

    result = cn.check_number_style(document, results, "roman")

    assert result.unsupported and "不在 9 个选项里" in result.unsupported


def test_number_style_ignores_unnumbered_headings_and_attachment_headings(tmp_path):
    document, results = build(tmp_path, heading(1, "一、总则"), heading(2, "没有编号"), heading(1, "附件一、投标函"), heading(2, "（一）范围"))

    result = cn.check_number_style(document, results, "std7")

    assert result.violations == ()
    assert result.actual_summary == "共 2 段带编号的标题：写法符合的 2 段、不符合的 0 段"
    assert result.notes == ("另有 1 段标题没有编号，本项没有比对（归「标题必须编号」那一项）",)


def test_number_style_without_any_numbered_heading_is_not_applicable(tmp_path):
    document, results = build(tmp_path, heading(1, "总则"), heading(2, "范围"))

    result = cn.check_number_style(document, results, "std7")

    assert result.violations == () and "都没有编号" in result.not_applicable_note


def test_number_style_deeper_than_the_written_forms_is_undetermined(tmp_path):
    styles = sx.HEADING_STYLES + "".join(sx.heading_style(n) for n in range(3, 9))
    document, results = build(tmp_path, heading(1, "一、总则"), heading(8, "1.1.1.1.1.1.1.1 八级"), styles=styles)
    result = cn.check_number_style(document, results, "std7")
    outcome = finalize(result)

    assert outcome.status == NEEDS_CONFIRMATION and result.violations == ()
    assert "另有 1 段标题的级别深于方案给出的写法" in outcome.coverage_note


# ---------------------------------------------------------------------------
# 自动编号：按编号定义推算显示文本
# ---------------------------------------------------------------------------


def test_auto_number_multilevel_list_is_computed_from_the_definition(tmp_path):
    document, results = build(tmp_path, numbered("总则", 1, 0), numbered("投标函", 1, 1, 2), numbered("开标一览表", 1, 1, 2),
                              numbered("附则", 1, 0), numbered("其它", 1, 1, 2), numbering=STD7_AUTO)

    shown = cn.auto_numbers(document)
    # 第二级定义的是 decimal「（%2）」，所以显示「（1）」；遇到一级之后二级重新从 1 起
    assert [shown[index].text for index in sorted(shown)] == ["一、", "（1）", "（2）", "二、", "（1）"]

    entries = cn.heading_numbers(document, results)
    assert [(entry.level, entry.number.text, entry.source) for entry in entries] == [
        (1, "一、", "auto"), (2, "（1）", "auto"), (2, "（2）", "auto"), (1, "二、", "auto"), (2, "（1）", "auto")]


def test_auto_number_start_value_other_than_one(tmp_path):
    document, _results = build(tmp_path, numbered("总则", 2), numbered("附则", 2), numbering=START3)

    entries = cn.heading_numbers(document, _results)

    assert [entry.number.values for entry in entries] == [(3,), (4,)]
    assert [entry.number.text for entry in entries] == ["三、", "四、"]


def test_auto_number_with_missing_definition_is_undetermined_not_guessed(tmp_path):
    document, results = build(tmp_path, numbered("总则", 7), numbered("附则", 7), numbering=STD7_AUTO)

    entries = cn.heading_numbers(document, results)
    assert [entry.source for entry in entries] == ["unknown", "unknown"]
    assert "numId=7" in entries[0].reason

    style = finalize(cn.check_number_style(document, results, "std7"))
    assert style.status == NEEDS_CONFIRMATION and "有 2 段标题的编号写法判不准" in style.coverage_note

    required = cn.check_require_number(document, results, True)
    assert required.violations == ()  # 挂了编号定义就算有编号

    auto = cn.check_no_auto_number(document, results, True)
    assert len(auto.violations) == 2 and "显示文本推不出" in auto.violations[0].actual_display


def test_auto_number_bullet_and_unsupported_format(tmp_path):
    numbering = abstract(20, 3, level(0, "bullet", "●")) + abstract(21, 4, level(0, "ordinal", "%1"))
    document, _results = build(tmp_path, numbered("总则", 3), numbered("附则", 4), numbering=numbering)

    entries = cn.heading_numbers(document, _results)
    assert [entry.source for entry in entries] == ["bullet", "unknown"] and "不支持" in entries[1].reason


def test_separate_num_ids_restart_their_own_counters(tmp_path):
    numbering = STD7_AUTO + abstract(12, 5, level(0, "chineseCounting", "%1、"))
    document, _results = build(tmp_path, numbered("总则", 1, 0), numbered("附则", 5, 0), numbering=numbering)

    assert [entry.number.text for entry in cn.heading_numbers(document, _results)] == ["一、", "一、"]


def test_body_list_items_share_the_counter_of_the_same_num_id(tmp_path):
    item = fx.text_p("正文里的列表项", '<w:numPr><w:ilvl w:val="0"/><w:numId w:val="1"/></w:numPr>')
    document, _results = build(tmp_path, numbered("总则", 1, 0), item, numbered("附则", 1, 0), numbering=STD7_AUTO)

    assert [entry.number.text for entry in cn.heading_numbers(document, _results)] == ["一、", "三、"]


# ---------------------------------------------------------------------------
# 标题编号连续性
# ---------------------------------------------------------------------------


def sequence_doc(tmp_path, *texts, level: int = 2, first: tuple = (1, "一、总则")):
    """一个一级标题后面跟若干同级标题（默认二级）：[(级别, 文字)]，第 k 个标题的段序号是 2k−1。"""
    return build(tmp_path, style_document([first] + [(level, text) for text in texts]))


def test_sequence_passes_when_each_level_counts_from_one_under_its_parent(tmp_path):
    document, results = build(tmp_path, style_document([
        (1, "一、总则"), (2, "（一）范围"), (2, "（二）内容"), (1, "二、附则"), (2, "（一）其它"),
    ]))

    result = cn.check_number_sequence(document, results, True)

    assert result.violations == () and result.undetermined == 0
    assert result.actual_summary == "共 5 段带编号的标题，编号不连续的 0 段"


@pytest.mark.parametrize("third,kind,expected", [("（三）内容", "跳号", "（二）"), ("（一）内容", "重复或倒退", "（二）")])
def test_sequence_reports_skipped_and_repeated_numbers(tmp_path, third, kind, expected):
    document, results = sequence_doc(tmp_path, "（一）范围", third)

    result = cn.check_number_sequence(document, results, True)
    outcome = finalize(result)

    assert outcome.status == FAILED and outcome.violation_count == 1
    violation = outcome.violations[0]
    assert violation.paragraph_index == 5 and violation.actual_display == third[:3]
    assert violation.detail == "要求同级标题编号连续；本级的上一个编号是「（一）」，本段应接「%s」，实际写成「%s」（%s）" % (
        expected, third[:3], kind)
    assert result.actual_summary == "共 3 段带编号的标题，编号不连续的 1 段"


def test_sequence_restarts_under_the_next_higher_heading(tmp_path):
    document, results = build(tmp_path, style_document([(1, "一、总则"), (2, "（一）范围"), (1, "二、附则"), (2, "（二）内容")]))

    result = cn.check_number_sequence(document, results, True)

    assert len(result.violations) == 1
    assert result.violations[0].paragraph_index == 7
    assert "本级的编号应在上一级标题之后重新从「（一）」，本段是「（二）」" in result.violations[0].detail


def test_sequence_first_number_must_be_one(tmp_path):
    document, results = build(tmp_path, style_document([(1, "二、总则")]))

    result = cn.check_number_sequence(document, results, True)

    assert "本级的编号应从「一、」，本段是「二、」" in result.violations[0].detail


def test_sequence_dotted_prefix_must_follow_the_current_parent(tmp_path):
    document, results = build(tmp_path, style_document([(1, "一、总则"), (2, "1.1范围"), (1, "二、附则"), (2, "1.1内容")]))

    result = cn.check_number_sequence(document, results, True)

    assert len(result.violations) == 1 and result.violations[0].paragraph_index == 7
    assert result.violations[0].detail == (
        "要求同级标题编号连续；本段编号是「1.1」，但当前上级标题的编号是「二、」，本段编号的前几段应与之一致")


def test_sequence_dotted_numbers_count_within_their_level(tmp_path):
    document, results = build(tmp_path, style_document([(1, "一、总则"), (2, "1.1范围"), (2, "1.3内容")]))

    result = cn.check_number_sequence(document, results, True)

    assert "本段应接「1.2」，实际写成「1.3」（跳号）" in result.violations[0].detail


def test_sequence_for_auto_numbers(tmp_path):
    document, results = build(tmp_path, numbered("总则", 1, 0), numbered("附则", 1, 0), numbered("再一处", 1, 0), numbering=STD7_AUTO)

    assert cn.check_number_sequence(document, results, True).violations == ()


def test_sequence_switch_must_be_true(tmp_path):
    document, results = build(tmp_path, heading(1, "一、总则"))

    assert cn.check_number_sequence(document, results, "是").unsupported


# ---------------------------------------------------------------------------
# 校验编号格式
# ---------------------------------------------------------------------------


def test_number_format_passes_when_each_level_has_one_spelling(tmp_path):
    document, results = build(tmp_path, style_document([(1, "一、总则"), (2, "（一）范围"), (1, "二、附则")]))

    result = cn.check_number_format(document, results, True)

    assert result.violations == () and result.undetermined == 0
    assert result.actual_summary == "共 3 段带编号的标题，写法与同级其它标题不一致的 0 段，编号重复的 0 段"
    assert result.notes == ("本项按「同一级标题的编号写法一致」判（编号与标题文字之间有没有空格不算差别）；与所选「标题序号规则」是否相符由那一项判",)


def test_number_format_ignores_a_space_between_the_number_and_the_title(tmp_path):
    document, results = build(tmp_path, style_document([(1, "1.1 总则"), (1, "1.1附则"), (1, "1.2 其它")]))

    result = cn.check_number_format(document, results, True)

    assert result.violations == () and result.actual_summary.endswith("不一致的 0 段，编号重复的 0 段")


def test_number_format_reports_the_odd_spelling_out(tmp_path):
    document, results = build(tmp_path, style_document([(1, "一、总则"), (1, "二、附则"), (1, "三.说明")]))

    result = cn.check_number_format(document, results, True)
    outcome = finalize(result)

    assert outcome.status == FAILED and outcome.violation_count == 1
    violation = outcome.violations[0]
    assert violation.paragraph_index == 5 and violation.actual_display == "三."
    assert violation.detail == "要求同一级标题的编号写法一致；本级其它标题写成「一、」，本段是「三.」"
    assert result.actual_summary == "共 3 段带编号的标题，写法与同级其它标题不一致的 1 段，编号重复的 0 段"


def test_number_format_reports_a_manual_number_typed_on_top_of_the_auto_number(tmp_path):
    document, results = build(tmp_path, numbered("一、总则", 1, 0), numbering=STD7_AUTO)

    result = cn.check_number_format(document, results, True)
    outcome = finalize(result)

    assert outcome.status == FAILED and outcome.violation_count == 1
    violation = outcome.violations[0]
    assert violation.excerpt == "【自动编号 一、】一、总则" and violation.actual_display == "一、 + 一、"
    assert violation.detail == "本段既有自动编号「一、」，文字里又手打了编号「一、」，编号重复"
    assert result.actual_summary == "共 1 段带编号的标题，写法与同级其它标题不一致的 0 段，编号重复的 1 段"


def test_number_format_without_numbered_headings_is_not_applicable(tmp_path):
    document, results = build(tmp_path, heading(1, "总则"))

    assert finalize(cn.check_number_format(document, results, True)).status == NOT_APPLICABLE


# ---------------------------------------------------------------------------
# 编号不得跳级
# ---------------------------------------------------------------------------


def test_no_level_jump_passes_when_levels_step_one_at_a_time(tmp_path):
    document, results = build(tmp_path, style_document([
        (1, "一、总则"), (2, "（一）范围"), (3, "1.格式"), (2, "（二）内容"), (1, "二、附则"),
    ]))

    result = cn.check_no_level_jump(document, results, True)

    assert result.violations == () and result.actual_summary == "共 5 段标题，跳级的 0 段"


def test_no_level_jump_reports_a_heading_that_skips_a_level(tmp_path):
    document, results = build(tmp_path, style_document([(1, "一、总则"), (3, "1.格式"), (2, "（一）回到二级")]))

    result = cn.check_no_level_jump(document, results, True)

    assert len(result.violations) == 1
    violation = result.violations[0]
    assert violation.paragraph_index == 3 and violation.actual_display == "1."
    assert violation.detail == "要求编号不得跳级；上一个标题是一级标题，本段是三级标题，中间少了 1 级"
    assert result.actual_summary == "共 3 段标题，跳级的 1 段"


def test_no_level_jump_counts_unnumbered_headings_by_level(tmp_path):
    document, results = build(tmp_path, style_document([(1, "一、总则"), (4, "没有编号的四级")]))

    assert len(cn.check_no_level_jump(document, results, True).violations) == 1


# ---------------------------------------------------------------------------
# 标题必须编号、不允许自动编号
# ---------------------------------------------------------------------------


def test_require_number_passes_when_every_heading_has_a_number(tmp_path):
    document, results = build(tmp_path, style_document([(1, "一、总则"), (2, "（一）范围"), (1, "附件一、投标函")]))

    result = cn.check_require_number(document, results, True)

    assert result.violations == () and result.actual_summary == "共 3 段标题，没有编号的 0 段（其中只有项目符号的 0 段）"


def test_require_number_reports_headings_without_a_number(tmp_path):
    document, results = build(tmp_path, style_document([(1, "一、总则"), (2, "范围")]))

    result = cn.check_require_number(document, results, True)

    assert len(result.violations) == 1
    violation = result.violations[0]
    assert violation.paragraph_index == 3 and violation.excerpt == "范围"
    assert violation.actual_display == "无编号"
    assert violation.actual_value == {"source": "none", "number": None, "level": 2, "kind": None, "values": [], "tail": "", "wrapper": ""}
    assert violation.char_start is None and violation.char_end is None
    assert violation.detail == "要求每个标题都必须带序号；本段没有编号"


def test_require_number_reports_a_heading_numbered_with_a_bullet(tmp_path):
    numbering = abstract(20, 3, level(0, "bullet", "●"))
    document, results = build(tmp_path, numbered("总则", 3), numbering=numbering)

    result = cn.check_require_number(document, results, True)

    assert result.violations[0].actual_display == "只有项目符号"
    assert "本段的自动编号是项目符号，不是序号" in result.violations[0].detail


def test_no_auto_number_reports_every_heading_with_a_numbering_definition(tmp_path):
    document, results = build(tmp_path, numbered("总则", 1, 0), numbered("附则", 1, 0), numbering=STD7_AUTO)

    result = cn.check_no_auto_number(document, results, True)

    assert len(result.violations) == 2 and result.not_applicable_note is None
    violation = result.violations[0]
    assert violation.paragraph_index == 1 and violation.actual_display == "自动编号「一、」"
    assert violation.actual_value["num_id"] == 1 and violation.actual_value["ilvl"] == 0 and violation.actual_value["source"] == "auto"
    assert violation.excerpt == "【自动编号 一、】总则" and violation.char_start is None
    assert violation.detail == "要求标题不得使用 Word 自动编号；本段挂了自动编号（numId=1、第 1 级），显示为「一、」"
    assert result.actual_summary == "共 2 段标题，挂了自动编号的 2 段"


def test_no_auto_number_counts_numbering_inherited_from_the_paragraph_style(tmp_path):
    style = sx.heading_style(1).replace(
        "<w:pPr><w:outlineLvl", '<w:pPr><w:numPr><w:ilvl w:val="0"/><w:numId w:val="1"/></w:numPr><w:outlineLvl', 1)
    document, results = build(tmp_path, heading(1, "总则"), numbering=STD7_AUTO, styles=style + sx.heading_style(2))

    assert len(cn.check_no_auto_number(document, results, True).violations) == 1


def test_no_auto_number_is_not_applicable_when_nothing_is_auto_numbered(tmp_path):
    document, results = build(tmp_path, heading(1, "一、总则"))

    result = cn.check_no_auto_number(document, results, True)
    outcome = finalize(result)

    assert outcome.status == NOT_APPLICABLE
    assert "标题段落都没有挂自动编号（共看了 1 段），本项没有可报的违规" in outcome.coverage_note


@pytest.mark.parametrize("name", ["check_require_number", "check_no_auto_number", "check_no_level_jump",
                                  "check_attachment_number", "check_restart_per_section"])
def test_switch_items_reject_other_values(tmp_path, name):
    document, results = build(tmp_path, heading(1, "一、总则"))

    assert getattr(cn, name)(document, results, "开").unsupported


# ---------------------------------------------------------------------------
# 附件 / 附表 / 附图标题序号
# ---------------------------------------------------------------------------


def test_attachment_number_passes_with_chinese_numerals_and_a_dunhao(tmp_path):
    document, results = build(tmp_path, style_document([(1, "附件一、投标函"), (1, "附表一、格式"), (1, "附件二、报价表")]))

    result = cn.check_attachment_number(document, results, True)

    assert result.violations == () and result.actual_summary == "共 3 段附件 / 附表 / 附图标题，序号不合要求的 0 段"


def test_attachment_number_reports_the_spelling(tmp_path):
    document, results = build(tmp_path, style_document([(1, "附件1：说明")]))

    result = cn.check_attachment_number(document, results, True)

    assert result.violations[0].detail == (
        "要求附件 / 附表 / 附图标题的序号写成「附件一、」这样（中文数字加顿号）并依次递增；本段是「附件1：」："
        "序号应用中文数字（如「附件一、」），本段写的是阿拉伯数字；序号后面应加顿号「、」，本段后面是「：」")


def test_attachment_number_reports_a_gap_in_the_sequence(tmp_path):
    document, results = build(tmp_path, style_document([(1, "附件一、投标函"), (1, "附件三、报价表"), (1, "附图一、布置")]))

    result = cn.check_attachment_number(document, results, True)

    assert len(result.violations) == 1 and result.violations[0].paragraph_index == 3
    assert "本段应是「附件二、」" in result.violations[0].detail
    assert result.actual_summary == "共 3 段附件 / 附表 / 附图标题，序号不合要求的 1 段"


def test_attachment_number_without_such_headings_is_not_applicable(tmp_path):
    document, results = build(tmp_path, style_document([(1, "一、总则")]))

    result = cn.check_attachment_number(document, results, True)

    assert "没有以「附件 / 附表 / 附图」开头的" in result.not_applicable_note


# ---------------------------------------------------------------------------
# 各部分独立编号
# ---------------------------------------------------------------------------


def two_parts(tmp_path, second: list, break_type: str = "nextPage", middle: list = ((1, "二、附则"),)):
    """第一部分「一、总则」+ ``middle``，分节符，第二部分 ``second``。"""
    return build(tmp_path, style_document([(1, "一、总则")] + list(middle)) + part_break(break_type) + style_document(second))


def test_restart_per_section_passes_when_each_part_starts_from_one(tmp_path):
    document, results = two_parts(tmp_path, [(1, "一、技术方案"), (2, "（一）概述")])

    result = cn.check_restart_per_section(document, results, True)

    assert result.violations == () and result.undetermined == 0
    assert result.actual_summary == "文档按分节符分成 2 个有标题的部分，开头的编号没有重新开始的 0 处"


def test_restart_per_section_reports_a_part_that_continues_the_numbering(tmp_path):
    document, results = two_parts(tmp_path, [(1, "三、技术方案")])

    result = cn.check_restart_per_section(document, results, True)

    assert len(result.violations) == 1
    violation = result.violations[0]
    assert violation.actual_display == "三、"
    assert violation.detail == "要求各部分独立编号（每个部分的标题从「一、」重新开始）；这是第 2 个部分里一级标题的第一个标题，本级的编号应从「一、」，本段是「三、」"


def test_restart_per_section_reports_a_sub_level_that_does_not_restart(tmp_path):
    document, results = two_parts(tmp_path, [(1, "一、技术方案"), (2, "（二）概述")])

    assert len(cn.check_restart_per_section(document, results, True).violations) == 1


def test_restart_per_section_needs_confirmation_without_a_section_break(tmp_path):
    document, results = build(tmp_path, style_document([(1, "一、总则"), (1, "二、附则")]))

    result = cn.check_restart_per_section(document, results, True)
    outcome = finalize(result)

    assert outcome.status == NEEDS_CONFIRMATION and result.violations == ()
    assert "文档没有把标题分开的分节符，分不出「各部分」" in outcome.coverage_note


def test_continuous_section_breaks_do_not_split_parts(tmp_path):
    document, results = two_parts(tmp_path, [(1, "一、技术方案")], break_type="continuous")

    assert finalize(cn.check_restart_per_section(document, results, True)).status == NEEDS_CONFIRMATION


def test_restart_per_section_needs_confirmation_when_a_part_does_not_start_with_level_one(tmp_path):
    document, results = two_parts(tmp_path, [(2, "（一）技术方案"), (2, "（二）概述")])

    result = cn.check_restart_per_section(document, results, True)
    outcome = finalize(result)

    assert outcome.status == NEEDS_CONFIRMATION and result.violations == ()
    assert "第 2 个部分开头的第一个标题是二级标题，看不出它是新的部分还是上一部分的延续（共 2 段标题）" in outcome.coverage_note


# ---------------------------------------------------------------------------
# 经引擎正式口径（runner.evaluate_item）：登记、降级、开关为否
# ---------------------------------------------------------------------------

KEYS = ["number_style", "check_attachment_number", "require_number", "check_number_format", "check_number_sequence",
        "no_auto_number", "no_level_jump", "restart_per_section"]


#: 这份文档（一、 / （一） / 二、，无附件标题、无自动编号、无分节符）上各项应有的结论
STATUSES = {"check_attachment_number": NOT_APPLICABLE, "no_auto_number": NOT_APPLICABLE, "restart_per_section": NEEDS_CONFIRMATION}


@pytest.mark.parametrize("key", KEYS)
def test_every_item_is_registered_and_judged_on_a_compliant_document(tmp_path, key):
    document, results = build(tmp_path, style_document([(1, "一、总则"), (2, "（一）范围"), (1, "二、附则")]))
    value = "std7" if key == "number_style" else True

    one = sx.judge(document, results, sx.item("heading", key, value))

    assert one.outcome.status == STATUSES.get(key, PASSED), (key, one.outcome)
    assert one.outcome.violation_count == 0


@pytest.mark.parametrize("key", KEYS)
def test_items_need_confirmation_when_the_document_has_no_reliable_headings(tmp_path, key):
    document, results = build(tmp_path, fx.text_p("一、总则"), fx.text_p(sx.LONG), styles="")
    value = "std7" if key == "number_style" else True

    one = sx.judge(document, results, sx.item("heading", key, value))

    assert one.outcome.status == NEEDS_CONFIRMATION and one.outcome.violation_count == 0
    assert "全文没有用标题样式或大纲级别标记的段落" in one.outcome.coverage_note


@pytest.mark.parametrize("key", KEYS[1:])
def test_switch_items_are_skipped_when_off(tmp_path, key):
    document, results = build(tmp_path, style_document([(1, "一、总则")]))

    one = sx.judge(document, results, sx.item("heading", key, False))

    assert one.outcome.status == "skipped"


def test_suspect_headings_make_a_clean_result_need_confirmation(tmp_path):
    """有可靠标题的文档里，居中的手工编号行没套标题样式（低置信）：没查出违规时不判通过。"""
    centered = fx.text_p("（五）没套样式的标题", '<w:jc w:val="center"/>')
    document, results = build(tmp_path, style_document([(1, "一、总则")]) + centered + para())

    suspects = cn._suspect_counts(results)
    assert suspects[0] == 1
    result = cn.check_number_sequence(document, results, True)
    outcome = finalize(result)

    assert outcome.status == NEEDS_CONFIRMATION and "正文里另有 1 段像手工编号" not in outcome.coverage_note
    assert "有 1 段标题的编号没判准（有自动编号但推不出显示文本，或正文里像手工编号标题的低置信段落）（判不准），需人工确认" in outcome.coverage_note


def test_empty_document_needs_confirmation_for_every_item(tmp_path):
    document, results = build(tmp_path)

    one = sx.judge(document, results, sx.item("heading", "require_number", True))

    assert one.outcome.status == NEEDS_CONFIRMATION
