"""段落归类的五类样本（任务卡 04 要求逐一建样本、逐一说明归类结果）：规范文档、无样式文档、手工编号文档、
含目录与封面文档、表格密集文档，另加混搭文档（标题样式 + 直接大纲级别）和 13,000 段文档的归类耗时。

样本全是纯内存拼的 XML（见 blind_check_docx_fixtures），不读任何用户文档、不连库、不联网。
用 ``-s`` 运行会打印每类样本的归类结果表（段序号｜类别｜级别｜置信｜摘录）。
"""

from __future__ import annotations

import time
from pathlib import Path

import pytest

from backend.services.blind_check_docx import DocxDocument, load_docx
from backend.services.blind_check_docx.classify import (
    classification_report,
    classify_document,
    heading_checks_available,
)
from backend.tests import blind_check_docx_fixtures as fx

pytestmark = pytest.mark.unit

LONG = ("本项目位于西安市高新区，招标范围为信息化系统建设，包括需求调研、软件开发、系统集成、部署上线与运行维护等"
        "工作内容，工期为十二个月，质量标准为合格，承包方式为交钥匙工程。")
INSTR_TOC = r'<w:instrText xml:space="preserve"> TOC \o "1-3" \h \z \u </w:instrText>'
INSTR_REF = r'<w:instrText xml:space="preserve"> PAGEREF _Toc1 \h </w:instrText>'
FLD = {'begin': '<w:fldChar w:fldCharType="begin"/>', 'separate': '<w:fldChar w:fldCharType="separate"/>',
       'end': '<w:fldChar w:fldCharType="end"/>'}


def load(builder: fx.PackageBuilder, tmp_path: Path, name: str = "doc.docx") -> DocxDocument:
    return load_docx(builder.save(tmp_path / name))


def rows(results) -> list[tuple]:
    """每段的 (类别, 级别, 置信)，按段序号。"""
    return [(c.category, c.level, c.confidence) for c in results.main]


def show(title: str, document: DocxDocument, results) -> None:
    """归类结果表（``-s`` 运行时可见）。"""
    print("\n----- %s -----" % title)
    for c in results.main:
        print("%s｜%s｜%s｜%s｜%s" % (c.index, c.category, c.level or "-", c.confidence, c.excerpt))
    for c in results.others:
        print("%s｜%s｜-｜%s｜%s" % (c.location, c.category, c.confidence, c.excerpt))
    print("cover_end=%s｜heading_checks_available=%r｜unavailable=%s" % (
        results.cover_end, heading_checks_available(document, results), sorted(results.unavailable)))


def heading_style(n: int, size: int) -> str:
    return ('<w:style w:type="paragraph" w:styleId="Heading%d"><w:name w:val="heading %d"/><w:basedOn w:val="Normal"/>'
            '<w:pPr><w:keepNext/><w:outlineLvl w:val="%d"/></w:pPr><w:rPr><w:b/><w:sz w:val="%d"/></w:rPr></w:style>'
            % (n, n, n - 1, size))


#: 规范文档的样式表：标题 1–3、封面（Title / Subtitle）、目录（TOC Heading / toc 1–2）、题注（Caption）
STANDARD_STYLES = (
    heading_style(1, 32) + heading_style(2, 28) + heading_style(3, 24)
    + '<w:style w:type="paragraph" w:styleId="Title"><w:name w:val="Title"/><w:basedOn w:val="Normal"/>'
    '<w:pPr><w:jc w:val="center"/></w:pPr><w:rPr><w:b/><w:sz w:val="44"/></w:rPr></w:style>'
    + '<w:style w:type="paragraph" w:styleId="Subtitle"><w:name w:val="Subtitle"/><w:basedOn w:val="Normal"/>'
    '<w:pPr><w:jc w:val="center"/></w:pPr><w:rPr><w:sz w:val="36"/></w:rPr></w:style>'
    + '<w:style w:type="paragraph" w:styleId="TOCHeading"><w:name w:val="TOC Heading"/><w:basedOn w:val="Normal"/>'
    '<w:pPr><w:jc w:val="center"/></w:pPr></w:style>'
    + "".join('<w:style w:type="paragraph" w:styleId="TOC%d"><w:name w:val="toc %d"/><w:basedOn w:val="Normal"/></w:style>'
              % (n, n) for n in (1, 2))
    + '<w:style w:type="paragraph" w:styleId="Caption"><w:name w:val="caption"/><w:basedOn w:val="Normal"/>'
    '<w:pPr><w:jc w:val="center"/></w:pPr></w:style>'
)


def page_break_p() -> str:
    return fx.p(fx.run('<w:br w:type="page"/>'))


def grid_table(rows_count: int, cols: int) -> str:
    return fx.table(
        [fx.tr([fx.tc(fx.text_p("第%d行第%d列" % (r + 1, c + 1))) for c in range(cols)]) for r in range(rows_count)],
        '<w:tblW w:w="0" w:type="auto"/>', [3000] * cols)


def add_media(builder: fx.PackageBuilder) -> fx.PackageBuilder:
    return builder.part("word/media/seal.png", fx.tiny_png(), fx.CT_PNG).relate("rIdPic", "image", "media/seal.png")


def toc_entry(text: str, style: str, *, end: bool = False) -> str:
    """目录条目：文字 + 制表符 + 页码（PAGEREF 域），可带 TOC 域结束标记。"""
    inner = (fx.run(FLD["begin"]) + fx.run(INSTR_REF) + fx.run(FLD["separate"]) + fx.r(text) + fx.run("<w:tab/>")
             + fx.r("1") + fx.run(FLD["end"]))
    if end:
        inner += fx.run(FLD["end"])
    return fx.p(inner, '<w:pStyle w:val="%s"/>' % style)


# ---------------------------------------------------------------------------
# 样本一：规范文档（样式齐全）
# ---------------------------------------------------------------------------


def sample_standard() -> fx.PackageBuilder:
    body = (
        fx.text_p("某某智慧园区信息化建设项目投标文件", '<w:pStyle w:val="Title"/>')
        + fx.text_p("技术标", '<w:pStyle w:val="Subtitle"/>')
        + fx.text_p("投标人：某建设集团有限公司", '<w:jc w:val="center"/>')
        + fx.text_p("二〇二四年十月", '<w:jc w:val="center"/>')
        + page_break_p()
        + fx.text_p("目录", '<w:pStyle w:val="TOCHeading"/>')
        + fx.p(fx.run(FLD["begin"]) + fx.run(INSTR_TOC) + fx.run(FLD["separate"]) + fx.r("第一章 项目概述")
               + fx.run("<w:tab/>") + fx.r("1"), '<w:pStyle w:val="TOC1"/>')
        + toc_entry("1.1 项目背景", "TOC2")
        + toc_entry("第二章 总体方案", "TOC1", end=True)
        + fx.text_p("第一章 项目概述", '<w:pStyle w:val="Heading1"/>')
        + fx.text_p(LONG)
        + fx.text_p("1.1 项目背景", '<w:pStyle w:val="Heading2"/>')
        + fx.text_p("近年来，智慧园区建设已成为城市发展的重要方向，本项目旨在打造综合管理平台。")
        + fx.p("")
        + fx.p(fx.run(fx.inline_picture("rIdPic")))
        + fx.text_p("图 1 系统总体架构", '<w:pStyle w:val="Caption"/>')
        + fx.text_p("表 1 主要设备清单", '<w:pStyle w:val="Caption"/>')
        + grid_table(2, 2)
        + fx.text_p("第二章 总体方案", '<w:pStyle w:val="Heading1"/>')
        + fx.p(fx.run(fx.anchored_text_box(fx.text_p("投标人：某建设集团有限公司"))))
        + fx.text_p("总体方案分为感知层、网络层、平台层与应用层四个层次。")
    )
    header = fx.p(fx.r("第 ") + fx.field(" PAGE ", "1") + fx.r(" 页"), '<w:jc w:val="center"/>')
    builder = fx.PackageBuilder()
    builder.styles(STANDARD_STYLES).theme().header("header1.xml", header, "rIdHeader")
    builder.footer("footer1.xml", fx.text_p("某建设集团有限公司"), "rIdFooter")
    add_media(builder)
    builder.document(body + fx.sect_pr(headers={"default": "rIdHeader"}, footers={"default": "rIdFooter"}))
    return builder


def test_sample_standard_document(tmp_path):
    """规范文档：样式齐全，全部高置信；封面区里没套样式的两行居中文字靠封面区（中置信）。"""
    document = load(sample_standard(), tmp_path)
    results = classify_document(document)
    show("规范文档", document, results)
    assert document.warnings == []
    assert rows(results) == [
        ("cover", None, "high"), ("cover", None, "high"), ("cover", None, "medium"), ("cover", None, "medium"),
        ("cover", None, "medium"),  # 第 5 段是带分页符的空段落：封面区的空段落
        ("toc", None, "high"), ("toc", 1, "high"), ("toc", 2, "high"), ("toc", 1, "high"),
        ("heading", 1, "high"), ("body", None, "high"), ("heading", 2, "high"), ("body", None, "high"),
        ("empty", None, "high"), ("figure", None, "high"), ("caption", None, "high"), ("caption", None, "high"),
        ("table_text", None, "high"), ("table_text", None, "high"), ("table_text", None, "high"),
        ("table_text", None, "high"),
        ("heading", 1, "high"), ("figure", None, "high"), ("body", None, "high"),
    ]
    assert results.cover_end == 5
    assert results.indices_of("heading", level=1) == (10, 22)
    assert results.indices_of("heading", level=2) == (12,)
    assert results.indices_of("body") == (11, 13, 24)
    assert results.indices_of("empty") == (14,)
    assert results.indices_of("figure") == (15, 23)
    assert results.indices_of("caption") == (16, 17)
    assert results.indices_of("table_text") == (18, 19, 20, 21)
    assert results.indices_of("toc") == (6, 7, 8, 9)
    assert results.indices_of("cover") == (1, 2, 3, 4, 5)
    assert results.get(15).reason == "段内没有文字，只有图形对象（图片）"
    assert "封面样式" in results.get(1).reason and "封面区" in results.get(3).reason
    assert [(c.category, c.story) for c in results.others] == [
        ("textbox", "textbox"), ("header", "header"), ("footer", "footer")]
    assert results.of_story("textbox")[0].in_cover is False
    assert heading_checks_available(document, results) is None
    assert dict(results.unavailable) == {}
    assert results.low_confidence == () and results.unknown == ()
    assert results.counts(story="main")["figure"] == 2 and len(results) == 27
    assert results.heading_levels() == {"1": 2, "2": 1, **{str(n): 0 for n in range(3, 10)}}
    assert len(document.warnings) == 0 and len(results) == len(document.paragraphs) + len(results.others)


# ---------------------------------------------------------------------------
# 样本二：无样式文档（全是正文样式：封面靠分页符、目录靠「目录」二字加制表符页码、标题靠手工编号）
# ---------------------------------------------------------------------------


def sample_unstyled() -> fx.PackageBuilder:
    body = (
        fx.text_run_p("某某项目施工组织设计", '<w:b/><w:sz w:val="44"/>', '<w:jc w:val="center"/>')
        + fx.text_p("投标人：某建设集团有限公司", '<w:jc w:val="center"/>')
        + fx.text_p("二〇二四年十月", '<w:jc w:val="center"/>')
        + page_break_p()
        + fx.text_p("目录", '<w:jc w:val="center"/>')
        + fx.p(fx.r("第一章 工程概况") + fx.run("<w:tab/>") + fx.r("1"))
        + fx.p(fx.r("1.1 项目简介") + fx.run("<w:tab/>") + fx.r("1"))
        + fx.p(fx.r("第二章 施工部署") + fx.run("<w:tab/>") + fx.r("5"))
        + fx.text_p("第一章 工程概况")
        + fx.text_p(LONG)
        + fx.text_p("1.1 项目简介")
        + fx.text_p("一、编制依据")
        + fx.text_p("（一）招标文件及答疑纪要")
        + fx.text_p("1、本施工组织设计依据招标文件、答疑纪要及现行规范编制。")
        + fx.text_p("表1 主要施工机械设备表")
        + fx.p("")
    )
    builder = fx.PackageBuilder()
    builder.theme().styles("").document(body + fx.SECT_A4)
    return builder


def test_sample_unstyled_document(tmp_path):
    """无样式文档：没有可靠的标题——标题只能按手工编号给低置信，正文按排除法归（中置信），标题类检查项要降级。"""
    document = load(sample_unstyled(), tmp_path)
    results = classify_document(document)
    show("无样式文档", document, results)
    assert rows(results) == [
        ("cover", None, "medium"), ("cover", None, "medium"), ("cover", None, "medium"), ("cover", None, "medium"),
        ("toc", None, "medium"), ("toc", None, "medium"), ("toc", None, "medium"), ("toc", None, "medium"),
        ("heading", 1, "low"), ("body", None, "medium"),
        # 级别按编号形式的相对深浅推断：第一章 < 一、 < （一） < 1.1
        ("heading", 4, "low"), ("heading", 2, "low"), ("heading", 3, "low"),
        ("body", None, "medium"), ("caption", None, "low"), ("empty", None, "high"),
    ]
    assert results.cover_end == 4
    assert results.indices_of("heading") == ()  # 默认不含低置信
    assert results.indices_of("heading", min_confidence="low") == (9, 11, 12, 13)
    assert results.indices_of("body") == (10, 14)  # 以「1、」开头又以句号收尾的是正文条目
    assert results.indices_of("toc") == (5, 6, 7, 8) and results.get(5).reason.startswith("目录标题")
    assert "像题注，但前后没有图 / 表" in results.get(15).reason
    assert "手工编号的标题" in results.get(9).reason and "不可靠" in results.get(9).reason
    assert heading_checks_available(document, results) == (
        "全文没有用标题样式或大纲级别标记的段落；有 4 段像手工编号的标题（低置信，没算进去）；标题类检查项需人工确认")
    assert set(results.unavailable) == {"heading", "table_text", "textbox", "caption"}
    assert results.unavailable["caption"] == "全文没有图和表，也没有题注：题注类检查项没有可检查的对象"
    assert sorted(c.index for c in results.low_confidence) == [9, 11, 12, 13, 15]
    assert results.heading_levels() == {str(n): 0 for n in range(1, 10)}
    assert results.heading_levels(min_confidence="low") == {"1": 1, "2": 1, "3": 1, "4": 1, **{str(n): 0 for n in range(5, 10)}}


# ---------------------------------------------------------------------------
# 样本三：手工编号文档（没有封面、没有样式，标题全靠文字编号）
# ---------------------------------------------------------------------------


def sample_manual() -> fx.PackageBuilder:
    body = (
        fx.text_run_p("第一章 总则", "<w:b/>")
        + fx.text_p(LONG)
        + fx.text_run_p("1. 投标人须知", "<w:b/>")
        + fx.text_p("1、投标人须具备独立法人资格。")
        + fx.text_p("（1）具有独立承担民事责任的能力。")
        + fx.text_p("（一）资格要求")
        + fx.text_p("1.1 适用范围")
        + fx.text_p("投标人应具备下列条件：")
        + fx.text_run_p("第二章 评标办法", "<w:b/>")
        + fx.text_p(LONG)
    )
    builder = fx.PackageBuilder()
    builder.theme().styles("").document(body + fx.SECT_A4)
    return builder


def test_sample_manual_numbering_document(tmp_path):
    """手工编号文档：带编号的短行是低置信标题（级别只是推测），带编号的句子、以冒号收尾的引出语是正文。"""
    document = load(sample_manual(), tmp_path)
    results = classify_document(document)
    show("手工编号文档", document, results)
    assert rows(results) == [
        ("heading", 1, "low"), ("body", None, "medium"),
        ("heading", 3, "low"), ("body", None, "medium"), ("body", None, "medium"),
        ("heading", 2, "low"), ("heading", 4, "low"), ("body", None, "medium"),
        ("heading", 1, "low"), ("body", None, "medium"),
    ]
    assert results.cover_end is None and results.indices_of("cover") == ()
    assert [results.get(n).reason.split("开头")[0] for n in (1, 3, 6, 7, 9)] == [
        "文字以「第一章」", "文字以「1.」", "文字以「（一）」", "文字以「1.1」", "文字以「第二章」"]
    assert results.indices_of("body") == (2, 4, 5, 8, 10)
    assert heading_checks_available(document, results) == (
        "全文没有用标题样式或大纲级别标记的段落；有 5 段像手工编号的标题（低置信，没算进去）；标题类检查项需人工确认")
    assert results.unavailable["cover"] == "未识别出封面，封面类检查项没有可检查的对象"
    assert results.unavailable["toc"].startswith("未识别出目录")


# ---------------------------------------------------------------------------
# 样本四：含目录与封面文档（封面以分节符结束；TOC 域的条目没套目录样式，靠域范围和书签链接认；
# 标题靠段落直接设的大纲级别）
# ---------------------------------------------------------------------------


def linked_entry(text: str, page: str, *, end: bool = False) -> str:
    inner = (fx.r(text) + fx.run("<w:tab/>") + fx.run(FLD["begin"]) + fx.run(INSTR_REF) + fx.run(FLD["separate"])
             + fx.r(page) + fx.run(FLD["end"]))
    if end:
        inner += fx.run(FLD["end"])
    return fx.p('<w:hyperlink w:anchor="_Toc1">' + inner + "</w:hyperlink>")


def sample_toc_cover() -> fx.PackageBuilder:
    body = (
        fx.text_run_p("某某医院信息化提升项目投标文件", '<w:b/><w:sz w:val="52"/>', '<w:jc w:val="center"/>')
        + fx.text_p("投标人：某科技股份有限公司", '<w:jc w:val="center"/>')
        + fx.text_p("2024年10月", '<w:jc w:val="center"/>')
        + fx.p("", fx.sect_pr(break_type="nextPage"))  # 带分节符的空段落：封面页到此为止
        + fx.text_p("目录", '<w:jc w:val="center"/>')
        + fx.p(fx.run(FLD["begin"]) + fx.run(INSTR_TOC) + fx.run(FLD["separate"])
               + '<w:hyperlink w:anchor="_Toc1">' + fx.r("第一章 总则") + fx.run("<w:tab/>")
               + fx.run(FLD["begin"]) + fx.run(INSTR_REF) + fx.run(FLD["separate"]) + fx.r("1")
               + fx.run(FLD["end"]) + "</w:hyperlink>")
        + linked_entry("1.1 项目背景", "1")
        + fx.p("")
        + linked_entry("第二章 方案", "5", end=True)
        + fx.text_p("第一章 总则", '<w:outlineLvl w:val="0"/>')
        + fx.text_p(LONG)
        + fx.text_p("1.1 项目背景", '<w:outlineLvl w:val="1"/>')
        + fx.text_p("本章介绍项目背景、建设目标与建设内容。")
    )
    builder = fx.PackageBuilder()
    builder.theme().styles("").document(body + fx.SECT_A4)
    return builder


def test_sample_toc_and_cover_document(tmp_path):
    document = load(sample_toc_cover(), tmp_path)
    results = classify_document(document)
    show("含目录与封面文档", document, results)
    assert rows(results) == [
        ("cover", None, "medium"), ("cover", None, "medium"), ("cover", None, "medium"), ("cover", None, "medium"),
        ("toc", None, "medium"),
        ("toc", None, "high"), ("toc", None, "high"), ("toc", None, "high"), ("toc", None, "high"),
        ("heading", 1, "high"), ("body", None, "high"), ("heading", 2, "high"), ("body", None, "high"),
    ]
    assert results.cover_end == 4
    assert results.get(4).blank and results.get(4).reason == "封面区的空段落"
    assert results.get(5).confidence == "medium" and "目录标题" in results.get(5).reason
    assert [results.get(n).reason for n in (6, 7, 9)] == ["TOC 域（目录域）里的结果文字"] * 3
    assert results.get(8).reason == "目录域里的空段落"  # 目录域里的空段落跟着目录走，不算正文空行
    assert results.indices_of("empty") == ()
    assert results.get(10).reason == "段落直接设大纲 1 级（样式「Normal」不是标题样式）"
    assert heading_checks_available(document, results) is None
    assert set(results.unavailable) == {"table_text", "textbox", "caption"}
    assert results.notes == ("封面区：第 1–4 段（到第一个标题 / 目录 / 分页符为止）",)


# ---------------------------------------------------------------------------
# 样本五：表格密集文档（嵌套表、表内「标题」、单元格里的空段落、紧挨表格的表题、图下的图题）
# ---------------------------------------------------------------------------


def sample_tables() -> fx.PackageBuilder:
    nested = fx.table([fx.tr(fx.tc(fx.text_p("嵌套表里的文字")))], '<w:tblW w:w="0" w:type="auto"/>', [2000])
    outer = fx.table(
        [
            fx.tr([fx.tc(fx.text_p("岗位") + nested), fx.tc(fx.text_p("人数"))]),
            fx.tr([fx.tc(fx.text_p("项目经理")), fx.tc(fx.text_p("1"))]),
        ],
        '<w:tblW w:w="0" w:type="auto"/>', [3000, 3000])
    titled = fx.table(
        [fx.tr([fx.tc(fx.text_p("一、技术要求", '<w:pStyle w:val="Heading1"/>')), fx.tc(fx.text_p("说明")),
                 fx.tc(fx.text_p(""))])],
        '<w:tblW w:w="0" w:type="auto"/>', [2000, 2000, 2000])
    body = (
        fx.text_p("第三章 项目实施", '<w:pStyle w:val="Heading1"/>')
        + fx.text_p("表 3-1 项目组织机构", '<w:pStyle w:val="Caption"/>')
        + grid_table(2, 2)
        + fx.p("")
        + fx.text_p("表 3-2 人员配置")
        + outer
        + fx.p(fx.run(fx.inline_picture("rIdPic")))
        + fx.text_p("图 3-1 进度计划")
        + titled
        + fx.text_p("以上人员均为本单位正式员工。")
        + fx.text_p("3.1 技术要求", '<w:pStyle w:val="Heading2"/>')
        + fx.text_p(LONG)
    )
    builder = fx.PackageBuilder()
    builder.styles(STANDARD_STYLES).theme()
    add_media(builder)
    builder.document(body + fx.SECT_A4)
    return builder


def test_sample_table_heavy_document(tmp_path):
    """表格密集文档：单元格里的段落一律按表格内文字计——套了标题样式的表内「标题」也一样（依据里写明、统计里单列）。"""
    document = load(sample_tables(), tmp_path)
    results = classify_document(document)
    show("表格密集文档", document, results)
    table_text = ("table_text", None, "high")
    assert rows(results) == [
        ("heading", 1, "high"), ("caption", None, "high"), table_text, table_text, table_text, table_text,
        ("empty", None, "high"),
        ("caption", None, "medium"),  # 「表 3-2」紧挨着下方的外层表
        table_text, table_text, table_text, table_text, table_text,  # 外层表 + 嵌套表
        ("figure", None, "high"), ("caption", None, "medium"),  # 图片 + 图下的「图 3-1」
        table_text, table_text, table_text,  # 表内「标题」（套了标题 1 样式）、说明、空单元格
        ("body", None, "high"), ("heading", 2, "high"), ("body", None, "high"),
    ]
    assert results.indices_of("table_text") == (3, 4, 5, 6, 9, 10, 11, 12, 13, 16, 17, 18)
    assert results.get(10).reason == "嵌套在表 2 里的表 3 第 1 行，单元格里的文字"
    assert results.get(16).reason == "表 4 第 1 行，单元格里的文字；带标题样式「heading 1」；按表格内文字计，不算文档标题"
    assert results.get(18).reason == "表 4 第 1 行，单元格里的空段落"
    assert results.get(8).reason == "文字以「表 3-2」开头，下方紧邻表格"
    assert results.get(15).reason == "文字以「图 3-1」开头，上一段是图片"
    assert dict(results.table_roles) == {"heading": 1}
    assert results.indices_of("heading") == (1, 20)  # 表内的「标题」不进标题
    assert results.heading_levels() == {"1": 1, "2": 1, **{str(n): 0 for n in range(3, 10)}}
    assert heading_checks_available(document, results) is None
    report = classification_report(results)
    assert report["categories"]["table_text"] == 12 and report["table_roles"] == {"heading": 1}
    assert report["cover"] is None and report["toc"] is None


# ---------------------------------------------------------------------------
# 混搭文档：标题样式 + 段落直接设大纲级别 + 继承标题样式的自定义样式 + 样式自己带大纲级别
# ---------------------------------------------------------------------------

MIXED_STYLES = (
    heading_style(1, 32) + heading_style(2, 28) + heading_style(4, 24)
    + '<w:style w:type="paragraph" w:styleId="SubHeading"><w:name w:val="SubHeading"/><w:basedOn w:val="Heading2"/></w:style>'
    + '<w:style w:type="paragraph" w:styleId="Section"><w:name w:val="节标题"/><w:basedOn w:val="Normal"/>'
    '<w:pPr><w:outlineLvl w:val="2"/></w:pPr></w:style>'
)


def sample_mixed() -> fx.PackageBuilder:
    body = (
        fx.text_p("施工组织设计", '<w:pStyle w:val="Heading4"/><w:outlineLvl w:val="2"/>')
        + fx.text_p("施工进度计划", '<w:pStyle w:val="Heading2"/>')
        + fx.text_p("编制说明", '<w:outlineLvl w:val="0"/>')
        + fx.text_p("材料设备进场计划", '<w:pStyle w:val="SubHeading"/>')
        + fx.text_p("人员安排", '<w:pStyle w:val="Section"/>')
        + fx.text_p("质量保证措施", '<w:pStyle w:val="Heading4"/><w:outlineLvl w:val="9"/>')
        + fx.text_p(LONG)
        + fx.p("", '<w:pStyle w:val="Heading1"/>')
    )
    builder = fx.PackageBuilder()
    builder.styles(MIXED_STYLES).theme().document(body + fx.SECT_A4)
    return builder


def test_sample_mixed_headings(tmp_path):
    """混搭：级别取有效大纲级别——「标题 4 样式 + 直接设大纲 3 级」按 3 级计；自定义样式跟着基样式走；
    标题样式被改成「正文」大纲级别（9）的降为中置信；带标题样式的空段落不算标题。"""
    document = load(sample_mixed(), tmp_path)
    results = classify_document(document)
    show("混搭文档", document, results)
    assert rows(results) == [
        ("heading", 3, "high"), ("heading", 2, "high"), ("heading", 1, "high"), ("heading", 2, "high"),
        ("heading", 3, "high"), ("heading", 4, "medium"), ("body", None, "high"), ("empty", None, "high"),
    ]
    assert [results.get(n).reason for n in range(1, 7)] == [
        "标题样式「heading 4」自带 4 级，段落直接设大纲 3 级，按 3 级计",
        "样式「heading 2」带大纲 2 级",
        "段落直接设大纲 1 级（样式「Normal」不是标题样式）",
        "样式「SubHeading」继承「heading 2」的大纲 2 级",
        "样式「节标题」带大纲 3 级",
        "标题样式「heading 4」，但大纲级别被改成「正文」（9），不出现在导航窗格和目录里",
    ]
    assert results.heading_levels() == {"1": 1, "2": 2, "3": 2, "4": 1, **{str(n): 0 for n in range(5, 10)}}
    assert results.get(8).reason == "空段落（没有文字，也没有图形）；虽然带着标题样式「heading 1」，空段落不算标题"
    assert heading_checks_available(document, results) is None


# ---------------------------------------------------------------------------
# 规模：13,000 段（含表格内段落）的合成文档，归类本身要在 1 秒量级
# ---------------------------------------------------------------------------

TARGET_PARAGRAPHS = 13_000
#: 宽松上限：只防实现回退到平方级；实测值见输出
CLASSIFY_BOUND_SECONDS = 5.0


@pytest.fixture(scope="module")
def big_loaded(tmp_path_factory) -> tuple[DocxDocument, object]:
    """13,000 段的合成文档（同 test_blind_check_docx_perf 的造法）只装载一次、归类一次。"""
    path = fx.synthetic_document(TARGET_PARAGRAPHS).save(tmp_path_factory.mktemp("classify") / "big.docx")
    document = load_docx(path)
    return document, classify_document(document)


def test_classify_time_of_13k_paragraph_document(big_loaded):
    document, results = big_loaded
    timings = []
    for _ in range(3):
        start = time.perf_counter()
        classify_document(document)
        timings.append(time.perf_counter() - start)
    best = min(timings)
    assert best < CLASSIFY_BOUND_SECONDS, "13,000 段的归类耗时 %.2fs，超过上限 %.0fs" % (best, CLASSIFY_BOUND_SECONDS)
    assert len(results.main) == TARGET_PARAGRAPHS == len(document.paragraphs)
    # 期望值从文档模型里取（合成文档的标题 / 表格位置由它的生成规则决定，不在这里硬算）
    assert set(results.indices_of("heading", level=1)) == {p.index for p in document.paragraphs if p.style_id == "Heading1"}
    assert set(results.indices_of("table_text")) == {p.index for p in document.paragraphs if p.in_table}
    assert results.indices_of("empty") == ()  # 合成文档没有空段落
    assert results.cover_end is None and results.unknown == () and results.low_confidence == ()
    assert {c.category for c in results.main} == {"heading", "body", "table_text"}
    report = classification_report(results)
    assert sum(report["categories"].values()) == TARGET_PARAGRAPHS
    print(
        "\n[perf] 13,000 段归类三次耗时：%s；最优 %.3fs（上限 %.0fs；参考线 1s）" % (
            " / ".join("%.3fs" % t for t in timings), best, CLASSIFY_BOUND_SECONDS))
