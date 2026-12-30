"""检查引擎的结果类型与常量（纯数据，不依赖文档模型 / 数据库）。

任务 07（doc/workspace/49 §4.3、决定 1、2）：服务端按方案快照逐项判定 docx。每个检查项得到一个
:class:`ItemOutcome`（落库成 ``blind_check_item_results`` 一行），里面的 :class:`Violation` 是违规记录
（落库成 ``blind_check_violations``）。检查函数本身只产出 :class:`CheckResult`（全部违规 + 概况 + 判不准的
数量），由 :func:`finalize` 折算成状态并截到存储上限——落库另做，方便单测。

状态口径（**归不出类、判不准都不等于合规**）：

- ``passed`` 通过：范围内每个对象都判过且都符合要求。
- ``failed`` 不通过：至少一处违规（``violation_count`` 是真实总数，哪怕记录被截断）。
- ``needs_confirmation`` 需人工确认：没有查出违规，但有判不准 / 没查到的对象，或归类不可靠。
- ``not_supported`` 暂不支持：引擎没有这一项的检查函数，或要求的写法（机器值形态）这一项不支持。
- ``not_applicable`` 不适用：检查函数在范围里没有碰到这类对象（如正文里没有用东亚字体显示的字符时的正文字体）。
  **文档归不出类不走这里**（空文档、归不出正文、没有可靠标题 → 需人工确认，见 runner）。
- ``skipped`` 未设置或停用：检查项被停用，或要求为空 / 开关为「否」。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable

PASSED = "passed"
FAILED = "failed"
NEEDS_CONFIRMATION = "needs_confirmation"
NOT_SUPPORTED = "not_supported"
NOT_APPLICABLE = "not_applicable"
SKIPPED = "skipped"
ITEM_STATUSES: tuple[str, ...] = (PASSED, FAILED, NEEDS_CONFIRMATION, NOT_SUPPORTED, NOT_APPLICABLE, SKIPPED)

#: 等级代码（与 schemas/blind_check_scheme.ItemLevel 一致）
LEVELS: tuple[str, ...] = ("fatal", "normal", "info")

#: 每个检测项最多存多少条违规记录（防大文档把表撑爆）；超出部分只计数。2026-12-24 从 500 提到 5000：
#: 段落格式类的检查项在大文档上一项就有上千处（一份 1,400 段的技术标行距错了 876 处），500 条存不下，
#: 结果页的问题树与文档预览就没法把每处问题都标出来；一条记录约 1 KB，5000 条 ≈ 5 MB，可以接受。
MAX_VIOLATIONS_PER_ITEM = 5000
#: 原文摘录上限（字）
EXCERPT_MAX_CHARS = 500
#: 落库的展示串列宽（detail / actual_display / location_label）
DISPLAY_MAX_CHARS = 500
LOCATION_MAX_CHARS = 200
DETAIL_MAX_CHARS = 1000
SUMMARY_MAX_CHARS = 1000
#: 覆盖说明的落库上限（字）
COVERAGE_NOTE_MAX_CHARS = 2000

#: 正文故事（与文档模型 MAIN 一致）
MAIN_STORY = "main"


@dataclass(frozen=True)
class Violation:
    """一处违规（检查函数产出的纯数据；落库时逐字段进 ``blind_check_violations``）。

    ``paragraph_index`` 是正文段序号（1 起，含表格内段落）；``char_start`` / ``char_end`` 是违规文字在
    段落文本里的半开区间（按码点计）——一段里多处同类问题合并成一条，取覆盖全部违规文字的范围。
    页眉页脚、节级记录没有段落与字符偏移（为 None），用 ``story`` / ``section_index`` / ``location_label`` 定位。
    ``section_index`` 0 起（同文档模型 ``Section.index``）。
    """

    paragraph_index: int | None = None
    char_start: int | None = None
    char_end: int | None = None
    story: str = MAIN_STORY
    section_index: int | None = None
    location_label: str = ""
    excerpt: str = ""
    actual_value: Any = None
    actual_display: str = ""
    detail: str = ""


@dataclass(frozen=True)
class CheckResult:
    """一个检查函数的输出（纯数据，落库前）。

    ``violations`` 是**全部**违规（未截断，按文档顺序）；``actual_summary`` 是实际值概况；
    ``notes`` 是要写进覆盖说明的话（要求怎么理解、哪些没查）；``undetermined`` 是判不准的对象数
    （字体 / 字号 / 颜色解析不出来的文字、页面设置缺失的节……），``undetermined_what`` 是它的量词短语
    （如「个字的字体」「节的页边距」）：没有违规但 ``undetermined > 0`` 时转需人工确认。
    ``unsupported`` 非空表示这一项的要求写法引擎不支持，直接落「暂不支持」并把它写进覆盖说明；
    ``not_applicable_note`` 非空表示范围里没有可判定的对象（如正文里没有中日韩文字），落「不适用」。
    """

    violations: tuple[Violation, ...] = ()
    actual_summary: str = ""
    notes: tuple[str, ...] = ()
    undetermined: int = 0
    undetermined_what: str = "处"
    unsupported: str | None = None
    not_applicable_note: str | None = None


@dataclass(frozen=True)
class ItemOutcome:
    """一个检查项的结论（落库的依据）。``violations`` 已截到 ``MAX_VIOLATIONS_PER_ITEM``。"""

    status: str
    violation_count: int = 0
    violations: tuple[Violation, ...] = ()
    truncated: bool = False
    actual_summary: str = ""
    coverage_note: str = ""


def clip(text: str | None, limit: int) -> str:
    """截到上限；None / 空串归一成空串。"""
    if not text:
        return ""
    return text if len(text) <= limit else text[:limit]


def finalize(result: CheckResult) -> ItemOutcome:
    """把检查函数的输出折算成结论：定状态、截到存储上限、拼覆盖说明。"""
    if result.unsupported:
        return ItemOutcome(
            status=NOT_SUPPORTED,
            coverage_note=clip(result.unsupported, COVERAGE_NOTE_MAX_CHARS),
        )
    if result.not_applicable_note:
        return ItemOutcome(
            status=NOT_APPLICABLE,
            coverage_note=clip(result.not_applicable_note, COVERAGE_NOTE_MAX_CHARS),
        )
    total = len(result.violations)
    stored = result.violations[:MAX_VIOLATIONS_PER_ITEM]
    notes = list(result.notes)
    if total:
        status = FAILED
        if total > len(stored):
            notes.append("违规记录只列前 %d 条，共 %d 处" % (len(stored), total))
        if result.undetermined:  # 有违规也不瞒着没判准的：改完这些还得人工看那部分
            notes.append("另有 %d %s（判不准），未计入" % (result.undetermined, result.undetermined_what))
    elif result.undetermined:
        status = NEEDS_CONFIRMATION
        notes.append("有 %d %s（判不准），需人工确认" % (result.undetermined, result.undetermined_what))
    else:
        status = PASSED
    return ItemOutcome(
        status=status,
        violation_count=total,
        violations=stored,
        truncated=total > len(stored),
        actual_summary=clip(result.actual_summary, SUMMARY_MAX_CHARS),
        coverage_note=clip("；".join(note for note in notes if note), COVERAGE_NOTE_MAX_CHARS),
    )


def skipped(note: str) -> ItemOutcome:
    """未设置或停用。"""
    return ItemOutcome(status=SKIPPED, coverage_note=clip(note, COVERAGE_NOTE_MAX_CHARS))


def not_supported(note: str) -> ItemOutcome:
    return ItemOutcome(status=NOT_SUPPORTED, coverage_note=clip(note, COVERAGE_NOTE_MAX_CHARS))


def not_applicable(note: str) -> ItemOutcome:
    return ItemOutcome(status=NOT_APPLICABLE, coverage_note=clip(note, COVERAGE_NOTE_MAX_CHARS))


def needs_confirmation(note: str, *, summary: str = "") -> ItemOutcome:
    return ItemOutcome(status=NEEDS_CONFIRMATION, actual_summary=clip(summary, SUMMARY_MAX_CHARS),
                       coverage_note=clip(note, COVERAGE_NOTE_MAX_CHARS))


# ---------------------------------------------------------------------------
# 检查项的字段读取与计数
# ---------------------------------------------------------------------------


def item_field(item: Any, name: str, default: Any = None) -> Any:
    """读检查项的一个字段：接受 ``CheckItem`` / 任何同名属性的对象 / dict。"""
    if isinstance(item, dict):
        return item.get(name, default)
    return getattr(item, name, default)


@dataclass(frozen=True)
class EvaluatedItem:
    """一个检查项与它的结论。"""

    item: Any
    outcome: ItemOutcome


def summarize_counts(entries: Iterable[tuple[str, str, int]]) -> dict[str, Any]:
    """计数（``task.summary`` 与报告接口同一口径）：逐项的 (等级, 状态, 违规数) → 汇总。

    ``total_violations`` 是真实违规总数（含被截断未存的）；``by_level`` 按检查项的等级分；
    ``by_status`` 是各状态的检查项数（六个状态都给，没出现的是 0）。
    """
    total = 0
    by_level: dict[str, int] = {level: 0 for level in LEVELS}
    by_status: dict[str, int] = {status: 0 for status in ITEM_STATUSES}
    for level, status, count in entries:
        count = int(count or 0)
        total += count
        if level in by_level:
            by_level[level] += count
        else:  # 约定之外的等级（不应出现）：单独记一笔，不让计数丢掉
            by_level["unknown"] = by_level.get("unknown", 0) + count
        by_status[status] = by_status.get(status, 0) + 1
    return {"total_violations": total, "by_level": by_level, "by_status": by_status}


def summarize(evaluated: Iterable[EvaluatedItem]) -> dict[str, Any]:
    """逐项结论 → 计数。"""
    return summarize_counts(
        (item_field(one.item, "level") or "unknown", one.outcome.status, one.outcome.violation_count) for one in evaluated
    )


__all__ = [
    "COVERAGE_NOTE_MAX_CHARS",
    "CheckResult",
    "DETAIL_MAX_CHARS",
    "DISPLAY_MAX_CHARS",
    "EXCERPT_MAX_CHARS",
    "EvaluatedItem",
    "FAILED",
    "ItemOutcome",
    "ITEM_STATUSES",
    "LEVELS",
    "LOCATION_MAX_CHARS",
    "MAIN_STORY",
    "MAX_VIOLATIONS_PER_ITEM",
    "NEEDS_CONFIRMATION",
    "NOT_APPLICABLE",
    "NOT_SUPPORTED",
    "PASSED",
    "SKIPPED",
    "SUMMARY_MAX_CHARS",
    "Violation",
    "clip",
    "finalize",
    "item_field",
    "needs_confirmation",
    "not_applicable",
    "not_supported",
    "skipped",
    "summarize",
    "summarize_counts",
]
