"""封面区按结构信号识别（分页符 / 分节符 / 段前分页切页）与「孤立的目录标题」的单元断言（任务 38）。

样本是按真实招标文件的结构抽象出来的：范本封面 / 使用说明 / 正式封面各占一页；封面和使用说明之间没有分页符；
格式篇末尾留给投标人填的空「目录」页。纯内存拼 XML，不连库、不联网。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from backend.services.blind_check_docx import DocxDocument, load_docx
from backend.services.blind_check_docx.classify import ClassificationResults, checks_available, classify_document
from backend.services.blind_check_engine.scope import body_classes, heading_classes
from backend.tests import blind_check_docx_fixtures as fx

pytestmark = pytest.mark.unit

LONG = "本项目位于西安市高新区，招标范围为信息化系统建设，包括需求调研、软件开发、系统集成与运行维护，工期十二个月。"
CENTER = '<w:jc w:val="center"/>'
PAGE_BREAK = fx.p(fx.run('<w:br w:type="page"/>'))


def classify(builder: fx.PackageBuilder, tmp_path: Path, name: str = "doc.docx") -> tuple[DocxDocument, ClassificationResults]:
    document = load_docx(builder.save(tmp_path / name))
    return document, classify_document(document)


def build(body: str, styles: str = "") -> fx.PackageBuilder:
    builder = fx.PackageBuilder()
    builder.styles(styles).theme().document(body + fx.SECT_A4)
    return builder


def covers(results: ClassificationResults) -> tuple[int, ...]:
    return tuple(c.index for c in results.main if c.category == "cover")


def cover_confidences(results: ClassificationResults) -> set[str]:
    return {c.confidence for c in results.main if c.category == "cover"}


def in_cover(results: ClassificationResults) -> tuple[int, ...]:
    return tuple(c.index for c in results.main if c.in_cover)


# 范本的封面页：三行居中的大字 + 一段「分页符 + 使用说明」（分页符后面带文字的这段整段算在封面页里）
TEMPLATE_COVER = (
    fx.text_p("黑龙江省房屋建筑和市政基础设施", CENTER) + fx.text_p("工程施工招标文件示范文本", CENTER)
    + fx.text_p("（电子招标2026版）", CENTER) + fx.p([fx.run('<w:br w:type="page"/>'), fx.r("使用说明")], CENTER)
)
# 使用说明页：成句的文字 + 分页符
NOTES_PAGE = fx.text_p("一、为规范房屋建筑和市政基础设施施工招标投标活动，根据有关法律法规规定，结合我省实际情况制定。") + (
    fx.text_p("二、本示范文本适用于全省行政区域内的房屋建筑和市政基础设施工程施工招标活动。")) + PAGE_BREAK
# 正式的封面页：项目名称 / 招标文件 / 招标人 / 日期 + 分页符
BID_COVER = (
    fx.text_p("（项目名称）") + fx.text_p("招 标 文 件", CENTER) + fx.text_p("（交易编号： ）", CENTER)
    + fx.text_p("招 标 人： （公章或电子印章）") + fx.text_p("日 期： 年 月 日") + PAGE_BREAK
)
TOC_STYLES = (
    '<w:style w:type="paragraph" w:styleId="toc1"><w:name w:val="toc 1"/><w:basedOn w:val="Normal"/></w:style>'
    '<w:style w:type="paragraph" w:styleId="toc2"><w:name w:val="toc 2"/><w:basedOn w:val="Normal"/></w:style>'
    '<w:style w:type="paragraph" w:styleId="Heading1"><w:name w:val="heading 1"/><w:basedOn w:val="Normal"/>'
    "<w:pPr><w:outlineLvl w:val=\"0\"/></w:pPr></w:style>"
)


class TestCoverPages:
    def test_cover_on_two_pages_with_a_page_of_notes_between(self, tmp_path):
        """范本封面、使用说明、正式封面各占一页：两页封面都认出来，中间的使用说明页是正文；分页符后面带文字的那段跟着前一页。"""
        toc = (fx.text_p("目 录", CENTER) + fx.p("") + fx.text_p("第一章  招标公告\t", '<w:pStyle w:val="toc1"/>')
               + fx.text_p("第二章  投标人须知\t", '<w:pStyle w:val="toc1"/>') + fx.p("", fx.sect_pr(break_type="nextPage")))
        body = TEMPLATE_COVER + NOTES_PAGE + BID_COVER + toc + fx.text_p("第一章 招标公告", '<w:pStyle w:val="Heading1"/>') + fx.text_p(LONG)
        document, results = classify(build(body, TOC_STYLES), tmp_path)

        assert covers(results) == tuple(range(1, 5)) + tuple(range(8, 14))
        assert in_cover(results) == covers(results)  # 使用说明页（第 5–7 段）不在封面区里
        assert results.cover_end == 13
        assert [(c.category, c.confidence, c.in_cover) for c in (results.get(1), results.get(4), results.get(5), results.get(8))] == [
            ("cover", "medium", True), ("cover", "medium", True), ("body", "high", False), ("cover", "medium", True)]
        assert results.indices_of("body") == (5, 6, 20) and results.get(20).in_cover is False
        assert results.notes[:2] == ("封面区：第 1–4 段（到第一个标题 / 目录 / 分页符为止）",
                                     "封面区：第 8–13 段（这一页在分页符 / 分节符之间，文字行都是短行）")
        assert results.get(8).reason == "封面区里的文字（这一页在分页符 / 分节符之间，文字行都是短行）"
        assert results.get(4).reason == "封面区里的文字（第一个标题 / 目录 / 分页符之前）"
        assert checks_available("cover", document, results) is None
        assert results.indices_of("toc") == (14, 16, 17)

    def test_first_page_cover_followed_by_notes_without_a_page_break(self, tmp_path):
        """封面和使用说明在同一页上、中间没有分页符：只把开头连续的短行当封面（低置信），成句的文字是正文。"""
        cover = (fx.text_p("广西壮族自治区房屋建筑和市政基础设施工程施工招标文件范本（2026年版）", CENTER)
                 + fx.p("") + fx.text_p("（招标项目名称）     施工招标", CENTER) + fx.p("")
                 + fx.text_p("招 标 文 件", CENTER) + fx.p("") + fx.text_p("招标项目编号：")
                 + fx.p("") + fx.text_p("招 标 人：                         （盖单位公章）") + fx.p("")
                 + fx.text_p("发布日期：           年         月        日") + fx.p("") + fx.text_p("使用说明", CENTER))
        body = cover + fx.text_p("一、《施工招标文件范本》适用于广西壮族自治区行政区域内的房屋建筑和市政基础设施工程。") + (
            fx.text_p(LONG)) + PAGE_BREAK + fx.text_p("目  录", CENTER) + fx.text_p("第一章  招标公告\t1")
        document, results = classify(build(body, TOC_STYLES), tmp_path)

        assert covers(results) == tuple(range(1, 14)) and cover_confidences(results) == {"low"}
        assert results.cover_end == 13 and results.indices_of("body") == (14, 15)
        assert results.get(1).category == "cover" and "按封面区的文字推断" in results.get(1).reason
        assert results.notes[0] == "封面区：第 1–13 段（首页开头的短行；封面和后面的文字之间没有分页符 / 分节符，只按开头的短行推断）"
        assert checks_available("cover", document, results).startswith("封面区只能按文档开头的短行推断")

    def test_short_leading_lines_are_not_a_cover_without_three_lines_and_a_centred_one(self, tmp_path):
        """第一页像投标函（一行居中的标题 + 一行以冒号收尾的称呼 + 成句的文字）：不算封面，哪怕后面有分页符。"""
        body = (fx.text_p("投标函", CENTER) + fx.text_p("某某招标有限公司：")
                + fx.text_p("我方认真研究了本项目招标文件的全部内容，愿意按照招标文件的要求参加投标。") + PAGE_BREAK
                + fx.text_p("一、施工组织设计") + fx.text_p("二、项目管理机构") + fx.text_p(LONG))
        _document, results = classify(build(body), tmp_path)
        assert covers(results) == () and in_cover(results) == () and results.cover_end is None

    def test_later_page_of_short_lines_is_not_a_cover_when_the_first_page_is_body(self, tmp_path):
        """第一页是正文：后面的页即使只有短行（签字页）也不当封面——封面只会在文档最前面。"""
        body = (fx.text_p(LONG) + PAGE_BREAK + fx.text_p("投标人：某某公司") + fx.text_p("法定代表人：某某") + (
            fx.text_p("二〇二六年五月", CENTER)) + PAGE_BREAK + fx.text_p(LONG))
        _document, results = classify(build(body), tmp_path)
        assert covers(results) == () and results.indices_of("body") == (1, 3, 4, 7)  # 第 5 段居中的短行是低置信标题

    def test_page_after_the_first_uses_the_strict_rule(self, tmp_path):
        """第一页之后的封面页用严格口径：有一行以逗号收尾就不算（第一页同样的行照常算封面）。"""
        loose = fx.text_p("招标人，", "")  # 以逗号收尾的短行
        strict = (fx.text_p("某某项目投标文件", CENTER) + loose + PAGE_BREAK
                  + fx.text_p("投标人：某某公司", CENTER) + loose + PAGE_BREAK + fx.text_p(LONG))
        _document, results = classify(build(strict), tmp_path)
        assert covers(results) == (1, 2, 3)
        assert results.get(5).category == "body" and results.get(5).in_cover is False

    def test_continuous_section_break_does_not_end_the_cover_page(self, tmp_path):
        """连续分节符不分页：封面两行后面紧接着成句的文字（同一页），没有「整页是封面」的中置信封面区，
        只剩「文档开头的两行短行」的低置信兜底；换成「下一页」分节符，封面页到分节符为止（中置信）。"""
        head = fx.text_p("某某项目投标文件", CENTER) + fx.text_p("二〇二四年十月", CENTER)
        _document, results = classify(build(head + fx.p("", fx.sect_pr(break_type="continuous")) + fx.text_p(LONG)), tmp_path)
        assert covers(results) == (1, 2) and cover_confidences(results) == {"low"}
        assert results.get(3).in_cover is False
        document, results = classify(build(head + fx.p("", fx.sect_pr(break_type="nextPage")) + fx.text_p(LONG)), tmp_path)
        assert covers(results) == (1, 2, 3) and cover_confidences(results) == {"medium"}
        assert checks_available("cover", document, results) is None

    def test_page_break_before_starts_a_new_page(self, tmp_path):
        """段落上的「段前分页」也是页的边界：封面两行 + 段前分页的正文 → 封面到正文前一段为止。"""
        body = fx.text_p("某某项目投标文件", CENTER) + fx.text_p("二〇二四年十月", CENTER) + fx.text_p(LONG, "<w:pageBreakBefore/>")
        document, results = classify(build(body), tmp_path)
        assert covers(results) == (1, 2) and checks_available("cover", document, results) is None

    def test_blank_page_at_the_start_is_not_a_cover(self, tmp_path):
        body = PAGE_BREAK + fx.text_p(LONG)
        _document, results = classify(build(body), tmp_path)
        assert covers(results) == () and results.get(1).category == "empty"

    def test_cover_paragraphs_stay_out_of_the_engine_scope(self, tmp_path):
        """封面上的大字标题（黑体、36 磅）不进正文字号 / 字体 / 行距的检查范围，也不进标题范围。"""
        body = (fx.text_run_p("招 标 文 件", '<w:rFonts w:eastAsia="黑体"/><w:sz w:val="72"/>', CENTER)
                + fx.text_run_p("某某项目", '<w:rFonts w:eastAsia="黑体"/><w:sz w:val="44"/>', CENTER)
                + PAGE_BREAK + fx.text_p("第一章 总则", '<w:pStyle w:val="Heading1"/>') + fx.text_p(LONG))
        _document, results = classify(build(body, TOC_STYLES), tmp_path)
        assert [c.index for c in body_classes(results)] == [5]
        assert [c.index for c in heading_classes(results)] == [4]
        assert all(c.in_cover for c in results.main if c.index in (1, 2, 3))


class TestLoneTocTitle:
    def test_toc_title_without_entries_is_low_confidence_toc(self, tmp_path):
        """格式篇末尾的「目 录」标题页：后面没有目录条目——按目录标题算但只给低置信（不当正文、不进可靠的目录范围，
        否则目录的范围会被拉到全文末尾）。"""
        body = (fx.text_p(LONG) + fx.p(fx.run('<w:br w:type="page"/>')) + fx.text_p("目   录", CENTER) + fx.p("")
                + fx.text_p("一、施工组织设计；") + fx.text_p("二、拟分包计划表；"))
        _document, results = classify(build(body), tmp_path)
        assert results.indices_of("toc") == () and results.indices_of("toc", min_confidence="low") == (3,)
        assert results.get(3).category == "toc" and results.get(3).confidence == "low"
        assert "后面没有目录条目" in results.get(3).reason and results.get(3).in_cover is False
        assert results.notes == ()  # 说明写在依据里；可靠的目录范围不被这一段拉长

    def test_toc_title_followed_by_styled_entries_without_page_numbers(self, tmp_path):
        """目录标题后面隔着空段落、条目套了目录样式但没有页码：标题照常按目录标题算。"""
        body = (fx.text_p(LONG) + PAGE_BREAK + fx.text_p("目 录", CENTER) + fx.p("")
                + fx.text_p("第一章  招标公告\t", '<w:pStyle w:val="toc1"/>') + fx.text_p("1. 总则\t", '<w:pStyle w:val="toc2"/>'))
        _document, results = classify(build(body, TOC_STYLES), tmp_path)
        assert [(c.category, c.confidence) for c in (results.get(3), results.get(5), results.get(6))] == [
            ("toc", "medium"), ("toc", "high"), ("toc", "high")]
        assert results.get(6).level == 2
        assert results.notes == ()
