"""主题（word/theme/theme1.xml）的单元测试。

覆盖：主题字体按文种解析成实际字体名（含 a:ea 留空时按 themeFontLang 取 Hans 槽位）、直接字体盖过主题字体、
同一元素里字体名与主题字体并存、主题没给东亚字体时的回退与 warning、没有主题部件、主题颜色与明暗
（themeShade / themeTint）、以及往 python-docx 生成的文档里**注入主题部件**后的解析。
"""

from __future__ import annotations

import zipfile
from pathlib import Path
from typing import Union

import pytest

from backend.services.blind_check_docx import Color, Fonts, Theme, ThemeFonts, load_docx
from backend.services.blind_check_docx.parts import parse_theme
from backend.services.blind_check_docx.styles import (
    apply_shade_tint,
    east_asian_script,
    resolve_theme_color,
    theme_font_name,
)
from backend.services.blind_check_docx.xmlutil import parse_xml
from backend.tests import blind_check_docx_fixtures as fx

pytestmark = pytest.mark.unit


def load(builder: fx.PackageBuilder, tmp_path: Path, name: str = "doc.docx"):
    return load_docx(builder.save(tmp_path / name))


def zipfile_zip(path: Union[str, Path]) -> zipfile.ZipFile:
    """打开 zip 的小别名（测试里只读一两个部件）。"""
    return zipfile.ZipFile(path)


#: 标题样式用 major 主题字体；Kai 样式直接写东亚字体（盖过文档默认值里的主题字体）
THEME_STYLES = (
    '<w:style w:type="paragraph" w:styleId="Head"><w:name w:val="Head"/><w:basedOn w:val="Normal"/>'
    "<w:rPr><w:rFonts w:asciiTheme=\"majorHAnsi\" w:eastAsiaTheme=\"majorEastAsia\" w:hAnsiTheme=\"majorHAnsi\" "
    'w:cstheme="majorBidi"/></w:rPr></w:style>'
    '<w:style w:type="paragraph" w:styleId="Kai"><w:name w:val="Kai"/><w:basedOn w:val="Normal"/>'
    '<w:rPr><w:rFonts w:eastAsia="楷体"/></w:rPr></w:style>'
)

#: 文档默认值里东亚语言是 zh-TW（没有 themeFontLang 时按它选文种）
DOC_DEFAULTS_ZH_TW = fx.DOC_DEFAULTS.replace('w:eastAsia="zh-CN"', 'w:eastAsia="zh-TW"')
DOC_DEFAULTS_NO_LANG = fx.DOC_DEFAULTS.replace('<w:lang w:val="en-US" w:eastAsia="zh-CN" w:bidi="ar-SA"/>', "")

THEME_HANS_HANT = (
    '<a:fontScheme name="简繁">'
    '<a:majorFont><a:latin typeface="Calibri Light"/><a:ea typeface=""/><a:cs typeface=""/>'
    '<a:font script="Hans" typeface="黑体"/><a:font script="Hant" typeface="微軟正黑體"/></a:majorFont>'
    '<a:minorFont><a:latin typeface="Calibri"/><a:ea typeface=""/><a:cs typeface=""/>'
    '<a:font script="Hans" typeface="宋体"/><a:font script="Hant" typeface="微軟正黑體"/><a:font script="Jpan" typeface="ＭＳ 明朝"/></a:minorFont>'
    "</a:fontScheme>"
)

#: settings 的内部内容（PackageBuilder.settings 会包上 w:settings 根元素）
SETTINGS_NO_LANG = '<w:zoom w:percent="100"/>'
SETTINGS_JA = '<w:themeFontLang w:val="en-US" w:eastAsia="ja-JP"/>'


def font_body() -> str:
    """四段：Head、Normal + 三种直接写法的 run、Kai、Normal + 主题字体的直接写法。"""
    return "".join(
        (
            fx.text_p("标题", '<w:pStyle w:val="Head"/>'),  # 1
            fx.p(
                [
                    fx.r("甲"),
                    fx.r("乙", '<w:rFonts w:eastAsia="楷体"/>'),
                    fx.r("丙", '<w:rFonts w:ascii="Arial" w:asciiTheme="minorHAnsi"/>'),
                    fx.r("丁", '<w:rFonts w:hint="eastAsia"/>'),
                ]
            ),  # 2
            fx.text_p("戊", '<w:pStyle w:val="Kai"/>'),  # 3
            fx.text_run_p("己", '<w:rFonts w:asciiTheme="majorHAnsi"/>', '<w:pStyle w:val="Kai"/>'),  # 4
            fx.text_run_p("庚", '<w:rFonts w:eastAsiaTheme="majorEastAsia"/>'),  # 5
            fx.SECT_A4,
        )
    )


class TestThemeFonts:
    def test_theme_fonts_resolve_by_script(self, tmp_path):
        """主题字体 → 实际字体名；a:ea 留空时东亚字体按 themeFontLang（zh-CN → Hans）从文种槽位取。"""
        builder = fx.PackageBuilder()
        builder.theme().settings().styles(THEME_STYLES).document(font_body())
        doc = load(builder, tmp_path)
        assert doc.warnings == []
        assert doc.theme.part == "word/theme/theme1.xml"
        assert doc.theme.name == "样本主题"
        assert doc.theme.minor.scripts["Hans"] == "宋体"
        assert doc.theme.colors["accent1"] == "4472C4"
        assert doc.theme.colors["dk1"] == "000000"  # a:sysClr 的 lastClr
        assert doc.theme.colors["lt1"] == "FFFFFF"
        assert doc.theme.colors["hlink"] == "0563C1"

        heading = doc.paragraph(1).runs[0].props
        assert heading.fonts == Fonts(ascii="Calibri Light", hAnsi="Calibri Light", eastAsia="黑体", cs="Calibri Light")
        assert heading.font_for("A") == "Calibri Light"
        assert heading.font_for("中") == "黑体"
        body = doc.paragraph(2)
        assert body.runs[0].props.fonts == Fonts(ascii="Calibri", hAnsi="Calibri", eastAsia="宋体", cs="Calibri")
        assert body.runs[0].prop_sources["font_ascii"] == "docDefaults"
        assert body.runs[0].prop_sources["font_eastAsia"] == "docDefaults"

    def test_direct_font_wins_over_theme(self, tmp_path):
        builder = fx.PackageBuilder()
        builder.theme().settings().styles(THEME_STYLES).document(font_body())
        doc = load(builder, tmp_path)
        body = doc.paragraph(2)
        # 直接写东亚字体：只盖这一个槽位，西文仍是主题字体
        assert body.runs[1].props.fonts == Fonts(ascii="Calibri", hAnsi="Calibri", eastAsia="楷体", cs="Calibri")
        assert body.runs[1].prop_sources["font_eastAsia"] == "direct"
        # 同一个 w:rFonts 里字体名和主题字体并存：按字体名
        assert body.runs[2].props.fonts.ascii == "Arial"
        assert body.runs[2].props.fonts.eastAsia == "宋体"
        # w:hint 原样保留，不改字体
        assert body.runs[3].props.fonts.hint == "eastAsia"
        assert body.runs[3].props.fonts.eastAsia == "宋体"
        assert body.runs[3].props.font_for("·") == "宋体"
        assert body.runs[0].props.font_for("·") == "Calibri"  # 没有 hint：两可字符按西文
        # 样式里的直接字体盖过文档默认值里的主题字体；再上层只写主题字体时东亚槽位仍是楷体（逐槽位继承）
        assert doc.paragraph(3).runs[0].props.fonts.eastAsia == "楷体"
        assert doc.paragraph(3).runs[0].props.fonts.ascii == "Calibri"
        mixed = doc.paragraph(4).runs[0].props.fonts
        assert mixed.ascii == "Calibri Light" and mixed.eastAsia == "楷体"
        # run 上直接写主题字体
        assert doc.paragraph(5).runs[0].props.fonts.eastAsia == "黑体"
        assert doc.paragraph(5).runs[0].props.fonts.ascii == "Calibri"

    def test_missing_script_falls_back_to_latin_with_warning(self, tmp_path):
        """主题没有任何文种字体（只有西文）：东亚字体退到西文字体，并给出 warning。"""
        builder = fx.PackageBuilder()
        builder.theme(fx.THEME_LATIN_ONLY).settings().styles(THEME_STYLES).document(font_body())
        doc = load(builder, tmp_path)
        assert doc.paragraph(2).runs[0].props.fonts.eastAsia == "Times New Roman"
        assert doc.paragraph(1).runs[0].props.fonts.eastAsia == "Arial"
        east_asia_warnings = [message for message in doc.warnings if "东亚字体" in message]
        assert len(east_asia_warnings) == 2  # 正文、标题各一条
        assert len(doc.warnings) == 2
        assert any(
            message == "主题字体 minorEastAsia 没有解析出实际字体名：主题没给正文东亚字体（文种 Hans），已退到西文字体「Times New Roman」"
            for message in east_asia_warnings
        )
        assert any(
            message == "主题字体 majorEastAsia 没有解析出实际字体名：主题没给标题东亚字体（文种 Hans），已退到西文字体「Arial」"
            for message in east_asia_warnings
        )

    def test_theme_ea_font_is_preferred_over_script(self, tmp_path):
        builder = fx.PackageBuilder()
        builder.theme(fx.THEME_EA_FONT).settings().styles(THEME_STYLES).document(font_body())
        doc = load(builder, tmp_path)
        assert doc.warnings == []
        assert doc.paragraph(2).runs[0].props.fonts.eastAsia == "楷体"
        assert doc.paragraph(1).runs[0].props.fonts.eastAsia == "黑体"

    def test_no_theme_part(self, tmp_path):
        """没有主题部件：引用主题字体的槽位为 None，只提示一次。"""
        builder = fx.PackageBuilder()
        builder.settings().styles(THEME_STYLES).document(font_body())
        doc = load(builder, tmp_path)
        assert doc.theme is None
        assert doc.warnings == ["主题字体 minorHAnsi 没有解析出实际字体名：文档没有主题部件"]
        assert doc.paragraph(2).runs[0].props.fonts == Fonts()
        assert doc.paragraph(1).runs[0].props.fonts == Fonts()
        assert doc.paragraph(2).runs[1].props.fonts.eastAsia == "楷体"  # 直接字体不依赖主题

    def test_script_comes_from_themeFontLang_then_doc_defaults(self, tmp_path):
        """东亚文种的决定顺序：settings 的 themeFontLang → 默认段落样式的 w:lang → 文档默认值的 w:lang。"""
        body = fx.text_p("甲") + fx.SECT_A4
        normal_no_lang = '<w:style w:type="paragraph" w:default="1" w:styleId="Normal"><w:name w:val="Normal"/></w:style>'

        # 没有 themeFontLang、默认段落样式也没写语言：按文档默认值里的东亚语言 zh-TW → Hant
        builder = fx.PackageBuilder()
        builder.theme(THEME_HANS_HANT).settings(SETTINGS_NO_LANG).styles(
            "", doc_defaults=DOC_DEFAULTS_ZH_TW, normal=normal_no_lang).document(body)
        doc = load(builder, tmp_path, "zh-tw.docx")
        assert doc.warnings == []
        assert doc.settings.theme_font_lang is None
        assert doc.paragraph(1).runs[0].props.fonts.eastAsia == "微軟正黑體"

        # 默认段落样式写了 w:lang：优先于文档默认值
        builder = fx.PackageBuilder()
        builder.theme(THEME_HANS_HANT).settings(SETTINGS_NO_LANG).styles("", doc_defaults=DOC_DEFAULTS_ZH_TW).document(body)
        doc = load(builder, tmp_path, "style-lang.docx")
        assert doc.paragraph(1).runs[0].props.fonts.eastAsia == "宋体"  # Normal 的 w:lang 是 zh-CN

        # settings 里的 themeFontLang 优先于两者
        builder = fx.PackageBuilder()
        builder.theme(THEME_HANS_HANT).settings(SETTINGS_JA).styles("", doc_defaults=DOC_DEFAULTS_ZH_TW).document(body)
        doc = load(builder, tmp_path, "ja.docx")
        assert doc.settings.theme_font_lang.east_asia == "ja-JP"
        assert doc.paragraph(1).runs[0].props.fonts.eastAsia == "ＭＳ 明朝"

        # 哪里都没写语言：取不到文种，退到西文字体并提示一次
        builder = fx.PackageBuilder()
        builder.theme().settings(SETTINGS_NO_LANG).styles(
            "", doc_defaults=DOC_DEFAULTS_NO_LANG, normal=normal_no_lang).document(body)
        doc = load(builder, tmp_path, "no-lang.docx")
        assert doc.paragraph(1).runs[0].props.fonts.eastAsia == "Calibri"
        assert len([message for message in doc.warnings if "东亚字体" in message]) == 1
        assert "未知" in doc.warnings[0]

    def test_east_asian_script_mapping(self):
        assert east_asian_script("zh-CN") == "Hans"
        assert east_asian_script("zh_TW") == "Hant"
        assert east_asian_script("zh-HK") == "Hant"
        assert east_asian_script("ZH") == "Hans"
        assert east_asian_script("ja") == "Jpan"
        assert east_asian_script("ko-KR") == "Hang"
        assert east_asian_script("en-US") is None
        assert east_asian_script(None) is None

    def test_theme_font_name_rules(self):
        assert theme_font_name(None, "minorHAnsi", "Hans") == (None, "文档没有主题部件")
        theme = Theme(
            part="word/theme/theme1.xml",
            major=ThemeFonts(latin="Calibri Light"),
            minor=ThemeFonts(latin="Calibri", ea=None, cs=None, scripts={"Hans": "宋体"}),
        )
        assert theme_font_name(theme, "minorEastAsia", "Hans") == ("宋体", None)
        assert theme_font_name(theme, "minorEastAsia", "Jpan") == ("Calibri", "主题没给正文东亚字体（文种 Jpan），已退到西文字体「Calibri」")
        assert theme_font_name(theme, "minorBidi", "Hans") == ("Calibri", None)  # a:cs 留空 → 西文，不算失败
        assert theme_font_name(theme, "majorAscii", "Hans") == ("Calibri Light", None)
        assert theme_font_name(theme, "majorEastAsia", "Hans") == (
            "Calibri Light", "主题没给标题东亚字体（文种 Hans），已退到西文字体「Calibri Light」")
        assert theme_font_name(theme, "bogus", "Hans") == (None, "主题里没有「bogus」这组字体")
        empty = Theme(part="x", major=ThemeFonts())
        assert theme_font_name(empty, "majorEastAsia", "Hans") == (None, "主题的东亚字体没有按文种 Hans 给出")
        assert theme_font_name(Theme(part="x"), "minorHAnsi", "Hans") == (None, "主题里没有「minorHAnsi」这组字体")


class TestThemeColors:
    COLOR_RUNS = (
        ('<w:color w:val="FF0000" w:themeColor="accent1"/>', Color(rgb="FF0000")),  # 具体颜色优先
        ('<w:color w:themeColor="accent1"/>', Color(rgb="4472C4")),
        ('<w:color w:themeColor="accent1" w:themeShade="80"/>', Color(rgb="223962")),
        ('<w:color w:themeColor="accent1" w:themeTint="80"/>', Color(rgb="A2B9E2")),
        ('<w:color w:val="auto"/>', Color(auto=True)),
        ('<w:color w:val="AUTO"/>', Color(auto=True)),
        ('<w:color w:themeColor="text1"/>', Color(rgb="000000")),
        ('<w:color w:themeColor="background1"/>', Color(rgb="FFFFFF")),
        ('<w:color w:themeColor="hyperlink"/>', Color(rgb="0563C1")),
        ('<w:color w:val="00ff00"/>', Color(rgb="00FF00")),  # 统一成大写
        ('<w:color w:val="not-a-color"/>', None),  # 非法且没有主题色引用 = 当作没写
    )

    def test_color_resolution(self, tmp_path):
        body = "".join(fx.text_run_p("字", markup) for markup, _expected in self.COLOR_RUNS) + fx.SECT_A4
        builder = fx.PackageBuilder()
        builder.theme().styles("").document(body)
        doc = load(builder, tmp_path)
        assert doc.warnings == []
        for number, (markup, expected) in enumerate(self.COLOR_RUNS, start=1):
            assert doc.paragraph(number).runs[0].props.color == expected, markup
            if expected is not None and expected.rgb is not None:
                assert expected.theme_color is None  # 算出具体颜色后不再留主题色引用

    def test_color_without_theme_part_keeps_reference(self, tmp_path):
        builder = fx.PackageBuilder()
        builder.styles("").document(fx.text_run_p("字", '<w:color w:themeColor="accent1"/>') + fx.SECT_A4)
        color = load(builder, tmp_path).paragraph(1).runs[0].props.color
        assert color == Color(rgb=None, theme_color="accent1")

    def test_shading_and_borders_with_theme_colors(self, tmp_path):
        body = "".join(
            (
                fx.text_run_p("甲", '<w:shd w:val="clear" w:color="auto" w:themeFill="accent1"/>'),  # 1
                fx.text_run_p("乙", '<w:shd w:val="clear" w:color="auto" w:fill="FFFF00" w:themeFill="accent1"/>'),  # 2
                fx.text_run_p(
                    "丙", '<w:u w:val="single" w:themeColor="hyperlink"/>'
                ),  # 3
                fx.text_p(
                    "丁",
                    '<w:pBdr><w:top w:val="single" w:sz="8" w:space="1" w:themeColor="accent1"/>'
                    '<w:bottom w:val="single" w:sz="8" w:space="1" w:color="000000" w:themeColor="accent1"/></w:pBdr>',
                ),  # 4
                fx.SECT_A4,
            )
        )
        builder = fx.PackageBuilder()
        builder.theme().styles("").document(body)
        doc = load(builder, tmp_path)
        first = doc.paragraph(1).runs[0].props.shading
        assert first.fill == "4472C4" and first.theme_fill is None and first.is_visible
        second = doc.paragraph(2).runs[0].props.shading
        assert second.fill == "FFFF00"  # 具体填充色优先
        assert doc.paragraph(3).runs[0].props.underline_color == Color(rgb="0563C1")
        borders = doc.paragraph(4).props.borders
        assert borders.top.color == "4472C4" and borders.top.theme_color is None
        assert borders.top.width_pt == 1.0 and borders.top.space == 1
        assert borders.bottom.color == "000000"
        assert borders.has_visible

    def test_shade_tint_math(self):
        assert apply_shade_tint("FFFFFF", "7F", None) == "7F7F7F"
        assert apply_shade_tint("000000", None, "FF") == "FFFFFF"
        assert apply_shade_tint("4472C4", None, None) == "4472C4"
        assert apply_shade_tint("4472C4", "80", "80") == "919CB1"
        assert apply_shade_tint("4472C4", "not-hex", None) == "4472C4"

    def test_resolve_theme_color(self, tmp_path):
        builder = fx.PackageBuilder()
        builder.theme().styles("").document(fx.text_p("甲") + fx.SECT_A4)
        theme = load(builder, tmp_path).theme
        assert resolve_theme_color(theme, "accent1") == "4472C4"
        assert resolve_theme_color(theme, "ACCENT2") == "ED7D31"
        assert resolve_theme_color(theme, "dark1") == "000000"
        assert resolve_theme_color(theme, "light2") == "E7E6E6"
        assert resolve_theme_color(theme, "accent1", "80", None) == "223962"
        assert resolve_theme_color(theme, "accent1", None, "80") == "A2B9E2"
        assert resolve_theme_color(theme, "noSuchColor") is None
        assert resolve_theme_color(None, "accent1") is None
        assert resolve_theme_color(Theme(part="x"), "accent1") is None

    def test_unsupported_theme_color_is_reported(self):
        scheme = (
            '<a:theme xmlns:a="%s"><a:themeElements><a:clrScheme name="x">'
            '<a:accent1><a:prstClr val="red"/></a:accent1>'
            '<a:dk1><a:sysClr val="windowText"/></a:dk1>'
            '<a:lt2><a:scrgbClr r="0.5" g="0" b="1"/></a:lt2>'
            "</a:clrScheme></a:themeElements></a:theme>" % fx.NS_A
        )
        warnings: list[str] = []
        theme = parse_theme(parse_xml(scheme.encode("utf-8"), part="word/theme/theme1.xml"), "word/theme/theme1.xml", warnings.append)
        assert theme.colors == {"dk1": "000000", "lt2": "8000FF"}
        assert warnings == ["主题部件 word/theme/theme1.xml 的 accent1 用了暂不支持的取色方式（prstClr），该主题色按缺失处理"]
        assert parse_theme(None, None) == Theme(part=None)


class TestInjectedThemeIntoPythonDocxDocument:
    def test_replace_theme_part_of_a_python_docx_document(self, tmp_path):
        """python-docx 生成的文档，把包里的 word/theme/theme1.xml 换成自己的主题：字体按注入的主题解析。"""
        from docx import Document

        document = Document()
        document.add_paragraph("正文一段")
        document.add_heading("一级标题", level=1)
        source = tmp_path / "source.docx"
        document.save(source)
        target = fx.rewrite_zip(source, tmp_path / "injected.docx", replace={"word/theme/theme1.xml": fx.theme_xml()})
        doc = load_docx(target)

        assert doc.warnings == []
        assert doc.theme.part == "word/theme/theme1.xml"
        assert [paragraph.text for paragraph in doc.paragraphs] == ["正文一段", "一级标题"]
        # python-docx 默认模板的 themeFontLang 是 ja-JP：东亚字体取注入主题里的 Jpan 槽位
        assert doc.settings.theme_font_lang.east_asia == "ja-JP"
        body_run = doc.paragraph(1).runs[0]
        assert doc.paragraph(1).style_name == "Normal"
        assert body_run.props.fonts == Fonts(ascii="Calibri", hAnsi="Calibri", eastAsia="ＭＳ 明朝", cs="Calibri")
        heading_run = doc.paragraph(2).runs[0]
        assert doc.paragraph(2).style_name.lower() == "heading 1"
        assert heading_run.props.fonts.ascii == "Calibri Light"
        assert heading_run.props.fonts.eastAsia == "ＭＳ ゴシック"
        # 换回 zh-CN 就是简体槽位
        source_settings = "word/settings.xml"
        with zipfile_zip(target) as archive:
            settings_text = archive.read(source_settings).decode("utf-8")
        assert 'w:eastAsia="ja-JP"' in settings_text
        retargeted = fx.replace_in_zip(
            target, tmp_path / "zh-cn.docx", source_settings, old='w:eastAsia="ja-JP"', new='w:eastAsia="zh-CN"')
        doc = load_docx(retargeted)
        assert doc.paragraph(1).runs[0].props.fonts.eastAsia == "宋体"
        assert doc.paragraph(2).runs[0].props.fonts.eastAsia == "黑体"
        # 样式里的其它属性不受主题替换影响
        assert doc.paragraph(2).props.outline_level == 0
