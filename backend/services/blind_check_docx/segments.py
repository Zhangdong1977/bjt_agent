"""混合格式：把一个段落切成「有效格式一致」的文字片段（TextSegment）。

后续检查按片段迭代：一个片段内的文字只有一种有效字符格式（RunProps）；相邻且有效格式相同的 run 合并成
一个片段，单个 run 就是一个片段。不占文字的 run（只挂着浮动图形、域代码，或被修订删除的文字）并到
相邻片段上，不单独成段——它们仍能通过 ``segment.runs`` 找到。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Iterator

from backend.services.blind_check_docx.model import Paragraph, RunProps, TextRun


@dataclass(frozen=True)
class TextSegment:
    """段落里一段格式一致的文字。``char_start`` / ``char_end`` 是它在段落文本里的半开区间。

    ``runs`` 是合并进来的 run（含不占文字的 run）；它按标识比较，不参与片段相等判断。
    """

    text: str
    char_start: int
    char_end: int
    run_props: RunProps
    runs: tuple[TextRun, ...] = field(default=(), compare=False)


def build_segments(paragraph: Paragraph) -> tuple[TextSegment, ...]:
    """把段落切成片段（按文字顺序）。空段落返回空元组。"""
    segments: list[TextSegment] = []
    props: RunProps | None = None
    start = 0
    runs: list[TextRun] = []
    leading: list[TextRun] = []  # 段首不占文字的 run：并到第一个片段上

    for run in paragraph.runs:
        if run.char_end <= run.char_start:  # 不占文字（浮动图形、域代码、被删除的文字……）
            if props is None:
                leading.append(run)
            else:
                runs.append(run)
            continue
        if props is None or run.props != props:
            if props is not None:
                end = runs[-1].char_end
                segments.append(TextSegment(paragraph.text[start:end], start, end, props, tuple(runs)))
            props = run.props
            start = run.char_start
            runs = leading + [run]
            leading = []
        else:
            runs.append(run)
    if props is not None:
        end = runs[-1].char_end
        segments.append(TextSegment(paragraph.text[start:end], start, end, props, tuple(runs)))
    return tuple(segments)


def iter_segments(paragraph: Paragraph) -> Iterator[TextSegment]:
    """同 build_segments，逐个产出。"""
    return iter(build_segments(paragraph))


__all__ = ["TextSegment", "build_segments", "iter_segments"]
