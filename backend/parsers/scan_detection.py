"""扫描件 PDF 检测（2026-11-28，复盘 §6.3）。

现象：扫描件 PDF（每页一张整页图、没有文本层）在解析期不产出任何文本，但
``coverage_summary.status`` 仍是 ``complete``——"假成功"。审查内容其实没漏（子代理对页图
做 OCR），但同一页会被多个子代理重复识别，OCR 成本占任务总成本 73~93%。

本模块只做**检测**，不做页级 OCR（解析期 OCR 落盘是另一项工作）。输出供：

- ``documents.coverage_summary``：写入 ``no_text_layer_pages`` / ``is_scanned`` 两个键，
  供巡检 SQL 与运营排查（``coverage_summary @> '{"is_scanned": true}'``）；
- ``documents.source_metadata.scan_detection``：前端文档列表据此提示
  "检测到扫描件，识别耗时与耗点较高"。

设计约束（主协调人 2026-11-28 决定）：**不新增枚举值**。``coverage_summary.status``
保持 ``complete / partial / insufficient`` 三值不动——它是后端 ``CoverageStatus`` Literal、
``duplicate_results.coverage_status`` 的 DB CHECK、两处 schema pattern 与前端
``CoverageStatus`` 类型的共同约束，加一个 ``scanned`` 值会让文档列表接口 500。

判定口径与 :func:`detect_scanned_pdf` 的 docstring 一致，纯函数、零 I/O，便于单测。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable, Sequence

# 连续无文本层页数达到该值才可能是扫描件：单页偶发（封面整页图、空白页、纯插图页）不算
SCAN_MIN_RUN = 3
# 无文本层页须占多数（严格大于一半）：混合文档（前几页扫描 + 后面正文）不算扫描件
SCAN_MIN_RATIO = 0.5


@dataclass(frozen=True)
class ScanDetection:
    """一份 PDF 的扫描件判定结果，字段均为 JSON 可序列化的标量。"""

    total_pages: int
    # 没有（可提取的）文本层的页数
    no_text_pages: int
    # 其中带页图的页数——只有这些才是"扫描页"的证据，纯空白页不算
    no_text_pages_with_image: int
    # 最长一段"连续无文本层"的页数
    longest_no_text_run: int
    is_scanned: bool

    def to_dict(self) -> dict:
        return {
            "total_pages": self.total_pages,
            "no_text_pages": self.no_text_pages,
            "no_text_pages_with_image": self.no_text_pages_with_image,
            "longest_no_text_run": self.longest_no_text_run,
            "is_scanned": self.is_scanned,
        }


def detect_scanned_pdf(
    page_flags: Sequence[tuple[bool, bool]],
    *,
    min_run: int = SCAN_MIN_RUN,
    min_ratio: float = SCAN_MIN_RATIO,
) -> ScanDetection:
    """按逐页的 ``(有文本层, 有页图)`` 标志判定是否扫描件。

    判定为扫描件须**同时**满足：

    1. 最长一段连续"无文本层"页数 ≥ ``min_run``（默认 3）——排除封面整页图、
       空白页、单页插图这类偶发情况；
    2. 无文本层页数 占总页数 严格大于 ``min_ratio``（默认一半）——排除
       "前几页扫描件 + 后面是正文"的混合文档（文本为主时审查能直接读到正文）。

    ``min_run`` 与 ``min_ratio`` 都可注入，便于用短样本做性质测试；生产调用用默认值。
    """
    total = len(page_flags)
    no_text = 0
    no_text_with_image = 0
    longest_run = 0
    current_run = 0
    for has_text, has_image in page_flags:
        if has_text:
            current_run = 0
            continue
        no_text += 1
        current_run += 1
        if current_run > longest_run:
            longest_run = current_run
        if has_image:
            no_text_with_image += 1

    if total == 0:
        is_scanned = False
    else:
        # 至少要有一页是"无文本 + 有页图"，否则可能只是空白页/损坏页，不能叫扫描件
        has_image_evidence = no_text_with_image > 0
        is_scanned = (
            has_image_evidence
            and longest_run >= min_run
            and no_text / total > min_ratio
        )
    return ScanDetection(
        total_pages=total,
        no_text_pages=no_text,
        no_text_pages_with_image=no_text_with_image,
        longest_no_text_run=longest_run,
        is_scanned=is_scanned,
    )


def scanned_pdf_keys(detection: ScanDetection | dict | None) -> dict:
    """写进 ``coverage_summary`` 的两个键；非扫描件时 ``is_scanned`` 为 False、键仍在。

    键恒在（而不是只在扫描件时才写）是为了让"老文档没有这个键"与"新文档判定为非扫描件"
    在 SQL 里可区分。

    ``detection`` 既接受 :class:`ScanDetection`，也接受它的 ``to_dict()`` 形态：解析任务拿到的是
    ``ConversionResult.scan_detection``，转换器返回前已经 ``to_dict()`` 过。2026-11-29 预发布首跑时
    这里只认 dataclass，所有 PDF 都在保存阶段 ``AttributeError`` 解析失败——两边的单测各自都过，
    漏的是「转换器输出 → 本函数」这一段契约（见 test_scanned_pdf_detection.py 的衔接用例）。
    """
    if detection is None:
        return {}
    if isinstance(detection, dict):
        return {
            "no_text_layer_pages": detection.get("no_text_pages"),
            "is_scanned": bool(detection.get("is_scanned")),
        }
    return {
        "no_text_layer_pages": detection.no_text_pages,
        "is_scanned": detection.is_scanned,
    }


def page_flags_from_lengths(
    text_lengths: Iterable[int], image_counts: Iterable[int]
) -> list[tuple[bool, bool]]:
    """把逐页的「文本字符数 / 图片数」转成 ``(有文本层, 有页图)``。

    与 :meth:`MarkitdownConverter._convert_pdf` 的取值口径一致：文本按 ``strip()`` 后非空
    判有，图片按该页 ``get_images()`` 数量判有。单独成函数便于两边共用同一口径。
    """
    lengths = list(text_lengths)
    images = list(image_counts)
    if len(lengths) != len(images):
        raise ValueError("text_lengths 与 image_counts 的页数不一致")
    return [(length > 0, count > 0) for length, count in zip(lengths, images)]


__all__ = [
    "SCAN_MIN_RATIO",
    "SCAN_MIN_RUN",
    "ScanDetection",
    "detect_scanned_pdf",
    "page_flags_from_lengths",
    "scanned_pdf_keys",
]
