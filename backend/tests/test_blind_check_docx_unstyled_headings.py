"""没套标题样式的页首标题不要当成正文（任务 39：``blind_check_docx/classify.py`` 的疑似标题 + 引擎范围的口径）。

居中、没套标题样式的短行（「使用说明」「开标记录表」）在文档里**有**可靠标题时也归「疑似标题」（低置信的标题）：既不进正文范围、
也不进可靠标题范围；带手工编号的低置信标题也算疑似标题。长度与句读是硬条件：以编号开头的正文长句、带句读的行、表内文字、
目录条目不会被当成疑似标题。纯内存拼 XML，不连库、不联网。
"""

from __future__ import annotations

import json
import re

import pytest

from backend.services.blind_check_docx.classify import (
    classification_report,
    heading_checks_available,
)
from backend.services.blind_check_engine.scope import body_classes, heading_classes, suspect_heading_classes
from backend.services.blind_check_engine.types import FAILED, NEEDS_CONFIRMATION, PASSED
from backend.tests import blind_check_docx_fixtures as fx
from backend.tests import blind_check_engine_fixtures as sx

pytestmark = pytest.mark.unit

CENTER = '<w:jc w:val="center"/>'
H1 = '<w:pStyle w:val="Heading1"/>'
PAGE_BREAK = '<w:br w:type="page"/>'


def with_page_break(paragraph: str) -> str:
    """把一段单文字 run 的段落改成段尾带分页符。"""
    assert paragraph.endswith("</w:r></w:p>"), paragraph
    return paragraph[: -len("</w:p>")] + "<w:r>%s</w:r></w:p>" % PAGE_BREAK


def note_of(results, category: str) -> str:
    return results.unavailable.get(category, "")


def cls(results, index: int) -> tuple:
    item = results.get(index)
    return item.category, item.level, item.confidence


# ---------------------------------------------------------------------------
# 归类：正例
# ---------------------------------------------------------------------------


class TestSuspectHeadings:
    def test_centred_unstyled_title_inside_a_document_with_styled_headings_is_a_suspect_heading(self, tmp_path):
        """有可靠标题的文档：「使用说明」单独一页（居中、没套样式），后面是正文——归疑似标题，不归正文，也不进可靠标题。"""
        body = (
            fx.text_p("第一章 投标人须知", H1) + fx.text_p(sx.LONG)
            + with_page_break(fx.text_p("使用说明", CENTER))
            + with_page_break(fx.text_p(sx.LONG))
            + fx.text_p("第二章 评标办法", H1) + fx.text_p(sx.LONG)
        )
        document, results = sx.load(sx.sample(body), tmp_path)

        assert len(results.main) == 6
        assert [cls(results, n) for n in range(1, 7)] == [
            ("heading", 1, "high"), ("body", None, "high"), ("heading", None, "low"), ("body", None, "high"),
            ("heading", 1, "high"), ("body", None, "high")]
        item = results.get(3)
        assert item.by_layout is True and item.in_cover is False and item.reliable is False
        assert "疑似标题" in item.reason and "居中" in item.reason and "4 字" in item.reason and "级别看不出" in item.reason
        assert all(not c.by_layout for c in results.main if c.index != 3)
        assert results.indices_of("body") == (2, 4, 6)  # 默认不含低置信
        assert results.indices_of("heading") == (1, 5)  # 可靠标题里没有它
        assert results.indices_of("heading", min_confidence="low") == (1, 3, 5)
        assert results.suspect_headings == (item,)
        # 文档有可靠标题：标题类检查项照常可判，不需要降级说明
        assert heading_checks_available(document, results) is None and "heading" not in results.unavailable

    def test_centred_title_followed_by_body_without_a_page_break_is_a_suspect_heading_too(self, tmp_path):
        """不单独成页也行：居中的短行后面（可以隔着空段落）紧跟正文 / 表格就是。"""
        table = fx.table([fx.tr(fx.tc(fx.text_p("甲")) + fx.tc(fx.text_p("乙")))])
        body = (
            fx.text_p("第一章 总则", H1) + fx.text_p(sx.LONG)
            + fx.text_p("开标记录表", CENTER) + fx.text_p(sx.LONG)
            + fx.text_p("评标委员会签到表", CENTER) + fx.text_p("") + table
        )
        _document, results = sx.load(sx.sample(body), tmp_path)

        assert cls(results, 3) == ("heading", None, "low") and cls(results, 5) == ("heading", None, "low")
        assert results.get(3).by_layout and results.get(5).by_layout
        assert [c.index for c in suspect_heading_classes(results)] == [3, 5]
        assert [c.index for c in body_classes(results)] == [2, 4]
        assert [c.index for c in heading_classes(results)] == [1]

    def test_last_paragraph_of_the_document_is_not_a_heading(self, tmp_path):
        """文档的最后一段后面什么都没有：即使是居中的短行也不算标题（落款、日期行常在文末）。"""
        body = fx.text_p("第一章 总则", H1) + fx.text_p(sx.LONG) + fx.text_p("特此承诺", CENTER)
        _document, results = sx.load(sx.sample(body), tmp_path)

        assert cls(results, 3) == ("body", None, "high") and results.get(3).by_layout is False
        assert results.suspect_headings == ()

    def test_unstyled_document_counts_long_centred_titles_the_same_way(self, tmp_path):
        """没有可靠标题的文档：26～40 字的居中标题超出了任务 04「短行」的 25 字上限，按新规则仍是疑似标题；
        降级说明里写明文档里有几处疑似标题。"""
        title = "投标文件格式篇留给投标人填写的空目录页填写说明及注意事项补充规定"
        assert len(title) == 32
        body = fx.text_p(title, CENTER) + fx.text_p(sx.LONG)
        _document, results = sx.load(sx.sample(body, styles=""), tmp_path)

        assert cls(results, 1) == ("heading", None, "low") and results.get(1).by_layout is True
        assert "32 字" in results.get(1).reason
        assert heading_checks_available(_document, results) == (
            "全文没有用标题样式或大纲级别标记的段落；文档里有 1 处没套标题样式的疑似标题（居中的短行，低置信，没算进去）；"
            "标题类检查项需人工确认")

    def test_unavailable_note_counts_both_kinds_of_suspect_headings(self, tmp_path):
        """没有可靠标题的文档里既有手工编号的标题、又有居中的长标题：降级说明两处数目都写。"""
        title = "投标文件格式的填写说明以及需要注意的各项补充规定事项"
        assert len(title) == 26
        body = (
            fx.text_p("第一章 总则") + fx.text_p(sx.LONG)
            + fx.text_p(title, CENTER) + fx.text_p(sx.LONG)
        )
        document, results = sx.load(sx.sample(body, styles=""), tmp_path)

        assert [c.index for c in results.suspect_headings] == [1, 3]
        assert [c.by_layout for c in results.suspect_headings] == [False, True]
        assert heading_checks_available(document, results) == (
            "全文没有用标题样式或大纲级别标记的段落；有 1 段像手工编号的标题（低置信，没算进去）；"
            "另有 1 处没套标题样式的疑似标题（居中的短行，低置信，没算进去）；标题类检查项需人工确认")


# ---------------------------------------------------------------------------
# 归类：反例（长度与句读是硬条件；表内文字、目录条目不算）
# ---------------------------------------------------------------------------

NUMBERED_SENTENCE = "1. 投标人应当按照招标文件的要求编制投标文件，并对其真实性、完整性、准确性负责。"
#: 同一句去掉句读：长度是唯一的硬条件
NUMBERED_LONG_PLAIN = "1. 投标人应当按照招标文件的要求编制投标文件并对其真实性完整性准确性负全部责任不得弄虚作假"
#: 不带编号、没有句读的长句
LONG_PLAIN = "投标人在递交投标文件截止时间前撤回投标文件的应当以书面形式及时通知招标人并说明理由否则后果自负"


class TestNotSuspectHeadings:
    @pytest.mark.parametrize("paragraph, why", [
        (fx.text_p(NUMBERED_SENTENCE, CENTER), "以编号开头的正文长句：有句读"),
        (fx.text_p(NUMBERED_LONG_PLAIN, CENTER), "以编号开头的正文长句：没有句读，但超过 40 字"),
        (fx.text_p(LONG_PLAIN, CENTER), "没有句读但超过 40 字"),
        (fx.text_p("本章由招标人根据国家行业和地方现行标准规范和规程等结合项目具体情况摘录。", CENTER), "以句号收尾的句子"),
        (fx.text_p("招标人（或招标代理机构）法定代表人（或其授权项目负责人）：（签名）", CENTER), "以冒号引出填写的落款行"),
        (fx.text_p("投标文件雷同性分析", '<w:jc w:val="both"/>'), "两端对齐的短行：不是居中，只凭加粗 / 普通排版不算"),
    ])
    def test_centred_body_text_is_not_a_suspect_heading(self, tmp_path, paragraph, why):
        if "超过 40 字" in why:  # 这两例只剩长度一个条件：先确认样本本身没有句读、确实超过上限
            plain = re.search(r"<w:t[^>]*>(.*)</w:t>", paragraph).group(1)
            assert len(plain) > 40 and not any(ch in plain for ch in "，。；：！？,;:!")
        body = fx.text_p("第一章 总则", H1) + fx.text_p(sx.LONG) + paragraph + fx.text_p(sx.LONG)
        _document, results = sx.load(sx.sample(body), tmp_path)

        assert cls(results, 3) == ("body", None, "high"), why
        assert results.get(3).by_layout is False and results.suspect_headings == ()

    def test_numbered_list_line_is_not_a_suspect_heading(self, tmp_path):
        """以编号开头的列举行（「1. 投标人须具备独立法人资格」）没有句读、也在 40 字以内：任务 04 的口径不变——
        文档里有可靠标题时，不居中 / 不加粗的按正文；居中的是带手工编号的低置信标题（任务 04 就有），不是本次新认的那种。"""
        plain = fx.text_p("1. 投标人须具备独立法人资格", '<w:jc w:val="both"/>')
        centred = fx.text_p("1. 投标人须具备独立法人资格", CENTER)
        body = fx.text_p("第一章 总则", H1) + fx.text_p(sx.LONG) + plain + centred + fx.text_p(sx.LONG)
        _document, results = sx.load(sx.sample(body), tmp_path)

        assert cls(results, 3) == ("body", None, "high")
        assert cls(results, 4) == ("heading", 1, "low") and results.get(4).by_layout is False
        assert [c.index for c in results.suspect_headings] == [4]

    def test_bold_left_aligned_short_line_stays_body(self, tmp_path):
        """只凭加粗认不出标题：正文里整段加粗的短句很常见（合成大文档里每几百段就有一段）。"""
        body = fx.text_p("第一章 总则", H1) + fx.text_p(sx.LONG) + fx.text_run_p("特此承诺", "<w:b/>") + fx.text_p(sx.LONG)
        _document, results = sx.load(sx.sample(body), tmp_path)

        assert cls(results, 3) == ("body", None, "high") and results.suspect_headings == ()

    def test_line_break_inside_the_paragraph_is_not_a_heading(self, tmp_path):
        """段内换行的不是「独立成行」：两行居中文字排成的一段更像表头 / 说明。"""
        paragraph = fx.p(fx.r("使用说明") + fx.run("<w:br/>") + fx.r("（请仔细阅读）"), CENTER)
        body = fx.text_p("第一章 总则", H1) + fx.text_p(sx.LONG) + paragraph + fx.text_p(sx.LONG)
        _document, results = sx.load(sx.sample(body), tmp_path)

        assert cls(results, 3) == ("body", None, "high")

    def test_centred_text_inside_a_table_cell_is_table_text(self, tmp_path):
        table = fx.table([fx.tr(fx.tc(fx.text_p("使用说明", CENTER)) + fx.tc(fx.text_p(sx.LONG)))])
        body = fx.text_p("第一章 总则", H1) + table + fx.text_p(sx.LONG)
        _document, results = sx.load(sx.sample(body), tmp_path)

        assert cls(results, 2) == ("table_text", None, "high") and results.get(2).in_table is True
        assert results.suspect_headings == () and "heading" not in results.table_roles

    def test_centred_toc_entries_stay_toc(self, tmp_path):
        """目录标题之后的条目（带页码）按目录算，不当疑似标题；单行「引导点 + 页码」是低置信的目录条目，也不是标题。"""
        def entry(text: str) -> str:
            return fx.p(fx.r(text) + fx.run("<w:tab/>") + fx.r("3"), CENTER)

        body = (
            fx.text_p("目录", CENTER) + entry("使用说明") + entry("第一章 总则") + fx.text_p(sx.LONG)
            + fx.text_p("第二章 评标办法", H1) + fx.text_p("评标办法前附表………12", CENTER) + fx.text_p(sx.LONG)
        )
        _document, results = sx.load(sx.sample(body), tmp_path)

        assert [cls(results, n) for n in (1, 2, 3, 4)] == [("toc", None, "medium"), ("toc", None, "medium"), ("toc", None, "medium"), ("body", None, "high")]
        assert cls(results, 6) == ("toc", None, "low") and results.get(6).by_layout is False
        assert results.suspect_headings == ()


# ---------------------------------------------------------------------------
# 引擎：疑似标题不进正文字体 / 字号 / 行距的范围；标题类检查项的说明里写明有几处
# ---------------------------------------------------------------------------

TITLE_PROPS = sx.FONT_HEI + '<w:b/><w:sz w:val="32"/><w:szCs w:val="32"/>'  # 黑体三号加粗：与正文（宋体四号、固定值 25 磅）都不同


def notes_page(run_props: str = TITLE_PROPS, para_props: str = CENTER + sx.LINE_SINGLE) -> str:
    """「使用说明」页：单独一段、段尾分页。"""
    return with_page_break(fx.text_run_p("使用说明", run_props, para_props))


def document_with(title_page: str):
    return sx.sample(
        fx.text_p("第一章 投标人须知", H1) + fx.text_p(sx.LONG) + title_page
        + fx.text_p(sx.LONG) + fx.text_p("第二章 评标办法", '<w:pStyle w:val="Heading2"/>') + fx.text_p(sx.LONG))


BODY_ITEMS = (
    (("body", "font_names"), ["宋体"]), (("body", "size_half_points"), 28), (("paragraph", "line_spacing"), {"rule": "exact", "pt": 25.0}),
)


class TestEngineScope:
    def test_unstyled_title_page_produces_no_body_violations(self, tmp_path):
        """构造「使用说明」页 + 正文 + 可靠标题：「使用说明」是黑体三号、单倍行距，与正文要求都不同，但它是疑似标题，
        不在正文字体 / 字号 / 行距的范围里——三项都通过、没有违规。"""
        document, results = sx.load(document_with(notes_page()), tmp_path)
        assert [c.index for c in body_classes(results)] == [2, 4, 6]
        assert [c.index for c in heading_classes(results)] == [1, 5]
        assert [c.index for c in suspect_heading_classes(results)] == [3]

        for (group, key), value in BODY_ITEMS:
            one = sx.judge(document, results, sx.item(group, key, value))
            assert one.outcome.status == PASSED, (group, key, one.outcome.coverage_note)
            assert one.outcome.violations == () and one.outcome.violation_count == 0

    def test_same_formatting_in_a_body_paragraph_is_still_reported(self, tmp_path):
        """对照：同样的黑体三号、单倍行距出现在正文段落（两端对齐的长句）上，照常报出，违规在第 3 段。"""
        sentence = fx.text_run_p(sx.LONG, TITLE_PROPS, '<w:jc w:val="both"/>' + sx.LINE_SINGLE)
        document, results = sx.load(document_with(sentence), tmp_path)
        assert [c.index for c in body_classes(results)] == [2, 3, 4, 6]

        for (group, key), value in BODY_ITEMS:
            one = sx.judge(document, results, sx.item(group, key, value))
            assert one.outcome.status == FAILED, (group, key)
            assert [v.paragraph_index for v in one.outcome.violations] == [3]

    def test_heading_item_turned_to_needs_confirmation_mentions_the_suspect_heading(self, tmp_path):
        """文档有可靠标题，但有一处疑似标题：标题大纲级别项判不准、转需人工确认，说明里写明有 1 段。"""
        document, results = sx.load(document_with(notes_page()), tmp_path)

        one = sx.judge(document, results, sx.item("heading", "min_outline_levels", 1))

        assert one.outcome.status == NEEDS_CONFIRMATION and one.outcome.violations == ()
        assert "有 1 段" in one.outcome.coverage_note and "判不准" in one.outcome.coverage_note
        without = sx.load(document_with(fx.text_p(sx.LONG, CENTER)), tmp_path)[1]  # 对照：居中的长句是正文
        assert sx.judge(document, without, sx.item("heading", "min_outline_levels", 1)).outcome.status == PASSED


# ---------------------------------------------------------------------------
# 归类报告
# ---------------------------------------------------------------------------

REPORT_KEYS = {
    "paragraphs", "categories", "main_categories", "confidence", "heading_levels", "heading_levels_low_confidence",
    "table_roles", "cover", "toc", "low_confidence", "unknown", "unavailable", "notes",
}


class TestReport:
    def test_classification_report_is_unchanged_and_lists_the_suspect_among_low_confidence(self, tmp_path):
        _document, results = sx.load(document_with(notes_page()), tmp_path)
        report = classification_report(results)

        assert set(report) == REPORT_KEYS  # 报告的结构不变（任务 04 的口径）
        assert json.dumps(report, ensure_ascii=False)
        assert [(e["index"], e["category"], e["confidence"]) for e in report["low_confidence"]] == [(3, "heading", "low")]
        assert report["heading_levels_low_confidence"]["unknown"] == 1  # 级别看不出的低置信标题
        assert "heading" not in report["unavailable"]

    def test_report_script_lists_suspect_headings(self, tmp_path, capsys):
        from backend.scripts import blind_check_classify_report as report_script

        path = document_with(notes_page()).save(tmp_path / "doc.docx")
        assert report_script.main([str(path)]) == 0
        out = capsys.readouterr().out

        assert "疑似标题（共 1 段" in out and "只凭居中短行认出的 1 段" in out
        listing = out[out.index("疑似标题（共 1 段"):]
        assert "第 3 段｜标题｜-｜低｜「使用说明」" in listing and "疑似标题" in listing
