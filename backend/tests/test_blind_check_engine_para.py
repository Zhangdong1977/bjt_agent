"""检查引擎的段落与排版类检查（services/blind_check_engine/checks_para.py，任务 13 的 20 项）。

每项都用构造样本判：合规文档通过、违规文档报出且要求值与实际值逐字段正确；另有「字符」缩进的换算、
样式继承、混排、空文档 / 无样式文档的降级各若干例。纯内存拼 XML，不连库、不联网。"""

from __future__ import annotations

import pytest

from backend.services.blind_check_engine import checks_para as cp
from backend.services.blind_check_engine.runner import evaluate_item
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

#: 文档默认字号四号（28 半磅 = 14 磅）：1 字符 = 280 缇，2 字符 = 560 缇
INDENT_2 = '<w:ind w:firstLineChars="200" w:firstLine="560"/>'
INDENT_NONE = '<w:ind w:firstLineChars="0" w:firstLine="0"/>'
HANGING_2 = '<w:ind w:left="560" w:hangingChars="200" w:hanging="560"/>'
#: 没写字号的文档默认值（2026-12-28 用户反馈的那份 WPS 文档就是这样：字号只写在「正文」样式里）
EMPTY_DOC_DEFAULTS = "<w:docDefaults><w:rPrDefault><w:rPr/></w:rPrDefault><w:pPrDefault><w:pPr/></w:pPrDefault></w:docDefaults>"
#: WPS 给自动编号段落写缩进的样子：编号级别带悬挂缩进；段落直接格式把左缩进归零、首行缩进按厘米设成 560 缇（四号 2 字符），
#: 并写 firstLineChars="0" 关掉从样式继承来的「2 字符」。字符值 0 = 这一层不用字符单位（Word 的行为），按缇值算。
WPS_NUMBERING = (
    '<w:abstractNum w:abstractNumId="0"><w:multiLevelType w:val="singleLevel"/>'
    '<w:lvl w:ilvl="0"><w:start w:val="1"/><w:numFmt w:val="decimal"/><w:lvlText w:val="(%1)"/><w:lvlJc w:val="left"/>'
    '<w:pPr><w:ind w:left="425" w:hanging="425"/></w:pPr></w:lvl></w:abstractNum>'
    '<w:num w:numId="5"><w:abstractNumId w:val="0"/></w:num>'
)
WPS_LIST_PARA = (
    '<w:numPr><w:ilvl w:val="0"/><w:numId w:val="5"/></w:numPr>'
    '<w:ind w:left="0" w:leftChars="0" w:firstLine="560" w:firstLineChars="0"/>'
)
CENTER = '<w:jc w:val="center"/>'
BOTH = '<w:jc w:val="both"/>'
H1 = '<w:pStyle w:val="Heading1"/>'
TABLE = fx.table([fx.tr([fx.tc(fx.text_p("甲")), fx.tc(fx.text_p("乙"))])], '<w:tblW w:w="0" w:type="auto"/>', [3000, 3000])


def build(tmp_path, body_xml: str, **kwargs):
    return sx.load(sx.sample(body_xml, **kwargs), tmp_path)


def body(*paragraphs: str) -> str:
    return sx.structured_body(*paragraphs)


def run(check, document, results, expected):
    return check(document, results, expected)


def indexes(result) -> list[int]:
    return [violation.paragraph_index for violation in result.violations]


# ---------------------------------------------------------------------------
# 对齐方式
# ---------------------------------------------------------------------------


class TestAlign:
    def test_passes_when_body_paragraphs_are_left_aligned_without_explicit_jc(self, tmp_path):
        document, results = build(tmp_path, body(fx.text_p(sx.LONG), fx.text_p(sx.LONG)))

        result = run(cp.check_body_align, document, results, "left")

        assert result.violations == () and result.undetermined == 0
        assert result.actual_summary == "左对齐 100%（2段）"

    def test_reports_each_paragraph_with_another_alignment(self, tmp_path):
        document, results = build(tmp_path, body(fx.text_p(sx.LONG), fx.text_p(sx.LONG, CENTER), fx.text_p(sx.LONG, BOTH)))

        result = run(cp.check_body_align, document, results, "left")

        assert indexes(result) == [3, 4]
        violation = result.violations[0]
        assert violation.paragraph_index == 3 and violation.story == "main" and violation.section_index == 0
        assert violation.char_start is None and violation.location_label == "第 3 段" and violation.excerpt == sx.LONG
        assert violation.actual_value == {"align": "center"} and violation.actual_display == "居中"
        assert violation.detail == "要求左对齐；本段实际是居中"
        assert result.violations[1].actual_value == {"align": "both"}
        assert result.actual_summary == "左对齐 33%（1段） / 居中 33%（1段） / 两端对齐 33%（1段）"

    def test_required_alignment_passes_on_matching_paragraphs_only(self, tmp_path):
        document, results = build(tmp_path, body(fx.text_p(sx.LONG), fx.text_p(sx.LONG, BOTH)))

        result = run(cp.check_body_align, document, results, "both")

        assert indexes(result) == [2] and result.violations[0].actual_display == "左对齐"
        assert result.violations[0].detail == "要求两端对齐；本段实际是左对齐"

    def test_alignment_from_paragraph_style_counts(self, tmp_path):
        """对齐写在段落样式里、段落自己没写：按有效格式判。"""
        styles = sx.HEADING_STYLES + (
            '<w:style w:type="paragraph" w:styleId="Quote"><w:name w:val="Quote"/><w:basedOn w:val="Normal"/>'
            "<w:pPr><w:jc w:val=\"right\"/></w:pPr></w:style>"
        )
        document, results = build(tmp_path, body(fx.text_p(sx.LONG, '<w:pStyle w:val="Quote"/>')), styles=styles)

        result = run(cp.check_body_align, document, results, "left")

        assert indexes(result) == [2] and result.violations[0].actual_value == {"align": "right"}

    def test_headings_are_out_of_body_scope(self, tmp_path):
        document, results = build(tmp_path, body(fx.text_p(sx.LONG)))

        result = run(cp.check_body_align, document, results, "right")

        assert indexes(result) == [2]  # 两个标题段（第 1、3 段）是左对齐，但不在正文范围里

    def test_unsupported_machine_value(self, tmp_path):
        document, results = build(tmp_path, body(fx.text_p(sx.LONG)))

        for bad in ("justify", "inherit", 1, None):
            assert run(cp.check_body_align, document, results, bad).unsupported is not None

    def test_caption_align_uses_caption_scope(self, tmp_path):
        xml = fx.text_p("表2 设备清单", CENTER) + TABLE + body(fx.text_p(sx.LONG, BOTH))
        document, results = build(tmp_path, xml)

        ok = run(cp.check_caption_align, document, results, "center")
        bad = run(cp.check_caption_align, document, results, "left")
        inherit = run(cp.check_caption_align, document, results, "inherit")

        assert ok.violations == () and ok.actual_summary == "居中 100%（1段）"
        assert indexes(bad) == [1] and bad.violations[0].actual_value == {"align": "center"}
        assert bad.actual_summary == "居中 100%（1段）"  # 正文段的两端对齐不在题注范围里
        assert inherit.undetermined == 1 and finalize(inherit).status == NEEDS_CONFIRMATION

    def test_caption_align_without_captions_is_not_applicable(self, tmp_path):
        document, results = build(tmp_path, body(fx.text_p(sx.LONG)))

        result = run(cp.check_caption_align, document, results, "center")

        assert result.not_applicable_note and finalize(result).status == NOT_APPLICABLE


# ---------------------------------------------------------------------------
# 首行缩进（字符）
# ---------------------------------------------------------------------------


class TestFirstLineIndent:
    def test_passes_on_character_value_written_by_word(self, tmp_path):
        document, results = build(tmp_path, body(fx.text_p(sx.LONG, INDENT_2), fx.text_p(sx.LONG, INDENT_2)))

        result = run(cp.check_body_first_line_indent, document, results, 2)

        assert result.violations == () and result.actual_summary == "首行缩进 2字符 100%（2段）"

    def test_reports_paragraphs_without_or_with_another_indent(self, tmp_path):
        document, results = build(tmp_path, body(fx.text_p(sx.LONG, INDENT_2), fx.text_p(sx.LONG), fx.text_p(sx.LONG, '<w:ind w:firstLineChars="100"/>')))

        result = run(cp.check_body_first_line_indent, document, results, 2)

        assert indexes(result) == [3, 4]
        assert result.violations[0].actual_value == {"chars": 0.0, "twips": 0, "basis": "chars"}
        assert result.violations[0].actual_display == "无首行缩进" and result.violations[0].detail == "要求首行缩进 2字符；本段实际是无首行缩进"
        assert result.violations[1].actual_value == {"chars": 1.0, "twips": None, "basis": "chars", "hanging": False}
        assert result.violations[1].actual_display == "首行缩进 1字符"
        assert result.actual_summary == "首行缩进 2字符 33%（1段） / 无首行缩进 33%（1段） / 首行缩进 1字符 33%（1段）"

    def test_twips_only_indent_is_converted_by_document_default_size(self, tmp_path):
        """只有缇值：按文档默认字号（四号 14 磅 → 1 字符 280 缇）折算。560 缇 = 2 字符合规，420 缇 = 1.5 字符违规。"""
        document, results = build(tmp_path, body(fx.text_p(sx.LONG, '<w:ind w:firstLine="560"/>'), fx.text_p(sx.LONG, '<w:ind w:firstLine="420"/>')))

        result = run(cp.check_body_first_line_indent, document, results, 2)

        assert indexes(result) == [3]
        assert result.violations[0].actual_value == {"chars": 1.5, "twips": 420, "basis": "twips", "hanging": False, "note": "文档默认字号 14磅"}
        assert result.violations[0].actual_display == "首行缩进 0.74厘米，按文档默认字号 14磅折合1.5字符"
        assert result.actual_summary == "首行缩进 0.99厘米，按文档默认字号 14磅折合2字符 50%（1段） / 首行缩进 0.74厘米，按文档默认字号 14磅折合1.5字符 50%（1段）"

    def test_character_grid_adjusts_the_character_width(self, tmp_path):
        """节定义了字符网格（linesAndChars，charSpace=2048 → 每字符加宽 1/2）：1 字符 = 420 缇，840 缇 = 2 字符。"""
        sect = sx.SECT_25.replace('w:type="lines"', 'w:type="linesAndChars" w:charSpace="2048"')
        document, results = build(tmp_path, body(fx.text_p(sx.LONG, '<w:ind w:firstLine="840"/>')), sect=sect)

        result = run(cp.check_body_first_line_indent, document, results, 2)

        assert result.violations == ()
        assert "charSpace 2048/4096" in result.actual_summary

    def test_twips_within_a_tenth_of_a_character_count_as_matching(self, tmp_path):
        """缇值折算留 0.1 字符的容差：用标尺拖出来的 2.05 字符（574 缇）算 2 字符，1.8 字符（504 缇）不算。"""
        document, results = build(tmp_path, body(fx.text_p(sx.LONG, '<w:ind w:firstLine="574"/>'), fx.text_p(sx.LONG, '<w:ind w:firstLine="504"/>')))

        result = run(cp.check_body_first_line_indent, document, results, 2)

        assert indexes(result) == [3]

    def test_twips_only_without_default_size_is_undetermined(self, tmp_path):
        """没有文档默认字号：缇值折算不了字符数，判不准（转需人工确认），不猜。"""
        defaults = sx.DEFAULTS.replace('<w:sz w:val="28"/><w:szCs w:val="28"/>', "")
        document, results = build(tmp_path, body(fx.text_p(sx.LONG, '<w:ind w:firstLine="560"/>')), doc_defaults=defaults)

        result = run(cp.check_body_first_line_indent, document, results, 2)

        assert result.violations == () and result.undetermined == 1
        assert finalize(result).status == NEEDS_CONFIRMATION

    def test_hanging_indent_is_reported_as_negative(self, tmp_path):
        document, results = build(tmp_path, body(fx.text_p(sx.LONG, HANGING_2)))

        result = run(cp.check_body_first_line_indent, document, results, 2)

        assert indexes(result) == [2]
        assert result.violations[0].actual_value == {"chars": -2.0, "twips": 560, "basis": "chars", "hanging": True}
        assert result.violations[0].actual_display == "悬挂缩进 2字符"

    def test_range_requirement(self, tmp_path):
        document, results = build(tmp_path, body(fx.text_p(sx.LONG, '<w:ind w:firstLineChars="150"/>')))

        assert run(cp.check_body_first_line_indent, document, results, {"min": 1, "max": 2}).violations == ()
        assert indexes(run(cp.check_body_first_line_indent, document, results, {"min": 2, "max": 3})) == [2]

    def test_indent_from_style_counts(self, tmp_path):
        styles = sx.HEADING_STYLES + (
            '<w:style w:type="paragraph" w:styleId="Text2"><w:name w:val="Text2"/><w:basedOn w:val="Normal"/>'
            '<w:pPr><w:ind w:firstLineChars="200" w:firstLine="560"/></w:pPr></w:style>'
        )
        document, results = build(tmp_path, body(fx.text_p(sx.LONG, '<w:pStyle w:val="Text2"/>')), styles=styles)

        assert run(cp.check_body_first_line_indent, document, results, 2).violations == ()
        assert indexes(run(cp.check_body_first_line_indent, document, results, 0)) == [2]

    def test_zero_character_value_switches_unit_off_and_falls_back_to_twips(self, tmp_path):
        """样式里同时写了 2 字符与 560 缇，段落直接只写 firstLineChars="0"（不带缇值）：Word 读出的仍是 28 磅
        （MS Word 16 实测）——字符值 0 只是把字符单位关掉，缩进按下层的缇值走，不能按 0 判。"""
        styles = sx.HEADING_STYLES + (
            '<w:style w:type="paragraph" w:styleId="Text2"><w:name w:val="Text2"/><w:basedOn w:val="Normal"/>'
            '<w:pPr><w:ind w:firstLineChars="200" w:firstLine="560"/></w:pPr></w:style>'
        )
        document, results = build(tmp_path, body(fx.text_p(sx.LONG, '<w:pStyle w:val="Text2"/><w:ind w:firstLineChars="0"/>')), styles=styles)

        result = run(cp.check_body_first_line_indent, document, results, 2)

        assert result.violations == () and result.actual_summary == "首行缩进 0.99厘米，按文档默认字号 14磅折合2字符 100%（1段）"
        assert indexes(run(cp.check_body_first_line_indent, document, results, 1)) == [2]

    def test_twips_next_to_zero_character_value_win(self, tmp_path):
        """WPS 按厘米设缩进时写 firstLineChars="0" 配缇值：按缇值折算（420 缇 = 1.5 字符），不再报「0 字符」。"""
        document, results = build(tmp_path, body(fx.text_p(sx.LONG, INDENT_NONE), fx.text_p(sx.LONG, '<w:ind w:firstLineChars="0" w:firstLine="420"/>')))

        result = run(cp.check_body_first_line_indent, document, results, 2)

        assert indexes(result) == [2, 3]
        assert result.violations[0].actual_value == {"chars": 0.0, "twips": 0, "basis": "chars"}
        assert result.violations[0].actual_display == "无首行缩进"
        assert result.violations[1].actual_value == {"chars": 1.5, "twips": 420, "basis": "twips", "hanging": False, "note": "文档默认字号 14磅"}
        assert result.violations[1].actual_display == "首行缩进 0.74厘米，按文档默认字号 14磅折合1.5字符"

    def test_wps_numbered_paragraph_with_absolute_first_line_indent(self, tmp_path):
        """2026-12-28 用户反馈的那份文档（WPS 生成）里 217 段的结构：样式带 2 字符，编号级别带悬挂缩进，段落直接格式
        把左缩进归零、首行缩进按厘米设成 560 缇并写 firstLineChars="0"。Word 里有效首行缩进 28 磅（四号 2 字符），应判合规。"""
        normal = (
            '<w:style w:type="paragraph" w:default="1" w:styleId="Normal"><w:name w:val="Normal"/>'
            '<w:pPr><w:ind w:firstLine="482" w:firstLineChars="200"/></w:pPr>'
            '<w:rPr><w:sz w:val="28"/><w:szCs w:val="28"/></w:rPr></w:style>'
        )
        builder = fx.PackageBuilder()
        builder.styles(sx.HEADING_STYLES, doc_defaults=EMPTY_DOC_DEFAULTS, normal=normal).numbering(WPS_NUMBERING).theme()
        builder.document(sx.structured_body(fx.text_p(sx.LONG, WPS_LIST_PARA), fx.text_p(sx.LONG, WPS_LIST_PARA)) + sx.SECT_25)
        document, results = sx.load(builder, tmp_path)

        result = run(cp.check_body_first_line_indent, document, results, 2)

        assert result.violations == () and result.actual_summary == "首行缩进 0.99厘米，按段落字号 14磅折合2字符 100%（2段）"
        assert run(cp.check_no_indent, document, results, True).violations == ()

    def test_twips_are_converted_by_the_paragraph_font_size(self, tmp_path):
        """缇值按段落自己的字号折算（MS Word 16 / WPS 实测）：文档默认 12 磅、段落样式 14 磅时 560 缇 = 2 字符；
        同一份文档里按默认字号的段落是 2.33 字符。"""
        defaults = sx.DEFAULTS.replace('<w:sz w:val="28"/><w:szCs w:val="28"/>', '<w:sz w:val="24"/><w:szCs w:val="24"/>')
        styles = sx.HEADING_STYLES + (
            '<w:style w:type="paragraph" w:styleId="Text2"><w:name w:val="Text2"/><w:basedOn w:val="Normal"/>'
            '<w:rPr><w:sz w:val="28"/><w:szCs w:val="28"/></w:rPr></w:style>'
        )
        document, results = build(
            tmp_path,
            body(fx.text_p(sx.LONG, '<w:pStyle w:val="Text2"/><w:ind w:firstLine="560"/>'), fx.text_p(sx.LONG, '<w:ind w:firstLine="560"/>')),
            styles=styles, doc_defaults=defaults,
        )

        result = run(cp.check_body_first_line_indent, document, results, 2)

        assert indexes(result) == [3]
        assert result.violations[0].actual_value["chars"] == pytest.approx(560 / 240) and result.violations[0].actual_value["note"] == "文档默认字号 12磅"
        assert result.actual_summary == (
            "首行缩进 0.99厘米，按段落字号 14磅折合2字符 50%（1段） / 首行缩进 0.99厘米，按文档默认字号 12磅折合2.33字符 50%（1段）"
        )

    def test_unsupported_machine_value(self, tmp_path):
        document, results = build(tmp_path, body(fx.text_p(sx.LONG)))

        assert run(cp.check_body_first_line_indent, document, results, "两字符").unsupported is not None
        assert run(cp.check_body_first_line_indent, document, results, {"value": 1, "unit": "磅"}).unsupported is not None


# ---------------------------------------------------------------------------
# 左右缩进、不得缩进
# ---------------------------------------------------------------------------


class TestSideIndent:
    def test_left_indent_in_characters(self, tmp_path):
        document, results = build(tmp_path, body(fx.text_p(sx.LONG, '<w:ind w:leftChars="100" w:left="280"/>'), fx.text_p(sx.LONG)))

        result = run(cp.check_indent_left, document, results, 1)

        assert indexes(result) == [3] and result.violations[0].actual_display == "无左缩进"
        assert run(cp.check_indent_left, document, results, 0).not_applicable_note

    def test_right_indent_converted_from_twips(self, tmp_path):
        document, results = build(tmp_path, body(fx.text_p(sx.LONG, '<w:ind w:right="280"/>')))

        assert run(cp.check_indent_right, document, results, 1).violations == ()
        bad = run(cp.check_indent_right, document, results, 2)
        assert indexes(bad) == [2] and bad.violations[0].actual_value == {"chars": 1.0, "twips": 280, "basis": "twips", "hanging": False, "note": "文档默认字号 14磅"}

    def test_no_indent_passes_on_zero_and_reports_any_side(self, tmp_path):
        document, results = build(tmp_path, body(fx.text_p(sx.LONG), fx.text_p(sx.LONG, '<w:ind w:left="420"/>'), fx.text_p(sx.LONG, '<w:ind w:rightChars="100"/>')))

        result = run(cp.check_no_indent, document, results, True)

        assert indexes(result) == [3, 4]
        assert result.violations[0].actual_value == {"left_chars": 1.5, "right_chars": 0.0, "left_twips": 420, "right_twips": None}
        assert result.violations[0].actual_display == "左缩进0.74厘米（折合1.5字符）、右缩进0"
        assert result.violations[1].actual_display == "左缩进0、右缩进1字符"
        assert run(cp.check_no_indent, document, results, False).unsupported is not None

    def test_twips_only_no_indent_is_decidable_without_font_size(self, tmp_path):
        """0 缇就是没有缩进：没有字号也判得出；非 0 缇值也算违规（字符数写不出来）。"""
        defaults = sx.DEFAULTS.replace('<w:sz w:val="28"/><w:szCs w:val="28"/>', "")
        document, results = build(tmp_path, body(fx.text_p(sx.LONG), fx.text_p(sx.LONG, '<w:ind w:left="420"/>')), doc_defaults=defaults)

        result = run(cp.check_no_indent, document, results, True)

        assert indexes(result) == [3] and result.undetermined == 0
        assert result.violations[0].actual_value == {"left_chars": None, "right_chars": 0.0, "left_twips": 420, "right_twips": None}
        assert result.violations[0].actual_display == "左缩进0.74厘米、右缩进0"

    def test_tiny_indent_noise_counts_as_zero(self, tmp_path):
        """WPS 会写出 -0.01 字符（leftChars=-1）这样的噪声值：0.05 字符以内按 0 算。"""
        document, results = build(tmp_path, body(fx.text_p(sx.LONG, '<w:ind w:leftChars="-1" w:left="-2"/>'), fx.text_p(sx.LONG, '<w:ind w:leftChars="10"/>')))

        result = run(cp.check_no_indent, document, results, True)

        assert indexes(result) == [3] and result.violations[0].actual_display == "左缩进0.1字符、右缩进0"

    def test_zero_left_chars_with_twips_is_an_indent(self, tmp_path):
        """WPS 把左缩进按厘米设成 420 缇并写 leftChars="0"：以前被读成「左缩进 0」而漏报，现在按缇值折成 1.5 字符。"""
        document, results = build(tmp_path, body(fx.text_p(sx.LONG, '<w:ind w:left="420" w:leftChars="0"/>')))

        no_indent = run(cp.check_no_indent, document, results, True)

        assert indexes(no_indent) == [2]
        assert no_indent.violations[0].actual_value == {"left_chars": 1.5, "right_chars": 0.0, "left_twips": 420, "right_twips": None}
        assert no_indent.violations[0].actual_display == "左缩进0.74厘米（折合1.5字符）、右缩进0"
        left = run(cp.check_indent_left, document, results, 1)
        assert indexes(left) == [2] and left.violations[0].actual_display == "左缩进 0.74厘米，按文档默认字号 14磅折合1.5字符"


# ---------------------------------------------------------------------------
# 段前段后间距、对齐文档网格
# ---------------------------------------------------------------------------

AFTER_8PT = '<w:spacing w:after="160"/>'
BEFORE_1_LINE = '<w:spacing w:beforeLines="100"/>'
BEFORE_AUTO = '<w:spacing w:beforeAutospacing="1"/>'


class TestParaSpacing:
    @pytest.mark.parametrize("check", [cp.check_body_no_para_spacing, cp.check_para_no_para_spacing])
    def test_passes_when_no_space_before_or_after(self, tmp_path, check):
        document, results = build(tmp_path, body(fx.text_p(sx.LONG), fx.text_p(sx.LONG, sx.LINE_SINGLE)))

        result = run(check, document, results, True)

        assert result.violations == () and result.actual_summary == "段前段后都为 0 100%（2段）"

    @pytest.mark.parametrize("check", [cp.check_body_no_para_spacing, cp.check_para_no_para_spacing])
    def test_reports_each_kind_of_spacing(self, tmp_path, check):
        document, results = build(tmp_path, body(fx.text_p(sx.LONG, AFTER_8PT), fx.text_p(sx.LONG, BEFORE_1_LINE), fx.text_p(sx.LONG, BEFORE_AUTO)))

        result = run(check, document, results, True)

        assert indexes(result) == [2, 3, 4]
        assert result.violations[0].actual_display == "段后8磅" and result.violations[0].actual_value == {
            "before_twips": None, "after_twips": 160, "before_lines": None, "after_lines": None, "before_auto": None, "after_auto": None,
        }
        assert result.violations[0].detail == "要求段前段后都为 0；本段实际是段后8磅"
        assert result.violations[1].actual_display == "段前1行" and result.violations[1].actual_value["before_lines"] == 100
        assert result.violations[2].actual_display == "段前自动间距" and result.violations[2].actual_value["before_auto"] is True
        assert result.actual_summary == "段后8磅 33%（1段） / 段前1行 33%（1段） / 段前自动间距 33%（1段）"

    def test_line_value_wins_over_twips_value(self, tmp_path):
        """Word 同时写行值与缇值时按行值显示；行值是 0 就算没有间距。"""
        document, results = build(tmp_path, body(fx.text_p(sx.LONG, '<w:spacing w:beforeLines="0" w:before="240" w:after="0"/>')))

        result = run(cp.check_body_no_para_spacing, document, results, True)

        assert result.violations == ()

    def test_spacing_from_paragraph_style_counts(self, tmp_path):
        styles = sx.HEADING_STYLES + (
            '<w:style w:type="paragraph" w:styleId="Body"><w:name w:val="Body"/><w:basedOn w:val="Normal"/>'
            '<w:pPr><w:spacing w:after="200"/></w:pPr></w:style>'
        )
        document, results = build(tmp_path, body(fx.text_p(sx.LONG, '<w:pStyle w:val="Body"/>')), styles=styles)

        assert indexes(run(cp.check_body_no_para_spacing, document, results, True)) == [2]

    def test_switch_off_is_unsupported(self, tmp_path):
        document, results = build(tmp_path, body(fx.text_p(sx.LONG)))

        assert run(cp.check_body_no_para_spacing, document, results, False).unsupported is not None


class TestSnapToGrid:
    def test_passes_when_unset(self, tmp_path):
        document, results = build(tmp_path, body(fx.text_p(sx.LONG)))

        result = run(cp.check_snap_to_grid, document, results, True)

        assert result.violations == () and result.actual_summary == "对齐文档网格 100%（1段）"

    def test_reports_paragraphs_snapped_off(self, tmp_path):
        document, results = build(tmp_path, body(fx.text_p(sx.LONG), fx.text_p(sx.LONG, '<w:snapToGrid w:val="0"/>')))

        result = run(cp.check_snap_to_grid, document, results, True)

        assert indexes(result) == [3]
        assert result.violations[0].actual_value == {"snap_to_grid": False} and result.violations[0].actual_display == "未对齐文档网格"
        assert result.actual_summary == "对齐文档网格 50%（1段） / 未对齐文档网格 50%（1段）"
        assert run(cp.check_snap_to_grid, document, results, "是").unsupported is not None


# ---------------------------------------------------------------------------
# 文字方向、最大大纲级别
# ---------------------------------------------------------------------------


class TestTextDirection:
    def test_passes_when_nothing_is_set(self, tmp_path):
        document, results = build(tmp_path, body(fx.text_p(sx.LONG)))

        result = run(cp.check_body_text_direction, document, results, "lrtb")

        assert result.violations == () and result.actual_summary == "横排从左到右 100%（1段）"

    def test_reports_vertical_paragraphs(self, tmp_path):
        document, results = build(tmp_path, body(fx.text_p(sx.LONG), fx.text_p(sx.LONG, '<w:textDirection w:val="tbRl"/>')))

        result = run(cp.check_body_text_direction, document, results, "lrtb")

        assert indexes(result) == [3]
        assert result.violations[0].actual_value == {"text_direction": "tbrl"} and result.violations[0].actual_display == "竖排从右到左"
        assert result.violations[0].detail == "要求横排从左到右；本段实际是竖排从右到左"
        # 反过来要求竖排：横排的段落违规
        reverse = run(cp.check_body_text_direction, document, results, "tbrl")
        assert indexes(reverse) == [2] and reverse.violations[0].actual_display == "横排从左到右"

    def test_section_direction_is_inherited_by_paragraphs(self, tmp_path):
        sect = fx.sect_pr(margins=(1417, 1417, 1417, 1417, 851, 992, 0), extra='<w:textDirection w:val="tbRl"/>')
        document, results = build(tmp_path, body(fx.text_p(sx.LONG)), sect=sect)

        assert indexes(run(cp.check_body_text_direction, document, results, "lrtb")) == [2]
        assert run(cp.check_body_text_direction, document, results, "tbrl").violations == ()

    def test_unsupported_machine_value(self, tmp_path):
        document, results = build(tmp_path, body(fx.text_p(sx.LONG)))

        assert run(cp.check_body_text_direction, document, results, "vertical").unsupported is not None
        assert run(cp.check_body_text_direction, document, results, "").unsupported is not None


class TestMaxOutlineLevel:
    def test_reports_headings_deeper_than_the_limit(self, tmp_path):
        document, results = build(tmp_path, body(fx.text_p(sx.LONG)))  # 标题 1、标题 2 各一段

        result = run(cp.check_max_outline_level, document, results, 1)

        assert indexes(result) == [3]  # 标题 2 那段
        assert result.violations[0].actual_value == {"outline_level": 2} and result.violations[0].actual_display == "大纲 2 级"
        assert result.violations[0].detail == "要求大纲级别不超过 1 级；本段实际是大纲 2 级"
        assert result.actual_summary == "共 3 段，超出 1 级的 1 段"
        assert run(cp.check_max_outline_level, document, results, 2).violations == ()
        assert run(cp.check_max_outline_level, document, results, 9).violations == ()

    def test_reports_body_paragraph_given_an_outline_level(self, tmp_path):
        document, results = build(tmp_path, body(fx.text_p(sx.LONG), fx.text_p(sx.LONG, '<w:outlineLvl w:val="4"/>')))

        result = run(cp.check_max_outline_level, document, results, 3)

        assert indexes(result) == [3] and result.violations[0].actual_display == "大纲 5 级"

    def test_zero_means_no_limit_and_bad_values_are_unsupported(self, tmp_path):
        document, results = build(tmp_path, body(fx.text_p(sx.LONG)))

        assert run(cp.check_max_outline_level, document, results, 0).not_applicable_note
        assert run(cp.check_max_outline_level, document, results, "3").unsupported is not None
        assert run(cp.check_max_outline_level, document, results, -1).unsupported is not None


# ---------------------------------------------------------------------------
# 空格
# ---------------------------------------------------------------------------


class TestNoSpaces:
    def test_passes_when_no_visible_spaces(self, tmp_path):
        """制表符、换行不是空格。"""
        tabbed = fx.p([fx.r("甲"), fx.run("<w:tab/>"), fx.r("乙")])
        broken = fx.p([fx.r("丙"), fx.run("<w:br/>"), fx.r("丁")])
        document, results = build(tmp_path, body(fx.text_p("甲乙丙丁。"), tabbed, broken))

        result = run(cp.check_body_no_spaces, document, results, True)

        assert result.violations == () and result.actual_summary == "无空格 100%（3段）"

    def test_reports_half_width_spaces_with_positions(self, tmp_path):
        document, results = build(tmp_path, body(fx.text_p("甲 乙丙 丁。"), fx.text_p("戊己庚。")))

        result = run(cp.check_body_no_spaces, document, results, True)

        assert indexes(result) == [2]
        violation = result.violations[0]
        assert violation.char_start == 1 and violation.char_end == 5
        assert violation.actual_value == [{"kind": "半角空格", "char": " ", "chars": 2, "spans": [[1, 2], [4, 5]]}]
        assert violation.actual_display == "半角空格 2 个"
        assert violation.detail == "要求正文不得有空格；本段有 半角空格 2 个（共 2 处）"
        assert result.actual_summary == "有空格 50%（1段） / 无空格 50%（1段）"

    def test_full_width_and_other_space_kinds_are_listed_separately(self, tmp_path):
        document, results = build(tmp_path, body(fx.text_p("甲\u3000\u3000乙 丙\u00a0丁")))

        result = run(cp.check_body_no_spaces, document, results, True)

        violation = result.violations[0]
        assert [(entry["kind"], entry["char"], entry["chars"], entry["spans"]) for entry in violation.actual_value] == [
            ("全角空格", "\u3000", 2, [[1, 3]]), ("半角空格", " ", 1, [[4, 5]]), ("不换行空格", "\u00a0", 1, [[6, 7]]),
        ]
        assert violation.actual_display == "全角空格 2 个、半角空格 1 个、不换行空格 1 个"
        assert violation.char_start == 1 and violation.char_end == 7

    def test_switch_off_is_unsupported_and_empty_scope_is_not_applicable(self, tmp_path):
        document, results = build(tmp_path, body(fx.text_p(sx.LONG)))
        assert run(cp.check_body_no_spaces, document, results, False).unsupported is not None
        assert run(cp.check_body_no_spaces, document, results, True).violations == ()


# ---------------------------------------------------------------------------
# 空行、分页符
# ---------------------------------------------------------------------------

EMPTY = "<w:p/>"
PAGE_BREAK_RUN = '<w:br w:type="page"/>'


def entry(text: str, page: str = "1", props: str = "") -> str:
    """手敲的目录条目：文字 + 制表符 + 页码。"""
    return fx.p([fx.r(text), fx.run("<w:tab/>"), fx.r(page)], props)


class TestEmptyLines:
    def test_reports_empty_paragraph_next_to_body_text(self, tmp_path):
        document, results = build(tmp_path, body(fx.text_p(sx.LONG), EMPTY, fx.text_p(sx.LONG)))

        for check in (cp.check_body_no_empty_lines, cp.check_para_no_empty_lines):
            result = run(check, document, results, True)
            assert indexes(result) == [3] and result.violations[0].actual_display == "空段落"
            assert result.violations[0].actual_value == {"empty_paragraph": True, "before": 2, "after": 4}
            assert result.violations[0].detail == "要求%s；在第 2 段「%s」之后、在第 4 段「%s」之前是空段落（没有文字，也没有图形）" % (
                "不允许正文空行" if check is cp.check_body_no_empty_lines else "段落前后不得有空行", sx.LONG[:20], sx.LONG[:20],
            )
            assert result.actual_summary == "有内容 80%（4段） / 空段落 20%（1段）"  # 概况含两个标题段

    def test_empty_line_between_headings_counts_for_paragraph_variant_only(self, tmp_path):
        document, results = build(tmp_path, fx.text_p("第一章 总则", H1) + EMPTY + fx.text_p("第二章 附则", '<w:pStyle w:val="Heading2"/>') + fx.text_p(sx.LONG))

        assert run(cp.check_body_no_empty_lines, document, results, True).violations == ()
        assert indexes(run(cp.check_para_no_empty_lines, document, results, True)) == [2]
        assert run(cp.check_para_no_empty_lines, document, results, False).unsupported is not None

    def test_tab_only_paragraph_is_empty_but_page_break_paragraph_is_not(self, tmp_path):
        only_tab = fx.p(fx.run("<w:tab/>"))
        only_break = fx.p(fx.run(PAGE_BREAK_RUN))
        document, results = build(tmp_path, body(fx.text_p(sx.LONG), only_tab, fx.text_p(sx.LONG), only_break))

        result = run(cp.check_para_no_empty_lines, document, results, True)

        assert indexes(result) == [3]

    def test_section_break_paragraphs_are_not_empty_lines_except_the_last_one(self, tmp_path):
        """带分节符的空段承载分节符，不算空行；文档最后一段带分节符的空段（WPS 常见）按目录说明计入。"""
        inner = "<w:p><w:pPr>%s</w:pPr></w:p>" % sx.SECT_25
        last = "<w:p><w:pPr>%s</w:pPr></w:p>" % sx.SECT_25
        document, results = build(tmp_path, body(fx.text_p(sx.LONG) + inner, fx.text_p(sx.LONG)) + last, sect="")

        result = run(cp.check_para_no_empty_lines, document, results, True)

        assert indexes(result) == [6]  # 第 3 段带分节符不算；第 6 段是文档最后一段（标题 1、正文、分节段、正文、标题 2 之后）

    def test_table_cells_and_empty_documents(self, tmp_path):
        empty_cell = fx.table([fx.tr([fx.tc(EMPTY), fx.tc(fx.text_p("乙"))])], '<w:tblW w:w="0" w:type="auto"/>', [3000, 3000])
        document, results = build(tmp_path, body(fx.text_p(sx.LONG), empty_cell))
        assert run(cp.check_para_no_empty_lines, document, results, True).violations == ()

        document, results = build(tmp_path, "")
        assert run(cp.check_para_no_empty_lines, document, results, True).not_applicable_note


class TestNoPageBreak:
    def test_reports_each_paragraph_with_a_manual_page_break(self, tmp_path):
        broken = fx.p([fx.r("甲乙"), fx.run(PAGE_BREAK_RUN), fx.run(PAGE_BREAK_RUN), fx.r("丙")])
        document, results = build(tmp_path, body(fx.text_p(sx.LONG), broken, fx.text_p(sx.LONG)))

        result = run(cp.check_no_page_break, document, results, True)

        assert indexes(result) == [3]
        assert result.violations[0].actual_value == {"page_breaks": 2} and result.violations[0].actual_display == "手动分页符 2 处"
        assert result.violations[0].char_start == 2 and result.violations[0].char_end == 4
        assert result.actual_summary == "共 5 段，含手动分页符的 1 段" and result.notes == ()

    def test_page_break_before_is_only_mentioned(self, tmp_path):
        document, results = build(tmp_path, body(fx.text_p(sx.LONG, "<w:pageBreakBefore/>")))

        result = run(cp.check_no_page_break, document, results, True)

        assert result.violations == ()
        assert result.notes == ("另有 1 段设置了「段前分页」（段落属性，不是插入的分页符，未计入）",)

    def test_switch_off_and_empty_document(self, tmp_path):
        document, results = build(tmp_path, "")
        assert run(cp.check_no_page_break, document, results, False).unsupported is not None
        assert run(cp.check_no_page_break, document, results, True).not_applicable_note


# ---------------------------------------------------------------------------
# 目录
# ---------------------------------------------------------------------------

TOC_XML = fx.text_p("目录") + entry("第一章 总则", "1") + entry("1.1 项目背景", "2")
ONE_STRAY_ENTRY = fx.text_p(sx.LONG) + fx.text_p("第一章 总则………1") + fx.text_p(sx.LONG)  # 单行引导点条目：低置信


class TestToc:
    def test_no_toc_reports_the_table_of_contents_as_one_region(self, tmp_path):
        document, results = build(tmp_path, TOC_XML + body(fx.text_p(sx.LONG)))

        result = run(cp.check_no_toc, document, results, True)

        assert indexes(result) == [1] and result.undetermined == 0
        assert result.violations[0].actual_value == {"toc": True, "paragraphs": 3, "first": 1, "last": 3, "field": False}
        assert result.violations[0].actual_display == "有目录（3 段）"
        assert result.violations[0].detail == "要求不允许设置目录；检出目录样式或带页码的目录条目，共 3 段（第 1 段至第 3 段）"
        assert result.actual_summary == "目录 3 段"

    def test_no_toc_passes_without_a_toc_and_is_undecided_on_a_stray_entry(self, tmp_path):
        document, results = build(tmp_path, body(fx.text_p(sx.LONG)))
        plain = run(cp.check_no_toc, document, results, True)
        assert plain.violations == () and plain.undetermined == 0 and plain.actual_summary == "没有目录"

        document, results = build(tmp_path, ONE_STRAY_ENTRY)
        stray = run(cp.check_no_toc, document, results, True)
        assert stray.violations == () and stray.undetermined == 1 and finalize(stray).status == NEEDS_CONFIRMATION
        assert run(cp.check_no_toc, document, results, False).unsupported is not None

    def test_require_toc_passes_with_a_toc_and_fails_without_one(self, tmp_path):
        document, results = build(tmp_path, TOC_XML + body(fx.text_p(sx.LONG)))
        ok = run(cp.check_require_toc, document, results, True)
        assert ok.violations == () and ok.actual_summary == "目录 3 段" and finalize(ok).status == PASSED

        document, results = build(tmp_path, body(fx.text_p(sx.LONG)))
        missing = run(cp.check_require_toc, document, results, True)
        assert finalize(missing).status == FAILED and len(missing.violations) == 1
        violation = missing.violations[0]
        assert violation.paragraph_index is None and violation.location_label == "全文" and violation.story == "main"
        assert violation.actual_value == {"toc": False} and violation.actual_display == "缺少目录"
        assert violation.detail == "要求设置目录；未检出目录域、目录样式的段落、目录标题或带页码的目录条目"

        document, results = build(tmp_path, ONE_STRAY_ENTRY)
        stray = run(cp.check_require_toc, document, results, True)
        assert stray.violations == () and stray.undetermined == 1 and finalize(stray).status == NEEDS_CONFIRMATION

    def test_toc_line_spacing_in_points(self, tmp_path):
        good = fx.text_p("目录") + entry("第一章 总则", "1", sx.LINE_EXACT_25) + entry("1.1 项目背景", "2", sx.LINE_EXACT_25)
        document, results = build(tmp_path, good + body(fx.text_p(sx.LONG)))

        ok = run(cp.check_toc_line_spacing, document, results, 25)
        assert ok.violations == () and ok.actual_summary == "固定值25磅 100%（3段）"  # 「目录」标题与两条目录都是文档默认的固定值 25 磅
        assert run(cp.check_toc_line_spacing, document, results, {"min": 20, "max": 25}).violations == ()

        mixed = fx.text_p("目录") + entry("第一章 总则", "1", sx.LINE_EXACT_25) + entry("1.1 项目背景", "2", sx.LINE_SINGLE)
        document, results = build(tmp_path, mixed + body(fx.text_p(sx.LONG)))
        bad = run(cp.check_toc_line_spacing, document, results, 25)
        assert indexes(bad) == [3]  # 「目录」标题、第一条合规；第二条是单倍行距
        assert bad.violations[0].actual_value == {"rule": "single"} and bad.violations[0].detail == "要求固定值25磅；本段实际是单倍行距"
        bad = run(cp.check_toc_line_spacing, document, results, 28)
        assert indexes(bad) == [1, 2, 3]  # 「目录」标题也是文档默认的固定值 25 磅
        assert bad.violations[1].detail == "要求固定值28磅；本段实际是固定值25磅"
        assert run(cp.check_toc_line_spacing, document, results, 0).not_applicable_note
        assert run(cp.check_toc_line_spacing, document, results, "25").unsupported is not None

    def test_toc_line_spacing_accepts_the_normalized_spacing_value(self, tmp_path):
        """服务端把「25磅」「单倍行距」规范化成与正文行距同一种机器值，目录行距按它判。"""
        mixed = fx.text_p("目录") + entry("第一章 总则", "1", sx.LINE_EXACT_25) + entry("1.1 项目背景", "2", sx.LINE_SINGLE)
        document, results = build(tmp_path, mixed + body(fx.text_p(sx.LONG)))

        exact = run(cp.check_toc_line_spacing, document, results, {"rule": "exact", "pt": 25.0})
        assert indexes(exact) == [3] and exact.violations[0].detail == "要求固定值25磅；本段实际是单倍行距"
        single = run(cp.check_toc_line_spacing, document, results, {"rule": "single"})
        assert indexes(single) == [1, 2] and single.violations[0].detail == "要求单倍行距；本段实际是固定值25磅"
        assert indexes(run(cp.check_toc_line_spacing, document, results, {"min": 20, "max": 25})) == [3]

    def test_toc_items_without_a_reliable_toc(self, tmp_path):
        document, results = build(tmp_path, body(fx.text_p(sx.LONG)))

        result = run(cp.check_toc_line_spacing, document, results, 25)

        assert result.not_applicable_note and finalize(result).status == NOT_APPLICABLE


# ---------------------------------------------------------------------------
# 题注的缩进与行距（对齐见 TestAlign）
# ---------------------------------------------------------------------------

CAPTION_TABLE = fx.text_p("表2 设备清单") + TABLE


class TestCaptionIndentAndSpacing:
    def test_caption_indent_in_characters(self, tmp_path):
        document, results = build(tmp_path, fx.text_p("表2 设备清单", INDENT_2) + TABLE + body(fx.text_p(sx.LONG)))

        assert run(cp.check_caption_indent, document, results, 2).violations == ()
        bad = run(cp.check_caption_indent, document, results, 1)
        assert indexes(bad) == [1] and bad.violations[0].actual_value == {"chars": 2.0, "twips": 560, "basis": "chars", "hanging": False}
        assert bad.violations[0].actual_display == "首行缩进 2字符"
        assert run(cp.check_caption_indent, document, results, 0).not_applicable_note
        assert finalize(run(cp.check_caption_indent, document, results, "inherit")).status == NEEDS_CONFIRMATION

    def test_caption_line_spacing(self, tmp_path):
        document, results = build(tmp_path, fx.text_p("表2 设备清单", sx.LINE_EXACT_25) + TABLE + body(fx.text_p(sx.LONG)))

        ok = run(cp.check_caption_line_spacing, document, results, {"rule": "exact", "pt": 25})
        assert ok.violations == () and ok.actual_summary == "固定值25磅 100%（1段）"

        bad = run(cp.check_caption_line_spacing, document, results, {"rule": "single"})
        assert indexes(bad) == [1] and bad.violations[0].actual_value == {"rule": "exact", "pt": 25.0}
        assert bad.violations[0].detail == "要求单倍行距；本段实际是固定值25磅"
        assert finalize(run(cp.check_caption_line_spacing, document, results, "inherit")).status == NEEDS_CONFIRMATION
        assert run(cp.check_caption_line_spacing, document, results, "很紧凑").unsupported is not None


# ---------------------------------------------------------------------------
# 通过引擎的正式口径判（归类不可靠 / 文档不完整时的降级）
# ---------------------------------------------------------------------------

MY_ITEMS = [
    ("body", "align"), ("body", "first_line_indent_chars"), ("body", "no_spaces"), ("body", "no_empty_lines"),
    ("body", "no_para_spacing"), ("body", "text_direction"), ("paragraph", "no_para_spacing"), ("paragraph", "no_empty_lines"),
    ("paragraph", "snap_to_grid"), ("paragraph", "indent_left_cm"), ("paragraph", "indent_right_cm"), ("paragraph", "no_indent"),
    ("paragraph", "no_page_break"), ("paragraph", "max_outline_level"), ("figure", "caption_align"),
    ("figure", "caption_indent_chars"), ("figure", "caption_line_spacing"), ("toc", "no_toc"), ("toc", "require_toc"),
    ("toc", "toc_line_spacing_pt"),
]


class TestThroughRunner:
    def test_all_twenty_items_are_registered(self):
        from backend.services.blind_check_engine.registry import implemented_keys

        assert [key for key in implemented_keys() if key in MY_ITEMS] == MY_ITEMS

    def test_no_body_paragraphs_needs_confirmation_for_body_items(self, tmp_path):
        document, results = build(tmp_path, fx.text_p("第一章 总则", H1) + fx.text_p("第二章 附则", '<w:pStyle w:val="Heading2"/>'))

        one = sx.judge(document, results, sx.item("body", "align", "left"))

        assert one.outcome.status == NEEDS_CONFIRMATION and "没有可识别的正文段落" in one.outcome.coverage_note

    def test_empty_document(self, tmp_path):
        document, results = build(tmp_path, "")

        assert sx.judge(document, results, sx.item("body", "align", "left")).outcome.status == NEEDS_CONFIRMATION
        assert sx.judge(document, results, sx.item("toc", "no_toc", True)).outcome.status == NOT_APPLICABLE
        assert sx.judge(document, results, sx.item("toc", "require_toc", True)).outcome.status == NOT_APPLICABLE

    def test_caption_and_toc_items_without_reliable_objects(self, tmp_path):
        document, results = build(tmp_path, body(fx.text_p(sx.LONG)))

        caption = sx.judge(document, results, sx.item("figure", "caption_align", "center"))
        toc = sx.judge(document, results, sx.item("toc", "toc_line_spacing_pt", 25))

        assert caption.outcome.status == NEEDS_CONFIRMATION and "题注类检查项没有可检查的对象" in caption.outcome.coverage_note
        assert toc.outcome.status == NEEDS_CONFIRMATION and "目录类检查项需人工确认" in toc.outcome.coverage_note

    def test_inherit_requirement_follows_the_runner(self, tmp_path):
        """「同正文」规范化后机器值为空：由执行层取同一方案里被继承项的取值（任务 15 的 resolve_inherited_value）
        再交给本题注项判；方案里没有被继承的那一项时落需人工确认（不算未设置，也不判通过）。"""
        document, results = build(tmp_path, fx.text_p("表2 设备清单") + TABLE + body(fx.text_p(sx.LONG)))
        caption = sx.item("figure", "caption_align", None, display="同正文", inherit_from=["body", "align"])

        alone = sx.judge(document, results, caption)
        assert alone.outcome.status == NEEDS_CONFIRMATION and "方案里没有「align」这一项" in alone.outcome.coverage_note

        body_item = sx.item("body", "align", "both")
        followed = evaluate_item(document, results, caption, warnings=document.warnings, items=[body_item])

        assert followed.outcome.status == FAILED and followed.outcome.violation_count == 1
        assert followed.outcome.coverage_note.startswith("取值按「正文·align」")
        assert followed.outcome.violations[0].detail == "要求两端对齐；本段实际是左对齐"

        missing = evaluate_item(document, results, caption, warnings=document.warnings, items=[])
        assert missing.outcome.status == NEEDS_CONFIRMATION and "方案里没有「align」这一项" in missing.outcome.coverage_note

    def test_styleless_document(self, tmp_path):
        """没有样式部件的文档：空行照样报得出；没查出违规的格式项不判通过。"""
        builder = fx.PackageBuilder()
        builder.document(fx.text_p(sx.LONG) + "<w:p/>" + fx.text_p(sx.LONG, BOTH) + sx.SECT_25)
        document, results = sx.load(builder, tmp_path)
        assert any("没有样式部件" in message for message in document.warnings)

        empty = sx.judge(document, results, sx.item("paragraph", "no_empty_lines", True))
        aligned = sx.judge(document, results, sx.item("body", "align", "both"))
        spacing = sx.judge(document, results, sx.item("body", "no_para_spacing", True))

        assert empty.outcome.status == FAILED and empty.outcome.violation_count == 1
        assert aligned.outcome.status == FAILED and "文档模型有不完整之处" in aligned.outcome.coverage_note
        assert spacing.outcome.status == NEEDS_CONFIRMATION and "没有样式部件" in spacing.outcome.coverage_note

    def test_full_document_through_the_runner(self, tmp_path):
        # 任务 39 之后，居中的短行「甲 乙」（没有句读、后面紧跟正文 / 标题）归低置信的疑似标题、不再算正文，这三项正文检查就报不出
        # 它了；这里要的是「正文样本」，所以用带句读的居中句子（仍然是正文，仍带空格、仍不左对齐）
        xml = TOC_XML + body(fx.text_p(sx.LONG, INDENT_2), fx.text_p("甲 乙，丙 丁。", CENTER), "<w:p/>")
        document, results = build(tmp_path, xml)
        statuses = {
            key: sx.judge(document, results, sx.item(key[0], key[1], value)).outcome.status
            for key, value in (
                (("body", "align"), "left"), (("body", "first_line_indent_chars"), 2), (("body", "no_spaces"), True),
                (("body", "no_empty_lines"), True), (("toc", "no_toc"), True), (("toc", "require_toc"), True),
                (("paragraph", "no_page_break"), True), (("paragraph", "max_outline_level"), 3),
            )
        }

        assert statuses == {
            ("body", "align"): FAILED, ("body", "first_line_indent_chars"): FAILED, ("body", "no_spaces"): FAILED,
            ("body", "no_empty_lines"): FAILED, ("toc", "no_toc"): FAILED, ("toc", "require_toc"): PASSED,
            ("paragraph", "no_page_break"): PASSED, ("paragraph", "max_outline_level"): PASSED,
        }
