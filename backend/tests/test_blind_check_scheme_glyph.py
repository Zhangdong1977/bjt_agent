"""粘贴解析的三处降噪与字形禁令核对（2026-12-24，手工验证标准10 时发现，49 号文档变更日志当日条）。

* 引用按条款编号选段：同一句话在原文里一字不差地写了几处时，取模型给的编号所在的那一段；
* 模型放进 unparsed 的「解释」（这句已经落成了检查项，只是没完全拆开）、整句豁免说明，不进「未解析」；
* 「所有字体均不得出现加粗、加色、倾斜、下划线」「所有文字、图、表均为黑色」这类一句对几组文字提几样要求的，
  按「组 × 样」核对模型有没有各出对应项，缺的点名。

样本取自生产真实要求（标准10），纯单测，不调模型。
"""

from __future__ import annotations

import copy
from typing import Any

import pytest

from backend.services import blind_check_scheme_parse as parse
from backend.services.blind_check_scheme_catalog import SchemeCatalog, build_catalog
from backend.tests import blind_check_scheme_fixtures as fx

pytestmark = pytest.mark.unit

STD10 = (
    "10.2.2颜色要求：所有文字、图、表均为黑色。\n"
    "10.2.3字体要求：标题及正文部分所用文字均采用“宋体”四号“常规”字；所有字体均不得出现加粗、加色、倾斜、下划线等标记。\n"
    "10.2.4排版要求：不得设置封面、目录。\n"
    "10.2.5图、表要求：图内的字体、字号不作要求。表内文字均采用“宋体”四号“常规”字，均不得出现加粗、加色、倾斜、下划线等标记。\n"
)
TABLE_BAN = "均不得出现加粗、加色、倾斜、下划线等标记"
ALL_BAN = "所有字体均不得出现加粗、加色、倾斜、下划线等标记"
ALL_BLACK = "所有文字、图、表均为黑色"


def _catalog() -> SchemeCatalog:
    """手拼目录 + 字形禁令核对用到的检测项（键名与真实目录一致）。"""
    schema = copy.deepcopy(fx.synthetic_schema())
    extra = {
        "heading": [
            {"key": "no_color", "label": "不允许标题加色", "type": "check", "level": "fatal", "default": True},
            {"key": "no_italic", "label": "不允许标题倾斜", "type": "check", "level": "fatal", "default": False},
            {"key": "no_underline", "label": "不允许标题下划线", "type": "check", "level": "fatal", "default": False},
            {"key": "font_extra", "label": "标题不得倾斜/下划线", "type": "check", "level": "fatal", "default": False},
        ],
        "body": [
            {"key": "font_extra", "label": "正文禁止加粗、倾斜、下划线", "type": "check", "level": "fatal", "default": False},
            {"key": "no_color", "label": "不允许正文彩色", "type": "check", "level": "fatal", "default": True},
        ],
        "figure": [
            {"key": "no_bold", "label": "不允许图表加粗", "type": "check", "level": "fatal", "default": True},
            {"key": "no_color", "label": "不允许图表彩色", "type": "check", "level": "fatal", "default": True},
            {"key": "font_extra", "label": "图表内字体额外设置", "type": "check", "level": "fatal", "default": False},
            {"key": "no_emphasis", "label": "不允许图表字体着重号", "type": "check", "level": "fatal", "default": False},
        ],
    }
    for group, fields in extra.items():
        schema["rule_schema"][group]["fields"].extend(fields)
    return build_catalog(schema)


def _item(group: str, item: str, quote: str, where: str | None = None, raw: str = "是") -> dict[str, Any]:
    return {"group": group, "item": item, "raw": raw, "quote": quote, "where": where, "note": None}


def _unparsed(result, text_part: str) -> list[str]:
    return [sentence.reason for sentence in result.unparsed if text_part in sentence.text]


def _glyph_hints(result) -> list[str]:
    """三句字形要求（全文禁令、表内文字禁令、均为黑色）上的全部未解析理由；别的句子不在这些用例的模型输出里，不管。"""
    return [sentence.reason for sentence in result.unparsed if any(part in sentence.text for part in (ALL_BAN, TABLE_BAN, ALL_BLACK))]


def _requirement(line: str, clause_index: int = 0):
    """一行里的第几个分句读成什么。"""
    paragraphs = parse._Paragraphs(line)
    lines = paragraphs.lines
    line_start, line_end, _number = lines[0]
    clauses = parse._split_clauses(line, line_start, line_end)
    start, end = clauses[clause_index]
    return parse._glyph_requirement(
        line, start, end, previous=parse._clauses_before(line, lines, 0, clause_index), continuation=parse._wrapped_tail(line, lines, 0)
    )


def _read(line: str, clause_index: int = 0):
    requirement = _requirement(line, clause_index)
    if requirement is None:
        return None
    return sorted(requirement.groups), [name for name, _mapping in requirement.effects], requirement.has_unknown


# ---------------------------------------------------------------------------
# 引用按条款编号选段
# ---------------------------------------------------------------------------


def test_locate_prefers_the_paragraph_named_by_the_clause_number():
    """「均不得出现加粗、加色、倾斜、下划线等标记」在第 2 段（全文要求）和第 4 段（表内文字要求）各出现一次：
    模型说它在 10.2.5，就定位到第 4 段；没给编号、或编号在哪段都找不到，照旧取全文第一处。"""
    folded = parse._Folded(STD10)
    paragraphs = parse._Paragraphs(STD10)

    assert paragraphs.where(folded.locate(TABLE_BAN)[0][0]) == "第 2 段"
    assert paragraphs.where(folded.locate(TABLE_BAN, within=paragraphs.label_spans("10.2.5"))[0][0]) == "第 4 段"
    assert paragraphs.where(folded.locate(TABLE_BAN, within=paragraphs.label_spans("9.9.9"))[0][0]) == "第 2 段"
    assert paragraphs.where(folded.locate(TABLE_BAN, within=paragraphs.label_spans(""))[0][0]) == "第 2 段"


def test_label_spans_puts_paragraphs_starting_with_the_number_first():
    paragraphs = parse._Paragraphs("按 10.2.5 的要求编制。\n10.2.5图、表要求：……\n")

    spans = paragraphs.label_spans("10.2.5")

    assert [paragraphs.where(span[0]) for span in spans] == ["第 2 段", "第 1 段"]


def test_same_requirement_in_two_paragraphs_reports_both_paragraphs_and_no_false_alarm():
    """同一检测项在两段各提了一次：「原文多处…」提示里的两个位置都要对，第 4 段那句不再被查漏报成「未识别成检查项」。"""
    items = [
        _item("图表", "不允许图表加粗", ALL_BAN, "10.2.3"),
        _item("图表", "不允许图表加粗", TABLE_BAN, "10.2.5"),
        _item("图表", "不允许图表彩色", ALL_BAN, "10.2.3"),
        _item("图表", "不允许图表彩色", TABLE_BAN, "10.2.5"),
        _item("图表", "图表内字体额外设置", ALL_BAN, "10.2.3"),
        _item("图表", "图表内字体额外设置", TABLE_BAN, "10.2.5"),
    ]
    result = parse.assemble_result(STD10, {"items": items, "unparsed": []}, _catalog())

    bold = next(item for item in result.items if item.label == "不允许图表加粗")
    assert bold.warnings == ["原文多处对本项提出同一要求（第 2 段（10.2.3）、第 4 段（10.2.5））"]
    # 这个用例的模型输出只有图表组：标题、正文两组缺项照常点名，但第 4 段那句（图表组三项都到了）不该有任何提示
    assert [sentence.reason for sentence in result.unparsed if sentence.text == TABLE_BAN] == []


# ---------------------------------------------------------------------------
# 模型放进 unparsed 的解释与豁免说明
# ---------------------------------------------------------------------------


def _all_glyph_items() -> list[dict[str, Any]]:
    items = []
    for group, names in (
        ("标题", ["不允许标题加粗", "不允许标题加色", "不允许标题倾斜", "不允许标题下划线"]),
        ("正文", ["正文禁止加粗、倾斜、下划线", "不允许正文彩色"]),
        ("图表", ["不允许图表加粗", "不允许图表彩色", "图表内字体额外设置"]),
    ):
        items.extend(_item(group, name, ALL_BAN, "10.2.3") for name in names)
    items.extend(
        _item(group, name, ALL_BLACK, "10.2.2")
        for group, name in (("标题", "不允许标题加色"), ("正文", "不允许正文彩色"), ("图表", "不允许图表彩色"))
    )
    return items


def test_model_explanation_of_a_fully_mapped_sentence_is_not_listed():
    """模型把「所有文字、图、表均为黑色」落成了三组检查项，又在 unparsed 里写了一句「…重复合并处理，未单独拆分」：
    句子里的要求都落到了，这句解释不进「未解析」。"""
    output = {
        "items": _all_glyph_items(),
        "unparsed": [{"text": "所有文字、图、表均为黑色", "reason": "原文对表格、图片文字的黑色彩色要求与10.2.5的加色禁令重复合并处理"}],
    }

    result = parse.assemble_result(STD10, output, _catalog())

    assert _glyph_hints(result) == []
    assert not any("豁免" in note for note in result.notes)


def test_model_explanation_is_replaced_by_the_named_hint_when_something_is_indeed_missing():
    output = {
        "items": [item for item in _all_glyph_items() if item["item"] != "不允许标题加色"],
        "unparsed": [{"text": "所有文字、图、表均为黑色", "reason": "图片彩色无法按目录项确定对应取值"}],
    }

    result = parse.assemble_result(STD10, output, _catalog())

    assert _unparsed(result, ALL_BLACK) == ["这句的要求没有全部变成检查项，缺：标题的「不允许标题加色」（黑色）。请确认是否添加"]


def test_pure_exemption_sentence_goes_to_notes_not_to_unparsed():
    output = {
        "items": _all_glyph_items(),
        "unparsed": [{"text": "图内的字体、字号不作要求。", "reason": "为不做要求/豁免性说明，无对应检查项。"}],
    }

    result = parse.assemble_result(STD10, output, _catalog())

    assert _glyph_hints(result) == []
    assert [note for note in result.notes if "豁免" in note] == [
        "另有 1 句是「不作要求 / 除外」一类的豁免说明，不需要检查项：「图内的字体、字号不作要求」"
    ]


def test_exemption_with_a_requirement_in_the_same_sentence_stays_in_unparsed():
    text = "图内的字体不作要求，但不得出现加粗。\n"
    output = {"items": [], "unparsed": [{"text": "图内的字体不作要求，但不得出现加粗", "reason": "目录里没有对应的检测项"}]}

    result = parse.assemble_result(text, output, _catalog())

    assert _unparsed(result, "图内的字体不作要求") == ["目录里没有对应的检测项"]
    assert result.notes == []


# ---------------------------------------------------------------------------
# 字形禁令 / 黑色要求：一句里说的是哪几组、哪几样
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("line", "clause_index", "expected"),
    [
        ("10.2.3字体要求：标题及正文部分所用文字均采用“宋体”四号“常规”字；所有字体均不得出现加粗、加色、倾斜、下划线等标记。", 1,
         (["body", "figure", "heading"], ["加粗", "彩色", "倾斜", "下划线"], False)),
        ("10.2.2颜色要求：所有文字、图、表均为黑色。", 0, (["body", "figure", "heading"], ["黑色"], False)),
        ("所有文字无斜体、无加粗、无着重号。", 0, (["body", "figure", "heading"], ["加粗", "倾斜", "着重号"], False)),
        ("正文标题、字体、图表及图表内文字使用黑色。", 0, (["body", "figure", "heading"], ["黑色"], False)),
        ("不允许正文字体加粗、倾斜等，不允许字符间距缩放。", 0, (["body"], ["加粗", "倾斜"], False)),
        ("正文部分（包含二级及以下标题）字体采用四号宋体，不得做加粗、倾斜等处理。", 1, (["body"], ["加粗", "倾斜"], False)),
        ("10.2.5图、表要求：表内文字均采用“宋体”四号“常规”字，均不得出现加粗、加色、倾斜、下划线等标记。", 1,
         (["figure"], ["加粗", "彩色", "倾斜", "下划线"], False)),
        ("表格编制采用黑色不得出现其他颜色。", 0, (["figure"], ["黑色", "彩色"], False)),
        ("不允许任何文字加粗、倾斜。", 0, (["body", "figure", "heading"], ["加粗", "倾斜"], False)),
        ("不得在标题中使用彩色、下划线。", 0, (["heading"], ["彩色", "下划线"], False)),
        ("页码使用宋体五号字，不得加粗、倾斜。", 1, (None, None, None)),
        ("所有字体均不得出现加粗、加色、倾斜、下划线、删除线、阴影等标记。", 0,
         (["body", "figure", "heading"], ["加粗", "彩色", "倾斜", "下划线"], True)),
    ],
)
def test_glyph_requirement_reads_groups_effects_and_unknown_marks(line, clause_index, expected):
    if expected == (None, None, None):
        assert _requirement(line, clause_index) is None  # 页码不是三组文字里的任何一组
    else:
        assert _read(line, clause_index) == expected


@pytest.mark.parametrize(
    ("line", "clause_index"),
    [
        ("技术标暗标标题不得加粗。", 0),  # 只提了一样、又不是对全文提的：漏了整句没人引用，查漏看得到
        ("标题：标题字号统一为三号字体，标题字体为宋体加粗。", 0),  # 「加粗」是要求加粗，不是禁令
        ("禁止设置:页码、页眉、页脚、 目录、加粗、斜体、下划线、艺术字、项目符号。", 0),  # 没说主语
        ("图表标题（名称）文字采用黑色四号宋体。", 0),  # 表题 / 图题
        ("所有边框采用 0.5 磅黑色单实直线。", 0),  # 线条
        ("4、表格线颜色为黑色。", 0),
        ("图内字体颜色为黑色。", 0),  # 图片里面的字
        ("颜色为标准黑色（RGB：0,0,0），不得加粗、倾斜。", 0),  # 纯黑另有检测项
        ("文字为白底黑色，图表可采用彩色。", 1),  # 允许，不是要求
        ("图表内文字及图表单位字色为黑色。", 0),
        ("均不得出现加粗、加色、倾斜、下划线等标记。", 0),  # 主语不知道在哪
        ("纸张:A4、纵向、 白底黑字，禁止任何彩色内容。", 1),
    ],
)
def test_glyph_requirement_abstains_when_it_cannot_read_the_sentence(line, clause_index):
    assert _requirement(line, clause_index) is None


WRAPPED = "\n".join(
    [
        "3、字体要求：标题及正文部分所用文字均采用“宋体”四号“常规”字，",
        "字体缩放为“100%”，字体间距为“标准”，所有字体均不得出现加粗、加色、",
        "倾斜、下划线、删除线、阴影等标记。",
        "5、图、表要求：图内的字体、字号不作要求。表内文字均采用“宋体”四",
        "号“常规”字，均不得出现加粗、加色、倾斜、下划线等标记；表内文字设为居中。",
    ]
)


def test_enumeration_wrapped_to_the_next_line_is_read_as_one_sentence():
    """从 PDF 复制的要求在行尾被硬折断：「…不得出现加粗、加色、⏎倾斜、下划线、删除线…」要连着读。"""
    lines = parse._Paragraphs(WRAPPED).lines

    wrapped_ban = parse._split_clauses(WRAPPED, *lines[1][:2])[-1]
    requirement = parse._glyph_requirement(
        WRAPPED, *wrapped_ban, previous=parse._clauses_before(WRAPPED, lines, 1, 2), continuation=parse._wrapped_tail(WRAPPED, lines, 1)
    )
    assert [name for name, _mapping in requirement.effects] == ["加粗", "彩色", "倾斜", "下划线"]
    assert requirement.has_unknown  # 删除线、阴影：目录里另有检测项，这里不核对

    # 下一行另起一条（带编号）时不算后半句
    numbered = "所有文字均为黑色" + chr(10) + "6、页数要求：不超过 150 页。"
    assert parse._wrapped_tail(numbered, parse._Paragraphs(numbered).lines, 0) == ""
    # 上一行以句号结束：不是同一句，没有可继承的主语
    closed = "封面采用黑体。" + chr(10) + "不得加粗、倾斜。"
    assert parse._clauses_before(closed, parse._Paragraphs(closed).lines, 1, 0) == ()


def test_subject_in_the_clause_wrapped_to_the_previous_line_is_found():
    """表内文字那句的主语被折在上一行行尾（「表内文字均采用“宋体”四⏎号“常规”字，均不得出现加粗…」）。"""
    lines = parse._Paragraphs(WRAPPED).lines
    clauses = parse._split_clauses(WRAPPED, *lines[4][:2])

    requirement = parse._glyph_requirement(WRAPPED, *clauses[1], previous=parse._clauses_before(WRAPPED, lines, 4, 1))

    assert requirement is not None and requirement.groups == frozenset({"figure"})
    assert [name for name, _mapping in requirement.effects] == ["加粗", "彩色", "倾斜", "下划线"]


def test_wrapped_requirement_is_checked_end_to_end():
    """整段走一遍：折行的两句禁令照样核对，缺的那条分别点名到折行的前半句和表内文字那句上。"""
    quote = "所有字体均不得出现加粗、加色、"
    items = [_item(group, name, quote, "3、") for group, name in _all_names() if (group, name) != ("图表", "图表内字体额外设置")]

    result = parse.assemble_result(WRAPPED, {"items": items, "unparsed": []}, _catalog())

    named = [sentence for sentence in result.unparsed if sentence.reason != parse.UNCOVERED_REASON]
    assert [sentence.text for sentence in named] == ["所有字体均不得出现加粗、加色、", "均不得出现加粗、加色、倾斜、下划线等标记"]
    assert {sentence.reason for sentence in named} == {"这句的要求没有全部变成检查项，缺：图表的「图表内字体额外设置」（倾斜、下划线）。请确认是否添加"}
    assert [sentence.where for sentence in named] == ["第 2 段", "第 5 段"]


def test_prompt_names_the_figure_italic_underline_switch():
    """规则 8 列举图表组时要带上「图表内字体额外设置」：62 份真实要求里约 20 份漏了它，就是因为这里没列。"""
    prompt = parse.build_system_prompt(_catalog())

    assert "在图表组是「不允许图表加粗」「不允许图表彩色」「图表内字体额外设置」" in prompt
    assert "三组都要出齐" in prompt


def test_missing_glyph_items_are_named_and_the_model_guess_is_replaced():
    """模型漏了「不允许标题加粗」「图表内字体额外设置」，还给表内文字那句写了句「图表组没有倾斜 / 下划线的检测项」
    （其实有）：未解析里是两句点名提示，模型那句不列。"""
    items = [item for item in _all_glyph_items() if item["item"] not in ("不允许标题加粗", "图表内字体额外设置")]
    for name in ("不允许图表加粗", "不允许图表彩色"):
        items.append(_item("图表", name, TABLE_BAN, "10.2.5"))
    output = {
        "items": items,
        "unparsed": [{"text": "表内文字……均不得出现加粗、加色、倾斜、下划线等标记", "reason": "图表组无对应的「不允许图表倾斜」「不允许图表下划线」检测项"}],
    }

    result = parse.assemble_result(STD10, output, _catalog())

    assert _unparsed(result, ALL_BAN) == [
        "这句的要求没有全部变成检查项，缺：标题的「不允许标题加粗」（加粗）、图表的「图表内字体额外设置」（倾斜、下划线）。请确认是否添加"
    ]
    assert [sentence.reason for sentence in result.unparsed if sentence.text == TABLE_BAN] == [
        "这句的要求没有全部变成检查项，缺：图表的「图表内字体额外设置」（倾斜、下划线）。请确认是否添加"
    ]
    assert not any("图表组无对应" in sentence.reason for sentence in result.unparsed)
    assert [sentence.where for sentence in result.unparsed if sentence.text in (ALL_BAN.rstrip("。"), TABLE_BAN)] == ["第 2 段", "第 4 段"]


def test_complete_glyph_output_produces_no_hints():
    output = {"items": _all_glyph_items(), "unparsed": []}

    result = parse.assemble_result(STD10, output, _catalog())

    assert _glyph_hints(result) == []
    assert len(result.items) == 9


def test_heading_extra_switch_stands_in_for_italic_and_underline():
    """模型用「标题不得倾斜/下划线」一个开关代替「不允许标题倾斜」「不允许标题下划线」：标题组的倾斜、下划线算是落到了。"""
    items = [item for item in _all_glyph_items() if item["item"] not in ("不允许标题倾斜", "不允许标题下划线")]
    items.append(_item("标题", "标题不得倾斜/下划线", ALL_BAN, "10.2.3"))

    result = parse.assemble_result(STD10, {"items": items, "unparsed": []}, _catalog())

    assert _glyph_hints(result) == []


def test_sentence_with_unchecked_marks_is_left_to_the_catch_all_when_known_ones_are_mapped():
    """句里另有删除线（这里不核对）：已知的几样都落到了，也不把整句当作核对完——没人引用它时查漏照旧列出。"""
    text = "10.2.3所有字体均不得出现加粗、加色、倾斜、下划线、删除线等标记。\n"
    items = [_item(group, name, "加粗、加色、倾斜、下划线", "10.2.3") for group, name in _all_names()]

    result = parse.assemble_result(text, {"items": items, "unparsed": []}, _catalog())

    assert _unparsed(result, "所有字体均不得出现加粗") == [parse.UNCOVERED_REASON]


def _all_names() -> list[tuple[str, str]]:
    names: list[tuple[str, str]] = []
    for item in _all_glyph_items():
        if item["item"] not in [name for _group, name in names]:
            names.append((item["group"], item["item"]))
    return names


def test_glyph_mapping_points_at_real_catalog_items():
    """核对用的「组 × 检测项」必须在真实目录里都有：目录改了键名而这里没跟上，会把每一句都报成缺项。"""
    from backend.services.blind_check_scheme_catalog import load_catalog

    catalog = load_catalog()

    for mapping in [*(mapping for _pattern, _name, mapping in parse._GLYPH_EFFECTS), parse._BLACK_EFFECT[1]]:
        for group, keys in mapping.items():
            for key in keys:
                assert catalog.get(group, key) is not None, f"{group}.{key}"
