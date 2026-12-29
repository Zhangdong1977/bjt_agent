"""扫描投标件可读性门禁（2026-12-29 生产反馈）。

生产事实：江门热水器项目的 615 页扫描标书（HP 一体机 + Acrobat MRC 压缩）解析后 OCR 全盲——
1,230 张图层中位识别 0 字；A002 子代理据 55 页的碎片报了 10 条「章节缺失」，全部 inherited critical +
涉废标，清单第一条是「第 7~16 页混入招标文件评分标准原文」（其实是招标文件要求提交的《评分索引》表）。
解析器已改为整页渲染（markitdown_converter），本模块是汇总层的兜底：下次再遇到解析器认不出的
扫描件形态，「未见 / 缺失」类断言不得以严重等级出现在清单里。

口径：
- 低可读 = 投标文件是扫描件（coverage_summary.is_scanned）且预识别图 ≥ MIN_IMAGES_FOR_LOW_YIELD 张、
  每张图 OCR 文本长度的中位数 < LOW_YIELD_MEDIAN_CHARS（正常文字页 500～1500 字，MRC 图层 0～36 字）；
- 低可读时，清单里说投标文件「没有」什么的行（缺席类断言）：critical 降 major、不涉废标、标待确认并写明
  原因；本来就不是 critical 的只标待确认。提示性行、非缺席断言不动。
任何失败只是不处理，绝不阻塞报告。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Iterable, Optional

# 缺席类断言：说投标文件里「没有」什么
_ABSENCE_RE = re.compile(
    r"未见|未提供|缺失|缺少|缺(?!陷|位|点|数|乏|德)|未附|未提交|未填写|未包含|未体现|未出现|未找到|未编制|未设置|未装订"
    r"|未列明|未注明|遗漏|漏项|没有|无此|空白|未[\u4e00-\u9fa5]{0,2}(?:盖|签|填|提供|附|提交|包含|体现|出现|编制|设置|装订|列明|注明)"
)
# 「未见异常」「未见不符合」这类不是缺席断言
_NOT_ABSENCE_RE = re.compile(r"未见.{0,6}(?:异常|不符合|问题|明显)|未发现(?:问题|异常)|无缺失|并非缺失|不缺失")
# 缺席的是谁：「招标文件未提供…」说的是招标文件侧，不归本门禁管；「投标文件未见…」「全篇未见…」才是
_BID_SUBJECT_RE = re.compile(r"(?:投标文件|响应文件|标书|投标书|响应书|本卷|全篇|全文|全套)\s*(?:未|没有|无|缺|不见)")
_TENDER_SUBJECT_RE = re.compile(r"(?:招标文件|招标书|采购文件|磋商文件|询比文件|竞争性磋商文件)\s*(?:未|没有|无|缺|不见)")

MIN_IMAGES_FOR_LOW_YIELD = 10      # 图太少的（一张营业执照、一份保函）不按可读性判
LOW_YIELD_MEDIAN_CHARS = 30        # 每张图 OCR 文本长度中位数低于它 = 这份扫描件读不出来


@dataclass(frozen=True)
class BidScanFacts:
    """该任务投标文件的扫描与可读情况."""

    scanned: bool = False
    images: int = 0
    median_ocr_chars: int = 0
    pages: Optional[int] = None
    low_yield: bool = False

    def to_dict(self) -> dict:
        return {
            "scanned": self.scanned, "images": self.images, "median_ocr_chars": self.median_ocr_chars,
            "pages": self.pages, "low_yield": self.low_yield,
        }


def _median(values: list[int]) -> int:
    if not values:
        return 0
    ordered = sorted(values)
    mid = len(ordered) // 2
    return ordered[mid] if len(ordered) % 2 else (ordered[mid - 1] + ordered[mid]) // 2


def _coverage_flag(coverage, key: str, default=None):
    """coverage_summary 列可能是 dict、JSON 字符串或 None。"""
    if isinstance(coverage, dict):
        return coverage.get(key, default)
    if isinstance(coverage, str) and coverage.strip():
        import json

        try:
            parsed = json.loads(coverage)
            return parsed.get(key, default) if isinstance(parsed, dict) else default
        except ValueError:
            return default
    return default


def scan_facts_from_annotations(annotation_rows: Iterable, coverage_by_doc: Optional[dict] = None) -> BidScanFacts:
    """按投标文件汇总扫描与可读情况.

    annotation_rows: ``(document_id, image_name, status, label, ocr_text)``——预识别表里该任务投标文件的行；
    coverage_by_doc: ``{document_id: coverage_summary}``（documents 表的 JSONB）。
    多份投标文件时只要有一份是低可读扫描件就算低可读——清单行不区分是哪一份文件上的结论。
    """
    coverage_by_doc = coverage_by_doc or {}
    per_doc: dict[str, list[int]] = {}
    for row in annotation_rows or []:
        try:
            document_id, _name, _status, _label, ocr_text = row
        except Exception:  # noqa: BLE001 — 行形状不对就跳过
            continue
        per_doc.setdefault(str(document_id), []).append(len((ocr_text or "").strip()))

    scanned_docs = 0
    low_yield_lengths: list[int] = []
    low_yield_pages: Optional[int] = None
    all_lengths: list[int] = []
    pages: Optional[int] = None
    for document_id, lengths in per_doc.items():
        coverage = coverage_by_doc.get(document_id)
        is_scanned = bool(_coverage_flag(coverage, "is_scanned", False))
        scanned_docs += int(is_scanned)
        doc_pages = _coverage_flag(coverage, "pages_total") or _coverage_flag(coverage, "total_pages")
        if isinstance(doc_pages, int) and (pages is None or doc_pages > pages):
            pages = doc_pages
        if (
            is_scanned
            and len(lengths) >= MIN_IMAGES_FOR_LOW_YIELD
            and _median(lengths) < LOW_YIELD_MEDIAN_CHARS
        ):
            low_yield_lengths.extend(lengths)
            if isinstance(doc_pages, int) and (low_yield_pages is None or doc_pages > low_yield_pages):
                low_yield_pages = doc_pages
        all_lengths.extend(lengths)

    # 有读不出来的那份时，数字只报那一份的（多卷投标里一卷全盲、其余正常，报告说明要说准是哪一卷的量）
    reported = low_yield_lengths if low_yield_lengths else all_lengths
    return BidScanFacts(
        scanned=scanned_docs > 0,
        images=len(reported),
        median_ocr_chars=_median(reported),
        pages=low_yield_pages if low_yield_lengths else pages,
        low_yield=bool(low_yield_lengths),
    )


def is_absence_claim(text: str) -> bool:
    """这条结论是否在说投标文件里「没有」什么（缺席类断言）.

    有缺席字样且不是「未见异常」类说法就算；缺席的主语是招标文件的（「招标文件未提供投标文件格式模板」）
    不算——除非同一句里另有投标侧的主语（「投标文件未见招标文件模板要求的响应书」）。
    """
    text = text or ""
    if not _ABSENCE_RE.search(text) or _NOT_ABSENCE_RE.search(text):
        return False
    if _BID_SUBJECT_RE.search(text):
        return True
    if _TENDER_SUBJECT_RE.search(text):
        return False
    return True


def _row_text(row: dict) -> str:
    location = row.get("location") if isinstance(row.get("location"), dict) else {}
    return " ".join(str(part or "") for part in (row.get("title"), row.get("problem"), location.get("doc")))


def confirm_reason(facts: BidScanFacts) -> str:
    return (
        f"投标文件是扫描件且 OCR 识别率很低（{facts.images} 张页图中位识别 {facts.median_ocr_chars} 字/张），"
        f"无法核实是否确实缺失；请人工翻阅原件确认"
    )


def apply_scan_readability_gate(rows: list, facts: BidScanFacts) -> list:
    """低可读扫描件上的缺席类断言：不再定 critical、不涉废标、标待确认。返回处理过的行."""
    handled: list[dict] = []
    if not facts or not getattr(facts, "low_yield", False):
        return handled
    for row in rows or []:
        if not isinstance(row, dict) or row.get("hint"):
            continue
        if not is_absence_claim(_row_text(row)):
            continue
        row["scan_readability_gate"] = True
        row["rejection_related"] = False
        if row.get("severity") == "critical":
            row["severity_before_scan_gate"] = "critical"
            row["severity"] = "major"
            row["severity_source"] = "scan_readability"
            row["severity_inherited"] = False
        if not row.get("needs_confirmation"):
            row["needs_confirmation"] = True
        row["confirm_reason"] = row.get("confirm_reason") or confirm_reason(facts)
        handled.append(row)
    return handled


def scan_gate_note(facts: BidScanFacts, handled: list) -> str:
    critical = sum(1 for row in handled if row.get("severity_before_scan_gate") == "critical")
    parts = [
        f"投标文件为扫描件且 OCR 识别率低（{facts.images} 张页图中位识别 {facts.median_ocr_chars} 字/张）",
        f"{len(handled)} 条「未见 / 缺失」类结论无法核实，已改为待确认",
    ]
    if critical:
        parts.append(f"其中 {critical} 条不再定为严重、不计涉废标")
    parts.append("请人工翻阅原件核对，或重新上传清晰的扫描件后再审")
    return "；".join(parts)
