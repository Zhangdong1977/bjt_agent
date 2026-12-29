"""Generate a structured PDF report for bid review results.

Uses reportlab's built-in CID CJK font ``STSong-Light`` so no external font
file is required — Chinese renders correctly out of the box on any platform.

The single public entry point is :func:`build_review_pdf`. It takes already-
grouped findings (groups MUST be pre-sorted by the caller — we sort here by
section label dictionary order as the canonical chapter order) and returns
PDF bytes.
"""

from __future__ import annotations

import io
import logging
import re
import threading
from datetime import datetime, timezone
from typing import Any
from uuid import uuid4
from zoneinfo import ZoneInfo

from backend.services.review_consolidation.common import hint_kind
from backend.utils.review_report_md import OBSERVATION_CHECK_ITEM
from backend.utils.time_utils import ensure_utc_aware

from reportlab.lib import colors
from reportlab.lib.enums import TA_CENTER
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.cidfonts import UnicodeCIDFont
from reportlab.platypus import (
    BaseDocTemplate,
    Frame,
    KeepTogether,
    LongTable,
    PageTemplate,
    Paragraph,
    Spacer,
    Table,
    TableStyle,
)

logger = logging.getLogger(__name__)

# Built-in CID CJK font — no font file needed. Registered once, idempotent.
CJK_FONT = "STSong-Light"
_font_registered = False
# PDF 构建跑在线程池里（导出接口 run_in_threadpool），注册标志可能被多线程同时检查
_font_lock = threading.Lock()


def _ensure_font() -> None:
    global _font_registered
    if _font_registered:
        return
    with _font_lock:
        if _font_registered:
            return
        try:
            pdfmetrics.registerFont(UnicodeCIDFont(CJK_FONT))
            _font_registered = True
        except Exception:
            # Should not happen with a stock reportlab install, but don't crash
            # the whole export — fall back silently (Latin/CJK may look wrong).
            logger.exception("[pdf_export] register CJK font failed")


# ---- Palette (lightweight, print-friendly) ----------------------------------
_BRAND_RED = colors.HexColor("#D7041A")
_TEXT_DARK = colors.HexColor("#222222")
_TEXT_MUTE = colors.HexColor("#888888")
_LINE = colors.HexColor("#DDDDDD")
_BG_HEADER = colors.HexColor("#F5F5F5")
_BG_RISK = colors.HexColor("#FFF1F0")
_LINK_BLUE = colors.HexColor("#2563EB")

# 风险等级配色（严重红/重要橙/一般绿），前端 OverallReportPanel 使用同一组色值
_HEX_CRITICAL = "#C0392B"
_HEX_MAJOR = "#E67E22"
_HEX_MINOR = "#27AE60"
_SEV_HEX = {"critical": _HEX_CRITICAL, "major": _HEX_MAJOR, "minor": _HEX_MINOR}
_LEVEL_HEX = {"高": _HEX_CRITICAL, "中": _HEX_MAJOR, "低": _HEX_MINOR}

# 总体报告三大风险节之后的章节序号
_CHAPTER_CN = {4: "四", 5: "五", 6: "六", 7: "七", 8: "八", 9: "九", 10: "十", 11: "十一", 12: "十二"}

# Promo banner shown in every page header — links to the review portal.
_PROMO_TEXT = "点我立即开始检查："
_PROMO_URL = "https://check.aibjt.com:30002"


# Display timezone for human-readable timestamps in the report. ``completed_at``
# is stored as tz-aware UTC (see backend/utils/time_utils.py); render it in
# China Standard Time so the PDF matches what users see in the UI. Naive
# datetimes (e.g. the legacy ``datetime.now()`` footer fallback) are treated as
# UTC by ``ensure_utc_aware`` before conversion.
LOCAL_TZ = ZoneInfo("Asia/Shanghai")


def _severity_label(severity: str | None) -> str:
    return {
        "critical": "严重",
        "major": "重要",
        "minor": "一般",
    }.get((severity or "").lower(), "—")


def _fmt_datetime(dt: datetime | None) -> str:
    if not dt:
        return "暂无"
    # reportlab's STSong-Light is CJK; keep zh-CN formatting consistent with UI.
    # Convert from UTC (the storage timezone) to local time before formatting —
    # otherwise the printed time is 8 hours behind for CST users.
    try:
        local = ensure_utc_aware(dt)
        if local is not None:
            local = local.astimezone(LOCAL_TZ)
        return (local or dt).strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        return str(dt)


def _escape(text: object) -> str:
    """Escape XML special chars for Paragraph; None -> em dash."""
    if text is None:
        return "—"
    s = str(text)
    # Paragraph parses inline XML (<b>..</b>, &amp; etc.), so escape ampersand
    # and angle brackets in user content to avoid parse errors.
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


class OutlineParagraph(Paragraph):
    """带 PDF 书签（outline 目录项）的标题段落。

    书签在 ``draw()`` 里注册——draw 只在段落最终落页的那一页执行，因此
    被 KeepTogether/Table 包裹或触发跨页重排后，书签仍指向正确页面。
    ``outline_title`` 传纯文本（不经 _escape / 内联标记转换），作为阅读器
    目录面板里显示的标题。
    """

    def __init__(
        self, text, style, *,
        outline_title: str, outline_level: int, closed: bool = False,
    ):
        super().__init__(text, style)
        self._outline_title = outline_title
        self._outline_level = outline_level
        self._outline_closed = closed

    def draw(self):
        # 每次绘制生成新 key：split 出的副本会复用实例属性，同一 key 的
        # 目标页会互相覆盖
        key = uuid4().hex
        self.canv.bookmarkPage(key)
        self.canv.addOutlineEntry(
            self._outline_title, key, self._outline_level, self._outline_closed,
        )
        super().draw()


def build_review_pdf(
    project_name: str,
    task_completed_at: datetime | None,
    summary: dict,
    groups: list[dict],
    *,
    overall_report: dict | None = None,
    generated_at: datetime | None = None,
    checklist: list[dict] | None = None,
    score_table: dict | None = None,
) -> bytes:
    """Render a structured bid-review report to PDF bytes.

    Args:
        project_name: Project name shown in the header.
        task_completed_at: When the review task finished.
        summary: ``{category_count, check_item_count, risk_item_count}``.
        groups: Each ``dict`` carries ``label`` (section title, already
            stripped of ``.md``), ``is_compliant``, ``non_compliant_count``
            and ``findings`` (list of ReviewResult-like objects/attrs).
            Groups are sorted by ``label`` dictionary order inside.
        overall_report: Optional overall report dict (see
            ``backend/agent/report_agent.py::assemble_report``). When present
            the PDF opens with the overall summary (rating, severity
            distribution, critical/major/minor sections, score items) and the
            per-category details become an appendix; when absent the legacy
            layout is kept.
        generated_at: Override "exported at" timestamp (UTC now by default).
        checklist: 修改清单行（``overall_report.action_checklist.items`` 或
            P0 兜底行，见 ``review_consolidation``）。非空时在三大风险节之后
            渲染"修改清单"章；空/缺省则不出该章（旧任务且无不合规项）。
        score_table: 预估评分表（``overall_report.score_table``）。存在时出
            "预估评分表"章并取代原 3 行"评分项得分摘要"；缺省沿用旧章。

    Returns:
        PDF file as bytes.
    """
    _ensure_font()

    # 裸的 datetime.now() 是服务器本地时间（北京时间），会被 _fmt_datetime 当成 UTC 再加 8 小时
    # （页脚比实际导出时间快 8 小时）；取带时区的 UTC 当前时间
    gen_at = generated_at or datetime.now(timezone.utc)
    buffer = io.BytesIO()

    page_w, page_h = A4
    margin = 18 * mm
    frame = Frame(
        margin, margin + 12 * mm,
        page_w - 2 * margin, page_h - 2 * margin - 24 * mm,
        leftPadding=0, rightPadding=0, topPadding=0, bottomPadding=0,
        id="normal",
    )

    # ---- shared styles ----
    title_style = ParagraphStyle(
        "Title", fontName=CJK_FONT, fontSize=22,
        leading=28, alignment=TA_CENTER, textColor=_BRAND_RED, spaceAfter=6,
    )
    subtitle_style = ParagraphStyle(
        "Subtitle", fontName=CJK_FONT, fontSize=11, leading=16,
        alignment=TA_CENTER, textColor=_TEXT_MUTE, spaceAfter=2,
    )
    h1_style = ParagraphStyle(
        "H1", fontName=CJK_FONT, fontSize=15, leading=20, spaceBefore=14,
        spaceAfter=6, textColor=_BRAND_RED,
    )
    normal_style = ParagraphStyle(
        "Normal", fontName=CJK_FONT, fontSize=10, leading=15, spaceAfter=2,
        textColor=_TEXT_DARK,
    )
    cell_label_style = ParagraphStyle(
        "CellLabel", fontName=CJK_FONT, fontSize=9.5, leading=14,
        textColor=_TEXT_MUTE,
    )
    cell_value_style = ParagraphStyle(
        "CellValue", fontName=CJK_FONT, fontSize=9.5, leading=14,
        textColor=_TEXT_DARK,
    )
    disclaimer_style = ParagraphStyle(
        "Disclaimer", fontName=CJK_FONT, fontSize=9, leading=13,
        textColor=_TEXT_MUTE, spaceBefore=10, spaceAfter=4,
    )
    empty_style = ParagraphStyle(
        "Empty", fontName=CJK_FONT, fontSize=12, leading=18, alignment=TA_CENTER,
        textColor=_TEXT_MUTE, spaceBefore=40,
    )

    def _on_page(canvas, doc):
        canvas.saveState()

        # 打开即显示书签目录面板（文档级 PageMode=UseOutlines，幂等）
        canvas.showOutline()

        # ---- Header: promo banner (clickable), mirrored on every page ----
        header_text = _PROMO_TEXT + _PROMO_URL
        canvas.setFont(CJK_FONT, 8)
        canvas.setFillColor(_LINK_BLUE)
        canvas.drawCentredString(page_w / 2.0, page_h - margin + 2, header_text)
        # Make the drawn text a clickable hyperlink rectangle.
        tw = pdfmetrics.stringWidth(header_text, CJK_FONT, 8)
        hx = page_w / 2.0 - tw / 2.0
        hy = page_h - margin + 2
        canvas.linkURL(
            _PROMO_URL,
            (hx - 2, hy - 2, hx + tw + 2, hy + 8),
            relative=0,
        )
        canvas.setStrokeColor(_LINE)
        canvas.setLineWidth(0.5)
        canvas.line(margin, page_h - margin - 6, page_w - margin, page_h - margin - 6)

        # ---- Footer ----
        canvas.setFont(CJK_FONT, 8)
        canvas.setFillColor(_TEXT_MUTE)
        canvas.drawString(
            margin, margin - 2,
            f"导出于 {_fmt_datetime(gen_at)}",
        )
        canvas.drawRightString(
            page_w - margin, margin - 2,
            f"第 {doc.page} 页",
        )
        canvas.setStrokeColor(_LINE)
        canvas.setLineWidth(0.5)
        canvas.line(margin, margin + 6, page_w - margin, margin + 6)
        canvas.restoreState()

    doc = BaseDocTemplate(
        buffer, pagesize=A4,
        leftMargin=margin, rightMargin=margin,
        topMargin=margin, bottomMargin=margin,
        title=f"标书审查报告 - {project_name}",
    )
    doc.addPageTemplates([
        PageTemplate(id="main", frames=[frame], onPage=_on_page),
    ])

    story: list[Any] = []

    # ---- Title block ----
    story.append(Paragraph("标书审查报告", title_style))
    story.append(Paragraph(
        f"项目名称：{_escape(project_name)}", subtitle_style,
    ))
    story.append(Paragraph(
        f"审查完成时间：{_fmt_datetime(task_completed_at)}", subtitle_style,
    ))
    story.append(Spacer(1, 8))

    # ---- Summary (3-col) ----
    cat = summary.get("category_count", 0)
    total = summary.get("check_item_count", 0)
    risk = summary.get("risk_item_count", 0)
    summary_tbl = Table(
        [[
            Paragraph(f"<b>{cat}</b> 检查大类", cell_value_style),
            Paragraph(f"<b>{total}</b> 检查项总数", cell_value_style),
            Paragraph(f"<b>{risk}</b> 风险项总数", cell_value_style),
        ]],
        colWidths=[(page_w - 2 * margin) / 3.0] * 3,
    )
    summary_tbl.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), _BG_HEADER),
        ("BOX", (0, 0), (-1, -1), 0.5, _LINE),
        ("INNERGRID", (0, 0), (-1, -1), 0.5, _LINE),
        ("ALIGN", (0, 0), (-1, -1), "CENTER"),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("TOPPADDING", (0, 0), (-1, -1), 8),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 8),
    ]))
    story.append(summary_tbl)

    # ---- Overall report: rating + severity distribution (overview) ----
    if overall_report:
        rej = overall_report.get("rejection_risk") or {}
        level = str(rej.get("level") or "低")
        level_hex = _LEVEL_HEX.get(level, "#222222")
        reason = _md_inline(rej.get("reason"))
        story.append(Paragraph(
            f"废标风险评级：<font color='{level_hex}'><b>{_escape(level)}</b></font>"
            + (f"　—　{reason}" if reason else ""),
            ParagraphStyle(
                "LevelLine", parent=normal_style, fontSize=11, leading=16,
                spaceBefore=8,
            ),
        ))
        dist = (overall_report.get("summary") or {}).get("severity_dist") or {}
        story.append(Paragraph(
            "风险等级分布："
            f"<font color='{_HEX_CRITICAL}'><b>严重 {dist.get('critical', 0)} 项</b></font>　"
            f"<font color='{_HEX_MAJOR}'><b>重要 {dist.get('major', 0)} 项</b></font>　"
            f"<font color='{_HEX_MINOR}'><b>一般 {dist.get('minor', 0)} 项</b></font>",
            ParagraphStyle("DistLine", parent=normal_style, fontSize=11, leading=16),
        ))
        failed = (overall_report.get("summary") or {}).get("failed_categories") or []
        if failed:
            story.append(Paragraph(
                f"提示：以下大类子检查未成功，结果可能不完整：{'、'.join(_escape(x) for x in failed)}",
                disclaimer_style,
            ))
        # 检查范围：没勾选的规则这次没有人看（2026-12-05 用户反馈）
        unselected = (overall_report.get("scope") or {}).get("unselected_rules") or []
        if unselected:
            selected_n = len((overall_report.get("scope") or {}).get("selected_rules") or [])
            story.append(Paragraph(
                f"检查范围：本次勾选 {selected_n} 条规则，未勾选 {len(unselected)} 条——"
                f"{'、'.join(_escape(x.get('name') or x.get('code') or '') for x in unselected)}；"
                "这些方面的问题不在本次检查范围内。",
                disclaimer_style,
            ))

    # ---- Disclaimer ----
    story.append(Paragraph(
        "免责声明：检查结果由大模型生成，仅供参考，请谨慎判别！本结果不可作为最终判定是否废标的依据，最终结果以专家实际判别为准。",
        disclaimer_style,
    ))

    # ---- Overall report: risk sections + score items ----
    if overall_report:
        if overall_report.get("degraded"):
            story.append(Paragraph(
                "提示：本次总体报告的精简描述生成失败，已降级为原始结论摘录。",
                disclaimer_style,
            ))

        section_specs = [
            ("critical", "一、严重风险", _HEX_CRITICAL),
            ("major", "二、重要风险", _HEX_MAJOR),
            ("minor", "三、一般风险", _HEX_MINOR),
        ]
        sections = overall_report.get("risk_sections") or {}
        for sev, title, hexcolor in section_specs:
            head_style = ParagraphStyle(
                f"H2_{sev}", fontName=CJK_FONT, fontSize=14, leading=19,
                spaceBefore=12, spaceAfter=4, textColor=colors.HexColor(hexcolor),
            )
            story.append(OutlineParagraph(
                title, head_style, outline_title=title, outline_level=0,
            ))
            entries = sections.get(sev) or []
            if not entries:
                story.append(Paragraph("无。", normal_style))
                continue
            for e in entries:
                head = (
                    f"<font color='{hexcolor}'><b>"
                    f"{_escape(e.get('rule_doc'))}（{e.get('count')} 项）"
                    f"</b></font>"
                )
                if sev == "critical" and e.get("rejection_related"):
                    head += (
                        f"　<font color='{_HEX_CRITICAL}'><b>〔涉及废标条款〕</b></font>"
                    )
                story.append(Paragraph(head, normal_style))
                story.append(Paragraph(_md_inline(e.get("summary") or "—"), normal_style))

        # 三大风险节之后的章节按实际出现顺序编号（四、五、…）
        chapter_no = 4
        coverage = overall_report.get("requirement_coverage")
        if isinstance(coverage, dict) and coverage.get("items"):
            chapter_title = f"{_CHAPTER_CN[chapter_no]}、要求覆盖对照表"
            story.append(OutlineParagraph(
                chapter_title, h1_style,
                outline_title=chapter_title, outline_level=0,
            ))
            story.append(Paragraph(_coverage_summary_text(coverage), normal_style))
            if coverage.get("note"):
                story.append(Paragraph(_escape(coverage["note"]), disclaimer_style))
            story.append(_coverage_table(coverage, page_w, margin))
            chapter_no += 1

        checklist_rows = [r for r in (checklist or []) if isinstance(r, dict)]
        if checklist_rows:
            chapter_title = f"{_CHAPTER_CN[chapter_no]}、修改清单"
            story.append(OutlineParagraph(
                chapter_title, h1_style,
                outline_title=chapter_title, outline_level=0,
            ))
            story.append(_checklist_table(checklist_rows, page_w, margin))
            chapter_no += 1

        score_rows = [r for r in ((score_table or {}).get("rows") or []) if isinstance(r, dict)]
        score_items = overall_report.get("score_items") or []
        if score_rows:
            chapter_title = f"{_CHAPTER_CN[chapter_no]}、预估评分表"
            story.append(OutlineParagraph(
                chapter_title, h1_style,
                outline_title=chapter_title, outline_level=0,
            ))
            for note in _score_table_notes(score_table):
                story.append(Paragraph(note, disclaimer_style))
            story.append(_score_table(score_table, score_rows, page_w, margin))
            chapter_no += 1
        elif score_items:
            # 旧任务（schema_version=1，没有 score_table）沿用原 3 行大类级摘要
            chapter_title = f"{_CHAPTER_CN[chapter_no]}、评分项得分摘要"
            story.append(OutlineParagraph(
                chapter_title, h1_style,
                outline_title=chapter_title, outline_level=0,
            ))
            head_row = [
                Paragraph("<b>评分项</b>", cell_value_style),
                Paragraph("<b>满分</b>", cell_value_style),
                Paragraph("<b>预估得分</b>", cell_value_style),
                Paragraph("<b>说明</b>", cell_value_style),
            ]
            rows: list[list[Any]] = [head_row]
            for it in score_items:
                rows.append([
                    Paragraph(_escape(it.get("name") or it.get("code")), cell_value_style),
                    Paragraph(_fmt_score(it.get("full_score")), cell_value_style),
                    Paragraph(_fmt_score(it.get("estimated_score")), cell_value_style),
                    Paragraph(_md_inline(it.get("note") or "—"), cell_value_style),
                ])
            content_w = page_w - 2 * margin
            score_tbl = Table(
                rows, colWidths=[content_w * 0.30, content_w * 0.12, content_w * 0.14, content_w * 0.44],
            )
            score_tbl.setStyle(TableStyle([
                ("BACKGROUND", (0, 0), (-1, 0), _BG_HEADER),
                ("BOX", (0, 0), (-1, -1), 0.5, _LINE),
                ("INNERGRID", (0, 0), (-1, -1), 0.5, _LINE),
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("ALIGN", (1, 0), (2, -1), "CENTER"),
                ("LEFTPADDING", (0, 0), (-1, -1), 6),
                ("RIGHTPADDING", (0, 0), (-1, -1), 6),
                ("TOPPADDING", (0, 0), (-1, -1), 5),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
            ]))
            story.append(score_tbl)
            chapter_no += 1

        hints = [h for h in (overall_report.get("hints") or []) if isinstance(h, dict)]
        if hints:
            chapter_title = f"{_CHAPTER_CN[chapter_no]}、补充提示"
            story.append(OutlineParagraph(
                chapter_title, h1_style,
                outline_title=chapter_title, outline_level=0,
            ))
            story.append(Paragraph(
                "这些不是查出来的问题：「其他观察」是子代理顺带注意到的、不属于本规则范围的事；"
                "「预检提示」是程序扫出来、报告没有覆盖到的线索。请人工对照原件确认。",
                disclaimer_style,
            ))
            story.append(_hints_table(hints, page_w, margin))
            chapter_no += 1

        story.append(OutlineParagraph(
            "附录：各大类检查明细", h1_style,
            outline_title="附录：各大类检查明细", outline_level=0,
        ))

    # ---- Body: one section per check category (dict order) ----
    sorted_groups = sorted(
        groups,
        key=lambda g: (g.get("label") or "").lower(),
    )
    # 有总体报告时各大类是"附录"的下级书签，旧版式里则是顶级章节
    cat_outline_level = 1 if overall_report else 0

    if not sorted_groups:
        story.append(Paragraph("暂无审查结果。", empty_style))

    for g in sorted_groups:
        label = g.get("label") or "未分类"
        is_compliant = bool(g.get("is_compliant"))
        non_compliant = int(g.get("non_compliant_count") or 0)
        findings = g.get("findings") or []

        section_flow: list[Any] = []
        section_flow.append(OutlineParagraph(
            _escape(label), h1_style,
            outline_title=label, outline_level=cat_outline_level, closed=True,
        ))
        status_text = (
            "状态：全部合规" if is_compliant
            else f"状态：存在风险项（{non_compliant} 个）"
        )
        section_flow.append(Paragraph(status_text, normal_style))

        if not findings:
            section_flow.append(Paragraph("本大项下无检查明细。", normal_style))
        else:
            for idx, f in enumerate(findings, start=1):
                card = _finding_card(
                    f, idx,
                    cell_label_style, cell_value_style,
                    page_w - 2 * margin,
                    outline_level=cat_outline_level + 1,
                )
                section_flow.append(Spacer(1, 4))
                section_flow.append(KeepTogether(card))

        # Group header + at least its first card stay together where possible.
        story.append(Spacer(1, 6))
        # KeepTogether the heading + status to avoid orphaned section title.
        head_block = KeepTogether(section_flow[:2])
        story.append(head_block)
        story.extend(section_flow[2:])

    doc.build(story)
    return buffer.getvalue()


def _fmt_score(value: Any) -> str:
    """Format a score number; None / unparsable -> em dash."""
    if value is None:
        return "—"
    try:
        f = float(value)
        return f"{f:g}"
    except (TypeError, ValueError):
        return _escape(value)


def _num_or_none(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _truncate_pdf(text: Any, limit: int) -> str:
    s = str(text or "").strip()
    return s if len(s) <= limit else s[:limit] + "…"


def _norm_cmp(text: Any) -> str:
    return re.sub(r"[\s\*\`~_]+", "", str(text or ""))


def _pages_text(pages: Any) -> str:
    if not isinstance(pages, list):
        return ""
    nums = [str(p) for p in pages if isinstance(p, int) and not isinstance(p, bool) and p > 0]
    return f"第 {'、'.join(nums)} 页" if nums else ""


# ---- 修改清单 / 预估评分表（长表：repeatRows 表头逐页重复，splitInRow 防超高行） ----

# 单元格文本上限：列宽固定，上限保证单行高度远小于页框（行是原子单位，超高即 LayoutError）
_CHECKLIST_PROBLEM_MAX = 300
_CHECKLIST_FIX_MAX = 300
_SCORE_REASON_MAX = 160

_SCORE_STATUS_LABELS = {
    "estimated": "已评估",
    "risk": "有风险",
    "unquantified": "无法量化",
    "unassessed": "未评估",
    "not_applicable": "不适用",
}


def _checklist_table(items: list[dict], page_w: float, margin: float) -> LongTable:
    """修改清单表：序号 / 等级 / 位置 / 问题 / 修改建议 / 来源.

    只出主行；同组的其余行折进主行的"另 N 条同类"（归组只标记不删除，明细在附录）。
    """
    cell = ParagraphStyle("ChecklistCell", fontName=CJK_FONT, fontSize=8.5, leading=12)
    cell_center = ParagraphStyle("ChecklistCellCenter", parent=cell, alignment=TA_CENTER)
    rows: list[list[Any]] = [[
        Paragraph(f"<b>{t}</b>", cell_center)
        for t in ("序号", "等级", "位置", "问题", "修改建议", "来源")
    ]]

    members_by_group: dict[str, list[dict]] = {}
    for r in items:
        if not r.get("group_primary", True) and r.get("group_id"):
            members_by_group.setdefault(r["group_id"], []).append(r)

    for r in items:
        if not r.get("group_primary", True):
            continue
        # 等级
        sev_hex = _SEV_HEX.get(str(r.get("severity") or "").lower())
        sev_text = _severity_label(r.get("severity"))
        sev_para = (
            f"<font color='{sev_hex}'><b>{sev_text}</b></font>" if sev_hex else _escape(sev_text)
        )
        marks = []
        if r.get("rejection_related"):
            marks.append("涉废标")
        if r.get("needs_confirmation"):
            marks.append("待确认")
        if r.get("hint"):
            marks.append("预检提示" if r.get("hint") == "precheck" else "其他观察")
        if marks:
            sev_para += "<br/>" + "、".join(marks)
        # 位置
        loc = r.get("location") or {}
        loc_lines = [_pages_text(loc.get("pages")) or "—"]
        doc = _truncate_pdf(loc.get("doc"), 30)
        if doc:
            loc_lines.append(_md_inline(doc))
        # 问题：标题 + 说明；P0 行的标题就是说明的第一句，不重复出
        title = str(r.get("title") or "").strip()
        problem = _truncate_pdf(r.get("problem"), _CHECKLIST_PROBLEM_MAX)
        title_core = title.rstrip("…")
        title_dup = bool(title_core) and _norm_cmp(problem).startswith(_norm_cmp(title_core))
        body = _md_inline(problem) if problem else "—"
        if title and not title_dup:
            body = f"<b>{_md_inline(title)}</b><br/>{body}"
        members = members_by_group.get(r.get("group_id") or "", [])
        if members:
            codes = "、".join(sorted({str(m.get("rule_code") or "") for m in members}))
            body += f"<br/><font color='#888888'>另 {len(members)} 条同类（{_escape(codes)}），见附录明细</font>"
        # 修改建议
        fix = _truncate_pdf(r.get("fix"), _CHECKLIST_FIX_MAX)
        if not fix and r.get("parent_suggestion"):
            fix = "（整项建议）" + _truncate_pdf(r.get("parent_suggestion"), _CHECKLIST_FIX_MAX - 6)
        # 来源
        check_no = r.get("check_no")
        source = _escape(r.get("rule_code") or "—")
        if isinstance(check_no, int) and 1 <= check_no < 90:
            source += f"<br/>检查项 {check_no}"
        rows.append([
            Paragraph(_escape(r.get("seq") if r.get("seq") is not None else "—"), cell_center),
            Paragraph(sev_para, cell_center),
            Paragraph("<br/>".join(loc_lines), cell),
            Paragraph(body, cell),
            Paragraph(_md_inline(fix) if fix else "—", cell),
            Paragraph(source, cell),
        ])

    content_w = page_w - 2 * margin
    fractions = (0.06, 0.10, 0.14, 0.355, 0.24, 0.105)
    return _long_table(rows, fractions, page_w, margin)


def _long_table(
    rows: list[list[Any]], fractions: tuple[float, ...], page_w: float, margin: float
) -> LongTable:
    """清单类的长表：表头逐页重复，单行超高时允许拆到下一页（LayoutError 的老坑）."""
    content_w = page_w - 2 * margin
    tbl = LongTable(
        rows, colWidths=[content_w * f for f in fractions],
        repeatRows=1, splitByRow=1, splitInRow=1,
    )
    tbl.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), _BG_HEADER),
        ("BOX", (0, 0), (-1, -1), 0.5, _LINE),
        ("INNERGRID", (0, 0), (-1, -1), 0.3, _LINE),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("ALIGN", (0, 0), (1, -1), "CENTER"),
        ("LEFTPADDING", (0, 0), (-1, -1), 4),
        ("RIGHTPADDING", (0, 0), (-1, -1), 4),
        ("TOPPADDING", (0, 0), (-1, -1), 3),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
    ]))
    return tbl


_COVERAGE_STANDARD_MAX = 400
_HINT_TEXT_MAX = 300


def _coverage_summary_text(coverage: dict) -> str:
    s = coverage.get("summary") or {}
    unchecked = int(s.get("unchecked") or 0)
    text = (
        f"对照「{_escape(coverage.get('source') or '评标办法')}」共 {s.get('total', 0)} 条评审因素："
        f"有问题 {s.get('issue', 0)} 条，未报问题 {s.get('ok', 0)} 条，未检查 {unchecked} 条"
    )
    if unchecked:
        parts = []
        if s.get("unselected"):
            parts.append(f"规则未勾选 {s['unselected']}")
        if s.get("no_rule"):
            parts.append(f"没有对应的检查规则 {s['no_rule']}")
        if s.get("failed"):
            parts.append(f"规则未查成 {s['failed']}")
        if parts:
            text += "（" + "、".join(parts) + "）"
    return text + "。"


def _coverage_table(coverage: dict, page_w: float, margin: float) -> LongTable:
    """要求覆盖对照表：条款号 / 评审阶段 / 评审因素 / 评审标准 / 负责规则 / 核对情况."""
    from backend.services.review_coverage import status_label

    cell = ParagraphStyle("CoverageCell", fontName=CJK_FONT, fontSize=8.5, leading=12)
    cell_center = ParagraphStyle("CoverageCellCenter", parent=cell, alignment=TA_CENTER)
    rows: list[list[Any]] = [[
        Paragraph(f"<b>{t}</b>", cell_center)
        for t in ("条款号", "评审阶段", "评审因素", "评审标准", "负责规则", "核对情况")
    ]]
    for it in coverage.get("items") or []:
        if not isinstance(it, dict):
            continue
        unselected = set(it.get("unselected") or [])
        codes = [
            _escape(c) + ("<br/>（未勾选）" if c in unselected else "")
            for c in (it.get("rules") or [])
        ]
        label = status_label(it)
        if it.get("status") == "issue":
            color = _SEV_HEX.get(str(it.get("max_severity") or "").lower())
        elif it.get("status") == "ok":
            color = _HEX_MINOR
        else:
            color = "#888888"
        status_para = (
            f"<font color='{color}'><b>{_escape(label)}</b></font>" if color else _escape(label)
        )
        rows.append([
            Paragraph(_escape(it.get("no") or "—"), cell_center),
            Paragraph(_escape(it.get("stage") or "—"), cell),
            Paragraph(_escape(it.get("factor") or "—"), cell),
            Paragraph(
                _escape(_truncate_pdf(it.get("standard") or "", _COVERAGE_STANDARD_MAX)) or "—", cell
            ),
            Paragraph("<br/>".join(codes) or "—", cell),
            Paragraph(status_para, cell),
        ])
    return _long_table(rows, (0.07, 0.11, 0.17, 0.33, 0.12, 0.20), page_w, margin)


def _hints_table(hints: list[dict], page_w: float, margin: float) -> LongTable:
    """补充提示表：种类 / 规则 / 等级 / 内容 / 处理建议."""
    cell = ParagraphStyle("HintCell", fontName=CJK_FONT, fontSize=8.5, leading=12)
    cell_center = ParagraphStyle("HintCellCenter", parent=cell, alignment=TA_CENTER)
    rows: list[list[Any]] = [[
        Paragraph(f"<b>{t}</b>", cell_center)
        for t in ("种类", "规则", "等级", "内容", "处理建议")
    ]]
    for h in hints:
        kind = "预检提示" if h.get("kind") == "precheck" else "其他观察"
        sev_hex = _SEV_HEX.get(str(h.get("severity") or "").lower())
        sev_text = _severity_label(h.get("severity"))
        body = _md_inline(_truncate_pdf(h.get("problem"), _HINT_TEXT_MAX)) or "—"
        title = str(h.get("title") or "").strip()
        if title and not _norm_cmp(h.get("problem")).startswith(_norm_cmp(title)):
            body = f"<b>{_md_inline(title)}</b><br/>{body}"
        if h.get("location_text"):
            body += f"<br/><font color='#888888'>{_escape(_truncate_pdf(h.get('location_text'), 80))}</font>"
        if h.get("needs_confirmation"):
            body += "<br/><font color='#888888'>未经 AI 核实，请人工确认</font>"
        rule = _escape(h.get("rule_code") or "—")
        if h.get("rule_name"):
            rule += "<br/>" + _escape(_truncate_pdf(h.get("rule_name"), 24))
        rows.append([
            Paragraph(kind, cell_center),
            Paragraph(rule, cell),
            Paragraph(
                f"<font color='{sev_hex}'><b>{sev_text}</b></font>" if sev_hex else _escape(sev_text),
                cell_center,
            ),
            Paragraph(body, cell),
            Paragraph(_md_inline(_truncate_pdf(h.get("fix"), _HINT_TEXT_MAX)) or "—", cell),
        ])
    return _long_table(rows, (0.10, 0.13, 0.08, 0.41, 0.28), page_w, margin)


def _score_table_notes(score_table: dict) -> list[str]:
    notes: list[str] = []
    status = str(score_table.get("ledger_status") or "")
    ledger = score_table.get("ledger") or {}
    if status == "incomplete" or (status == "reused" and ledger.get("balanced") is False):
        notes.append("提示：评分办法提取可能不完整，合计仅供参考。")
    if score_table.get("mode") == "category":
        notes.append("提示：未能按招标文件评分办法逐项对账，以下为按检查大类给出的预估。")
    totals = score_table.get("totals") or {}
    if totals:
        notes.append(
            f"已评估：预估 {_fmt_score(totals.get('estimated_low'))}–"
            f"{_fmt_score(totals.get('estimated_high'))} 分 / 满分 "
            f"{_fmt_score(totals.get('evaluated_full'))} 分；其中 "
            f"{_fmt_score(totals.get('unquantified_full'))} 分无法量化；未评估 "
            f"{_fmt_score(totals.get('unassessed_full'))} 分。"
        )
    notes.append("预估得分由大模型依据投标文件现状估算，仅供参考，最终以评委评审为准。")
    return notes


def _score_band(row: dict) -> str:
    status = row.get("status")
    if status == "estimated":
        return _fmt_score(row.get("estimated"))
    if status == "risk":
        low, high = _num_or_none(row.get("low")), _num_or_none(row.get("high"))
        return f"{low:g}–{high:g}" if low is not None and high is not None else "—"
    return "—"


def _score_loss(row: dict) -> str:
    status = row.get("status")
    full = _num_or_none(row.get("full_score"))
    if full is None:
        return "—"
    low, high = _num_or_none(row.get("low")), _num_or_none(row.get("high"))
    if status in ("estimated", "risk") and low is not None and high is not None:
        loss_lo, loss_hi = full - high, full - low
        return f"{loss_lo:g}" if loss_lo == loss_hi else f"{loss_lo:g}–{loss_hi:g}"
    if status == "unquantified":
        return f"0–{full:g}"
    return "—"


def _score_table(score_table: dict, rows: list[dict], page_w: float, margin: float) -> LongTable:
    """预估评分表：按评分大类分组、每组小计、末尾合计。"""
    cell = ParagraphStyle("ScoreCell", fontName=CJK_FONT, fontSize=8.5, leading=12)
    cell_center = ParagraphStyle("ScoreCellCenter", parent=cell, alignment=TA_CENTER)
    head = [Paragraph(f"<b>{t}</b>", cell_center) for t in (
        "评分项", "满分", "预估得分", "预估失分", "状态", "依据", "可挽回",
    )]
    data: list[list[Any]] = [head]
    style: list[tuple] = [
        ("BACKGROUND", (0, 0), (-1, 0), _BG_HEADER),
        ("BOX", (0, 0), (-1, -1), 0.5, _LINE),
        ("INNERGRID", (0, 0), (-1, -1), 0.3, _LINE),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("ALIGN", (1, 0), (2, -1), "CENTER"),
        ("ALIGN", (4, 0), (4, -1), "CENTER"),
        ("ALIGN", (6, 0), (6, -1), "CENTER"),
        ("LEFTPADDING", (0, 0), (-1, -1), 4),
        ("RIGHTPADDING", (0, 0), (-1, -1), 4),
        ("TOPPADDING", (0, 0), (-1, -1), 3),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
    ]

    grouped: dict[str, list[dict]] = {}
    for r in rows:
        grouped.setdefault(str(r.get("group") or "未分组") or "未分组", []).append(r)

    def _sum(rs: list[dict], field: str) -> float | None:
        values = [v for v in (_num_or_none(r.get(field)) for r in rs) if v is not None]
        return sum(values) if values else None

    def _band(low: float | None, high: float | None) -> str:
        if low is None or high is None:
            return "—"
        return f"{low:g}" if low == high else f"{low:g}–{high:g}"

    for group_name, rs in grouped.items():
        r0 = len(data)
        head_text = (
            f"<b>{_escape(group_name)}</b>　满分 {_fmt_score(_sum(rs, 'full_score'))}"
        )
        data.append([Paragraph(head_text, cell)] + [""] * 6)
        style.append(("SPAN", (0, r0), (-1, r0)))
        style.append(("BACKGROUND", (0, r0), (-1, r0), _BG_HEADER))
        for r in rs:
            checked = "、".join(r.get("checked_by") or [])
            reason = _truncate_pdf(r.get("reason"), _SCORE_REASON_MAX)
            basis = _md_inline(reason) if reason else "—"
            if checked:
                basis += f"<br/><font color='#888888'>依据检查：{_escape(checked)}</font>"
            data.append([
                Paragraph(f"{_escape(r.get('no') or '')} {_escape(r.get('title') or '—')}".strip(), cell),
                Paragraph(_fmt_score(r.get("full_score")), cell_center),
                Paragraph(_score_band(r), cell_center),
                Paragraph(_score_loss(r), cell_center),
                Paragraph(_SCORE_STATUS_LABELS.get(str(r.get("status") or ""), "—"), cell_center),
                Paragraph(basis, cell),
                Paragraph(_fmt_score(r.get("recoverable")), cell_center),
            ])
        r1 = len(data)
        evaluated = [r for r in rs if r.get("status") in ("estimated", "risk")]
        data.append([
            Paragraph(f"<b>{_escape(group_name)} 小计</b>", cell), "",
            Paragraph(f"<b>{_band(_sum(evaluated, 'low'), _sum(evaluated, 'high'))}</b>", cell_center),
            "", "", "",
        ])
        style.append(("SPAN", (0, r1), (1, r1)))
        style.append(("BACKGROUND", (0, r1), (-1, r1), _BG_HEADER))

    totals = score_table.get("totals") or {}
    if totals:
        rt = len(data)
        data.append([
            Paragraph("<b>合计</b>", cell), "",
            Paragraph(
                f"<b>{_band(_num_or_none(totals.get('estimated_low')), _num_or_none(totals.get('estimated_high')))}</b>",
                cell_center,
            ),
            "", "", "", "",
        ])
        style.append(("SPAN", (0, rt), (1, rt)))
        style.append(("BACKGROUND", (0, rt), (-1, rt), colors.HexColor("#EEEEEE")))

    content_w = page_w - 2 * margin
    fractions = (0.26, 0.08, 0.11, 0.11, 0.10, 0.26, 0.08)
    tbl = LongTable(
        data, colWidths=[content_w * f for f in fractions],
        repeatRows=1, splitByRow=1, splitInRow=1,
    )
    tbl.setStyle(TableStyle(style))
    return tbl


def _lead_text(text: Any, limit: int = 40) -> str:
    """提示性明细卡片头的起头文字：去掉 markdown 强调标记，取第一句，太长就截断."""
    s = re.sub(r"[*`]+", "", str(text or ""))
    s = re.sub(r"\s+", " ", s).strip(" #>|-\t")
    if len(s) <= limit:
        return s or "—"
    cut = max(s.find(mark, 8, limit) for mark in "。；，,；:：")
    return (s[:cut] if cut > 0 else s[:limit]) + "…"


def _finding_card(
    finding: Any,
    idx: int,
    label_style: ParagraphStyle,
    value_style: ParagraphStyle,
    content_width: float,
    outline_level: int | None = None,
) -> Table:
    """Render one finding as a single-column card (label/value rows).

    ``outline_level`` 非空时卡片头行同时注册一条检查项级 PDF 书签。
    """
    check_item = _get(finding, "check_item_name") or _get(finding, "requirement_key") or "—"
    is_compliant = bool(_get(finding, "is_compliant"))
    severity = _get(finding, "severity")
    page = _get(finding, "location_page")
    line = _get(finding, "location_line")
    requirement = _get(finding, "requirement_content")
    bid = _get(finding, "bid_content")
    explanation = _get(finding, "explanation")
    suggestion = _get(finding, "suggestion")

    if hint_kind(check_item):
        # 提示性明细（其他观察 / 预检提示）：卡片头写种类和这一条的起头文字，不占书签——
        # 一个大类下常有十几条「其他观察」，每条一个同名书签会把目录刷屏（「补充提示」章另有汇总）
        kind_label = "其他观察" if check_item == OBSERVATION_CHECK_ITEM else "预检提示"
        header_para = Paragraph(
            f"{kind_label} {idx}：{_escape(_lead_text(explanation or requirement or check_item))}",
            value_style,
        )
    else:
        compliance_text = "合规" if is_compliant else "不合规"
        header = (
            f"检查项 {_escape(idx)}：{_escape(check_item)}"
            f"　|　合规性：{_escape(compliance_text)}"
            + ("" if is_compliant else f"（{_severity_label(severity)}）")
        )
        if outline_level is not None:
            header_para = OutlineParagraph(
                header, value_style,
                outline_title=f"检查项 {idx}：{check_item}",
                outline_level=outline_level,
            )
        else:
            header_para = Paragraph(header, value_style)

    rows: list[list[Any]] = [[header_para]]

    # Location row
    if page is not None or line is not None:
        loc_parts = []
        if page is not None:
            loc_parts.append(f"第 {_escape(page)} 页")
        if line is not None:
            loc_parts.append(f"第 {_escape(line)} 行")
        rows.append([Paragraph(
            f"<b>位置</b>：{' '.join(loc_parts)}", value_style,
        )])

    if requirement:
        rows.extend(_md_kv_rows("依据要求", requirement, value_style, content_width))
    if bid:
        rows.extend(_md_kv_rows("投标内容", bid, value_style, content_width))
    if explanation:
        rows.extend(_md_kv_rows("问题描述", explanation, value_style, content_width))
    if suggestion:
        rows.extend(_md_kv_rows("修改建议", suggestion, value_style, content_width))

    # splitInRow：md 表格分块（_MD_TABLE_CHUNK_ROWS）只按行数分块，单元格文本长时分块
    # 整体可能超过一页（2026-09-01 生产 LayoutError：11 行×5 列业绩核对表 724pt >
    # 页框 671.8pt）。卡片表的行是原子单位，默认只在行间分页，必须允许行内继续分页。
    tbl = Table(rows, colWidths=[content_width], splitInRow=1)
    style = TableStyle([
        ("BOX", (0, 0), (-1, -1), 0.5, _LINE),
        ("INNERGRID", (0, 0), (-1, -1), 0.3, _LINE),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("LEFTPADDING", (0, 0), (-1, -1), 8),
        ("RIGHTPADDING", (0, 0), (-1, -1), 8),
        ("TOPPADDING", (0, 0), (-1, -1), 5),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
        # Header row tinted; risk cards tinted red.
        ("BACKGROUND", (0, 0), (0, 0),
         _BG_RISK if not is_compliant else _BG_HEADER),
    ])
    tbl.setStyle(style)
    return tbl


def _chunk_text(text: str, limit: int = 1200) -> list[str]:
    """Split over-long text into page-safe chunks (each renders well below one frame).

    Single table rows taller than one page frame raise reportlab LayoutError
    (rows are atomic and cannot split) — seen with A009 findings whose
    ``requirement_content`` embeds the full rejection-clause list (~2700 chars
    ≈ 900pt tall). Splitting into ~1200-char chunks keeps every row ≈30 lines
    and lets the table split at row boundaries.
    """
    text = text or ""
    if len(text) <= limit:
        return [text] if text else []
    chunks: list[str] = []
    rest = text
    while rest:
        if len(rest) <= limit:
            chunks.append(rest)
            break
        cut = rest.rfind("\n", 0, limit)
        if cut < limit // 2:
            cut = limit
        chunks.append(rest[:cut])
        rest = rest[cut:].lstrip("\n")
    return chunks


# ---- 轻量 Markdown 渲染（findings 字段是 md 文本，PDF 里不能裸输出标记） ----
# 只覆盖子 agent 输出里实际出现的语法：加粗/斜体/行内代码/删除线/链接、
# 标题、无序/有序列表、代码块、表格。分块行渲染，天然兼容超长字段分块。

# 嵌套 md 表格每块的行数上限（防止单块行高超过页框，同 _chunk_text 的动机）
_MD_TABLE_CHUNK_ROWS = 12


def _md_inline(text: str) -> str:
    """Markdown 行内标记 → reportlab 段落标记（先转义，用户内容不会注入标签）."""
    t = _escape(text)
    # 招标表单原文常带 ____（4 连以上下划线的空格填写线），不是加粗标记；
    # 先摘出防止被下面的 __ 规则两两配对成 <b>（2026-11-16 五虎山任务导出
    # 500：空格线加粗跨越反引号收尾，与 <font> 交叉嵌套致 paraparser 抛错）。
    blanks: list[str] = []

    def _stash_blank(m: re.Match) -> str:
        blanks.append(m.group(0))
        return f"\x00{len(blanks) - 1}\x00"

    t = re.sub(r"_{4,}", _stash_blank, t)
    t = re.sub(r"\*\*\*(.+?)\*\*\*", r"<b><i>\1</i></b>", t)
    t = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", t)
    t = re.sub(r"__(.+?)__", r"<b>\1</b>", t)

    def _italic(m: re.Match) -> str:
        inner = m.group(1)
        # 首尾必须是字母/汉字才视为强调，避免把 "2*3 与 4*6" 这类算式误转斜体
        if inner and re.match(r"[A-Za-z\u4e00-\u9fff]", inner) and re.search(r"[A-Za-z\u4e00-\u9fff]$", inner):
            return f"<i>{inner}</i>"
        return m.group(0)

    t = re.sub(r"\*([^*\n]{1,80}?)\*", _italic, t)
    t = re.sub(r"~~(.+?)~~", r"<strike>\1</strike>", t)
    t = re.sub(r"`([^`]+)`", r'<font face="Courier">\1</font>', t)
    t = re.sub(r"\[([^\]]+)\]\(([^)\s]+)\)", r"\1（\2）", t)
    t = re.sub(r"\x00(\d+)\x00", lambda m: blanks[int(m.group(1))], t)
    return _balance_markup(t)


# _md_inline 只生成这四种标签（font 带属性），配平器只需识别它们
_INLINE_TAG_RE = re.compile(r"</?(?:b|i|strike|font)\b[^>]*>", re.IGNORECASE)


def _balance_markup(t: str) -> str:
    """把顺序正则替换可能产生的交叉/未闭合标签重排成合法嵌套。

    各替换自身成对，但 md 标记互相跨越时整体可交叉（如 ``A **B` C**`` 生成
    ``<font>A <b>B</font> C</b>``），reportlab paraparser 遇到直接抛
    ValueError 使整个导出 500。策略：闭合标签比栈顶更深时先闭外层再闭目标
    （格式可能早收一个词，可接受）；无对应开标签的闭合标签丢弃；结尾补齐。
    """
    out: list[str] = []
    stack: list[str] = []
    pos = 0
    for m in _INLINE_TAG_RE.finditer(t):
        out.append(t[pos:m.start()])
        token = m.group(0)
        name = re.match(r"</?(\w+)", token).group(1).lower()
        if token.startswith("</"):
            if name in stack:
                while stack and stack[-1] != name:
                    out.append(f"</{stack.pop()}>")
                stack.pop()
                out.append(token)
            # 没有开标签的孤儿闭合标签：丢弃
        else:
            stack.append(name)
            out.append(token)
        pos = m.end()
    out.append(t[pos:])
    while stack:
        out.append(f"</{stack.pop()}>")
    return "".join(out)


def _md_blocks(text: str) -> list[tuple[str, Any]]:
    """把 md 文本切成 (类型, 内容) 块：p/h/li/num/code/table."""
    lines = text.splitlines()
    blocks: list[tuple[str, Any]] = []
    i = 0
    while i < len(lines):
        s = lines[i].strip()
        if not s or re.fullmatch(r"-{3,}|\*{3,}", s):
            i += 1
            continue
        if s.startswith("|"):
            j = i
            tbl: list[str] = []
            while j < len(lines) and lines[j].strip().startswith("|"):
                tbl.append(lines[j].strip())
                j += 1
            blocks.append(("table", tbl))
            i = j
            continue
        if s.startswith("```"):
            j = i + 1
            code: list[str] = []
            while j < len(lines) and not lines[j].strip().startswith("```"):
                code.append(lines[j])
                j += 1
            blocks.append(("code", "\n".join(code)))
            i = j + 1
            continue
        m = re.match(r"^#{1,6}\s+(.*)$", s)
        if m:
            blocks.append(("h", m.group(1)))
            i += 1
            continue
        if re.match(r"^[-*+]\s+\S", s):
            blocks.append(("li", re.sub(r"^[-*+]\s+", "", s)))
            i += 1
            continue
        m = re.match(r"^(\d+)[.、)）]\s*(\S.*)$", s)
        if m:
            blocks.append(("num", f"{m.group(1)}. {m.group(2)}"))
            i += 1
            continue
        blocks.append(("p", s))
        i += 1
    return blocks


def _md_table_rows(
    tbl_lines: list[str],
    value_style: ParagraphStyle,
    content_width: float,
) -> list[list[Any]]:
    """md 表格 → 嵌套 reportlab Table（按行分块防超页），每块作为卡片的一行."""
    data: list[list[str]] = []
    for ln in tbl_lines:
        if re.fullmatch(r"\|[\s:\-|]+\|?", ln):
            continue  # 对齐分隔行
        data.append([c.strip() for c in ln.strip().strip("|").split("|")])
    if not data:
        return []
    ncols = max(len(r) for r in data)
    cell_style = ParagraphStyle(
        "MdCell", parent=value_style, fontSize=8.5, leading=12,
    )
    avail = max(content_width - 16, 60)  # 扣掉卡片单元格左右 padding
    col_w = [avail / ncols] * ncols
    out: list[list[Any]] = []
    for start in range(0, len(data), _MD_TABLE_CHUNK_ROWS):
        chunk = data[start:start + _MD_TABLE_CHUNK_ROWS]
        tbl_rows: list[list[Any]] = []
        for ri, r in enumerate(chunk):
            cells = r + [""] * (ncols - len(r))
            tbl_rows.append([
                Paragraph(
                    (f"<b>{_md_inline(c)}</b>" if start == 0 and ri == 0 else _md_inline(c)) or " ",
                    cell_style,
                )
                for c in cells
            ])
        t = Table(tbl_rows, colWidths=col_w)
        t.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, 0), _BG_HEADER if start == 0 else colors.white),
            ("BOX", (0, 0), (-1, -1), 0.5, _LINE),
            ("INNERGRID", (0, 0), (-1, -1), 0.3, _LINE),
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("LEFTPADDING", (0, 0), (-1, -1), 4),
            ("RIGHTPADDING", (0, 0), (-1, -1), 4),
            ("TOPPADDING", (0, 0), (-1, -1), 3),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
        ]))
        out.append([t])
    return out


def _md_block_rows(
    blocks: list[tuple[str, Any]],
    value_style: ParagraphStyle,
    content_width: float,
) -> list[list[Any]]:
    list_style = ParagraphStyle(
        "MdList", parent=value_style, leftIndent=14, firstLineIndent=-14,
    )
    rows: list[list[Any]] = []
    for kind, content in blocks:
        if kind == "p":
            for chunk in _chunk_text(content):
                rows.append([Paragraph(_md_inline(chunk), value_style)])
        elif kind == "h":
            rows.append([Paragraph(f"<b>{_md_inline(content)}</b>", value_style)])
        elif kind == "li":
            rows.append([Paragraph(f"• {_md_inline(content)}", list_style)])
        elif kind == "num":
            rows.append([Paragraph(_md_inline(content), list_style)])
        elif kind == "code":
            code_lines = content.splitlines() or [content]
            for cs in range(0, len(code_lines), 20):
                part = code_lines[cs:cs + 20]
                html = "<br/>".join(_escape(l) or "&nbsp;" for l in part)
                rows.append([
                    Paragraph(f'<font face="Courier">{html}</font>', value_style),
                ])
        elif kind == "table":
            rows.extend(_md_table_rows(content, value_style, content_width))
    return rows


def _md_kv_rows(
    label: str,
    value: object,
    value_style: ParagraphStyle,
    content_width: float,
) -> list[list[Any]]:
    """md 字段渲染入口：单一普通段落走原分块路径（标签内联），多块走块渲染."""
    text = str(value or "")
    if not text.strip():
        return []
    blocks = _md_blocks(text)
    if len(blocks) == 1 and blocks[0][0] == "p":
        chunks = _chunk_text(blocks[0][1])
        if not chunks:
            return []
        rows = [[
            Paragraph(f"<b>{_escape(label)}</b>：{_md_inline(chunks[0])}", value_style),
        ]]
        for chunk in chunks[1:]:
            rows.append([Paragraph(_md_inline(chunk), value_style)])
        return rows
    rows = [[Paragraph(f"<b>{_escape(label)}</b>：", value_style)]]
    rows.extend(_md_block_rows(blocks, value_style, content_width))
    return rows


def _get(obj: Any, name: str, default: Any = None) -> Any:
    """Attribute-or-item accessor: works for ORM models and plain dicts."""
    if obj is None:
        return default
    if isinstance(obj, dict):
        return obj.get(name, default)
    return getattr(obj, name, default)
