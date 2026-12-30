"""文档模型解析文字填充 w14:textFill（Word 2010 起 / WPS 的「文本填充」）的单元断言（任务 38）。

口径：实色填充（w14:solidFill）算出颜色，文字颜色按「填充优先于 w:color」；渐变 / 图案 / 无填充算不出颜色，
记进 warnings、文字颜色退回 w:color。纯内存拼 XML，不连库、不联网。
"""

from __future__ import annotations

from pathlib import Path

import pytest
from lxml import etree

from backend.services.blind_check_docx import load_docx
from backend.services.blind_check_docx.model import Color
from backend.services.blind_check_docx.styles import TextFill, parse_rpr
from backend.services.blind_check_docx.xmlutil import NS_W14
from backend.tests import blind_check_docx_fixtures as fx

pytestmark = pytest.mark.unit

LONG = "本项目位于西安市高新区，招标范围为信息化系统建设，包括需求调研、软件开发、系统集成与运行维护，工期十二个月。"


def load(tmp_path: Path, body: str, styles: str = ""):
    builder = fx.PackageBuilder()
    builder.styles(styles).theme().document(body + fx.SECT_A4)
    return load_docx(builder.save(tmp_path / "doc.docx"))


def fill(inner: str) -> str:
    return "<w14:textFill>%s</w14:textFill>" % inner


def solid(inner: str) -> str:
    return fill("<w14:solidFill>%s</w14:solidFill>" % inner)


class TestSolidTextFill:
    def test_solid_fill_overrides_w_color(self, tmp_path):
        """w:color 写的是黑、实色填充是红：文字颜色按填充色算；填充色单独记在 text_fill 里；不产生 warnings。"""
        props = '<w:color w:val="000000"/>' + solid('<w14:srgbClr w14:val="FF0000"/>')
        document = load(tmp_path, fx.text_run_p(LONG, props))
        run = document.paragraphs[0].runs[0]
        assert run.props.color is not None and run.props.color.rgb == "FF0000" and run.props.color.auto is False
        assert run.props.text_fill == run.props.color
        assert document.warnings == []

    def test_scheme_colour_resolves_through_the_theme(self, tmp_path):
        """WPS 的常见写法：w:color 黑 + 填充主题文字色 tx1（= 主题 dk1，黑）→ 黑色；主题 accent1（4472C4）也算得出。"""
        body = (fx.text_run_p(LONG, '<w:color w:val="000000" w:themeColor="text1"/>' + solid('<w14:schemeClr w14:val="tx1"/>'))
                + fx.text_run_p(LONG, solid('<w14:schemeClr w14:val="accent1"/>')))
        document = load(tmp_path, body)
        first, second = (document.paragraphs[n].runs[0].props for n in (0, 1))
        assert first.color.rgb == "000000" and second.color.rgb == "4472C4"
        assert document.warnings == []

    def test_luminance_modifiers_are_applied_in_order(self, tmp_path):
        """明暗修饰按文件里的顺序逐通道算：lumMod 50% 把 4472C4 压暗成一半；lumMod 60% + lumOff 40% 是向白靠（Word 的淡色写法）。"""
        dark = solid('<w14:schemeClr w14:val="accent1"><w14:lumMod w14:val="50000"/></w14:schemeClr>')
        light = solid('<w14:schemeClr w14:val="accent1"><w14:lumMod w14:val="60000"/><w14:lumOff w14:val="40000"/></w14:schemeClr>')
        document = load(tmp_path, fx.text_run_p(LONG, dark) + fx.text_run_p(LONG, light))
        dark_rgb = document.paragraphs[0].runs[0].props.color.rgb
        light_rgb = document.paragraphs[1].runs[0].props.color.rgb
        assert dark_rgb == "223962"  # 44→22, 72→39, C4→62
        assert light_rgb == "8FAADC"  # 68×0.6+255×0.4≈143, 114×0.6+102≈170, 196×0.6+102≈220
        assert document.warnings == []

    def test_sys_clr_uses_the_last_colour(self, tmp_path):
        document = load(tmp_path, fx.text_run_p(LONG, solid('<w14:sysClr w14:val="windowText" w14:lastClr="123456"/>')))
        assert document.paragraphs[0].runs[0].props.color.rgb == "123456"

    def test_fill_from_the_paragraph_style_wins_over_a_direct_w_color(self, tmp_path):
        """段落样式里写了填充红、段落里的 run 直接设 w:color 黑：填充盖过 w:color，文字是红色。"""
        styles = ('<w:style w:type="paragraph" w:styleId="FillRed" xmlns:w14="%s"><w:name w:val="填充红"/>'
                  '<w:basedOn w:val="Normal"/><w:rPr>%s</w:rPr></w:style>' % (
                      NS_W14, solid('<w14:srgbClr w14:val="FF0000"/>')))
        document = load(tmp_path, fx.text_run_p(LONG, '<w:color w:val="000000"/>', '<w:pStyle w:val="FillRed"/>'), styles)
        assert document.paragraphs[0].runs[0].props.color.rgb == "FF0000"

    def test_without_a_fill_the_colour_is_w_color(self, tmp_path):
        document = load(tmp_path, fx.text_run_p(LONG, '<w:color w:val="00B050"/>'))
        props = document.paragraphs[0].runs[0].props
        assert props.color.rgb == "00B050" and props.text_fill is None


class TestFillsTheModelCannotRead:
    def test_gradient_fill_is_reported_and_the_colour_falls_back(self, tmp_path):
        """渐变填充算不出颜色：warning 写明元素，文字颜色退回 w:color（这里 w:color 是黑）。"""
        gradient = fill('<w14:gradFill><w14:gsLst><w14:gs w14:pos="0"><w14:srgbClr w14:val="FF0000"/></w14:gs>'
                        '<w14:gs w14:pos="100000"><w14:srgbClr w14:val="0000FF"/></w14:gs></w14:gsLst>'
                        '<w14:lin w14:ang="0"/></w14:gradFill>')
        document = load(tmp_path, fx.text_run_p(LONG, '<w:color w:val="000000"/>' + gradient))
        assert document.paragraphs[0].runs[0].props.color.rgb == "000000"
        assert document.paragraphs[0].runs[0].props.text_fill is None
        assert document.warnings == ["未识别或不支持的元素 w14:gradFill（1 处）已跳过"]

    def test_no_fill_and_unsupported_modifiers_are_reported(self, tmp_path):
        """无填充；色相修饰算不出颜色；主题色引用不认识：都记成「不认识」，不改文字颜色。"""
        hue = solid('<w14:schemeClr w14:val="accent1"><w14:hue w14:val="30000"/></w14:schemeClr>')
        body = (fx.text_run_p(LONG, '<w:color w:val="000000"/>' + fill("<w14:noFill/>"))
                + fx.text_run_p(LONG, '<w:color w:val="000000"/>' + hue)
                + fx.text_run_p(LONG, '<w:color w:val="000000"/>' + solid('<w14:schemeClr w14:val="notAColour"/>')))
        document = load(tmp_path, body)
        assert [document.paragraphs[n].runs[0].props.color.rgb for n in range(3)] == ["000000"] * 3
        assert document.warnings == [
            "未识别或不支持的元素 w14:schemeClr（2 处）已跳过", "未识别或不支持的元素 w14:noFill（1 处）已跳过"]

    def test_parse_rpr_reports_the_counts(self):
        """解析器层面：实色填充不计数；算不出来的按元素计数。"""
        unknown: dict[str, int] = {}
        rpr = etree.fromstring('<w:rPr %s xmlns:w14="%s">%s</w:rPr>' % (
            fx.W_DECLS, NS_W14, '<w:color w:val="000000"/>' + solid('<w14:srgbClr w14:val="FF0000"/>')
            + fill("<w14:noFill/>") + fill("<w14:patFill><w14:foreClr/></w14:patFill>")))
        result = parse_rpr(rpr, unknown)
        assert isinstance(result["text_fill"], TextFill) and result["color"].rgb == "000000"
        assert unknown == {"{%s}noFill" % NS_W14: 1, "{%s}patFill" % NS_W14: 1}

    def test_fill_colour_without_theme_part_is_none(self):
        """主题色算不出（没有主题部件）时填充色为 None。"""
        assert TextFill(base=Color(theme_color="dk1")).resolve(None) is None
