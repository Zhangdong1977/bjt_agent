"""有效格式解析（styles.py）的单元测试。

覆盖：文档默认值 → 段落样式链 → 字符样式 → 直接格式的逐属性覆盖与来源、开关属性在样式层的翻转规则、
零散字符属性（隐藏文字 / 着重号 / 荧光笔 / 字符间距 / 缩放 / 上下标 …）、单位换算。
样本都是手拼的 OOXML 包（见 blind_check_docx_fixtures），每个属性来自哪一层一目了然。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from backend.services.blind_check_docx import (
    Color,
    Fonts,
    RunProps,
    TabStop,
    TableLook,
    load_docx,
)
from backend.services.blind_check_docx.styles import TOGGLE_KEYS, parse_table_look
from backend.services.blind_check_docx.units import (
    eighth_points_to_pt,
    emu_to_cm,
    emu_to_pt,
    emu_to_twips,
    half_points_to_pt,
    line_multiple,
    pt_to_twips,
    points_to_emu,
    twips_to_cm,
    twips_to_pt,
)
from backend.tests import blind_check_docx_fixtures as fx

pytestmark = pytest.mark.unit


def load(builder: fx.PackageBuilder, tmp_path: Path, name: str = "doc.docx"):
    return load_docx(builder.save(tmp_path / name))


def package(styles: str = "", *, doc_defaults: str = fx.DOC_DEFAULTS, normal: str = fx.NORMAL_STYLE, with_theme: bool = True):
    """带样式表（和主题，让主题字体能解析、warnings 为空）的手拼包；正文由调用方再填。"""
    builder = fx.PackageBuilder()
    if with_theme:
        builder.theme()
    builder.styles(styles, doc_defaults=doc_defaults, normal=normal)
    return builder


# ---------------------------------------------------------------------------
# 样式表样本
# ---------------------------------------------------------------------------

#: Base：居中、首行缩进、段前段后、制表位；东亚字体楷体、小四、加粗、红字
STYLE_BASE = (
    '<w:style w:type="paragraph" w:styleId="Base"><w:name w:val="Base"/><w:basedOn w:val="Normal"/>'
    '<w:pPr><w:tabs><w:tab w:val="left" w:pos="720"/></w:tabs><w:jc w:val="center"/>'
    '<w:ind w:firstLine="480"/><w:spacing w:before="120" w:after="240"/></w:pPr>'
    '<w:rPr><w:rFonts w:eastAsia="楷体"/><w:sz w:val="28"/><w:b/><w:color w:val="FF0000"/></w:rPr></w:style>'
)
#: Child（basedOn Base）：只改段后、字号、斜体
STYLE_CHILD = (
    '<w:style w:type="paragraph" w:styleId="Child"><w:name w:val="Child"/><w:basedOn w:val="Base"/>'
    '<w:pPr><w:spacing w:after="360"/></w:pPr><w:rPr><w:sz w:val="32"/><w:i/></w:rPr></w:style>'
)
STYLE_EMPH = (
    '<w:style w:type="character" w:styleId="Emph"><w:name w:val="Emph"/>'
    '<w:rPr><w:u w:val="single"/><w:color w:val="0000FF"/></w:rPr></w:style>'
)
STYLE_EMPH_STRONG = (
    '<w:style w:type="character" w:styleId="EmphStrong"><w:name w:val="Emph Strong"/>'
    '<w:basedOn w:val="Emph"/><w:rPr><w:b/></w:rPr></w:style>'
)
INHERIT_STYLES = STYLE_BASE + STYLE_CHILD + STYLE_EMPH + STYLE_EMPH_STRONG


def inheritance_document() -> fx.PackageBuilder:
    """六个段落：Child（三种 run）、Base、Normal、Child + 直接格式覆盖、Child + 段落标记格式。"""
    body = "".join(
        (
            fx.p(
                [
                    fx.r("甲"),
                    fx.r("乙", '<w:rStyle w:val="Emph"/><w:sz w:val="36"/><w:b w:val="0"/><w:color w:val="00FF00"/>'),
                    fx.r("丙", '<w:rStyle w:val="EmphStrong"/>'),
                ],
                '<w:pStyle w:val="Child"/>',
            ),
            fx.text_p("丁", '<w:pStyle w:val="Base"/>'),
            fx.text_p("戊"),
            fx.text_p("己", '<w:pStyle w:val="Child"/><w:spacing w:after="0"/><w:ind w:left="200"/>'
                            '<w:tabs><w:tab w:val="clear" w:pos="720"/>'
                            '<w:tab w:val="right" w:pos="8000" w:leader="dot"/></w:tabs>'),
            fx.text_p("庚", '<w:pStyle w:val="Child"/><w:ind w:firstLine="0"/>'),
            fx.p(
                fx.r("辛"),
                '<w:pStyle w:val="Child"/><w:rPr><w:b w:val="0"/><w:sz w:val="30"/></w:rPr>',
            ),
            fx.SECT_A4,
        )
    )
    builder = package(INHERIT_STYLES)
    builder.document(body)
    return builder


# ---------------------------------------------------------------------------
# 1. 文档默认值 → basedOn 样式链 → 字符样式 → 直接格式（逐属性覆盖）
# ---------------------------------------------------------------------------


class TestInheritanceAndOverride:
    def test_style_chain_layer_by_layer(self, tmp_path):
        doc = load(inheritance_document(), tmp_path)
        assert doc.warnings == []
        first = doc.paragraph(1)
        plain = first.runs[0]

        # 字符：字号 / 斜体来自 Child，加粗 / 颜色 / 东亚字体来自 Base，西文字体来自文档默认值（按主题解析）
        assert plain.props.size == 32
        assert plain.props.italic is True
        assert plain.props.bold is True
        assert plain.props.color == Color(rgb="FF0000")
        assert plain.props.fonts == Fonts(ascii="Calibri", hAnsi="Calibri", eastAsia="楷体", cs="Calibri")
        assert plain.props.underline is None
        assert plain.char_style_id is None
        assert plain.prop_sources["size"] == "para-style:Child"
        assert plain.prop_sources["italic"] == "para-style:Child"
        assert plain.prop_sources["bold"] == "para-style:Base"
        assert plain.prop_sources["color"] == "para-style:Base"
        assert plain.prop_sources["font_eastAsia"] == "para-style:Base"
        assert plain.prop_sources["font_ascii"] == "docDefaults"

        # 段落：对齐 / 首行缩进 / 段前来自 Base，段后被 Child 覆盖，行距来自文档默认值
        assert first.props.alignment == "center"
        assert first.props.first_line_indent == 480
        assert first.props.space_before == 120
        assert first.props.space_after == 360
        assert first.props.line == 240
        assert first.props.line_rule == "auto"
        assert first.props.line_multiple == 1.0
        assert first.style_id == "Child"
        assert first.style_name == "Child"
        assert first.style_chain == ("Normal", "Base", "Child")

    def test_character_style_then_direct_formatting(self, tmp_path):
        first = load(inheritance_document(), tmp_path).paragraph(1)
        styled = first.runs[1]
        # 字符样式给下划线；直接格式给字号、取消加粗、改颜色；段落样式的斜体仍在
        assert styled.props.underline == "single"
        assert styled.props.size == 36
        assert styled.props.bold is False
        assert styled.props.italic is True
        assert styled.props.color == Color(rgb="00FF00")
        assert styled.char_style_id == "Emph"
        assert styled.char_style_name == "Emph"
        assert styled.prop_sources["underline"] == "char-style:Emph"
        assert styled.prop_sources["size"] == "direct"
        assert styled.prop_sources["bold"] == "direct"
        assert styled.prop_sources["color"] == "direct"
        assert styled.prop_sources["italic"] == "para-style:Child"

    def test_paragraph_style_run_props_apply_regardless_of_character_style(self, tmp_path):
        """段落样式里的字符属性对该段的每个 run 都生效，与有没有字符样式无关；字符样式逐属性盖在上面。"""
        third = load(inheritance_document(), tmp_path).paragraph(1).runs[2]
        assert third.char_style_id == "EmphStrong"
        assert third.props.size == 32  # Child 的字号，字符样式没写字号
        assert third.props.italic is True  # Child 的斜体
        assert third.props.underline == "single"  # 字符样式链的祖先 Emph
        assert third.props.color == Color(rgb="0000FF")  # 字符样式盖掉段落样式的红色
        assert third.props.bold is False  # Base 加粗被字符样式的 <w:b/> 翻转掉（见翻转规则）

    def test_parent_style_and_default_style(self, tmp_path):
        doc = load(inheritance_document(), tmp_path)
        base_para, normal_para = doc.paragraph(2), doc.paragraph(3)
        base_run = base_para.runs[0]
        assert base_run.props.size == 28
        assert base_run.props.bold is True
        assert base_run.props.italic is None  # 哪一层都没写 → None
        assert base_para.props.space_after == 240
        assert base_para.props.alignment == "center"
        assert base_para.style_chain == ("Normal", "Base")

        normal_run = normal_para.runs[0]
        assert normal_run.props.size == 24  # 文档默认值
        assert normal_run.props.bold is None
        assert normal_run.props.color is None
        assert normal_para.props.alignment is None
        assert normal_para.props.space_after == 0
        assert normal_para.props.space_before is None
        assert normal_para.props.style_id == "Normal"
        assert normal_para.style_name == "Normal"
        assert normal_para.style_chain == ("Normal",)
        assert normal_para.props.tab_stops == ()
        assert normal_para.props.tabs_count == 0

    def test_direct_formatting_overrides_per_attribute(self, tmp_path):
        """w:spacing / w:ind 是逐属性继承的：直接格式只改其中一项，其余仍来自样式。"""
        fourth = load(inheritance_document(), tmp_path).paragraph(4)
        assert fourth.props.space_after == 0  # 直接格式
        assert fourth.props.space_before == 120  # 仍是 Base
        assert fourth.props.indent_left == 200  # 直接格式
        assert fourth.props.first_line_indent == 480  # 仍是 Base
        assert fourth.props.alignment == "center"

        fifth = load(inheritance_document(), tmp_path).paragraph(5)
        assert fifth.props.first_line_indent == 0  # 显式清零也是直接格式
        assert fifth.props.hanging_indent is None

    def test_zero_character_indent_value_switches_unit_off(self, tmp_path):
        """w:ind 的「字符」值为 0 = 这一层不用字符单位（Word 的行为）：键在、值为 None，照样盖掉下层的字符值，缩进按缇值走。
        WPS 按厘米设置缩进时写的正是 firstLineChars="0" 配缇值（2026-12-28 用户反馈的 217 段误报）。"""
        builder = package(
            '<w:style w:type="paragraph" w:styleId="Text2"><w:name w:val="Text2"/><w:basedOn w:val="Normal"/>'
            '<w:pPr><w:ind w:firstLineChars="200" w:firstLine="560" w:leftChars="200" w:left="560"/></w:pPr></w:style>'
        )
        builder.document("".join((
            fx.text_p("甲", '<w:pStyle w:val="Text2"/><w:ind w:left="0" w:leftChars="0" w:firstLine="560" w:firstLineChars="0"/>'),
            fx.text_p("乙", '<w:pStyle w:val="Text2"/><w:ind w:firstLineChars="0"/>'),
            fx.SECT_A4,
        )))

        document = load(builder, tmp_path)

        wps_like = document.paragraph(1).props
        assert (wps_like.first_line_chars, wps_like.first_line_indent, wps_like.indent_left_chars, wps_like.indent_left) == (None, 560, None, 0)
        only_switched_off = document.paragraph(2).props
        assert (only_switched_off.first_line_chars, only_switched_off.first_line_indent, only_switched_off.indent_left_chars, only_switched_off.indent_left) == (None, 560, 200, 560)

    def test_tab_stops_merge_by_position(self, tmp_path):
        """制表位按位置合并：直接格式的 clear 清掉样式的同位置制表位。"""
        assert load(inheritance_document(), tmp_path).paragraph(4).props.tab_stops == (
            TabStop(kind="right", pos=8000, leader="dot"),
        )
        assert load(inheritance_document(), tmp_path).paragraph(1).props.tab_stops == (
            TabStop(kind="left", pos=720, leader=None),
        )

    def test_paragraph_mark_format_is_separate(self, tmp_path):
        """段落标记的字符格式（w:pPr/w:rPr）不影响段内 run。"""
        sixth = load(inheritance_document(), tmp_path).paragraph(6)
        assert sixth.mark_props.size == 30
        assert sixth.mark_props.bold is False  # 段落标记上的直接格式
        assert sixth.runs[0].props.bold is True  # run 仍继承 Base 的加粗
        assert sixth.runs[0].props.size == 32

    def test_doc_defaults_and_style_table_exposed(self, tmp_path):
        doc = load(inheritance_document(), tmp_path)
        assert doc.doc_defaults.present is True
        assert doc.doc_defaults.run_props.size == 24
        assert doc.doc_defaults.para_props.line == 240
        assert doc.doc_defaults.para_props.line_rule == "auto"
        assert doc.doc_defaults.para_props.space_after == 0
        assert doc.styles.default_paragraph_id == "Normal"
        assert doc.styles.get("Child").based_on == "Base"
        assert doc.styles.get("Child").style_type == "paragraph"
        assert doc.styles.name_of("Emph") == "Emph"
        assert doc.styles.by_name("Emph Strong").style_id == "EmphStrong"
        assert doc.styles.default_character_id is None
        assert [definition.style_id for definition in doc.styles.chain("EmphStrong")] == ["Emph", "EmphStrong"]
        assert len(doc.styles) == 5
        assert "Base" in doc.styles
        assert doc.styles.get("NoSuch") is None
        assert doc.styles.chain("NoSuch") == ()
        # 没有 w:default="1" 的样式不是默认样式：默认字符样式 / 表格样式都不存在
        assert doc.styles.default_character_id is None
        assert doc.styles.default_table_id is None
        assert doc.styles.get("Emph").is_default is False

    def test_default_style_is_the_marked_one_not_the_first(self, tmp_path):
        """默认段落样式是带 w:default="1" 的那个，不是样式表里排在前面的那个。"""
        styles = (
            '<w:style w:type="paragraph" w:styleId="Alpha"><w:name w:val="Alpha"/>'
            "<w:rPr><w:b/><w:sz w:val=\"36\"/></w:rPr></w:style>"
            '<w:style w:type="paragraph" w:styleId="Normal" w:default="1"><w:name w:val="Normal"/>'
            '<w:rPr><w:sz w:val="24"/></w:rPr></w:style>'
            '<w:style w:type="character" w:styleId="DefaultParagraphFont" w:default="1">'
            '<w:name w:val="Default Paragraph Font"/></w:style>'
            '<w:style w:type="character" w:styleId="OtherChar"><w:name w:val="Other Char"/></w:style>'
            '<w:style w:type="table" w:styleId="TableNormal" w:default="1"><w:name w:val="Normal Table"/>'
            "<w:tblPr/></w:style>"
        )
        builder = package(styles, normal="")
        builder.document(fx.text_p("没写 pStyle") + fx.text_p("写了 Alpha", '<w:pStyle w:val="Alpha"/>') + fx.SECT_A4)
        doc = load(builder, tmp_path, "defaults.docx")
        assert doc.warnings == []
        assert doc.styles.default_paragraph_id == "Normal"
        assert doc.styles.default_character_id == "DefaultParagraphFont"
        assert doc.styles.default_table_id == "TableNormal"
        assert doc.paragraph(1).style_id == "Normal"
        assert doc.paragraph(1).runs[0].props.size == 24
        assert doc.paragraph(1).runs[0].props.bold is None
        assert doc.paragraph(2).style_id == "Alpha"
        assert doc.paragraph(2).runs[0].props.size == 36
        assert doc.paragraph(2).runs[0].props.bold is True

    def test_table_look_partial_attributes(self):
        """w:tblLook 只写了部分选项时，没写的选项是「没启用」，不是「启用」。"""
        from lxml import etree

        look = etree.fromstring('<w:tblLook xmlns:w="%s" w:firstRow="1" w:noVBand="1"/>' % fx.NS_W)
        assert parse_table_look(look) == TableLook(first_row=True, last_row=False, first_col=False, last_col=False,
                                                   no_h_band=False, no_v_band=True)
        mask = etree.fromstring('<w:tblLook xmlns:w="%s" w:val="04A0"/>' % fx.NS_W)
        parsed = parse_table_look(mask)
        assert (parsed.first_row, parsed.first_col, parsed.no_v_band, parsed.last_row, parsed.last_col, parsed.no_h_band) == (
            True, True, True, False, False, False)
        assert parse_table_look(None) == TableLook()

    def test_raw_layers_on_demand(self, tmp_path):
        """没建进 RunProps 的属性可以从原始层里查。"""
        doc = load(inheritance_document(), tmp_path)
        first = doc.paragraph(1)
        layers = first.run_layers(first.runs[1])
        assert [origin for origin, _element in layers] == [
            "docDefaults", "para-style:Normal", "para-style:Base", "para-style:Child", "char-style:Emph", "direct",
        ]
        assert layers[0][1].tag.endswith("}rPr")
        assert layers[-1][1].tag.endswith("}rPr")
        para_layers = doc.paragraph(4).para_layers()
        assert [origin for origin, _element in para_layers] == [
            "docDefaults", "para-style:Normal", "para-style:Base", "para-style:Child", "direct",
        ]
        assert para_layers[-1][1].tag.endswith("}pPr")

    def test_missing_values_stay_none(self, tmp_path):
        """没有任何文档默认值：文件里没写的属性保持 None，不替用户补默认值。"""
        builder = package("", doc_defaults=fx.EMPTY_DOC_DEFAULTS, with_theme=False)
        builder.document(fx.text_p("只有文字") + fx.SECT_A4)
        doc = load(builder, tmp_path)
        assert doc.warnings == []
        run = doc.paragraph(1).runs[0]
        assert run.props == RunProps()
        assert run.props.size is None
        assert run.props.size_pt is None
        assert run.props.fonts == Fonts()
        assert doc.doc_defaults.present is False
        assert doc.doc_defaults.run_props == RunProps()
        assert doc.paragraph(1).props.line is None
        assert doc.paragraph(1).props.line_rule is None
        assert doc.paragraph(1).props.space_after is None


# ---------------------------------------------------------------------------
# 3. 开关属性的翻转规则
# ---------------------------------------------------------------------------

TOGGLE_STYLES = (
    '<w:style w:type="paragraph" w:styleId="TBold"><w:name w:val="TBold"/><w:basedOn w:val="Normal"/>'
    "<w:rPr><w:b/><w:i/><w:strike/><w:vanish/></w:rPr></w:style>"
    '<w:style w:type="paragraph" w:styleId="TOff"><w:name w:val="TOff"/><w:basedOn w:val="TBold"/>'
    '<w:rPr><w:b w:val="0"/><w:i w:val="false"/><w:strike w:val="off"/></w:rPr></w:style>'
    '<w:style w:type="paragraph" w:styleId="TToggle"><w:name w:val="TToggle"/><w:basedOn w:val="TBold"/>'
    '<w:rPr><w:b/><w:vanish w:val="1"/></w:rPr></w:style>'
    '<w:style w:type="paragraph" w:styleId="TTriple"><w:name w:val="TTriple"/><w:basedOn w:val="TToggle"/>'
    "<w:rPr><w:b/></w:rPr></w:style>"
    '<w:style w:type="character" w:styleId="CNoBold"><w:name w:val="CNoBold"/><w:rPr><w:b w:val="0"/></w:rPr></w:style>'
    '<w:style w:type="character" w:styleId="CBold"><w:name w:val="CBold"/><w:rPr><w:b/></w:rPr></w:style>'
)


def toggle_document(doc_defaults: str = fx.DOC_DEFAULTS, normal: str = fx.NORMAL_STYLE) -> fx.PackageBuilder:
    body = "".join(
        (
            fx.text_p("样式 TBold", '<w:pStyle w:val="TBold"/>'),  # 1
            fx.text_p("样式 TOff：写 false 不起作用", '<w:pStyle w:val="TOff"/>'),  # 2
            fx.text_p("样式 TToggle：再次翻转", '<w:pStyle w:val="TToggle"/>'),  # 3
            fx.text_p("样式 TTriple：翻转三次", '<w:pStyle w:val="TTriple"/>'),  # 4
            fx.text_run_p("直接格式开", "<w:b/>", '<w:pStyle w:val="TToggle"/>'),  # 5
            fx.text_run_p("直接格式关", '<w:b w:val="0"/><w:i w:val="false"/>', '<w:pStyle w:val="TBold"/>'),  # 6
            fx.text_run_p("字符样式写 false", '<w:rStyle w:val="CNoBold"/>', '<w:pStyle w:val="TBold"/>'),  # 7
            fx.text_run_p("字符样式写 true", '<w:rStyle w:val="CBold"/>', '<w:pStyle w:val="TBold"/>'),  # 8
            fx.text_run_p("普通段落 + 字符样式", '<w:rStyle w:val="CBold"/>'),  # 9
            fx.SECT_A4,
        )
    )
    builder = package(TOGGLE_STYLES, doc_defaults=doc_defaults, normal=normal)
    builder.document(body)
    return builder


class TestToggleSemantics:
    def test_true_in_style_toggles_false_in_style_is_ignored(self, tmp_path):
        doc = load(toggle_document(), tmp_path)
        assert doc.warnings == []
        bold_on = doc.paragraph(1).runs[0].props
        assert (bold_on.bold, bold_on.italic, bold_on.strike, bold_on.hidden) == (True, True, True, True)

        # 样式 TOff 写了 b=0 / i=false / strike=off：样式层的 false 不起作用，继承到的仍是 true
        off = doc.paragraph(2).runs[0]
        assert (off.props.bold, off.props.italic, off.props.strike, off.props.hidden) == (True, True, True, True)
        assert off.prop_sources["bold"] == "para-style:TBold"

    def test_style_a_bold_style_b_toggled_off(self, tmp_path):
        """任务书点名的组合：样式 A 加粗、样式 B（basedOn A）再写一次加粗 → 取消加粗。"""
        doc = load(toggle_document(), tmp_path)
        toggled = doc.paragraph(3).runs[0]
        assert toggled.props.bold is False  # TBold 开 → TToggle 再写一次 → 关
        assert toggled.props.hidden is False  # vanish 同样是翻转属性
        assert toggled.props.italic is True  # 没被再写，保持
        assert toggled.prop_sources["bold"] == "para-style:TToggle"
        triple = doc.paragraph(4).runs[0]
        assert triple.props.bold is True  # 开 → 关 → 开

    def test_direct_formatting_sets_absolutely(self, tmp_path):
        doc = load(toggle_document(), tmp_path)
        assert doc.paragraph(5).runs[0].props.bold is True  # 样式算出来是关，直接 <w:b/> 绝对设为开
        sixth = doc.paragraph(6).runs[0]
        assert sixth.props.bold is False  # 样式是开，直接 b=0 绝对设为关
        assert sixth.props.italic is False
        assert sixth.prop_sources["bold"] == "direct"

    def test_character_style_cannot_cancel_but_can_toggle(self, tmp_path):
        doc = load(toggle_document(), tmp_path)
        # 字符样式写 false：起不了「取消加粗」的作用
        assert doc.paragraph(7).runs[0].props.bold is True
        assert doc.paragraph(7).runs[0].prop_sources["bold"] == "para-style:TBold"
        # 字符样式写 true：按翻转规则把段落样式的加粗翻掉
        assert doc.paragraph(8).runs[0].props.bold is False
        # 没有段落样式加粗时，字符样式的 true 就是开
        assert doc.paragraph(9).runs[0].props.bold is True

    def test_doc_defaults_is_the_starting_point(self, tmp_path):
        """文档默认值是翻转的起点（绝对值）：默认值开 + 样式开 → 关；直接格式再开 → 开。"""
        defaults = (
            "<w:docDefaults><w:rPrDefault><w:rPr><w:b/><w:i w:val=\"0\"/></w:rPr></w:rPrDefault>"
            "<w:pPrDefault><w:pPr><w:spacing w:after=\"0\"/></w:pPr></w:pPrDefault></w:docDefaults>"
        )
        normal = (
            '<w:style w:type="paragraph" w:default="1" w:styleId="Normal"><w:name w:val="Normal"/>'
            "<w:rPr><w:b/></w:rPr></w:style>"
        )
        builder = package("", doc_defaults=defaults, normal=normal, with_theme=False)
        builder.document(fx.text_p("默认开 + 样式开") + fx.text_run_p("再加直接开", "<w:b/>") + fx.SECT_A4)
        doc = load(builder, tmp_path, "defaults.docx")
        assert doc.doc_defaults.run_props.bold is True
        assert doc.paragraph(1).runs[0].props.bold is False
        assert doc.paragraph(2).runs[0].props.bold is True
        assert doc.paragraph(1).runs[0].props.italic is False  # 文档默认值里的 false 是绝对值

    def test_toggle_key_set(self):
        assert TOGGLE_KEYS == frozenset(
            {"bold", "bold_cs", "italic", "italic_cs", "caps", "small_caps", "strike", "double_strike", "outline",
             "shadow", "emboss", "imprint", "hidden"}
        )

    def test_all_toggle_properties_obey_the_rule(self, tmp_path):
        """翻转规则对全部开关属性成立（这里逐个过一遍 b / bCs / i / iCs / caps / smallCaps / strike / dstrike /
        outline / shadow / emboss / imprint / vanish）。"""
        names = ("b", "bCs", "i", "iCs", "caps", "smallCaps", "strike", "dstrike", "outline", "shadow", "emboss", "imprint", "vanish")
        styles = (
            '<w:style w:type="paragraph" w:styleId="AllOn"><w:name w:val="AllOn"/><w:basedOn w:val="Normal"/>'
            "<w:rPr>" + "".join("<w:%s/>" % name for name in names) + "</w:rPr></w:style>"
            '<w:style w:type="paragraph" w:styleId="AllOff"><w:name w:val="AllOff"/><w:basedOn w:val="AllOn"/>'
            "<w:rPr>" + "".join('<w:%s w:val="1"/>' % name for name in names) + "</w:rPr></w:style>"
        )
        builder = package(styles)
        builder.document(
            fx.text_p("全开", '<w:pStyle w:val="AllOn"/>') + fx.text_p("全翻转", '<w:pStyle w:val="AllOff"/>') + fx.SECT_A4
        )
        doc = load(builder, tmp_path, "all.docx")
        fields = ("bold", "bold_cs", "italic", "italic_cs", "caps", "small_caps", "strike", "double_strike", "outline",
                  "shadow", "emboss", "imprint", "hidden")
        assert [getattr(doc.paragraph(1).runs[0].props, name) for name in fields] == [True] * len(fields)
        assert [getattr(doc.paragraph(2).runs[0].props, name) for name in fields] == [False] * len(fields)


# ---------------------------------------------------------------------------
# 12. 隐藏文字、着重号、荧光笔、字符间距 / 缩放、上下标及其余字符属性
# ---------------------------------------------------------------------------


class TestCharacterProperties:
    def test_individually(self, tmp_path):
        cases = [
            ("<w:vanish/>", "hidden", True),
            ('<w:em w:val="dot"/>', "emphasis", "dot"),
            ('<w:highlight w:val="yellow"/>', "highlight", "yellow"),
            ('<w:spacing w:val="20"/>', "char_spacing", 20),
            ('<w:spacing w:val="-10"/>', "char_spacing", -10),
            ('<w:w w:val="150"/>', "char_scale", 150),
            ('<w:vertAlign w:val="superscript"/>', "vert_align", "superscript"),
            ('<w:vertAlign w:val="subscript"/>', "vert_align", "subscript"),
            ("<w:strike/>", "strike", True),
            ('<w:dstrike w:val="true"/>', "double_strike", True),
            ('<w:position w:val="6"/>', "position", 6),
            ('<w:sz w:val="21"/>', "size", 21),
            ('<w:szCs w:val="22"/>', "size_cs", 22),
            ('<w:u w:val="double"/>', "underline", "double"),
            ('<w:u w:val="none"/>', "underline", "none"),
            ("<w:caps/>", "caps", True),
            ("<w:smallCaps/>", "small_caps", True),
            ("<w:outline/>", "outline", True),
            ("<w:shadow/>", "shadow", True),
            ("<w:emboss/>", "emboss", True),
            ("<w:imprint/>", "imprint", True),
            ("<w:webHidden/>", "web_hidden", True),
            ("<w:rtl/>", "rtl", True),
            ("<w:cs/>", "complex_script", True),
            ('<w:kern w:val="14"/>', "kern", 14),
            ('<w:bCs/>', "bold_cs", True),
            ('<w:iCs w:val="0"/>', "italic_cs", False),
            ('<w:em w:val="none"/>', "emphasis", "none"),
            ('<w:highlight w:val="none"/>', "highlight", "none"),
        ]
        paragraphs = [fx.text_run_p("字", markup) for markup, _field, _value in cases]
        builder = package("")
        builder.document("".join(paragraphs) + fx.SECT_A4)
        doc = load(builder, tmp_path)
        assert doc.warnings == []
        for number, (markup, field, value) in enumerate(cases, start=1):
            props = doc.paragraph(number).runs[0].props
            assert getattr(props, field) == value, (markup, field)
            assert props.size == (21 if field == "size" else 24)  # 其余属性不受影响

    def test_combined_and_conversions(self, tmp_path):
        props_markup = (
            "<w:vanish/><w:em w:val=\"circle\"/><w:highlight w:val=\"green\"/>"
            '<w:spacing w:val="20"/><w:w w:val="150"/><w:vertAlign w:val="superscript"/>'
            '<w:u w:val="single" w:color="FF0000"/><w:sz w:val="21"/>'
            '<w:shd w:val="clear" w:color="auto" w:fill="D9D9D9"/>'
            '<w:bdr w:val="single" w:sz="4" w:space="1" w:color="FF0000"/>'
        )
        builder = package("")
        builder.document(fx.text_run_p("隐藏的小字上标", props_markup) + fx.SECT_A4)
        props = load(builder, tmp_path).paragraph(1).runs[0].props
        assert props.hidden is True
        assert props.emphasis == "circle"
        assert props.highlight == "green"
        assert props.char_spacing == 20 and props.char_spacing_pt == 1.0
        assert props.char_scale == 150
        assert props.vert_align == "superscript"
        assert props.underline == "single"
        assert props.underline_color == Color(rgb="FF0000")
        assert props.size == 21 and props.size_pt == 10.5
        assert props.shading.fill == "D9D9D9" and props.shading.is_visible
        assert props.borders.has_visible
        assert props.borders.top.val == "single"
        assert props.borders.top.size == 4 and props.borders.top.width_pt == 0.5
        assert props.borders.top.color == "FF0000"
        assert props.borders.top.space == 1
        assert props.borders.left == props.borders.top == props.borders.bottom == props.borders.right

    def test_run_shading_without_fill_is_not_visible(self, tmp_path):
        builder = package("")
        builder.document(fx.text_run_p("字", '<w:shd w:val="clear" w:color="auto"/>') + fx.SECT_A4)
        shading = load(builder, tmp_path).paragraph(1).runs[0].props.shading
        assert shading.val == "clear" and shading.fill is None and not shading.is_visible

    def test_font_slot_by_character(self):
        fonts = Fonts(ascii="Arial", hAnsi="Arial", eastAsia="宋体", cs="Times New Roman")
        assert fonts.for_char("A") == "Arial"
        assert fonts.for_char("中") == "宋体"
        assert fonts.for_char("é") == "Arial"  # 拉丁扩展用 hAnsi
        assert fonts.for_char("أ") == "Times New Roman"  # 复杂文字用 cs
        assert fonts.for_char("\t") == "Arial"  # 控制字符按 ascii
        assert fonts.for_char("·") == "Arial"  # 两可字符默认按西文
        assert fonts.for_char("") is None
        east = Fonts(ascii="Arial", hAnsi="Arial", eastAsia="宋体", hint="eastAsia")
        assert east.for_char("·") == "宋体"  # w:hint="eastAsia" 时两可字符用东亚字体
        assert east.for_char("A") == "Arial"
        assert Fonts().for_char("中") is None


# ---------------------------------------------------------------------------
# 单位换算
# ---------------------------------------------------------------------------


class TestUnits:
    def test_conversions(self):
        assert twips_to_pt(240) == 12.0
        assert twips_to_pt(20) == 1.0
        assert twips_to_cm(1440) == pytest.approx(2.54)
        assert twips_to_cm(567) == pytest.approx(1.0, abs=0.001)
        assert twips_to_cm(11906) == pytest.approx(21.0, abs=0.01)
        assert half_points_to_pt(24) == 12.0
        assert half_points_to_pt(21) == 10.5
        assert eighth_points_to_pt(8) == 1.0
        assert eighth_points_to_pt(4) == 0.5
        assert emu_to_cm(360000) == 1.0
        assert emu_to_cm(914400) == pytest.approx(2.54)
        assert emu_to_pt(12700) == 1.0
        assert emu_to_twips(914400) == 1440
        assert emu_to_twips(12700) == 20
        assert pt_to_twips(10.5) == 210
        assert pt_to_twips(2.54) == 51
        assert points_to_emu(1) == 12700
        assert line_multiple(240) == 1.0
        assert line_multiple(360) == 1.5

    def test_none_pass_through(self):
        for function in (twips_to_pt, twips_to_cm, half_points_to_pt, eighth_points_to_pt, emu_to_cm, emu_to_pt,
                         emu_to_twips, line_multiple, pt_to_twips, points_to_emu):
            assert function(None) is None
