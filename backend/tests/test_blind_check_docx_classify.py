"""段落归类（services/blind_check_docx/classify.py）的单元断言：标题识别的边界、目录、题注、封面、
空段落 / 文本框 / 表格、低置信与 unknown 的样例、降级判断的两种结果、结果对象与统计报告。
五类样本的逐段结果在 test_blind_check_docx_classify_samples.py。纯内存拼 XML，不连库、不联网。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from backend.services.blind_check_docx import DocxDocument, load_docx
from backend.services.blind_check_docx.classify import (
    CATEGORIES,
    ClassificationResults,
    ParagraphClass,
    checks_available,
    classification_report,
    classify_document,
    heading_checks_available,
)
from backend.tests import blind_check_docx_fixtures as fx

pytestmark = pytest.mark.unit

LONG = "本项目位于西安市高新区，招标范围为信息化系统建设，包括需求调研、软件开发、系统集成与运行维护，工期十二个月。"


def build(styles: str = "", body: str = "", *, normal: str = fx.NORMAL_STYLE) -> fx.PackageBuilder:
    builder = fx.PackageBuilder()
    builder.styles(styles, normal=normal).theme().document(body + fx.SECT_A4)
    return builder


def classify(builder: fx.PackageBuilder, tmp_path: Path, name: str = "doc.docx") -> tuple[DocxDocument, ClassificationResults]:
    document = load_docx(builder.save(tmp_path / name))
    return document, classify_document(document)


def cls(results: ClassificationResults, index: int) -> tuple:
    """第 index 段的 (类别, 级别, 置信)。"""
    item = results.get(index)
    return item.category, item.level, item.confidence


def heading_style(n: int, outline: int = None) -> str:
    outline_xml = '<w:outlineLvl w:val="%d"/>' % outline if outline is not None else ""
    return ('<w:style w:type="paragraph" w:styleId="Heading%d"><w:name w:val="heading %d"/><w:basedOn w:val="Normal"/>'
            "<w:pPr>%s</w:pPr></w:style>" % (n, n, outline_xml))


# ---------------------------------------------------------------------------
# 标题
# ---------------------------------------------------------------------------


class TestHeadings:
    def test_outline_level_from_default_paragraph_style_is_not_a_heading_signal(self, tmp_path):
        """默认段落样式（Normal）带了大纲级别，等于每段都有——不是标题信号，不该把全文都认成标题。"""
        normal = ('<w:style w:type="paragraph" w:default="1" w:styleId="Normal"><w:name w:val="Normal"/>'
                  '<w:pPr><w:outlineLvl w:val="0"/></w:pPr></w:style>')
        _document, results = classify(build(body="".join(fx.text_p(LONG) for _ in range(5)), normal=normal), tmp_path)
        assert {cls(results, n) for n in range(1, 6)} == {("body", None, "medium")}
        assert results.indices_of("heading", min_confidence="low") == ()
        assert heading_checks_available(None, results) == "全文没有用标题样式或大纲级别标记的段落；标题类检查项需人工确认"

    def test_pervasive_outline_levels_go_to_unknown_but_styled_headings_stay(self, tmp_path):
        """自定义正文样式带大纲级别、全文 25 段都是它：大纲级别分不出标题——这些段落归 unknown（低置信），
        套了标题样式的照常算标题；归类的说明里写明原因。"""
        styles = heading_style(1, 0) + (
            '<w:style w:type="paragraph" w:styleId="BodyText"><w:name w:val="Body Text"/><w:basedOn w:val="Normal"/>'
            '<w:pPr><w:outlineLvl w:val="0"/></w:pPr></w:style>')
        body = fx.text_p("第一章 总则", '<w:pStyle w:val="Heading1"/>') + "".join(
            fx.text_p(LONG, '<w:pStyle w:val="BodyText"/>') for _ in range(25))
        _document, results = classify(build(styles, body), tmp_path)
        assert cls(results, 1) == ("heading", 1, "high")
        assert {cls(results, n) for n in range(2, 27)} == {("unknown", None, "low")}
        assert "大纲级别泛滥" in results.get(2).reason
        assert len(results.unknown) == 25 and any("大纲级别分不出标题与正文" in note for note in results.notes)
        assert heading_checks_available(None, results) is None  # 有可靠标题，标题类检查项可用

    def test_outline_level_from_numbering_level(self, tmp_path):
        numbering = ('<w:abstractNum w:abstractNumId="0"><w:multiLevelType w:val="multilevel"/>'
                     '<w:lvl w:ilvl="0"><w:start w:val="1"/><w:numFmt w:val="decimal"/><w:lvlText w:val="%1"/>'
                     '<w:pPr><w:outlineLvl w:val="1"/></w:pPr></w:lvl></w:abstractNum>'
                     '<w:num w:numId="1"><w:abstractNumId w:val="0"/></w:num>')
        builder = build(body=fx.text_p(LONG) + fx.text_p("适用范围", '<w:numPr><w:numId w:val="1"/></w:numPr>'))
        builder.numbering(numbering)
        _document, results = classify(builder, tmp_path)
        assert cls(results, 1) == ("body", None, "high")
        assert cls(results, 2) == ("heading", 2, "high")
        assert "列表编号的级别带大纲 2 级" in results.get(2).reason

    @pytest.mark.parametrize("style_id, name", [
        ("H2", "标题 2"), ("3", "heading 3"), ("LevelOne", "一级标题"), ("H9", "heading9"),
    ])
    def test_heading_style_by_name_or_id_even_without_outline_level(self, tmp_path, style_id, name):
        styles = ('<w:style w:type="paragraph" w:styleId="%s"><w:name w:val="%s"/><w:basedOn w:val="Normal"/></w:style>'
                  % (style_id, name))
        _document, results = classify(build(styles, fx.text_p("概况", '<w:pStyle w:val="%s"/>' % style_id)), tmp_path)
        expected = {"H2": 2, "3": 3, "LevelOne": 1, "H9": 9}[style_id]
        assert cls(results, 1) == ("heading", expected, "high")
        assert "样式本身没设大纲级别" in results.get(1).reason

    def test_structured_document_treats_plain_list_numbering_as_body(self, tmp_path):
        """文档里有可靠标题时，没套样式的「1、」「（1）」「2 概述」更像正文列举——没有居中 / 加粗的证据就不当标题候选；
        「1.1」这种多级编号、加粗的「3.」才算低置信标题。"""
        body = (
            fx.text_p("第一章 投标人须知", '<w:pStyle w:val="Heading1"/>')
            + fx.text_p("1、投标人须具备独立法人资格")
            + fx.text_p("2 概述")
            + fx.text_run_p("3. 评标原则", "<w:b/>")
            + fx.text_p("（1）具有独立承担民事责任的能力")
            + fx.text_p("1.1 适用范围")
            + fx.text_p(LONG)
        )
        document, results = classify(build(heading_style(1, 0), body), tmp_path)
        assert [cls(results, n) for n in range(1, 8)] == [
            ("heading", 1, "high"), ("body", None, "high"), ("body", None, "high"), ("heading", 1, "low"),
            ("body", None, "high"), ("heading", 2, "low"), ("body", None, "high"),
        ]
        assert results.indices_of("body") == (2, 3, 5, 7)
        assert results.indices_of("heading") == (1,)  # 低置信的候选默认不进标题范围
        assert results.indices_of("heading", min_confidence="low") == (1, 4, 6)
        assert [c.index for c in results.low_confidence] == [4, 6]
        assert heading_checks_available(document, results) is None

    def test_short_emphasized_line_without_numbering_is_low_confidence_heading_only_in_unstyled_document(self, tmp_path):
        """没有可靠标题的文档里，短行 + 居中 / 加粗像手工排版的标题（级别看不出）；带句读的还是正文。"""
        body = (
            fx.text_run_p("前言", "<w:b/>", '<w:jc w:val="center"/>')
            + fx.text_run_p("特此承诺！", "<w:b/>", '<w:jc w:val="center"/>')
            + fx.text_run_p("投标人：某某公司", "<w:b/>", '<w:jc w:val="right"/>')
            + fx.text_p(LONG)
        )
        document, results = classify(build(body=body), tmp_path)
        assert [cls(results, n) for n in range(1, 5)] == [
            ("heading", None, "low"), ("body", None, "medium"), ("body", None, "medium"), ("body", None, "medium")]
        assert "级别看不出" in results.get(1).reason
        assert heading_checks_available(document, results) == (
            "全文没有用标题样式或大纲级别标记的段落；有 1 段像手工编号的标题（低置信，没算进去）；标题类检查项需人工确认")

    def test_blank_paragraph_with_heading_style_is_empty_not_heading(self, tmp_path):
        body = fx.text_p("第一章", '<w:pStyle w:val="Heading1"/>') + fx.p("", '<w:pStyle w:val="Heading1"/>')
        _document, results = classify(build(heading_style(1, 0), body), tmp_path)
        assert cls(results, 1) == ("heading", 1, "high")
        assert cls(results, 2) == ("empty", None, "high")
        assert "空段落不算标题" in results.get(2).reason and results.heading_levels() == {"1": 1, **{str(n): 0 for n in range(2, 10)}}


# ---------------------------------------------------------------------------
# 目录
# ---------------------------------------------------------------------------

FLD = {"begin": '<w:fldChar w:fldCharType="begin"/>', "separate": '<w:fldChar w:fldCharType="separate"/>',
       "end": '<w:fldChar w:fldCharType="end"/>'}
INSTR_TOC = r'<w:instrText xml:space="preserve"> TOC \o "1-3" \h \z \u </w:instrText>'


def entry(text: str, page: str = "1") -> str:
    """手敲的目录条目：文字 + 制表符 + 页码。"""
    return fx.p(fx.r(text) + fx.run("<w:tab/>") + fx.r(page))


class TestToc:
    def test_simple_toc_field_and_following_entries(self, tmp_path):
        """w:fldSimple 形式的 TOC 域只占一段（高置信）；其后带页码的条目按目录算（中置信），正文不受影响。"""
        body = fx.text_p("目录") + fx.p(fx.simple_field(r" TOC \h \z \u ", "第一章 总则\t1")) + entry("1.1 项目背景", "2") + fx.text_p(LONG)
        _document, results = classify(build(body=body), tmp_path)
        assert [cls(results, n) for n in range(1, 5)] == [
            ("toc", None, "medium"), ("toc", None, "high"), ("toc", None, "medium"), ("body", None, "high")]
        assert "TOC 域" in results.get(2).reason and "目录标题" in results.get(1).reason
        assert "按正文计" in results.get(4).reason  # 有目录域 = 有可靠的结构信号，正文给高置信
        assert results.indices_of("heading", min_confidence="low") == ()  # 目录条目不会被当成手工编号的标题

    def test_unclosed_toc_field_does_not_run_past_body_text(self, tmp_path):
        body = (
            fx.p(fx.run(FLD["begin"]) + fx.run(INSTR_TOC) + fx.run(FLD["separate"]) + fx.r("第一章 总则") + fx.run("<w:tab/>") + fx.r("1"))
            + entry("1.1 项目背景", "2")
            + fx.text_p(LONG)
            + entry("第二章 方案", "5")
        )
        _document, results = classify(build(body=body), tmp_path)
        assert [cls(results, n) for n in range(1, 5)] == [
            ("toc", None, "high"), ("toc", None, "medium"), ("body", None, "high"), ("body", None, "high")]
        assert any("没有找到结束标记" in note for note in results.notes)
        assert results.indices_of("heading", min_confidence="low") == ()  # 「章名 + 制表符 + 页码」也不当标题候选

    def test_toc_field_begin_in_its_own_empty_paragraph(self, tmp_path):
        """有的生成器把 TOC 域的开始标记单独放在一个空段落里：这个空段落和域内其它空段落都在目录域里，不算正文空行。"""
        body = (fx.text_p("目录") + fx.p(fx.run(FLD["begin"]) + fx.run(INSTR_TOC) + fx.run(FLD["separate"]))
                + entry("第一章 总则", "1") + entry("1.1 项目背景", "2") + fx.p(fx.run(FLD["end"])) + fx.text_p(LONG))
        _document, results = classify(build(body=body), tmp_path)
        assert [cls(results, n) for n in range(1, 7)] == [
            ("toc", None, "medium"), ("toc", None, "high"), ("toc", None, "high"), ("toc", None, "high"),
            ("toc", None, "high"), ("body", None, "high")]
        assert results.get(2).reason == results.get(5).reason == "目录域里的空段落"
        assert results.indices_of("empty") == () and results.blank_indices == (2, 5)

    def test_standalone_manual_toc_lines(self, tmp_path):
        lines = [fx.text_p("第%d章 名称%d………%d" % (n, n, n * 3)) for n in range(1, 5)]
        _document, results = classify(build(body=fx.text_p(LONG) + "".join(lines) + fx.text_p(LONG)), tmp_path)
        assert results.indices_of("toc") == (2, 3, 4, 5)
        assert "连续 4 行" in results.get(2).reason and results.get(2).confidence == "medium"
        assert results.indices_of("body") == (1, 6) and results.indices_of("heading", min_confidence="low") == ()
        _document, single = classify(build(body=fx.text_p(LONG) + lines[0] + fx.text_p(LONG)), tmp_path)
        assert cls(single, 2) == ("toc", None, "low") and "单行" in single.get(2).reason
        assert checks_available("toc", _document, single).startswith("未识别出目录")

    @pytest.mark.parametrize("title", ["目 录", "附图目录", "表目录", "Contents", "TABLE OF CONTENTS"])
    def test_toc_title_variants_anchor_the_entries(self, tmp_path, title):
        body = fx.text_p(title) + entry("1.1 项目背景", "2") + fx.text_p(LONG)
        _document, results = classify(build(body=body), tmp_path)
        assert [cls(results, n)[0] for n in range(1, 4)] == ["toc", "toc", "body"]
        assert cls(results, 1) == ("toc", None, "medium")

    def test_text_that_merely_mentions_toc_is_body(self, tmp_path):
        body = fx.text_p("目录编制说明") + entry("1.1 项目背景", "2") + fx.text_p(LONG)
        _document, results = classify(build(body=body), tmp_path)
        # 没有目录锚点：单独一行「制表符 + 页码」只是弱信号，按正文算
        assert [cls(results, n)[0] for n in range(1, 4)] == ["body", "body", "body"]
        assert checks_available("toc", _document, results) is not None


# ---------------------------------------------------------------------------
# 题注
# ---------------------------------------------------------------------------

TWO_CELL_TABLE = fx.table([fx.tr([fx.tc(fx.text_p("甲")), fx.tc(fx.text_p("乙"))])], '<w:tblW w:w="0" w:type="auto"/>', [3000, 3000])


class TestCaptions:
    def test_caption_by_seq_field(self, tmp_path):
        body = fx.p(fx.r("图 ") + fx.field(r"SEQ 图 \* ARABIC", "1") + fx.r(" 系统架构")) + fx.text_p(LONG)
        _document, results = classify(build(body=body), tmp_path)
        assert cls(results, 1) == ("caption", None, "high") and results.get(1).reason == "含题注域（SEQ 图）"

    def test_caption_text_needs_adjacency_for_medium_confidence(self, tmp_path):
        body = fx.text_p("表2 设备清单") + TWO_CELL_TABLE + fx.text_p(LONG) + fx.text_p("图1 系统架构") + fx.text_p(LONG)
        _document, results = classify(build(body=body), tmp_path)
        assert cls(results, 1) == ("caption", None, "medium") and results.get(1).reason == "文字以「表2」开头，下方紧邻表格"
        assert (cls(results, 5)[0], cls(results, 5)[2]) == ("caption", "low")  # 只有字样、前后没有图表
        assert results.indices_of("caption") == (1,) and [c.index for c in results.low_confidence] == [5]
        assert results.indices_of("body") == (4, 6)
        assert checks_available("caption", _document, results) is None

    def test_caption_adjacent_to_picture(self, tmp_path):
        builder = build(body=fx.p(fx.run(fx.inline_picture("rIdPic"))) + fx.text_p("图 1 系统架构")
                        + fx.p(fx.run(fx.inline_picture("rIdPic")) + fx.r("图 2 网络拓扑图")))
        builder.part("word/media/seal.png", fx.tiny_png(), fx.CT_PNG).relate("rIdPic", "image", "media/seal.png")
        _document, results = classify(builder, tmp_path)
        assert cls(results, 1) == ("figure", None, "high")
        assert (cls(results, 2)[0], cls(results, 2)[2]) == ("caption", "medium")
        assert results.get(2).reason == "文字以「图 1」开头，上一段是图片"
        assert results.get(3).reason == "文字以「图 2」开头，本段带图片"

    def test_sentences_referencing_figures_are_body(self, tmp_path):
        body = "".join(fx.text_p(text) for text in (
            "图 1 所示为本系统总体架构，包括感知、网络与平台三个层次。",
            "表1所列设备均需提供合格证。",
            "图为示意图，以实际交付为准。",
            "表明本系统能够满足招标文件的全部要求。",
        ))
        _document, results = classify(build(body=body), tmp_path)
        assert results.indices_of("body") == (1, 2, 3, 4) and results.indices_of("caption") == ()

    def test_caption_and_toc_signals_conflict_is_unknown(self, tmp_path):
        """既像题注又像目录条目、前后又没有图表：两条弱信号打架、没有上下文，归 unknown（低置信）。"""
        _document, results = classify(build(body=fx.text_p("图1 系统架构……12") + fx.text_p(LONG)), tmp_path)
        assert cls(results, 1) == ("unknown", None, "low")
        assert [c.index for c in results.unknown] == [1] and results.low_confidence == ()
        assert "既像题注" in results.get(1).reason and "归不出类" in results.get(1).reason
        assert results.counts()["unknown"] == 1
        builder = build(body=fx.p(fx.run(fx.inline_picture("rIdPic"))) + fx.text_p("图1 系统架构……12"))
        builder.part("word/media/seal.png", fx.tiny_png(), fx.CT_PNG).relate("rIdPic", "image", "media/seal.png")
        _document, next_to_picture = classify(builder, tmp_path)  # 紧挨着图片：上下文打破平局，按题注
        assert cls(next_to_picture, 2) == ("caption", None, "medium") and next_to_picture.unknown == ()


# ---------------------------------------------------------------------------
# 封面
# ---------------------------------------------------------------------------


class TestCover:
    def test_fallback_cover_needs_two_lines_or_a_big_title(self, tmp_path):
        """没有分页符 / 分节符 / 标题把封面和正文隔开：开头的短行至少两行、或有一行 18 磅以上的大字，才按封面（低置信）算。"""
        two_lines = (fx.text_p("某某项目投标文件", '<w:jc w:val="center"/>') + fx.text_p("2024年10月", '<w:jc w:val="center"/>')
                     + fx.text_p(LONG))
        _document, results = classify(build(body=two_lines), tmp_path)
        assert [cls(results, n) for n in range(1, 4)] == [
            ("cover", None, "low"), ("cover", None, "low"), ("body", None, "medium")]
        assert results.cover_end == 2 and "只按文档开头的短行推断" in results.notes[0]
        big_title = fx.text_run_p("某某项目投标文件", '<w:sz w:val="52"/><w:b/>', '<w:jc w:val="center"/>') + fx.text_p(LONG)
        _document, results = classify(build(body=big_title), tmp_path)
        assert cls(results, 1) == ("cover", None, "low") and results.cover_end == 1
        assert checks_available("cover", _document, results).startswith("封面区只能按文档开头的短行推断")

    def test_no_cover_when_the_first_page_reads_like_a_letter(self, tmp_path):
        """第一页是「投标函」这种成句的文字：即使后面有分页符，也不当封面。"""
        body = (fx.text_p("投标函", '<w:jc w:val="center"/>') + fx.text_p("某某招标有限公司：")
                + fx.text_p("我方认真研究了本项目招标文件的全部内容，愿意按照招标文件的要求参加投标。")
                + fx.p(fx.run('<w:br w:type="page"/>')) + fx.text_p(LONG))
        _document, results = classify(build(body=body), tmp_path)
        assert results.cover_end is None and results.indices_of("cover") == ()
        assert cls(results, 4) == ("empty", None, "high") and "分页符" in results.get(4).reason
        assert cls(results, 1) == ("heading", None, "low")  # 单独一行居中的「投标函」更像首个标题
        assert checks_available("cover", _document, results) == "未识别出封面，封面类检查项没有可检查的对象"

    def test_cover_made_of_a_table(self, tmp_path):
        """封面用整页表格排版：表里的段落按表格内文字计、但落在封面区（in_cover）；表后带分页符的空段落归封面。"""
        cover_table = fx.table([fx.tr([fx.tc(fx.text_p("某某项目投标文件", '<w:jc w:val="center"/>'))])],
                               '<w:tblW w:w="0" w:type="auto"/>', [8000])
        body = (cover_table + fx.p(fx.run('<w:br w:type="page"/>'))
                + fx.text_p("第一章 总则", '<w:outlineLvl w:val="0"/>') + fx.text_p(LONG))
        _document, results = classify(build(body=body), tmp_path)
        assert [cls(results, n) for n in range(1, 5)] == [
            ("table_text", None, "high"), ("cover", None, "medium"), ("heading", 1, "high"), ("body", None, "high")]
        assert results.cover_end == 2 and results.get(1).in_cover and "位于封面区" in results.get(1).reason
        assert results.get(2).reason == "封面区的空段落"
        assert results.indices_of("empty") == () and results.blank_indices == (2,)  # 封面区的空行不算正文空行，但 blank 标志为真

    def test_textbox_anchored_in_cover_region(self, tmp_path):
        body = (fx.text_p("某某项目投标文件", '<w:jc w:val="center"/>') + fx.text_p("2024年10月", '<w:jc w:val="center"/>')
                + fx.p(fx.run(fx.anchored_text_box(fx.text_p("投标人：某某公司"))))
                + fx.p(fx.run('<w:br w:type="page"/>')) + fx.text_p(LONG))
        _document, results = classify(build(body=body), tmp_path)
        assert results.cover_end == 4
        box = results.of_story("textbox")[0]
        assert (box.category, box.in_cover, box.location) == ("textbox", True, "文本框 1 第 1 段")
        assert "锚定在正文第 3 段" in box.reason
        assert cls(results, 3) == ("figure", None, "high") and results.get(3).in_cover  # 文本框的锚点段


# ---------------------------------------------------------------------------
# 空段落 / 表格 / 文本框 / 其它故事
# ---------------------------------------------------------------------------


class TestStructure:
    def test_empty_paragraph_variants(self, tmp_path):
        body = (fx.text_p(LONG) + fx.p("") + fx.text_p("   ") + fx.text_p("\t") + fx.text_p("\u200b")
                + fx.p(fx.run("<w:br/>")) + fx.p(fx.run('<w:br w:type="page"/>'))
                + fx.p("", fx.sect_pr(break_type="nextPage")) + fx.text_p(LONG))
        _document, results = classify(build(body=body), tmp_path)
        assert results.indices_of("empty") == (2, 3, 4, 5, 6, 7, 8)
        assert results.get(7).reason == "空段落（没有文字，也没有图形）；本段带分页符"
        assert results.get(8).reason == "空段落（没有文字，也没有图形）；本段带分节符"
        assert all(results.get(n).blank for n in range(2, 9)) and results.get(1).blank is False
        assert results.indices_of("body") == (1, 9)

    def test_table_blank_cell_counts_as_table_text_not_empty(self, tmp_path):
        body = (fx.text_p(LONG) + fx.table([fx.tr([fx.tc(fx.text_p("")), fx.tc(fx.text_p("甲"))])], "", [3000, 3000])
                + fx.text_p(LONG))
        _document, results = classify(build(body=body), tmp_path)
        assert results.get(2).category == "table_text" and results.get(2).blank and results.get(2).in_table
        assert results.get(2).reason == "表 1 第 1 行，单元格里的空段落"
        assert results.indices_of("empty") == () and results.blank_indices == (2,)
        assert checks_available("table_text", _document, results) is None

    def test_textbox_paragraphs_and_framed_paragraphs(self, tmp_path):
        body = (fx.text_p(LONG)
                + fx.p(fx.run(fx.anchored_text_box(fx.text_p("框内文字") + fx.text_p("", '<w:jc w:val="center"/>'))))
                + fx.p(fx.run(fx.vml_text_box(fx.text_p("旧式文本框"))))
                + fx.text_p("框架里的文字", '<w:framePr w:w="3000" w:h="600" w:wrap="around"/>')
                + fx.text_p("首字下沉的正文", '<w:framePr w:dropCap="drop" w:lines="3"/>')
                + fx.text_p(LONG))
        _document, results = classify(build(body=body), tmp_path)
        boxes = results.of_story("textbox")
        assert [(c.category, c.confidence, c.index, c.location) for c in boxes] == [
            ("textbox", "high", None, "文本框 1 第 1 段"), ("textbox", "high", None, "文本框 1 第 2 段"),
            ("textbox", "high", None, "文本框 2 第 1 段")]
        assert boxes[1].blank is True and [c.excerpt for c in boxes] == ["框内文字", "", "旧式文本框"]
        assert cls(results, 2) == ("figure", None, "high") and "文本框的锚点" in results.get(2).reason
        assert cls(results, 4) == ("textbox", None, "medium") and results.get(4).index == 4  # 文本框架段落有段序号
        assert "文本框架" in results.get(4).reason and results.indices_of("textbox") == (4,)
        assert results.indices_of("body") == (1, 5, 6)  # 首字下沉的框架段落是正文
        assert len(results.classes_of("textbox")) == 4 and checks_available("textbox", _document, results) is None

    def test_header_footer_note_comment_stories(self, tmp_path):
        header = fx.text_p("页眉文字") + fx.table([fx.tr([fx.tc(fx.text_p("页眉里的表格"))])], "", [3000])
        footnotes = fx.xml('<w:footnotes %s><w:footnote w:id="1"><w:p>%s</w:p></w:footnote></w:footnotes>' % (fx.W_DECLS, fx.r("脚注文字")))
        builder = fx.PackageBuilder()
        builder.styles("").theme().header("header1.xml", header, "rIdHeader").footer("footer1.xml", fx.text_p("页脚文字"), "rIdFooter")
        builder.part("word/footnotes.xml", footnotes, "application/vnd.openxmlformats-officedocument.wordprocessingml.footnotes+xml")
        builder.relate("rIdFootnotes", "footnotes", "footnotes.xml")
        builder.comments('<w:comment w:id="7" w:author="甲"><w:p>' + fx.r("一句话批注") + "</w:p></w:comment>")
        builder.document(fx.text_p(LONG) + fx.sect_pr(headers={"default": "rIdHeader"}, footers={"default": "rIdFooter"}))
        _document, results = classify(builder, tmp_path)
        assert [(c.category, c.story, c.location) for c in results.others] == [
            ("header", "header", "页眉部件 word/header1.xml 第 1 段"),
            ("header", "header", "页眉部件 word/header1.xml 第 2 段"),  # 页眉里的表格：故事优先
            ("footer", "footer", "页脚部件 word/footer1.xml 第 1 段"),
            ("note", "footnote", "脚注部件 word/footnotes.xml 第 1 段"),
            ("comment", "comment", "批注 7 第 1 段"),
        ]
        assert all(c.confidence == "high" and c.index is None for c in results.others)
        assert results.of_story("header")[1].in_table and results.of_story("footnote")[0].excerpt == "脚注文字"
        assert results.counts() == {**dict.fromkeys(CATEGORIES, 0), "body": 1, "header": 2, "footer": 1, "note": 1, "comment": 1}


# ---------------------------------------------------------------------------
# 结果对象、统计报告、降级判断
# ---------------------------------------------------------------------------

REPORT_KEYS = {
    "paragraphs", "categories", "main_categories", "confidence", "heading_levels", "heading_levels_low_confidence",
    "table_roles", "cover", "toc", "low_confidence", "unknown", "unavailable", "notes",
}


class TestResultsApi:
    def test_accessors_and_filters(self, tmp_path):
        body = (fx.text_p("第一章 总则", '<w:pStyle w:val="Heading1"/>') + fx.text_p(LONG)
                + fx.text_run_p("一、概况", "<w:b/>")  # 有可靠标题的文档里，「一、」加粗才算低置信标题候选
                + fx.text_p(LONG) + fx.p(fx.run(fx.anchored_text_box(fx.text_p("框内文字")))))
        _document, results = classify(build(heading_style(1, 0), body), tmp_path)
        assert isinstance(results, ClassificationResults) and isinstance(results.get(1), ParagraphClass)
        assert [c.index for c in results.main] == [1, 2, 3, 4, 5] and results.main[2] is results.get(3)
        assert (results.get(1).reliable, results.get(3).reliable) == (True, False)
        for bad in (0, 6):
            with pytest.raises(IndexError):
                results.get(bad)
        assert results.indices_of("heading") == (1,)  # 默认只取高 / 中置信
        assert results.indices_of("heading", level=1, min_confidence="low") == (1, 3)
        assert results.indices_of("heading", level=2, min_confidence="low") == ()  # 级别不符
        assert results.indices_of("body") == (2, 4) and results.indices_of("figure") == (5,)
        assert results.indices_of("textbox") == () and len(results.of_story("textbox")) == 1
        assert [c.category for c in results.classes_of("textbox")] == ["textbox"]
        assert results.classes_of("textbox", story="textbox")[0].story == "textbox"
        assert results.classes_of("body", story="textbox") == () and results.of_story("main") == results.main
        assert len(results) == 6 and [c.location for c in results][-1] == "文本框 1 第 1 段"
        assert results.confidence_counts() == {"high": 5, "medium": 0, "low": 1}
        assert results.counts(story="textbox")["textbox"] == 1 and results.counts(story="main")["textbox"] == 0
        assert [c.index for c in results.low_confidence] == [3] and results.unknown == ()

    def test_report_is_json_serializable_and_lists_low_confidence_and_unknown(self, tmp_path):
        body = (fx.text_p("第一章 总则") + fx.text_p(LONG) + fx.text_p("图1 系统架构……12") + fx.text_p("表1 设备表")
                + fx.text_p("一" * 60))
        _document, results = classify(build(body=body), tmp_path)
        report = classification_report(results)
        json.dumps(report, ensure_ascii=False)  # 全是普通类型，可直接转 JSON
        assert set(report) == REPORT_KEYS
        assert report["paragraphs"] == {"main": 5, "textbox": 0, "header": 0, "footer": 0, "footnote": 0, "endnote": 0,
                                        "comment": 0, "total": 5}
        assert report["categories"] == report["main_categories"] == {
            **dict.fromkeys(CATEGORIES, 0), "heading": 1, "body": 2, "caption": 1, "unknown": 1}
        assert report["confidence"] == {"high": 0, "medium": 2, "low": 3}
        assert report["heading_levels"] == {str(n): 0 for n in range(1, 10)}
        assert report["heading_levels_low_confidence"] == {"1": 1, **{str(n): 0 for n in range(2, 10)}, "unknown": 0}
        assert [(e["index"], e["category"]) for e in report["low_confidence"]] == [(1, "heading"), (4, "caption")]
        assert report["low_confidence"][0] == {
            "index": 1, "location": "第 1 段", "story": "main", "category": "heading", "level": 1, "confidence": "low",
            "excerpt": "第一章 总则", "reason": results.get(1).reason}
        unknown = report["unknown"][0]
        assert (unknown["index"], unknown["excerpt"], unknown["confidence"]) == (3, "图1 系统架构……12", "low")
        assert "归不出类" in unknown["reason"] and len(report["unknown"]) == 1
        assert report["cover"] is None and report["toc"] is None and report["table_roles"] == {}
        assert len(results.get(5).excerpt) == 40  # 摘录取前 40 字

    def test_report_spans_of_cover_and_toc(self, tmp_path):
        body = (fx.text_p("某某项目投标文件", '<w:jc w:val="center"/>') + fx.text_p("2024年10月", '<w:jc w:val="center"/>')
                + fx.p(fx.run('<w:br w:type="page"/>')) + fx.text_p("目录") + entry("第一章 总则", "1")
                + fx.text_p("第一章 总则", '<w:pStyle w:val="Heading1"/>'))
        _document, results = classify(build(heading_style(1, 0), body), tmp_path)
        report = classification_report(results)
        assert report["cover"] == {"start": 1, "end": 3, "paragraphs": 3, "confidence": "medium"}
        assert report["toc"] == {"start": 4, "end": 5, "paragraphs": 2, "confidence": "medium"}
        assert list(report["notes"]) == list(results.notes)


class TestAvailability:
    def test_everything_available_returns_none(self, tmp_path):
        body = (fx.text_p("某某项目投标文件", '<w:pStyle w:val="Title"/>') + fx.p(fx.run('<w:br w:type="page"/>'))
                + fx.p(fx.simple_field(r" TOC \h \z \u ", "第一章 总则\t1"))
                + fx.text_p("第一章 总则", '<w:pStyle w:val="Heading1"/>') + fx.text_p(LONG)
                + fx.text_p("表1 设备清单", '<w:pStyle w:val="Caption"/>') + TWO_CELL_TABLE
                + fx.p(fx.run(fx.anchored_text_box(fx.text_p("框内文字")))))
        styles = heading_style(1, 0) + (
            '<w:style w:type="paragraph" w:styleId="Title"><w:name w:val="Title"/></w:style>'
            '<w:style w:type="paragraph" w:styleId="Caption"><w:name w:val="caption"/></w:style>')
        document, results = classify(build(styles, body), tmp_path)
        assert dict(results.unavailable) == {}
        for category in ("heading", "body", "table_text", "textbox", "caption", "toc", "cover"):
            assert checks_available(category, document, results) is None, category
        assert heading_checks_available(document, results) is None

    def test_unavailable_returns_note_and_matches_results(self, tmp_path):
        document, results = classify(build(body=fx.text_p(LONG) + fx.text_p(LONG)), tmp_path)
        assert heading_checks_available(document, results) == "全文没有用标题样式或大纲级别标记的段落；标题类检查项需人工确认"
        assert dict(results.unavailable) == {
            "heading": "全文没有用标题样式或大纲级别标记的段落；标题类检查项需人工确认",
            "table_text": "全文没有表格，表格类检查项没有可检查的对象",
            "textbox": "全文没有文本框，文本框类检查项没有可检查的对象",
            "caption": "全文没有图和表，也没有题注：题注类检查项没有可检查的对象",
            "toc": "未识别出目录：没有 TOC 域或目录样式的段落，也没有紧挨着的带页码条目；目录类检查项需人工确认",
            "cover": "未识别出封面，封面类检查项没有可检查的对象",
        }
        for category in results.unavailable:  # 现算与归类时存下的一致
            assert checks_available(category, document, results) == results.unavailable[category]
        assert checks_available("body", document, results) is None

    def test_heading_only_inside_table_does_not_make_heading_checks_available(self, tmp_path):
        body = fx.text_p(LONG) + fx.table(
            [fx.tr([fx.tc(fx.text_p("第一章 总则", '<w:pStyle w:val="Heading1"/>'))])], "", [8000]) + fx.text_p(LONG)
        document, results = classify(build(heading_style(1, 0), body), tmp_path)
        assert heading_checks_available(document, results) == (
            "全文没有用标题样式或大纲级别标记的段落；只有 1 段在表格单元格里带着标题样式或大纲级别"
            "（按表格内文字计，不算文档标题）；标题类检查项需人工确认")
        assert dict(results.table_roles) == {"heading": 1} and checks_available("table_text", document, results) is None

    def test_caption_unavailable_when_tables_exist_without_captions(self, tmp_path):
        document, results = classify(build(body=TWO_CELL_TABLE + fx.text_p(LONG) + fx.text_p("图1 系统架构")), tmp_path)
        assert checks_available("caption", document, results) == (
            "未识别出题注：全文有 1 个表、0 张图，但没有带题注样式，或「图 N / 表 N」字样且紧邻图表的段落；"
            "只有 1 段文字像题注但前后没有图表（低置信，没算进去）；题注类检查项需人工确认")

    def test_categories_without_checks_and_header_only_tables(self, tmp_path):
        builder = fx.PackageBuilder()
        builder.styles("").theme().header("header1.xml", fx.table([fx.tr([fx.tc(fx.text_p("页眉表格"))])], "", [3000]), "rIdHeader")
        builder.document(fx.text_p(LONG) + fx.sect_pr(headers={"default": "rIdHeader"}))
        document, results = classify(builder, tmp_path)
        assert checks_available("table_text", document, results) == "全文没有表格，表格类检查项没有可检查的对象"  # 正文里没有
        for category in ("empty", "figure", "header", "footer", "note", "comment", "unknown"):
            assert checks_available(category, document, results) is None

    def test_empty_document(self, tmp_path):
        document, results = classify(build(body=""), tmp_path)
        assert results.main == () and results.others == () and results.cover_end is None
        report = classification_report(results)
        assert report["paragraphs"]["total"] == 0 and set(report["categories"].values()) == {0}
        assert report["unavailable"]["body"] == "没有可识别的正文段落"
        assert checks_available("body", document, results) == "没有可识别的正文段落"


# ---------------------------------------------------------------------------
# 包级导出与命令行报告脚本
# ---------------------------------------------------------------------------


def test_package_exports_the_public_api():
    from backend.services import blind_check_docx as package

    assert package.classify_document is classify_document
    assert package.ClassificationResults is ClassificationResults
    assert package.classification_report is classification_report
    assert package.heading_checks_available is heading_checks_available
    assert {"classify_document", "ClassificationResults", "classification_report", "heading_checks_available"} <= set(package.__all__)


class TestReportScript:
    def test_prints_report_and_tolerates_unreadable_files(self, tmp_path, capsys):
        from backend.scripts import blind_check_classify_report as report_script

        good = build(body=fx.text_p("第一章 总则") + fx.text_p("图1 系统架构……12") + fx.text_p(LONG)).save(tmp_path / "good.docx")
        missing = tmp_path / "missing.docx"
        json_path = tmp_path / "report.json"
        assert report_script.main([str(good), str(missing), "--json", str(json_path)]) == 0  # 一个读不了不影响其它文件
        out = capsys.readouterr().out
        assert "各类段数：" in out and "归不出类（1 段）" in out and "低置信（1 段）" in out
        assert "[error] 文件不存在" in out and "标题类检查项：需降级" in out
        saved = json.loads(json_path.read_text(encoding="utf-8"))
        assert len(saved) == 1 and saved[0]["report"]["categories"]["unknown"] == 1
        assert report_script.main([str(missing)]) == 1  # 全部读不了才返回 1
        assert report_script.main([str(good), "--all", "--story", "textbox", "--limit", "1"]) == 0
        out = capsys.readouterr().out
        assert "正文逐段（3 段）" in out and "故事 textbox（0 段）" in out
