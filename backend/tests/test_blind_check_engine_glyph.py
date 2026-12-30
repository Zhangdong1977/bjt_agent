"""检查引擎的字形与颜色类检查（services/blind_check_engine/checks_glyph.py，任务 12）：每项用构造样本判——
合规文档通过、违规文档报出且要求值与实际值逐字段正确；样式带来的字形按有效格式判；范围各有一例；
判不准的落需人工确认而不是通过。纯内存拼 XML，不连库、不联网。"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from backend.services.blind_check_engine import checks_glyph as g
from backend.services.blind_check_engine.registry import CHECKS, implemented_keys
from backend.services.blind_check_engine.types import (
    FAILED,
    NEEDS_CONFIRMATION,
    NOT_APPLICABLE,
    NOT_SUPPORTED,
    PASSED,
    SKIPPED,
    finalize,
)
from backend.services.blind_check_engine.scope import figure_classes, heading_classes, pick_scope
from backend.tests import blind_check_docx_fixtures as fx
from backend.tests import blind_check_engine_fixtures as sx

pytestmark = pytest.mark.unit

H1_TEXT, H2_TEXT = "第一章 总则", "第二章 附则"
BOLD, ITALIC = "<w:b/>", "<w:i/>"
UNDERLINE = '<w:u w:val="single"/>'
RUN_BORDER = '<w:bdr w:val="single" w:sz="4" w:space="1" w:color="auto"/>'
CHAR_SHADING = '<w:shd w:val="clear" w:color="auto" w:fill="FFFF00"/>'
PARA_BORDER = '<w:pBdr><w:bottom w:val="single" w:sz="6" w:space="1" w:color="auto"/></w:pBdr>'
PARA_SHADING = '<w:shd w:val="clear" w:color="auto" w:fill="FFFF00"/>'


def heading(level: int, text: str, run_props: str = "", para_props: str = "") -> str:
    style = "Heading%d" % level
    return fx.text_run_p(text, run_props, '<w:pStyle w:val="%s"/>%s' % (style, para_props))


def structured(*paragraphs: str, h1: str = "", h2: str = "") -> str:
    """一个标题 1 + 若干正文段落 + 收尾标题 2（与 sx.structured_body 同结构；``h1`` / ``h2`` 只能用关键字传，
    用来替换两头的标题）。段序号：标题 1 是第 1 段，正文段落从第 2 段起。"""
    return (h1 or heading(1, H1_TEXT)) + "".join(paragraphs) + (h2 or heading(2, H2_TEXT))


def run(document, results, func, value):
    """直接调检查函数并折算成结论（登记之前的单测用）。"""
    return finalize(func(document, results, value))


def heading_styles(level1_props: str) -> str:
    size = '<w:sz w:val="32"/><w:szCs w:val="32"/>'
    return sx.heading_style(1, run_props=sx.FONT_HEI + size + level1_props) + sx.heading_style(2, run_props=sx.FONT_SONG + sx.SIZE_28)


FLD = {"begin": '<w:fldChar w:fldCharType="begin"/>', "separate": '<w:fldChar w:fldCharType="separate"/>',
       "end": '<w:fldChar w:fldCharType="end"/>'}
INSTR_TOC = '<w:instrText xml:space="preserve"> TOC \\o "1-3" \\h \\z \\u </w:instrText>'


def toc_entry(text: str, text_props: str = "", page: str = "1", page_props: str = "") -> str:
    """目录条目：文字 + 制表符 + 页码（各自可以带字符格式）。"""
    return fx.p(fx.r(text, text_props) + fx.run("<w:tab/>") + fx.r(page, page_props))


def toc_block(*entries: str) -> str:
    """「目录」标题 + TOC 域（域代码单独一段）+ 若干条目 + 域结束标记。"""
    return (fx.text_p("目录") + fx.p(fx.run(FLD["begin"]) + fx.run(INSTR_TOC) + fx.run(FLD["separate"]))
            + "".join(entries) + fx.p(fx.run(FLD["end"])))


# ---------------------------------------------------------------------------
# 标题：不得加粗 / 倾斜 / 下划线（样式带来的字形按有效格式判）
# ---------------------------------------------------------------------------


class TestHeadingBold:
    def test_passes_when_no_heading_is_bold(self, tmp_path):
        document, results = sx.load(sx.sample(structured(fx.text_p(sx.LONG))), tmp_path)
        assert [c.index for c in heading_classes(results)] == [1, 3]  # 标题 1 段、正文 1 段、标题 2 段

        outcome = run(document, results, g.check_heading_no_bold, True)

        assert outcome.status == PASSED and outcome.violations == ()
        assert outcome.actual_summary == "不加粗 100%（10字）"  # 「第一章 总则」里的空格不算字

    def test_bold_from_the_heading_style_is_a_violation(self, tmp_path):
        """标题样式自带加粗：段落没有直接格式，按有效格式仍然算加粗。"""
        document, results = sx.load(sx.sample(structured(fx.text_p(sx.LONG)), styles=heading_styles(BOLD)), tmp_path)
        assert all(not any(run.props.bold is True for run in p.runs) or p.index == 1 for p in document.paragraphs)

        outcome = run(document, results, g.check_heading_no_bold, True)

        assert outcome.status == FAILED and outcome.violation_count == 1
        violation = outcome.violations[0]
        assert violation.paragraph_index == 1 and violation.story == "main" and violation.section_index == 0
        assert (violation.char_start, violation.char_end) == (0, len(H1_TEXT))
        assert violation.location_label == "第 1 段" and violation.excerpt == H1_TEXT
        assert violation.actual_value == [{"bold": True, "chars": 5, "spans": [[0, 6]]}]
        assert violation.actual_display == "加粗 5 字"
        assert violation.detail == "要求标题不加粗；本段有 5 个字不符合：加粗 5 字"
        assert outcome.actual_summary == "加粗 50%（5字） / 不加粗 50%（5字）"

    def test_direct_format_can_turn_off_the_style_bold(self, tmp_path):
        document, results = sx.load(
            sx.sample(structured(fx.text_p(sx.LONG), h1=heading(1, H1_TEXT, '<w:b w:val="0"/>')), styles=heading_styles(BOLD)), tmp_path)

        outcome = run(document, results, g.check_heading_no_bold, True)

        assert outcome.status == PASSED, outcome

    def test_mixed_runs_locate_the_bold_characters(self, tmp_path):
        h2 = fx.p([fx.r("第二章", ITALIC), fx.r(" 附则")], '<w:pStyle w:val="Heading2"/>')
        document, results = sx.load(sx.sample(structured(fx.text_p(sx.LONG), h2=h2)), tmp_path)

        outcome = run(document, results, g.check_heading_no_italic, True)

        assert outcome.status == FAILED and outcome.violation_count == 1
        violation = outcome.violations[0]
        assert violation.paragraph_index == 3 and (violation.char_start, violation.char_end) == (0, 3)
        assert violation.actual_value == [{"italic": True, "chars": 3, "spans": [[0, 3]]}]
        assert violation.actual_display == "倾斜 3 字" and violation.excerpt == H2_TEXT

    @pytest.mark.parametrize("value", ["是", 1, "true", None, {"bold": True}])
    def test_machine_value_must_be_a_switch(self, tmp_path, value):
        document, results = sx.load(sx.sample(structured()), tmp_path)

        outcome = run(document, results, g.check_heading_no_bold, value)

        assert outcome.status == NOT_SUPPORTED and "开关" in outcome.coverage_note


class TestHeadingOtherGlyphs:
    @pytest.mark.parametrize("func,props,aspect,label", [
        (g.check_heading_no_underline, UNDERLINE, {"underline": "single"}, "下划线"),
        (g.check_heading_font_extra, ITALIC, {"italic": True}, "倾斜"),
        (g.check_heading_font_extra, UNDERLINE, {"underline": "single"}, "下划线"),
        (g.check_heading_no_emphasis, '<w:em w:val="dot"/>', {"emphasis": "dot"}, "着重号"),
        (g.check_heading_no_strike, "<w:strike/>", {"strike": True}, "删除线"),
        (g.check_heading_no_strike, "<w:dstrike/>", {"double_strike": True}, "双删除线"),
        (g.check_heading_no_border, RUN_BORDER, {"border": "字符边框"}, "字符边框"),
        (g.check_heading_no_shading, CHAR_SHADING, {"shading": "字符底纹（填充 FFFF00）"}, "字符底纹"),
    ])
    def test_each_glyph_on_a_heading_is_reported(self, tmp_path, func, props, aspect, label):
        document, results = sx.load(sx.sample(structured(fx.text_p(sx.LONG), h1=heading(1, H1_TEXT, props))), tmp_path)

        outcome = run(document, results, func, True)

        assert outcome.status == FAILED and outcome.violation_count == 1, outcome
        violation = outcome.violations[0]
        assert violation.paragraph_index == 1 and (violation.char_start, violation.char_end) == (0, len(H1_TEXT))
        assert violation.actual_value == [{**aspect, "chars": 5, "spans": [[0, 6]]}]
        assert violation.actual_display == "%s 5 字" % label
        assert outcome.actual_summary.endswith("50%（5字）") and outcome.actual_summary.startswith(label)

    def test_plain_headings_pass_every_glyph_item(self, tmp_path):
        document, results = sx.load(sx.sample(structured(fx.text_p(sx.LONG))), tmp_path)
        for func in (g.check_heading_no_italic, g.check_heading_no_underline, g.check_heading_font_extra,
                     g.check_heading_no_emphasis, g.check_heading_no_strike, g.check_heading_no_border, g.check_heading_no_shading):
            assert run(document, results, func, True).status == PASSED, func.__doc__

    def test_paragraph_border_and_shading_count_for_the_whole_paragraph(self, tmp_path):
        """段落边框 / 段落底纹是段落级的：该段全部文字都算，哪怕文字本身没有直接格式。"""
        for func, props, value, label in (
            (g.check_heading_no_border, PARA_BORDER, {"border": "段落边框"}, "段落边框"),
            (g.check_heading_no_shading, PARA_SHADING, {"shading": "段落底纹（填充 FFFF00）"}, "段落底纹"),
        ):
            document, results = sx.load(sx.sample(structured(fx.text_p(sx.LONG), h2=heading(2, H2_TEXT, "", props))), tmp_path)

            outcome = run(document, results, func, True)

            assert outcome.status == FAILED and outcome.violation_count == 1, label
            violation = outcome.violations[0]
            assert violation.paragraph_index == 3 and (violation.char_start, violation.char_end) == (0, len(H2_TEXT))
            assert violation.actual_value == [{**value, "chars": 5, "spans": [[0, 6]]}] and violation.actual_display == "%s 5 字" % label

    def test_shading_with_an_unresolvable_theme_fill_needs_confirmation(self, tmp_path):
        props = '<w:shd w:val="clear" w:color="auto" w:themeFill="accent1" w:themeFillShade="80"/>'
        builder = sx.sample(structured(fx.text_p(sx.LONG), h1=heading(1, H1_TEXT, props)), with_theme=False)
        document, results = sx.load(builder, tmp_path)

        outcome = run(document, results, g.check_heading_no_shading, True)

        assert outcome.status == NEEDS_CONFIRMATION and outcome.violations == ()
        assert "判不准" in outcome.coverage_note and outcome.actual_summary.startswith("未识别 50%")
    def test_same_theme_fill_resolves_when_the_theme_part_exists(self, tmp_path):
        props = '<w:shd w:val="clear" w:color="auto" w:themeFill="accent1" w:themeFillShade="80"/>'
        document, results = sx.load(sx.sample(structured(fx.text_p(sx.LONG), h1=heading(1, H1_TEXT, props))), tmp_path)

        outcome = run(document, results, g.check_heading_no_shading, True)

        assert outcome.status == FAILED and outcome.violations[0].actual_display.startswith("字符底纹 5 字")
        assert outcome.violations[0].actual_value[0]["shading"].startswith("字符底纹（填充 ")


# ---------------------------------------------------------------------------
# 正文：禁止加粗、倾斜、下划线 / 底纹 / 边框 / 着重号 / 删除线
# ---------------------------------------------------------------------------


class TestBodyGlyphs:
    def test_bold_italic_and_underline_in_one_paragraph_are_one_record(self, tmp_path):
        mixed = fx.p([fx.r("甲乙", BOLD), fx.r("丙丁"), fx.r("戊己", ITALIC), fx.r("庚辛", BOLD + UNDERLINE)])
        document, results = sx.load(sx.sample(structured(fx.text_p(sx.LONG), mixed)), tmp_path)

        outcome = run(document, results, g.check_body_font_extra, True)

        assert outcome.status == FAILED and outcome.violation_count == 1
        violation = outcome.violations[0]
        assert violation.paragraph_index == 3 and (violation.char_start, violation.char_end) == (0, 8)
        # 加粗的两处（「甲乙」「庚辛」）合成一项；倾斜、下划线各自一项
        assert violation.actual_value == [
            {"bold": True, "chars": 4, "spans": [[0, 2], [6, 8]]},
            {"italic": True, "chars": 2, "spans": [[4, 6]]},
            {"underline": "single", "chars": 2, "spans": [[6, 8]]},
        ]
        assert violation.actual_display == "加粗 4 字、倾斜 2 字、下划线 2 字"
        assert violation.detail == "要求正文不加粗、不倾斜、不加下划线；本段有 2 处、共 6 个字不符合：加粗 4 字、倾斜 2 字、下划线 2 字"
        assert outcome.actual_summary == (
            "不加粗、不倾斜、不加下划线 90%（56字） / 加粗 3%（2字） / 倾斜 3%（2字） / 加粗、下划线 3%（2字）"
        )

    def test_whitespace_never_counts_as_a_styled_character(self, tmp_path):
        trailing = fx.p([fx.r("甲乙丙"), fx.r(" ", BOLD)])
        document, results = sx.load(sx.sample(structured(trailing)), tmp_path)

        outcome = run(document, results, g.check_body_font_extra, True)

        assert outcome.status == PASSED and outcome.actual_summary == "不加粗、不倾斜、不加下划线 100%（3字）"

    @pytest.mark.parametrize("func,props,label", [
        (g.check_body_no_shading, CHAR_SHADING, "字符底纹"),
        (g.check_body_no_border, RUN_BORDER, "字符边框"),
        (g.check_body_no_emphasis, '<w:em w:val="circle"/>', "着重号"),
        (g.check_body_no_strike, "<w:strike/>", "删除线"),
    ])
    def test_each_glyph_on_body_text_is_reported(self, tmp_path, func, props, label):
        document, results = sx.load(sx.sample(structured(fx.text_run_p("甲乙丙丁", props), fx.text_p(sx.LONG))), tmp_path)

        outcome = run(document, results, func, True)

        assert outcome.status == FAILED and outcome.violation_count == 1, label
        violation = outcome.violations[0]
        assert violation.paragraph_index == 2 and (violation.char_start, violation.char_end) == (0, 4)
        assert violation.actual_display == "%s 4 字" % label and violation.excerpt == "甲乙丙丁"

    def test_plain_body_text_passes_and_table_text_is_out_of_the_body_scope(self, tmp_path):
        table = fx.table([fx.tr(fx.tc(fx.text_run_p("表格里的加粗文字", BOLD)))], '<w:tblW w:w="0" w:type="auto"/>', [4000])
        document, results = sx.load(sx.sample(structured(fx.text_p(sx.LONG)) + table), tmp_path)
        assert results.indices_of("table_text") == (4,)

        for func in (g.check_body_font_extra, g.check_body_no_shading, g.check_body_no_border, g.check_body_no_emphasis,
                     g.check_body_no_strike):
            outcome = run(document, results, func, True)
            assert outcome.status == PASSED and outcome.violations == (), func.__doc__


# ---------------------------------------------------------------------------
# 标题必须加粗 / 某一级标题加粗
# ---------------------------------------------------------------------------

SIZE_32 = '<w:sz w:val="32"/><w:szCs w:val="32"/>'


class TestHeadingMustBold:
    def test_plain_headings_are_reported_as_not_bold(self, tmp_path):
        document, results = sx.load(sx.sample(structured(fx.text_p(sx.LONG))), tmp_path)

        outcome = run(document, results, g.check_heading_must_bold, True)

        assert outcome.status == FAILED and outcome.violation_count == 2
        first = outcome.violations[0]
        assert first.paragraph_index == 1 and (first.char_start, first.char_end) == (0, len(H1_TEXT))
        assert first.actual_value == [{"bold": False, "chars": 5, "spans": [[0, 6]]}]
        assert first.actual_display == "未加粗 5 字"
        assert first.detail == "要求标题加粗；本段有 5 个字不符合：未加粗 5 字"
        assert [v.paragraph_index for v in outcome.violations] == [1, 3]
        assert outcome.actual_summary == "未加粗 100%（10字）"

    def test_mixed_heading_reports_only_the_characters_that_are_not_bold(self, tmp_path):
        h1 = fx.p([fx.r("第一章", BOLD), fx.r(" 总则")], '<w:pStyle w:val="Heading1"/>')
        document, results = sx.load(sx.sample(structured(fx.text_p(sx.LONG), h1=h1)), tmp_path)

        outcome = run(document, results, g.check_heading_must_bold, True)

        assert outcome.status == FAILED and outcome.violation_count == 2
        assert outcome.violations[0].paragraph_index == 1 and outcome.violations[0].actual_value == [
            {"bold": False, "chars": 2, "spans": [[4, 6]]}]  # 「 总则」：空格在偏移 3，不算字
        assert outcome.violations[0].detail == "要求标题加粗；本段有 2 个字不符合：未加粗 2 字"
        assert outcome.actual_summary == "未加粗 70%（7字） / 加粗 30%（3字）"

    def test_bold_from_heading_styles_passes(self, tmp_path):
        styles = (sx.heading_style(1, run_props=sx.FONT_HEI + SIZE_32 + BOLD)
                  + sx.heading_style(2, run_props=sx.FONT_SONG + sx.SIZE_28 + BOLD))
        document, results = sx.load(sx.sample(structured(fx.text_p(sx.LONG)), styles=styles), tmp_path)

        outcome = run(document, results, g.check_heading_must_bold, True)

        assert outcome.status == PASSED and outcome.actual_summary == "加粗 100%（10字）"

    @pytest.mark.parametrize("value", ["是", 1, "true", False, None])
    def test_machine_value_must_be_the_switch_true(self, tmp_path, value):
        document, results = sx.load(sx.sample(structured(fx.text_p(sx.LONG))), tmp_path)

        outcome = run(document, results, g.check_heading_must_bold, value)

        assert outcome.status == NOT_SUPPORTED and "开关" in outcome.coverage_note


class TestLevelBold:
    def test_level_one_must_bold_only_looks_at_level_one(self, tmp_path):
        """二级标题加粗、一级标题不加粗：只报一级；二级由它自己的项管。"""
        document, results = sx.load(sx.sample(structured(fx.text_p(sx.LONG), h2=heading(2, H2_TEXT, BOLD))), tmp_path)

        outcome = run(document, results, g.check_heading_lv1_must_bold, True)

        assert outcome.status == FAILED and outcome.violation_count == 1
        violation = outcome.violations[0]
        assert violation.paragraph_index == 1 and violation.detail == "要求1 级标题加粗；本段有 5 个字不符合：未加粗 5 字"
        assert outcome.actual_summary == "未加粗 100%（5字）"

    def test_level_must_not_bold(self, tmp_path):
        document, results = sx.load(sx.sample(structured(fx.text_p(sx.LONG), h2=heading(2, H2_TEXT, BOLD))), tmp_path)

        outcome = run(document, results, g.check_heading_lv2_must_bold, False)

        assert outcome.status == FAILED and outcome.violation_count == 1
        violation = outcome.violations[0]
        assert violation.paragraph_index == 3 and violation.actual_value == [{"bold": True, "chars": 5, "spans": [[0, 6]]}]
        assert violation.detail == "要求2 级标题不加粗；本段有 5 个字不符合：加粗 5 字"
        assert outcome.actual_summary == "加粗 100%（5字）"

    def test_level_seven_is_reached_through_its_own_function(self, tmp_path):
        styles = sx.HEADING_STYLES + sx.heading_style(7, run_props=sx.FONT_SONG + sx.SIZE_28)
        seventh = heading(7, "补充说明", BOLD)
        document, results = sx.load(sx.sample(structured(fx.text_p(sx.LONG), seventh), styles=styles), tmp_path)

        passing = run(document, results, g.check_heading_lv7_must_bold, True)
        failing = run(document, results, g.check_heading_lv7_must_bold, False)

        assert passing.status == PASSED and passing.actual_summary == "加粗 100%（4字）"
        assert failing.status == FAILED and failing.violations[0].paragraph_index == 3

    def test_level_without_any_heading_is_not_applicable(self, tmp_path):
        document, results = sx.load(sx.sample(structured(fx.text_p(sx.LONG))), tmp_path)

        outcome = run(document, results, g.check_heading_lv3_must_bold, True)

        assert outcome.status == NOT_APPLICABLE and "没有可判定的3 级标题段落" in outcome.coverage_note

    def test_machine_value_must_be_a_switch(self, tmp_path):
        document, results = sx.load(sx.sample(structured(fx.text_p(sx.LONG))), tmp_path)

        outcome = run(document, results, g.check_heading_lv1_must_bold, "该级必须加粗")

        assert outcome.status == NOT_SUPPORTED and "开关" in outcome.coverage_note


def test_bold_ranges_locate_bold_and_plain_characters_for_other_checks(tmp_path):
    document, _results = sx.load(sx.sample(structured(fx.p([fx.r("甲乙", BOLD), fx.r(" 丙丁 "), fx.r("戊己")]))), tmp_path)
    paragraph = document.paragraphs[1]

    assert g.bold_ranges(paragraph) == ([[0, 2]], [[3, 8]])  # 空格不算字：「丙丁」与「戊己」相邻，并成一处
    assert g.is_bold(paragraph.runs[0].props) is True and g.is_bold(paragraph.runs[1].props) is False


# ---------------------------------------------------------------------------
# 图表内文字：表格内文字与文本框
# ---------------------------------------------------------------------------

TWO_CELL_TABLE = fx.table(
    [fx.tr([fx.tc(fx.text_p("甲")), fx.tc(fx.text_p("乙"))])], '<w:tblW w:w="0" w:type="auto"/>', [3000, 3000])
CELL_SHADING = '<w:shd w:val="clear" w:color="auto" w:fill="D9D9D9"/>'


def boxed(*paragraphs: str) -> str:
    """一段里锚着一个浮动文本框，框内是 ``paragraphs``。"""
    return fx.p(fx.run(fx.anchored_text_box("".join(paragraphs))))


class TestFigureScope:
    def test_scope_is_table_text_and_textboxes_only(self, tmp_path):
        document, results = sx.load(sx.sample(structured(fx.text_p(sx.LONG), TWO_CELL_TABLE, boxed(fx.text_p("框内文字")))), tmp_path)
        classes = figure_classes(results)

        assert [c.index for c in classes if c.index is not None] == [3, 4]  # 两个单元格里的段落
        assert [c.story for c in classes if c.index is None] == ["textbox"]
        picked = pick_scope(document, results, classes)
        assert [p.text for _c, p in picked] == ["甲", "乙", "框内文字"]
        # 正文段、标题段、锚点段（只有图形、没有文字）都不在图表范围里
        assert all(_c.index not in (1, 2, 5, 6, 7) for _c, p in picked)

    def test_bold_in_a_table_cell_and_in_a_textbox_are_reported(self, tmp_path):
        table = fx.table([fx.tr(fx.tc(fx.text_run_p("表内文字", BOLD)))], '<w:tblW w:w="0" w:type="auto"/>', [4000])
        document, results = sx.load(sx.sample(structured(fx.text_p(sx.LONG), table, boxed(fx.text_run_p("框内文字", BOLD)))), tmp_path)

        outcome = run(document, results, g.check_figure_no_bold, True)

        assert outcome.status == FAILED and outcome.violation_count == 2
        cell, box = outcome.violations
        assert cell.paragraph_index == 3 and cell.story == "main" and (cell.char_start, cell.char_end) == (0, 4)
        assert cell.location_label == "第 3 段" and cell.actual_value == [{"bold": True, "chars": 4, "spans": [[0, 4]]}]
        # 文本框里的段落没有正文段序号：用故事 + 归类给的位置
        assert box.paragraph_index is None and box.story == "textbox" and box.section_index is None
        assert (box.char_start, box.char_end) == (0, 4) and box.excerpt == "框内文字"
        assert box.location_label == "文本框 1 第 1 段" and box.detail == "要求图表内文字不加粗；本段有 4 个字不符合：加粗 4 字"
        assert outcome.actual_summary == "加粗 100%（8字）"

    def test_cell_shading_counts_as_figure_shading(self, tmp_path):
        table = fx.table([fx.tr(fx.tc(fx.text_p("甲"), CELL_SHADING))], '<w:tblW w:w="0" w:type="auto"/>', [4000])
        document, results = sx.load(sx.sample(structured(fx.text_p(sx.LONG), table)), tmp_path)

        outcome = run(document, results, g.check_figure_no_shading, True)

        assert outcome.status == FAILED and outcome.violation_count == 1
        violation = outcome.violations[0]
        assert violation.actual_value == [{"shading": "单元格底纹（填充 D9D9D9）", "chars": 1, "spans": [[0, 1]]}]
        assert violation.actual_display == "单元格底纹 1 字"
        # 单元格底纹不是正文的底纹
        assert run(document, results, g.check_body_no_shading, True).status == PASSED

    @pytest.mark.parametrize("func", [g.check_figure_font_extra, g.check_figure_no_bold, g.check_figure_no_color])
    def test_plain_table_text_passes(self, tmp_path, func):
        document, results = sx.load(sx.sample(structured(fx.text_p(sx.LONG), TWO_CELL_TABLE)), tmp_path)

        outcome = run(document, results, func, True)

        assert outcome.status == PASSED and outcome.actual_summary.endswith("100%（2字）"), func.__doc__

    def test_without_tables_or_textboxes_the_item_is_not_applicable(self, tmp_path):
        document, results = sx.load(sx.sample(structured(fx.text_run_p("正文里的加粗", BOLD))), tmp_path)

        outcome = run(document, results, g.check_figure_no_bold, True)

        assert outcome.status == NOT_APPLICABLE and "图表范围内（表格内文字与文本框）里没有文字" in outcome.coverage_note


# ---------------------------------------------------------------------------
# 彩色 / 纯黑：标题、图表内文字、目录
# ---------------------------------------------------------------------------

RED = '<w:color w:val="FF0000"/>'
HIGHLIGHT = '<w:highlight w:val="yellow"/>'


class TestColor:
    def test_plain_and_auto_colored_headings_pass(self, tmp_path):
        h1 = fx.p([fx.r("第一章"), fx.r(" 总则", sx.COLOR_AUTO)], '<w:pStyle w:val="Heading1"/>')
        document, results = sx.load(sx.sample(structured(fx.text_p(sx.LONG), h1=h1)), tmp_path)

        for func in (g.check_heading_no_color, g.check_heading_standard_black):
            outcome = run(document, results, func, True)
            assert outcome.status == PASSED and outcome.actual_summary == "黑色 100%（10字）", func.__doc__

    def test_red_heading_text_is_reported_by_both_items(self, tmp_path):
        document, results = sx.load(sx.sample(structured(fx.text_p(sx.LONG), h1=heading(1, H1_TEXT, RED))), tmp_path)

        for func, want in ((g.check_heading_no_color, "要求标题文字为黑色、无彩色突出显示"),
                           (g.check_heading_standard_black, "要求标题文字为纯黑（RGB 0,0,0）")):
            outcome = run(document, results, func, True)
            assert outcome.status == FAILED and outcome.violation_count == 1, func.__doc__
            violation = outcome.violations[0]
            assert violation.paragraph_index == 1 and violation.actual_value == [{"rgb": "FF0000", "chars": 5, "spans": [[0, 6]]}]
            assert violation.actual_display == "红色（FF0000） 5 字" and violation.detail == "%s；本段有 5 个字不符合：红色（FF0000） 5 字" % want
            assert outcome.actual_summary == "红色（FF0000） 50%（5字） / 黑色 50%（5字）"  # 并列按文档先后

    def test_colored_highlight_breaks_no_color_but_not_pure_black(self, tmp_path):
        """彩色突出显示按目录 help 算「加色 / 彩色」；「须为纯黑」只看文字颜色。"""
        document, results = sx.load(sx.sample(structured(fx.text_p(sx.LONG), h1=heading(1, H1_TEXT, HIGHLIGHT))), tmp_path)

        colored = run(document, results, g.check_heading_no_color, True)
        pure = run(document, results, g.check_heading_standard_black, True)

        assert colored.status == FAILED and colored.violations[0].actual_value == [
            {"highlight": "yellow", "chars": 5, "spans": [[0, 6]]}]
        assert colored.violations[0].actual_display == "突出显示（黄色） 5 字"
        assert pure.status == PASSED

    def test_white_highlight_is_invisible_and_passes(self, tmp_path):
        document, results = sx.load(sx.sample(structured(fx.text_p(sx.LONG), h1=heading(1, H1_TEXT, '<w:highlight w:val="white"/>'))), tmp_path)

        assert run(document, results, g.check_heading_no_color, True).status == PASSED

    def test_table_text_and_toc_entries_are_covered(self, tmp_path):
        table = fx.table([fx.tr(fx.tc(fx.text_run_p("表内文字", RED)))], '<w:tblW w:w="0" w:type="auto"/>', [4000])
        toc = fx.text_p("目录") + fx.p(fx.run(FLD["begin"]) + fx.run(INSTR_TOC) + fx.run(FLD["separate"])) \
            + toc_entry("第一章 总则", RED) + fx.p(fx.run(FLD["end"]))
        document, results = sx.load(sx.sample(structured(fx.text_p(sx.LONG)) + toc + table), tmp_path)
        assert results.indices_of("toc") and results.indices_of("table_text")

        figure = run(document, results, g.check_figure_no_color, True)
        entry = run(document, results, g.check_toc_no_color, True)

        assert figure.status == FAILED and figure.violations[0].actual_display == "红色（FF0000） 4 字"
        assert entry.status == FAILED and entry.violations[0].paragraph_index in results.indices_of("toc")
        assert entry.violations[0].detail == "要求目录文字为黑色、无彩色突出显示；本段有 5 个字不符合：红色（FF0000） 5 字"

    def test_unresolvable_theme_color_needs_confirmation(self, tmp_path):
        builder = sx.sample(structured(fx.text_p(sx.LONG), h1=heading(1, H1_TEXT, '<w:color w:themeColor="accent1"/>')), with_theme=False)
        document, results = sx.load(builder, tmp_path)

        outcome = run(document, results, g.check_heading_no_color, True)

        assert outcome.status == NEEDS_CONFIRMATION and "颜色解析不出来" in outcome.coverage_note

    @pytest.mark.parametrize("func", [g.check_heading_no_color, g.check_heading_standard_black, g.check_figure_no_color, g.check_toc_no_color])
    def test_machine_value_must_be_a_switch(self, tmp_path, func):
        document, results = sx.load(sx.sample(structured(fx.text_p(sx.LONG))), tmp_path)

        assert run(document, results, func, "是").status == NOT_SUPPORTED


# ---------------------------------------------------------------------------
# 字符间距 / 字符缩放：要求数值，或要求保持标准
# ---------------------------------------------------------------------------

SPACING_10 = '<w:spacing w:val="10"/>'  # 0.5 磅
SPACING_20 = '<w:spacing w:val="20"/>'  # 1 磅
SPACING_30 = '<w:spacing w:val="30"/>'  # 1.5 磅
SCALE_150 = '<w:w w:val="150"/>'


class TestCharSpacingAndScale:
    def test_zero_requirement_means_no_limit(self, tmp_path):
        document, results = sx.load(sx.sample(structured(fx.text_run_p("甲乙丙", SPACING_20))), tmp_path)

        outcome = run(document, results, g.check_body_char_spacing, 0)

        assert outcome.status == NOT_APPLICABLE and "要求为 0（不限）" in outcome.coverage_note

    def test_required_spacing_passes_and_other_values_are_reported(self, tmp_path):
        document, results = sx.load(sx.sample(structured(fx.text_run_p("甲乙丙", SPACING_10), fx.text_run_p("丁戊己", SPACING_20))), tmp_path)

        outcome = run(document, results, g.check_body_char_spacing, 0.5)

        assert outcome.status == FAILED and outcome.violation_count == 1
        violation = outcome.violations[0]
        assert violation.paragraph_index == 3 and violation.actual_value == [{"spacing_pt": 1.0, "chars": 3, "spans": [[0, 3]]}]
        assert violation.actual_display == "1磅 3 字"
        assert violation.detail == "要求字符间距0.5磅；本段有 3 个字不符合：1磅 3 字"
        assert outcome.actual_summary == "0.5磅 50%（3字） / 1磅 50%（3字）"

    def test_range_requirement_with_half_a_twip_of_tolerance(self, tmp_path):
        document, results = sx.load(sx.sample(structured(fx.text_run_p("甲乙丙", SPACING_20), fx.text_run_p("丁戊己", SPACING_30))), tmp_path)

        outcome = run(document, results, g.check_body_char_spacing, {"min": 0, "max": 1})

        assert outcome.status == FAILED and [v.paragraph_index for v in outcome.violations] == [3]
        assert outcome.violations[0].actual_value == [{"spacing_pt": 1.5, "chars": 3, "spans": [[0, 3]]}]

    def test_scale_is_compared_in_percent_and_unset_means_100(self, tmp_path):
        document, results = sx.load(sx.sample(structured(fx.text_run_p("甲乙丙", SCALE_150), fx.text_p(sx.LONG))), tmp_path)

        outcome = run(document, results, g.check_body_char_scale, 100)

        assert outcome.status == FAILED and outcome.violation_count == 1
        violation = outcome.violations[0]
        assert violation.paragraph_index == 2 and violation.actual_value == [{"scale_percent": 150, "chars": 3, "spans": [[0, 3]]}]
        assert violation.actual_display == "150% 3 字" and violation.detail == "要求字符缩放100%；本段有 3 个字不符合：150% 3 字"
        assert outcome.actual_summary == "标准（100%） 95%（54字） / 150% 5%（3字）"

    @pytest.mark.parametrize("func", [g.check_body_char_spacing, g.check_body_char_scale, g.check_heading_char_spacing, g.check_heading_char_scale])
    @pytest.mark.parametrize("value", ["0.5", "是", True, {"min": "a", "max": 1}, {"min": 2, "max": 1}])
    def test_machine_value_must_be_a_number_or_a_range(self, tmp_path, func, value):
        document, results = sx.load(sx.sample(structured(fx.text_p(sx.LONG))), tmp_path)

        outcome = run(document, results, func, value)

        assert outcome.status == NOT_SUPPORTED and "不是数值或区间" in outcome.coverage_note


class TestNoCustomCharSpacing:
    def test_widened_spacing_and_scaled_characters_are_one_record(self, tmp_path):
        mixed = fx.p([fx.r("甲乙", SPACING_10), fx.r("丙丁戊", SCALE_150), fx.r("己庚")])
        document, results = sx.load(sx.sample(structured(fx.text_run_p("甲乙丙", SPACING_10), mixed)), tmp_path)

        outcome = run(document, results, g.check_body_no_custom_char_spacing, True)

        assert outcome.status == FAILED and outcome.violation_count == 2  # 第 2 段只有加宽、第 3 段加宽与缩放并列
        violation = outcome.violations[1]
        assert violation.paragraph_index == 3 and (violation.char_start, violation.char_end) == (0, 5)
        # 字数多的排前面：缩放 3 字、加宽 2 字
        assert violation.actual_value == [
            {"scale_percent": 150, "chars": 3, "spans": [[2, 5]]}, {"spacing_pt": 0.5, "chars": 2, "spans": [[0, 2]]}]
        assert violation.actual_display == "字符缩放150% 3 字、字符间距0.5磅 2 字"
        assert violation.detail == "要求正文字符间距与缩放为标准；本段有 5 个字不符合：字符缩放150% 3 字、字符间距0.5磅 2 字"
        assert outcome.actual_summary == (
            "字符间距0.5磅 50%（5字） / 字符缩放150% 30%（3字） / 字符间距与缩放均为标准 20%（2字）")

    def test_standard_text_passes_in_every_scope(self, tmp_path):
        table = fx.table([fx.tr(fx.tc(fx.text_p("甲")))], '<w:tblW w:w="0" w:type="auto"/>', [4000])
        document, results = sx.load(sx.sample(structured(fx.text_p(sx.LONG)) + toc_block(toc_entry("第一章 总则")) + table), tmp_path)

        for func in (g.check_heading_no_custom_char_spacing, g.check_body_no_custom_char_spacing,
                     g.check_figure_no_custom_char_spacing, g.check_toc_no_custom_char_spacing):
            outcome = run(document, results, func, True)
            assert outcome.status == PASSED, func.__doc__

    def test_toc_entries_and_table_text_are_covered(self, tmp_path):
        toc = toc_block(toc_entry("第一章 总则", SCALE_150))
        table = fx.table([fx.tr(fx.tc(fx.text_run_p("表内文字", SPACING_20)))], '<w:tblW w:w="0" w:type="auto"/>', [4000])
        document, results = sx.load(sx.sample(structured(fx.text_p(sx.LONG)) + toc + table), tmp_path)

        entry = run(document, results, g.check_toc_no_custom_char_spacing, True)
        figure = run(document, results, g.check_figure_no_custom_char_spacing, True)

        assert entry.status == FAILED and entry.violations[0].actual_display == "字符缩放150% 5 字"
        assert entry.violations[0].detail == "要求目录字符间距与缩放为标准；本段有 5 个字不符合：字符缩放150% 5 字"
        assert figure.status == FAILED and figure.violations[0].actual_display == "字符间距1磅 4 字"


# ---------------------------------------------------------------------------
# 西文字体（按西文槽位的字符判）/ 旧口径「西文跟随中文字体」
# ---------------------------------------------------------------------------

WEST_TNR = '<w:rFonts w:ascii="Times New Roman" w:hAnsi="Times New Roman" w:eastAsia="宋体"/>'
WEST_ARIAL = '<w:rFonts w:ascii="Arial" w:hAnsi="Arial" w:eastAsia="宋体"/>'
WEST_SONG = '<w:rFonts w:ascii="宋体" w:hAnsi="宋体" w:eastAsia="宋体"/>'
DIGITS = "工期 12 个月，Budget 100 万元。"  # 西文字符：12、Budget、100，共 11 个


class TestWesternFonts:
    def test_western_characters_are_judged_by_the_western_slot(self, tmp_path):
        document, results = sx.load(
            sx.sample(structured(fx.text_run_p("共 3 个标段。"), fx.text_run_p(DIGITS, WEST_ARIAL))), tmp_path)

        outcome = run(document, results, g.check_body_west_font_names, ["Times New Roman"])

        assert outcome.status == FAILED and outcome.violation_count == 1
        violation = outcome.violations[0]
        assert violation.paragraph_index == 3 and (violation.char_start, violation.char_end) == (3, 19)
        assert violation.actual_value == [{"font": "Arial", "chars": 11, "spans": [[3, 5], [9, 15], [16, 19]]}]
        assert violation.actual_display == "Arial 11 字"
        assert violation.detail == "要求Times New Roman；本段有 3 处、共 11 个字不符合：Arial 11 字"
        assert outcome.actual_summary == "Arial 92%（11字） / Times New Roman 8%（1字）"

    def test_any_of_the_required_fonts_passes(self, tmp_path):
        document, results = sx.load(sx.sample(structured(fx.text_run_p(DIGITS, WEST_ARIAL))), tmp_path)

        outcome = run(document, results, g.check_body_west_font_names, ["Times New Roman", "Arial"])

        assert outcome.status == PASSED and outcome.actual_summary == "Arial 100%（11字）"

    def test_a_chinese_font_requirement_applies_to_the_western_slot_too(self, tmp_path):
        """河南「中文、西文及阿拉伯数字均采用宋体」：西文字体要求写宋体，西文槽位也得是宋体。"""
        same = sx.sample(structured(fx.text_run_p("第 1 标段", WEST_SONG)))
        other = sx.sample(structured(fx.text_run_p("第 1 标段")))

        assert run(*sx.load(same, tmp_path), g.check_body_west_font_names, ["宋体"]).status == PASSED
        assert run(*sx.load(other, tmp_path), g.check_body_west_font_names, ["宋体"]).status == FAILED

    def test_table_text_is_in_the_figure_scope(self, tmp_path):
        table = fx.table([fx.tr(fx.tc(fx.text_run_p("A1", WEST_ARIAL)))], '<w:tblW w:w="0" w:type="auto"/>', [4000])
        document, results = sx.load(sx.sample(structured(fx.text_p(sx.LONG), table)), tmp_path)

        outcome = run(document, results, g.check_figure_west_font_names, ["Times New Roman"])

        assert outcome.status == FAILED and outcome.violations[0].paragraph_index == 3
        assert outcome.violations[0].actual_value == [{"font": "Arial", "chars": 2, "spans": [[0, 2]]}]

    def test_without_western_characters_the_item_is_not_applicable(self, tmp_path):
        document, results = sx.load(sx.sample(structured(fx.text_p(sx.LONG))), tmp_path)

        outcome = run(document, results, g.check_body_west_font_names, ["Times New Roman"])

        assert outcome.status == NOT_APPLICABLE and outcome.coverage_note == "正文里没有英文、数字等西文字符，没有可检查的对象"

    def test_unresolvable_western_font_needs_confirmation(self, tmp_path):
        builder = sx.sample(structured(fx.text_run_p("共 3 个标段。")), doc_defaults=sx.THEME_DEFAULTS, with_theme=False)
        document, results = sx.load(builder, tmp_path)

        outcome = run(document, results, g.check_body_west_font_names, ["Times New Roman"])

        assert outcome.status == NEEDS_CONFIRMATION and "西文字符的字体解析不出来" in outcome.coverage_note

    @pytest.mark.parametrize("value", ["Times New Roman", [], [""], {"font": "宋体"}, 28])
    def test_machine_value_must_be_a_font_name_list(self, tmp_path, value):
        document, results = sx.load(sx.sample(structured(fx.text_run_p(DIGITS))), tmp_path)

        outcome = run(document, results, g.check_body_west_font_names, value)

        assert outcome.status == NOT_SUPPORTED and "字体名列表" in outcome.coverage_note


class TestWesternFollowsChinese:
    def test_same_font_passes_and_a_different_western_font_is_reported(self, tmp_path):
        same = sx.load(sx.sample(structured(fx.text_run_p("共 3 个标段", WEST_SONG))), tmp_path)
        other = sx.load(sx.sample(structured(fx.text_run_p("共 3 个标段"))), tmp_path)  # 文档默认值：西文 Times New Roman、中文宋体

        passing = run(*same, g.check_body_check_west_font, True)
        failing = run(*other, g.check_body_check_west_font, True)

        assert passing.status == PASSED and passing.actual_summary == "西文跟随中文字体 100%（1字）"
        assert failing.status == FAILED and failing.violation_count == 1
        violation = failing.violations[0]
        assert (violation.char_start, violation.char_end) == (2, 3)
        assert violation.actual_value == [{"western_font": "Times New Roman", "east_asia_font": "宋体", "chars": 1, "spans": [[2, 3]]}]
        assert violation.actual_display == "西文用Times New Roman、中文用宋体 1 字"
        assert violation.detail == "要求西文字体与中文字体一致（旧口径）；本段有 1 个字不符合：西文用Times New Roman、中文用宋体 1 字"


# ---------------------------------------------------------------------------
# 目录字体 / 字号；题注字体 / 字号
# ---------------------------------------------------------------------------


def with_toc(*entries: str) -> str:
    """标题 1 + 正文 + 目录 + 正文 + 标题 2。"""
    return structured(fx.text_p(sx.LONG), toc_block(*entries), fx.text_p(sx.LONG))


class TestTocFontAndSize:
    def test_entries_in_another_east_asian_font_are_reported(self, tmp_path):
        entries = (toc_entry("第一章 总则"), toc_entry("1.1 项目背景", sx.FONT_HEI, "2"))
        document, results = sx.load(sx.sample(with_toc(*entries)), tmp_path)
        toc_indexes = results.indices_of("toc")
        assert len(toc_indexes) >= 4  # 目录标题、域代码段、两个条目、域结束

        outcome = run(document, results, g.check_toc_font, ["宋体"])

        assert outcome.status == FAILED and outcome.violation_count == 1
        violation = outcome.violations[0]
        assert violation.paragraph_index in toc_indexes and (violation.char_start, violation.char_end) == (4, 8)
        # 「1.1」与页码「2」是西文字符，不按东亚字体判
        assert violation.actual_value == [{"font": "黑体", "chars": 4, "spans": [[4, 8]]}]
        assert violation.actual_display == "黑体 4 字" and violation.detail == "要求宋体；本段有 4 个字不符合：黑体 4 字"
        assert outcome.actual_summary == "宋体 64%（7字） / 黑体 36%（4字）"  # 「目录」两个字的标题段也在目录范围里

    def test_page_number_in_another_size_is_reported(self, tmp_path):
        entries = (toc_entry("第一章 总则"), toc_entry("1.1 项目背景", page_props=sx.SIZE_21))
        document, results = sx.load(sx.sample(with_toc(*entries)), tmp_path)

        outcome = run(document, results, g.check_toc_size, 28)

        assert outcome.status == FAILED and outcome.violation_count == 1
        violation = outcome.violations[0]
        assert violation.actual_value == [{"half_points": 21, "chars": 1, "spans": [[9, 10]]}]
        assert violation.actual_display == "五号（10.5磅） 1 字"
        assert violation.detail == "要求四号（14磅）；本段有 1 个字不符合：五号（10.5磅） 1 字"
        assert outcome.actual_summary == "四号（14磅） 94%（15字） / 五号（10.5磅） 6%（1字）"

    def test_plain_entries_pass_and_body_text_is_out_of_scope(self, tmp_path):
        document, results = sx.load(sx.sample(with_toc(toc_entry("第一章 总则"))), tmp_path)

        assert run(document, results, g.check_toc_font, ["宋体"]).status == PASSED
        assert run(document, results, g.check_toc_size, 28).actual_summary == "四号（14磅） 100%（8字）"

    def test_caption_font_and_size_only_look_at_caption_paragraphs(self, tmp_path):
        """题注「表1 设备清单」用黑体五号，下方紧邻一张宋体四号的表：只报题注，不报表内文字。"""
        caption = fx.text_run_p("表1 设备清单", sx.FONT_HEI + sx.SIZE_21)
        document, results = sx.load(sx.sample(structured(fx.text_p(sx.LONG), caption + TWO_CELL_TABLE)), tmp_path)
        assert results.indices_of("caption") and results.indices_of("table_text")

        font = run(document, results, g.check_figure_caption_font_names, ["宋体"])
        size = run(document, results, g.check_figure_caption_size_half_points, 28)

        assert font.status == FAILED and font.violation_count == 1
        assert font.violations[0].paragraph_index in results.indices_of("caption")
        assert font.violations[0].actual_value == [{"font": "黑体", "chars": 5, "spans": [[0, 1], [3, 7]]}]  # 「1」是西文
        assert font.violations[0].detail == "要求宋体；本段有 2 处、共 5 个字不符合：黑体 5 字"
        assert size.status == FAILED and size.violations[0].actual_value == [{"half_points": 21, "chars": 6, "spans": [[0, 7]]}]
        assert size.violations[0].detail == "要求四号（14磅）；本段有 6 个字不符合：五号（10.5磅） 6 字"

    @pytest.mark.parametrize("func,value,fragment", [
        (g.check_toc_font, "宋体", "字体名列表"), (g.check_figure_caption_font_names, [], "字体名列表"),
        (g.check_toc_size, "四号", "半磅值"), (g.check_figure_caption_size_half_points, 14.5, "半磅值"),
    ])
    def test_machine_value_shapes(self, tmp_path, func, value, fragment):
        document, results = sx.load(sx.sample(with_toc(toc_entry("第一章 总则"))), tmp_path)

        outcome = run(document, results, func, value)

        assert outcome.status == NOT_SUPPORTED and fragment in outcome.coverage_note


# ---------------------------------------------------------------------------
# 严格区分仿宋 / 仿宋GB2312；图表 / 图示 / 嵌入对象里的文字看不到
# ---------------------------------------------------------------------------

FANGSONG = '<w:rFonts w:eastAsia="仿宋"/>'
FANGSONG_GB = '<w:rFonts w:eastAsia="仿宋_GB2312"/>'


class TestStrictGb2312:
    def test_the_switch_alone_cannot_be_judged_and_needs_confirmation(self, tmp_path):
        document, results = sx.load(sx.sample(structured(fx.text_p(sx.LONG), fx.text_run_p("甲乙丙", FANGSONG), fx.text_run_p("丁戊己庚", FANGSONG_GB))), tmp_path)

        outcome = run(document, results, g.check_strict_gb2312, True)

        assert outcome.status == NEEDS_CONFIRMATION and outcome.violations == ()
        assert outcome.actual_summary == "仿宋 3 字 / 仿宋_GB2312 4 字"
        assert "逐项判定" in outcome.coverage_note and "需人工确认" in outcome.coverage_note
        assert "有 7 个仿宋族文字的取舍（判不准）" in outcome.coverage_note

    def test_without_fangsong_text_there_is_nothing_to_tell_apart(self, tmp_path):
        document, results = sx.load(sx.sample(structured(fx.text_p(sx.LONG))), tmp_path)

        outcome = run(document, results, g.check_strict_gb2312, True)

        assert outcome.status == NOT_APPLICABLE and "没有要区分的对象" in outcome.coverage_note

    def test_machine_value_must_be_a_switch(self, tmp_path):
        document, results = sx.load(sx.sample(structured(fx.text_p(sx.LONG))), tmp_path)

        assert run(document, results, g.check_strict_gb2312, "是").status == NOT_SUPPORTED


class TestUncheckedObjects:
    def test_chart_objects_turn_a_clean_figure_item_into_needs_confirmation(self, tmp_path):
        document, results = sx.load(sx.sample(structured(fx.text_p(sx.LONG), TWO_CELL_TABLE)), tmp_path)

        class _Chart:
            kind, story, paragraph_index = "chart", "main", 2

        with_chart = SimpleNamespace(
            objects=(_Chart(),), paragraphs=document.paragraphs, textboxes=document.textboxes, warnings=document.warnings)

        clean = run(document, results, g.check_figure_no_bold, True)
        unchecked = run(with_chart, results, g.check_figure_no_bold, True)

        assert clean.status == PASSED
        assert unchecked.status == NEEDS_CONFIRMATION
        assert "文档里有图表 1 个，其中的文字不在 docx 正文里，本项没有检查，需人工确认" in unchecked.coverage_note
        assert "判不准" in unchecked.coverage_note


# ---------------------------------------------------------------------------
# 登记之后走引擎的正式口径（runner）：登记齐全、归不出类的降级、取值为 False / 0 的处理
# ---------------------------------------------------------------------------

MY_KEYS = {
    "heading": (
        "font_extra no_bold must_bold no_italic no_underline no_color standard_black no_shading no_emphasis no_strike no_border "
        "char_spacing no_custom_char_spacing char_scale west_font_names check_west_font "
        "lv1_must_bold lv2_must_bold lv3_must_bold lv4_must_bold lv5_must_bold lv6_must_bold lv7_must_bold"
    ).split(),
    "body": "font_extra no_shading no_border no_emphasis no_strike char_scale char_spacing no_custom_char_spacing west_font_names check_west_font".split(),
    "figure": (
        "font_extra no_bold no_color standard_black no_shading no_emphasis no_strike no_custom_char_spacing west_font_names "
        "check_west_font caption_font_names caption_size_half_points"
    ).split(),
    "toc": "toc_font toc_size toc_no_underline toc_no_color toc_no_shading toc_no_bold toc_no_italic toc_no_strike toc_no_emphasis "
           "toc_no_custom_char_spacing".split(),
    "other": ["strict_gb2312"],
}
#: 每项一条合规的要求：开关项为是，数值 / 字体 / 字号项取文档默认值（宋体四号、西文 Times New Roman）
MY_VALUES = {
    "char_spacing": 0, "char_scale": 100, "west_font_names": ["Times New Roman"], "toc_font": ["宋体"], "toc_size": 28,
    "caption_font_names": ["宋体"], "caption_size_half_points": 28,
}
CATEGORY_ITEMS = [(g, k) for g in ("heading", "body", "toc") for k in MY_KEYS[g]] + [
    ("figure", "caption_font_names"), ("figure", "caption_size_half_points")]
MY_KEYS_ALL = [(g, k) for g, keys in MY_KEYS.items() for k in keys]
FIGURE_ITEMS = [(g, k) for g, k in ((("figure", k) for k in MY_KEYS["figure"])) if not k.startswith("caption")]


#: 每项的检查函数名（与 registry 里的登记对应；目录项的函数名不带分组前缀，严格区分仿宋的函数名没有分组）
_FUNC_NAMES = {
    key: "check_strict_gb2312" if key == ("other", "strict_gb2312")
    else "check_%s_%s" % (key[0], key[1][len("toc_"):] if key[0] == "toc" else key[1])
    for key in MY_KEYS_ALL
}


def judged(document, results, keys, value_of=lambda key: MY_VALUES.get(key, True)):
    return {(group, key): sx.judge(document, results, sx.item(group, key, value_of(key))).outcome for group, key in keys}


def test_all_56_items_are_registered_to_functions_in_checks_glyph():
    done = set(implemented_keys())
    keys = [(group, key) for group, group_keys in MY_KEYS.items() for key in group_keys]

    assert len(keys) == 56 and [key for key in keys if key not in done] == []
    assert all(CHECKS[key].func.__code__.co_filename.endswith("checks_glyph.py") for key in keys)


class TestThroughRunner:
    def test_empty_document_needs_confirmation_where_classification_is_missing(self, tmp_path):
        """空文档：标题 / 正文 / 目录 / 题注类没有可靠对象，不判通过也不记不适用；图表范围与严格区分仿宋没有对象，记不适用。"""
        document, results = sx.load(sx.sample(""), tmp_path)

        outcomes = judged(document, results, CATEGORY_ITEMS)

        assert all(o.status == NEEDS_CONFIRMATION and o.violations == () for o in outcomes.values()), outcomes
        assert "没有可识别的正文段落" in outcomes[("body", "font_extra")].coverage_note
        assert "目录类检查项需人工确认" in outcomes[("toc", "toc_font")].coverage_note
        assert "题注类检查项没有可检查的对象" in outcomes[("figure", "caption_font_names")].coverage_note
        assert all(o.status == NOT_APPLICABLE for o in judged(document, results, FIGURE_ITEMS + [("other", "strict_gb2312")]).values())

    def test_document_without_a_toc_or_captions_only_degrades_those_items(self, tmp_path):
        document, results = sx.load(sx.sample(structured(fx.text_p(sx.LONG))), tmp_path)

        outcomes = judged(document, results, CATEGORY_ITEMS)

        assert all(o.status == NEEDS_CONFIRMATION and "未识别出目录" in o.coverage_note for (g, _k), o in outcomes.items() if g == "toc")
        # 标题 / 正文项照常判（这份样本里「必须加粗」不成立，所以是通过与不通过都有，但都不是「需人工确认」）
        judged_scopes = [o for (g, _k), o in outcomes.items() if g in ("heading", "body")]
        assert {o.status for o in judged_scopes} == {PASSED, FAILED, NOT_APPLICABLE}, outcomes
        assert outcomes[("figure", "caption_font_names")].status == NEEDS_CONFIRMATION

    def test_styleless_document_is_never_judged_passed(self, tmp_path):
        """没有样式部件的文档：直接写出来的底纹照常报；没查出违规的项不判通过；不通过时写明模型不完整。"""
        builder = fx.PackageBuilder()
        builder.document(structured(fx.text_p(sx.LONG), fx.text_run_p("带底纹的文字", CHAR_SHADING)) + sx.SECT_25)
        document, results = sx.load(builder, tmp_path)
        assert any("没有样式部件" in message for message in document.warnings)

        clean = sx.judge(document, results, sx.item("body", "no_strike", True)).outcome
        shaded = sx.judge(document, results, sx.item("body", "no_shading", True)).outcome

        assert clean.status == NEEDS_CONFIRMATION and "没有样式部件" in clean.coverage_note
        assert shaded.status == FAILED and shaded.violation_count == 1 and "没有样式部件" in shaded.coverage_note

    def test_false_switch_is_skipped_but_a_false_level_requirement_is_judged(self, tmp_path):
        """开关项取值「否」不检查；「N 级标题不得加粗」取值 False 是一条要求，照常判。"""
        document, results = sx.load(sx.sample(structured(fx.text_p(sx.LONG), h2=heading(2, H2_TEXT, BOLD))), tmp_path)

        off = sx.judge(document, results, sx.item("heading", "no_bold", False)).outcome
        not_bold = sx.judge(document, results, sx.item("heading", "lv2_must_bold", False, raw="二级标题不得加粗")).outcome
        no_level = sx.judge(document, results, sx.item("heading", "lv3_must_bold", False, raw="三级标题不得加粗")).outcome

        assert off.status == SKIPPED and "开关为「否」" in off.coverage_note
        assert not_bold.status == FAILED and not_bold.violations[0].detail == "要求2 级标题不加粗；本段有 5 个字不符合：加粗 5 字"
        assert no_level.status == NOT_APPLICABLE

    def test_zero_numeric_requirement_is_not_applicable_through_the_runner(self, tmp_path):
        document, results = sx.load(sx.sample(structured(fx.text_p(sx.LONG))), tmp_path)

        for key in ("char_spacing", "char_scale"):
            outcome = sx.judge(document, results, sx.item("body", key, 0)).outcome
            assert outcome.status == NOT_APPLICABLE and "不限" in outcome.coverage_note, key


# ---------------------------------------------------------------------------
# 逐项对账：56 项每一项都有一份合规样本（通过）和一份违规样本（不通过）
# ---------------------------------------------------------------------------

TEXT = "甲乙丙丁 A1"
#: (分组, 检测项) → (违规样本的要求值, 违规样本的字符格式, 合规样本的要求值, 合规样本的字符格式)；"" 表示不设直接格式
#: （文档默认值：宋体四号、西文 Times New Roman、间距与缩放标准）。要求值两份样本可以不同（如字符间距给区间）。
_SPACING_RANGE = {"min": 0, "max": 1}
BOTH_WAYS = {
    ("heading", "font_extra"): (True, ITALIC, True, ""),
    ("heading", "no_bold"): (True, BOLD, True, ""),
    ("heading", "must_bold"): (True, "", True, BOLD),
    ("heading", "no_italic"): (True, ITALIC, True, ""),
    ("heading", "no_underline"): (True, UNDERLINE, True, ""),
    ("heading", "no_color"): (True, RED, True, ""),
    ("heading", "standard_black"): (True, RED, True, sx.COLOR_AUTO),
    ("heading", "no_shading"): (True, CHAR_SHADING, True, ""),
    ("heading", "no_emphasis"): (True, '<w:em w:val="dot"/>', True, ""),
    ("heading", "no_strike"): (True, "<w:strike/>", True, ""),
    ("heading", "no_border"): (True, RUN_BORDER, True, ""),
    ("heading", "char_spacing"): (_SPACING_RANGE, SPACING_30, _SPACING_RANGE, ""),
    ("heading", "no_custom_char_spacing"): (True, SPACING_10, True, ""),
    ("heading", "char_scale"): (100, SCALE_150, 100, ""),
    ("heading", "west_font_names"): (["Times New Roman"], WEST_ARIAL, ["Times New Roman"], ""),
    ("heading", "check_west_font"): (True, "", True, WEST_SONG),
    ("body", "font_extra"): (True, BOLD, True, ""),
    ("body", "no_shading"): (True, CHAR_SHADING, True, ""),
    ("body", "no_border"): (True, RUN_BORDER, True, ""),
    ("body", "no_emphasis"): (True, '<w:em w:val="dot"/>', True, ""),
    ("body", "no_strike"): (True, "<w:dstrike/>", True, ""),
    ("body", "char_scale"): (100, SCALE_150, 100, ""),
    ("body", "char_spacing"): (_SPACING_RANGE, SPACING_30, _SPACING_RANGE, ""),
    ("body", "no_custom_char_spacing"): (True, SCALE_150, True, ""),
    ("body", "west_font_names"): (["Times New Roman"], WEST_ARIAL, ["Times New Roman"], ""),
    ("body", "check_west_font"): (True, "", True, WEST_SONG),
    ("figure", "font_extra"): (True, UNDERLINE, True, ""),
    ("figure", "no_bold"): (True, BOLD, True, ""),
    ("figure", "no_color"): (True, HIGHLIGHT, True, '<w:highlight w:val="white"/>'),
    ("figure", "standard_black"): (True, RED, True, ""),
    ("figure", "no_shading"): (True, CHAR_SHADING, True, ""),
    ("figure", "no_emphasis"): (True, '<w:em w:val="dot"/>', True, ""),
    ("figure", "no_strike"): (True, "<w:strike/>", True, ""),
    ("figure", "no_custom_char_spacing"): (True, SPACING_10, True, ""),
    ("figure", "west_font_names"): (["Times New Roman"], WEST_ARIAL, ["Times New Roman"], ""),
    ("figure", "check_west_font"): (True, "", True, WEST_SONG),
    ("figure", "caption_font_names"): (["宋体"], sx.FONT_HEI, ["宋体"], ""),
    ("figure", "caption_size_half_points"): (28, sx.SIZE_21, 28, ""),
    ("toc", "toc_font"): (["宋体"], sx.FONT_HEI, ["宋体"], ""),
    ("toc", "toc_size"): (28, sx.SIZE_21, 28, ""),
    ("toc", "toc_no_underline"): (True, UNDERLINE, True, ""),
    ("toc", "toc_no_color"): (True, RED, True, ""),
    ("toc", "toc_no_shading"): (True, CHAR_SHADING, True, ""),
    ("toc", "toc_no_bold"): (True, BOLD, True, ""),
    ("toc", "toc_no_italic"): (True, ITALIC, True, ""),
    ("toc", "toc_no_strike"): (True, "<w:strike/>", True, ""),
    ("toc", "toc_no_emphasis"): (True, '<w:em w:val="dot"/>', True, ""),
    ("toc", "toc_no_custom_char_spacing"): (True, SCALE_150, True, ""),
    ("other", "strict_gb2312"): (True, FANGSONG, None, None),  # 判不出：有仿宋族文字 → 需人工确认，没有 → 不适用
}
for _level in range(1, 8):
    BOTH_WAYS[("heading", "lv%d_must_bold" % _level)] = (True, "", True, BOLD)

#: 一至七级标题样式（题头样本默认只有 1、2 级）
ALL_LEVEL_STYLES = sx.HEADING_STYLES + "".join(sx.heading_style(n, run_props=sx.FONT_SONG + sx.SIZE_28) for n in range(3, 8))


def sample_for(key, props: str):
    """按范围拼样本：``props`` 用在该项所管的那段文字上。"""
    group, item = key
    run = lambda text: fx.text_run_p(text, props)  # noqa: E731
    if key[0] == "heading" and key[1].startswith("lv"):
        level = int(key[1][2])
        # 收尾的标题 2 也是 2 级：判 2 级时它同样在范围里，格式要跟着变
        tail = heading(2, H2_TEXT, props) if level == 2 else ""
        return sx.sample(structured(fx.text_p(sx.LONG), h2=tail, h1=heading(level, "标题文字", props)), styles=ALL_LEVEL_STYLES)
    if group == "heading":
        tail = heading(2, H2_TEXT, props) if item == "must_bold" else ""  # 「标题必须加粗」管全部标题
        return sx.sample(structured(fx.text_p(sx.LONG), h2=tail, h1=heading(1, "第一章 总则 A1", props)))
    if group == "body":
        return sx.sample(structured(run(TEXT), fx.text_p(sx.LONG)))
    if group == "other":
        return sx.sample(structured(fx.text_p(sx.LONG), run("甲乙丙"), fx.text_p(sx.LONG)))
    if group == "figure" and not item.startswith("caption"):
        table = fx.table([fx.tr(fx.tc(run(TEXT)))], '<w:tblW w:w="0" w:type="auto"/>', [4000])
        return sx.sample(structured(fx.text_p(sx.LONG), table))
    if group == "figure":
        return sx.sample(structured(fx.text_p(sx.LONG), run("表1 设备清单") + TWO_CELL_TABLE))
    return sx.sample(with_toc(toc_entry("第一章 总则", props, "2", props)))


@pytest.mark.parametrize("key", sorted(BOTH_WAYS), ids=lambda key: "%s.%s" % key)
def test_every_item_has_a_passing_and_a_failing_sample(tmp_path, key):
    bad_value, bad_props, good_value, good_props = BOTH_WAYS[key]
    assert len(BOTH_WAYS) == 56
    bad_value, bad_props, good_value, good_props = BOTH_WAYS[key]
    func = getattr(g, _FUNC_NAMES[key])
    if key == ("other", "strict_gb2312"):  # 本项判不出，只给用量：有仿宋族文字 → 需人工确认，没有 → 不适用
        assert run(*sx.load(sample_for(key, bad_props), tmp_path, "bad.docx"), func, True).status == NEEDS_CONFIRMATION
        assert run(*sx.load(sample_for(key, ""), tmp_path, "plain.docx"), func, True).status == NOT_APPLICABLE
        return

    bad = run(*sx.load(sample_for(key, bad_props), tmp_path, "bad.docx"), func, bad_value)
    good = run(*sx.load(sample_for(key, good_props), tmp_path, "good.docx"), func, good_value)

    assert bad.status == FAILED and bad.violation_count >= 1 and bad.violations[0].actual_value, key
    assert good.status == PASSED and good.violations == (), (key, good)
