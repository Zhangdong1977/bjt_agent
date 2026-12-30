"""页面类检查（纯函数）：页边距（上 / 下 / 左 / 右）与「不允许插入页眉页脚」。

- **页边距**按节判：每个节的 ``w:pgMar`` 换算成厘米与要求比（数值或区间），留 0.005 厘米的容差
  （Word 以缇存储，2.5 厘米存成 1417 缇 = 2.4994 厘米；界面上的两个不同取值至少差 0.01 厘米）。
  装订线（``w:gutter``）不并进边距。节里没写页面设置的判不准。
- **页眉页脚**按节引用的部件判：每个节生效的页眉 / 页脚部件（默认页恒生效；首页页眉只在「首页不同」、
  偶数页页眉只在「奇偶页不同」开启时生效）里有看得见的文字、图形或表格，就是一处违规——同一个部件被多个节
  引用算一处（改一次就好），位置写「页眉（第 1–3 节）」。空的页眉 / 页脚部件（没有文字、图形、表格）不算违规，
  但在覆盖说明里留话。全文没有任何页眉页脚引用时通过。
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
import re
from typing import Any, Optional

from backend.services.blind_check_docx.classify import ClassificationResults
from backend.services.blind_check_docx.model import DocxDocument, StoryPart
from backend.services.blind_check_docx.units import TWIPS_PER_CM

from backend.services.blind_check_engine.measure import fmt_number, share_summary
from backend.services.blind_check_engine.scope import section_label, story_name

# 任务 14（页面设置扩展）追加的检测项用到的文档模型与量取函数；上面任务 07 的部分没有改动
from backend.services.blind_check_docx.model import Paragraph, TAB_CHAR
from backend.services.blind_check_docx.sections import PAPER_SIZES
from backend.services.blind_check_docx.units import EMU_PER_INCH, TWIPS_PER_INCH

from backend.services.blind_check_engine.measure import color_label, font_key, size_label
from backend.services.blind_check_engine.scope import location_of
from backend.services.blind_check_engine.types import (
    DETAIL_MAX_CHARS,
    DISPLAY_MAX_CHARS,
    EXCERPT_MAX_CHARS,
    LOCATION_MAX_CHARS,
    MAIN_STORY,
    CheckResult,
    Violation,
    clip,
)

#: 厘米 → 缇的存储误差上限（0.005 厘米 ≈ 2.8 缇）
MARGIN_TOLERANCE_CM = 0.005

# 检测项 key → (Section 上的字段, 中文名)
MARGIN_ITEMS: dict[str, tuple[str, str]] = {
    "margin_top_cm": ("margin_top", "上边距"),
    "margin_bottom_cm": ("margin_bottom", "下边距"),
    "margin_left_cm": ("margin_left", "左边距"),
    "margin_right_cm": ("margin_right", "右边距"),
}


# ---------------------------------------------------------------------------
# 页边距
# ---------------------------------------------------------------------------


def _expected_margin(expected: Any) -> Optional[tuple[str, tuple[float, float], str]]:
    """页边距要求的机器值 → ("exact" | "range", (下限, 上限) 厘米, 展示)；不是数字或 {min, max} 返回 None。"""
    if isinstance(expected, bool):
        return None
    if isinstance(expected, (int, float)):
        value = float(expected)
        return "exact", (value, value), "%s厘米" % fmt_number(value)
    if (
        isinstance(expected, dict)
        and _is_number(expected.get("min"))
        and _is_number(expected.get("max"))
        and expected["min"] <= expected["max"]
    ):
        return "range", (float(expected["min"]), float(expected["max"])), "%s-%s厘米" % (
            fmt_number(float(expected["min"])), fmt_number(float(expected["max"])))
    return None


def _is_number(value: Any) -> bool:
    return not isinstance(value, bool) and isinstance(value, (int, float))


def _cm_display(cm: float) -> str:
    """2.4994 → "2.5厘米"（按界面上的两位小数展示，避免存储误差露出来）。"""
    return "%s厘米" % fmt_number(round(cm, 2))


def _margin_check(document: DocxDocument, expected: Any, *, attribute: str, label: str) -> CheckResult:
    parsed = _expected_margin(expected)
    if parsed is None:
        return CheckResult(unsupported="页边距要求的机器值应是数字或区间（厘米），暂不支持这种要求写法")
    _kind, (low, high), expected_display = parsed
    totals: Counter = Counter()
    violations: list[Violation] = []
    undetermined = 0
    for section in document.sections:
        twips = getattr(section, attribute)
        if twips is None:
            undetermined += 1
            continue
        cm = twips / TWIPS_PER_CM
        display = _cm_display(cm)
        totals[display] += 1
        if low - MARGIN_TOLERANCE_CM <= cm <= high + MARGIN_TOLERANCE_CM:
            continue
        violations.append(
            Violation(
                story=MAIN_STORY,
                section_index=section.index,
                location_label=section_label([section.index]),
                excerpt="",
                actual_value={"cm": round(cm, 4), "twips": twips},
                actual_display=display,
                detail=clip("要求%s%s；第 %d 节实际是%s" % (label, expected_display, section.index + 1, display), DETAIL_MAX_CHARS),
            )
        )
    # 有节没写页面设置 → undetermined > 0：没有违规时由 finalize 转需人工确认（全部缺失时同样是需人工确认）
    return CheckResult(
        violations=tuple(violations),
        actual_summary=share_summary(totals, label_of=str, unit="节"),
        undetermined=undetermined,
        undetermined_what="节的页面设置缺失",
    )


def check_margin_top(document: DocxDocument, _results: ClassificationResults, expected: Any) -> CheckResult:
    """页上边距：每个节的上边距应符合要求（厘米）。"""
    return _margin_check(document, expected, attribute="margin_top", label="上边距")


def check_margin_bottom(document: DocxDocument, _results: ClassificationResults, expected: Any) -> CheckResult:
    """页下边距：每个节的下边距应符合要求（厘米）。"""
    return _margin_check(document, expected, attribute="margin_bottom", label="下边距")


def check_margin_left(document: DocxDocument, _results: ClassificationResults, expected: Any) -> CheckResult:
    """页左边距：每个节的左边距应符合要求（厘米）；不含装订线。"""
    return _margin_check(document, expected, attribute="margin_left", label="左边距")


def check_margin_right(document: DocxDocument, _results: ClassificationResults, expected: Any) -> CheckResult:
    """页右边距：每个节的右边距应符合要求（厘米）。"""
    return _margin_check(document, expected, attribute="margin_right", label="右边距")


# ---------------------------------------------------------------------------
# 不允许插入页眉页脚
# ---------------------------------------------------------------------------

_KIND_NAME: dict[str, str] = {"header": "页眉", "footer": "页脚"}
_VARIANT_PREFIX: dict[str, str] = {"default": "", "first": "首页", "even": "偶数页"}
# 首页 / 偶数页变体各自受哪个节属性控制；默认页恒生效
_VARIANT_GATE: dict[str, Optional[str]] = {"default": None, "first": "title_pg", "even": "even_and_odd_headers"}


@dataclass
class _PartUse:
    """一个页眉 / 页脚部件被哪些节、以哪些变体引用。"""

    kind: str
    part: StoryPart
    sections: list[int]
    variants: list[str]


def effective_parts(document: DocxDocument) -> tuple[list[_PartUse], int]:
    """每个节生效的页眉 / 页脚部件按 (种类, 部件) 归并；另返回不生效（未开启首页 / 奇偶页不同）的引用数。

    引用指向的部件不存在时文档模型不会建这个引用（装载时按缺失处理并写 warnings）——由 runner 按
    warnings 把这一项转需人工确认，这里不重复判断。
    """
    uses: dict[tuple[str, str], _PartUse] = {}
    unused = 0
    for section in document.sections:
        for kind in ("header", "footer"):
            for variant, gate in _VARIANT_GATE.items():
                ref = getattr(section, "%s_%s" % (kind, variant))
                if ref is None:
                    continue
                if gate is not None and not getattr(section, gate):
                    unused += 1
                    continue
                use = uses.get((kind, ref.part.part))
                if use is None:
                    use = _PartUse(kind=kind, part=ref.part, sections=[], variants=[])
                    uses[(kind, ref.part.part)] = use
                use.sections.append(section.index)
                use.variants.append(_VARIANT_PREFIX[variant] + _KIND_NAME[kind])  # 「页眉」「首页页眉」「偶数页页脚」
    return list(uses.values()), unused


def _part_text(document: DocxDocument, use: _PartUse) -> str:
    """部件里的文字（域结果算、域代码不算；去掉图形占位记号）与其中文本框的文字，空白压成空格。"""
    pieces = [" ".join(paragraph.visible_text.split()) for paragraph in use.part.paragraphs]
    for box in document.textboxes:
        if box.story == use.kind and box.part == use.part.part:
            pieces.append("文本框：" + " ".join(box.text.split()))
    return clip(" / ".join(piece for piece in pieces if piece), EXCERPT_MAX_CHARS)


def check_no_header_footer(document: DocxDocument, _results: ClassificationResults, expected: Any) -> CheckResult:
    """不允许插入页眉页脚：生效的页眉 / 页脚部件带文字、图形或表格即违规（同一部件被多个节引用算一处）。

    空的部件（没有文字、图形、表格）不算违规，但写进覆盖说明；开关为「否」由 runner 记未检查。
    """
    if expected is not True:
        return CheckResult(unsupported="开关要求的机器值应为布尔（是 / 否），暂不支持这种要求写法")
    uses, unused = effective_parts(document)
    ordinal: Counter = Counter()
    violations: list[Violation] = []
    filled = empty = 0
    for use in uses:
        ordinal[use.kind] += 1
        # 文本框的锚点图形已计在 object_count 里
        if not (use.part.has_visible_text or use.part.object_count or use.part.table_count):
            empty += 1
            continue
        filled += 1
        text = _part_text(document, use)
        variants = sorted(set(use.variants))
        where = "、".join(variants)
        extras = []
        if use.part.object_count:
            extras.append("%d 个图形" % use.part.object_count)
        if use.part.table_count:
            extras.append("%d 张表格" % use.part.table_count)
        quoted = "「%s」" % text if text else ""
        violations.append(
            Violation(
                story=story_name(use.kind, use.part.part, ordinal[use.kind]),
                section_index=min(use.sections),
                location_label=clip("%s（%s）" % (where, section_label(use.sections)), LOCATION_MAX_CHARS),
                excerpt=text,
                actual_value={
                    "kind": use.kind, "variants": variants, "part": use.part.part, "sections": sorted(use.sections),
                    "text": text[:200], "objects": use.part.object_count, "tables": use.part.table_count,
                },
                actual_display=clip("、".join(piece for piece in ([quoted] if quoted else []) + extras), DISPLAY_MAX_CHARS),
                detail=clip(
                    "要求不允许插入页眉页脚；%s的%s有内容%s%s" % (
                        section_label(use.sections), where, quoted, "、".join([""] + extras)),
                    DETAIL_MAX_CHARS,
                ),
            )
        )
    notes: tuple[str, ...] = ()
    if empty:
        notes += ("有 %d 个页眉 / 页脚部件是空的（没有文字、图形、表格），未计违规" % empty,)
    if unused:
        notes += ("有 %d 处首页 / 偶数页页眉页脚因未开启「首页不同 / 奇偶页不同」而不显示，未计" % unused,)
    if not uses:
        summary = "全文没有页眉页脚"
    else:
        summary = "%d 个页眉页脚部件%s%s" % (
            filled + empty, "有内容" if filled else "", "、%d 个为空" % empty if empty else "")
    return CheckResult(violations=tuple(violations), actual_summary=summary, notes=notes)


# ---------------------------------------------------------------------------
# 任务 14：页面设置扩展（18 项，都是追加的检测项；上面任务 07 的函数没有改动）。三个口径：
# - **节级项逐节判**：节的页面设置读不到（没有 w:pgSz / w:pgMar）计入判不准，没有违规时由 finalize 转需人工确认；
#   违规记录用 ``section_index`` + 位置标签「第 N 节」定位，``excerpt`` 留空、靠 ``detail`` 说明。
# - **数值项的机器值 0 表示「不限」**（目录口径）：落不适用，不检查。
# - **页码类**只看各节生效的页眉 / 页脚部件（以及文本框、正文）里的 PAGE 域，按域所在段落的格式判；
#   文档里没有页码域时落不适用。
# ---------------------------------------------------------------------------

#: 缇 → EMU（图形尺寸与页面尺寸换算用）
_EMU_PER_TWIP = EMU_PER_INCH // TWIPS_PER_INCH
_ORIENT_NAMES: dict[str, str] = {"portrait": "纵向", "landscape": "横向"}
_PAPER_NAMES: frozenset[str] = frozenset(name for name, _w, _h in PAPER_SIZES)
# 四个页边距的展示顺序
_MARGIN_SIDES: tuple[tuple[str, str], ...] = (
    ("margin_top", "上边距"), ("margin_right", "右边距"), ("margin_bottom", "下边距"), ("margin_left", "左边距"),
)


def _switch_result(expected: Any) -> Optional[CheckResult]:
    """开关类检测项：要求的机器值不是 True 时给出「暂不支持」的结果；是 True 返回 None（开关为否由 runner 记未检查）。"""
    if expected is True:
        return None
    return CheckResult(unsupported="开关要求的机器值应为布尔（是 / 否），暂不支持这种要求写法")


def _has_page_size(section: Any) -> bool:
    return section.page_width is not None and section.page_height is not None


def _effective_orientation(section: Any) -> str:
    """纸张方向按宽高判（Word 以 w:w / w:h 为准，w:orient 只是提示）；没有宽高时用文件里写的方向。"""
    if _has_page_size(section):
        return "landscape" if section.page_width > section.page_height else "portrait"
    return section.orientation


def _section_violation(section: Any, *, actual_value: Any, actual_display: str, detail: str) -> Violation:
    return Violation(
        story=MAIN_STORY,
        section_index=section.index,
        location_label=section_label([section.index]),
        excerpt="",
        actual_value=actual_value,
        actual_display=actual_display,
        detail=clip(detail, DETAIL_MAX_CHARS),
    )


def _expected_number(expected: Any) -> Optional[tuple[str, float, float, str]]:
    """数值要求的机器值 → ("number" | "range", 下限, 上限, 展示)；不是数字或 {min, max} 返回 None。"""
    if _is_number(expected):
        value = float(expected)
        return "number", value, value, "%s厘米" % fmt_number(value)
    if (
        isinstance(expected, dict)
        and _is_number(expected.get("min"))
        and _is_number(expected.get("max"))
        and expected["min"] <= expected["max"]
    ):
        return "range", float(expected["min"]), float(expected["max"]), "%s-%s厘米" % (
            fmt_number(float(expected["min"])), fmt_number(float(expected["max"])))
    return None


# 纸张方向 / 纸张大小 / 页边距最小与最大允许值 ------------------------------------------------


def check_orientation(document: DocxDocument, _results: ClassificationResults, expected: Any) -> CheckResult:
    """纸张方向：每个节都应是要求的方向（portrait 纵向 / landscape 横向）。"""
    if expected not in _ORIENT_NAMES:
        return CheckResult(unsupported="纸张方向要求的机器值应是 portrait（纵向）或 landscape（横向），暂不支持这种要求写法")
    wanted = _ORIENT_NAMES[expected]
    totals: Counter = Counter()
    violations: list[Violation] = []
    undetermined = 0
    for section in document.sections:
        if not _has_page_size(section):
            undetermined += 1
            continue
        actual = _effective_orientation(section)
        display = _ORIENT_NAMES[actual]
        totals[display] += 1
        if actual == expected:
            continue
        violations.append(_section_violation(
            section,
            actual_value={"orientation": actual, "page_width_twips": section.page_width, "page_height_twips": section.page_height},
            actual_display=display,
            detail="要求纸张方向为%s；第 %d 节实际是%s" % (wanted, section.index + 1, display),
        ))
    return CheckResult(
        violations=tuple(violations),
        actual_summary=share_summary(totals, label_of=str, unit="节"),
        undetermined=undetermined,
        undetermined_what="节的页面设置缺失",
    )


def check_paper(document: DocxDocument, _results: ClassificationResults, expected: Any) -> CheckResult:
    """纸张大小：每个节的纸张都应是要求的纸张（A4 / A3 / A5 / Letter …，按宽高认，横向的也算）。"""
    if not isinstance(expected, str) or expected not in _PAPER_NAMES:
        return CheckResult(unsupported="纸张大小要求的机器值应是目录里的纸张名（A4 / A3 / A5 / Letter …），暂不支持这种要求写法")
    totals: Counter = Counter()
    violations: list[Violation] = []
    undetermined = 0
    for section in document.sections:
        if not _has_page_size(section):
            undetermined += 1
            continue
        display = section.paper or "其它尺寸（%s×%s厘米）" % (
            fmt_number(round(section.page_width / TWIPS_PER_CM, 1)), fmt_number(round(section.page_height / TWIPS_PER_CM, 1)))
        totals[section.paper or "其它尺寸"] += 1
        if section.paper == expected:
            continue
        violations.append(_section_violation(
            section,
            actual_value={"paper": section.paper, "page_width_twips": section.page_width, "page_height_twips": section.page_height},
            actual_display=display,
            detail="要求纸张大小为%s；第 %d 节实际是%s" % (expected, section.index + 1, display),
        ))
    return CheckResult(
        violations=tuple(violations),
        actual_summary=share_summary(totals, label_of=str, unit="节"),
        undetermined=undetermined,
        undetermined_what="节的页面设置缺失",
    )


def _margin_bounds_check(document: DocxDocument, expected: Any, *, minimum: bool) -> CheckResult:
    """页边距最小 / 最大允许值：每个节的上、右、下、左四个边距都要不小于（或不大于）要求值；装订线不算。"""
    label = "页边距最小允许值" if minimum else "页边距最大允许值"
    if isinstance(expected, bool) or not _is_number(expected):
        return CheckResult(unsupported="%s要求的机器值应是数字（厘米），暂不支持这种要求写法" % label)
    if expected == 0:
        return CheckResult(not_applicable_note="%s要求为 0（不限），本项不检查" % label)
    value = float(expected)
    relation = "不小于" if minimum else "不大于"
    opposite = "小于" if minimum else "大于"
    totals: Counter = Counter()
    violations: list[Violation] = []
    undetermined = 0
    for section in document.sections:
        values = [(name, side, getattr(section, name)) for name, side in _MARGIN_SIDES]
        if any(twips is None for _name, _side, twips in values):
            undetermined += 1
            continue
        below = lambda cm: cm < value - MARGIN_TOLERANCE_CM  # noqa: E731
        bad = [
            (side, twips / TWIPS_PER_CM) for _name, side, twips in values
            if (below(twips / TWIPS_PER_CM) if minimum else twips / TWIPS_PER_CM > value + MARGIN_TOLERANCE_CM)
        ]
        totals["%s要求" % relation if not bad else "%s要求" % opposite] += 1
        if not bad:
            continue
        facts = {name: {"cm": round(twips / TWIPS_PER_CM, 4), "twips": twips} for name, _side, twips in values}
        listed = "、".join("%s%s" % (side, _cm_display(cm)) for side, cm in bad)
        violations.append(_section_violation(
            section,
            actual_value={
                "cm": {name: fact["cm"] for name, fact in facts.items()},
                "twips": {name: fact["twips"] for name, fact in facts.items()},
            },
            actual_display=listed,
            detail="要求页边距%s%s厘米；第 %d 节的%s%s%s厘米" % (relation, fmt_number(value), section.index + 1, listed, opposite, fmt_number(value)),
        ))
    return CheckResult(
        violations=tuple(violations),
        actual_summary=share_summary(totals, label_of=str, unit="节"),
        undetermined=undetermined,
        undetermined_what="节的页面设置缺失",
    )


def check_margin_min(document: DocxDocument, _results: ClassificationResults, expected: Any) -> CheckResult:
    """页边距最小允许值：每个节的四个页边距都不应小于它（厘米）；0 表示不检查下限。"""
    return _margin_bounds_check(document, expected, minimum=True)


def check_margin_max(document: DocxDocument, _results: ClassificationResults, expected: Any) -> CheckResult:
    """页边距最大允许值：每个节的四个页边距都不应大于它（厘米）；0 表示不检查上限。"""
    return _margin_bounds_check(document, expected, minimum=False)


# 装订线 / 页眉页脚边距 ------------------------------------------------------------------------


def _has_margins(section: Any) -> bool:
    return all(getattr(section, name) is not None for name, _side in _MARGIN_SIDES)


def _length_check(document: DocxDocument, expected: Any, *, attribute: str, label: str, mode: str) -> CheckResult:
    """节里的一个长度设置（装订线 / 页眉边距 / 页脚边距）与要求比。

    ``mode="max"``：要求数值时实际值不超过它（目录：「超出即提示」）；``mode="exact"``：要求数值时与它相等。
    两种模式在要求是区间时都是落在区间内。留 0.005 厘米的容差（同页边距）。
    """
    if isinstance(expected, bool) or not _is_number(expected) and not isinstance(expected, dict):
        return CheckResult(unsupported="%s要求的机器值应是数字或区间（厘米），暂不支持这种要求写法" % label)
    if _is_number(expected) and expected == 0:
        return CheckResult(not_applicable_note="%s要求为 0（不限），本项不检查" % label)
    parsed = _expected_number(expected)
    if parsed is None:
        return CheckResult(unsupported="%s要求的机器值应是数字或区间（厘米），暂不支持这种要求写法" % label)
    kind, low, high, expected_display = parsed
    if mode == "max" and kind == "number":
        wanted = "不超过%s" % expected_display
    elif kind == "number":
        wanted = "为%s" % expected_display
    else:
        wanted = "在%s范围内" % expected_display
    totals: Counter = Counter()
    violations: list[Violation] = []
    undetermined = 0
    for section in document.sections:
        twips = getattr(section, attribute)
        if not _has_margins(section) or (attribute != "margin_gutter" and twips is None):
            undetermined += 1
            continue
        if twips is None:  # 写了 w:pgMar 但没写装订线：Word 按 0 显示
            twips = 0
        cm = twips / TWIPS_PER_CM
        display = _cm_display(cm)
        totals[display] += 1
        if mode == "max" and kind == "number":
            okay = cm <= high + MARGIN_TOLERANCE_CM
        else:
            okay = low - MARGIN_TOLERANCE_CM <= cm <= high + MARGIN_TOLERANCE_CM
        if okay:
            continue
        violations.append(_section_violation(
            section,
            actual_value={"cm": round(cm, 4), "twips": twips},
            actual_display=display,
            detail="要求%s%s；第 %d 节实际是%s" % (label, wanted, section.index + 1, display),
        ))
    return CheckResult(
        violations=tuple(violations),
        actual_summary=share_summary(totals, label_of=str, unit="节"),
        undetermined=undetermined,
        undetermined_what="节的页面设置缺失",
    )


def check_gutter(document: DocxDocument, _results: ClassificationResults, expected: Any) -> CheckResult:
    """装订线宽度：每个节的装订线不应超过要求值，或落在要求的区间内（厘米）；0 表示不限。"""
    return _length_check(document, expected, attribute="margin_gutter", label="装订线宽度", mode="max")


def check_header_margin(document: DocxDocument, _results: ClassificationResults, expected: Any) -> CheckResult:
    """页眉边距：每个节的页眉距页面顶端应等于要求值，或落在要求的区间内（厘米）；0 表示不限。"""
    return _length_check(document, expected, attribute="margin_header", label="页眉边距", mode="exact")


def check_footer_margin(document: DocxDocument, _results: ClassificationResults, expected: Any) -> CheckResult:
    """页脚边距：每个节的页脚距页面底端应等于要求值，或落在要求的区间内（厘米）；0 表示不限。"""
    return _length_check(document, expected, attribute="margin_footer", label="页脚边距", mode="exact")


# 每页固定行数 / 每行固定字数（要分页信息，web 端判不了）----------------------------------------------


def _grid_summary(document: DocxDocument) -> str:
    """各节文档网格的概况（给人确认时参考；「约 N 行」是按版心高度 ÷ 网格行距估的，不是分页结果）。"""
    names = {"default": "只指定行网格", "lines": "只指定行网格", "linesAndChars": "指定行和字符网格",
             "snapToChars": "文字对齐字符网格", "none": "无网格"}
    totals: Counter = Counter()
    for section in document.sections:
        grid = section.doc_grid
        name = "未设置" if grid is None or grid.type is None else names.get(grid.type, grid.type)
        if grid is not None and grid.line_pitch and section.page_height is not None and section.margin_top is not None \
                and section.margin_bottom is not None and grid.type in ("default", "lines", "linesAndChars"):
            name += "（每页约 %d 行）" % int((section.page_height - section.margin_top - section.margin_bottom) / grid.line_pitch)
        totals[name] += 1
    return share_summary(totals, label_of=str, unit="节") if totals else ""


def _needs_pagination(document: DocxDocument, expected: Any, label: str) -> CheckResult:
    """``lines_per_page`` / ``chars_per_page``：实际每页的行数、每行的字数要分页后才知道，读 docx 判不了。"""
    if isinstance(expected, bool) or not _is_number(expected):
        return CheckResult(unsupported="%s要求的机器值应是数字，暂不支持这种要求写法" % label)
    if expected == 0:
        return CheckResult(not_applicable_note="%s要求为 0（不检查），本项不检查" % label)
    return CheckResult(
        actual_summary=_grid_summary(document),
        notes=("%s需要分页信息，插件端补充（任务 32）；文档网格设置见实际值概况，仅供参考" % label,),
        undetermined=1,
        undetermined_what="项需分页后才能判定",
    )


def check_lines_per_page(document: DocxDocument, _results: ClassificationResults, expected: Any) -> CheckResult:
    """每页固定行数：web 端落需人工确认（需要分页信息，插件端补充，任务 32）。"""
    return _needs_pagination(document, expected, "每页固定行数")


def check_chars_per_line(document: DocxDocument, _results: ClassificationResults, expected: Any) -> CheckResult:
    """每行固定字数：web 端落需人工确认（需要分页信息，插件端补充，任务 32）。"""
    return _needs_pagination(document, expected, "每行固定字数")


# 不得出现倒页 ----------------------------------------------------------------------------------
#
# 口径（web 端读 docx 能判的范围）：倒页 = 页面内容被旋转 180°、要倒转过来才能读。docx 里能做到这一点的只有
# 把图片 / 文本框 / 形状旋转约 180°，这些显式设置判为违规。**横向页面不是倒页**（宽表格常用），只在说明里提一句；
# 图片自身内容倒置（扫描时就倒着）、打印装订后页面颠倒，读 docx 判不了——文档里有图片时落需人工确认。

_OBJECT_NAMES: dict[str, str] = {
    "inline_picture": "图片", "anchored_picture": "图片", "shape": "形状", "text_box": "文本框", "word_art": "艺术字",
    "group": "组合", "chart": "图表", "ole_object": "嵌入对象", "diagram": "图示", "picture_placeholder": "图片占位",
    "other": "图形",
}
#: 旋转角与 180° 相差不超过这个度数算「倒置」
UPSIDE_DOWN_TOLERANCE_DEG = 15.0


def is_upside_down(rotation_deg: Optional[float]) -> bool:
    """旋转角约等于 180°（按 360° 取模，留容差）。"""
    if rotation_deg is None:
        return False
    return abs(rotation_deg % 360 - 180) <= UPSIDE_DOWN_TOLERANCE_DEG


#: DrawingML 的命名空间（读图形对象自己的旋转角用）
_DRAWINGML_NS = "http://schemas.openxmlformats.org/drawingml/2006/main"


def object_rotation_deg(obj: Any) -> Optional[float]:
    """图形对象内容最终的旋转角（度，0–360）。

    文档模型只记了文本框正文的旋转（``wps:bodyPr/@rot``）与 VML 的 rotation；图片、形状自身的 ``a:xfrm/@rot``
    没有建进模型，这里从源元素上补读。两处都有时相加（框转 180°、框内文字再转 180° 是正的）。
    """
    frame = None
    if obj.element is not None:
        try:
            transform = next(obj.element.iter("{%s}xfrm" % _DRAWINGML_NS), None)
            raw = transform.get("rot") if transform is not None else None
            frame = int(raw) / 60000.0 if raw else None
        except (AttributeError, TypeError, ValueError):
            frame = None
    text = obj.rotation_deg
    if frame is None:
        return text
    if text is None:
        return frame % 360
    return (text + frame) % 360


def _part_label(story: str, part: Optional[str]) -> str:
    """非正文故事的位置：「页眉（header1.xml）」「文本框（无部件名时只写种类）」。"""
    kind = _KIND_NAME.get(story) or {"textbox": "文本框", "footnote": "脚注", "endnote": "尾注", "comment": "批注"}.get(story, story)
    stem = (part or "").rsplit("/", 1)[-1]
    return "%s（%s）" % (kind, stem) if stem else kind


def _story_of(document: DocxDocument, story: str, part: Optional[str]) -> str:
    """记录用的故事名：页眉 / 页脚按部件名里的序号写成 ``header-1``（与页眉页脚的违规记录一致），其它故事照原样。"""
    if story not in _KIND_NAME or not part:
        return story
    return story_name(story, part, 0)


def _object_location(document: DocxDocument, obj: Any) -> tuple[str, Optional[int]]:
    """图形对象的位置标签与所在节：锚在正文段落上按段序号，否则按部件。"""
    name = _OBJECT_NAMES.get(obj.kind, obj.kind)
    if obj.paragraph_index is not None and obj.story == MAIN_STORY:
        paragraph = document.paragraph(obj.paragraph_index)
        return "%s的%s" % (location_of(paragraph), name), paragraph.section_index
    return "%s的%s" % (_part_label(obj.story, obj.part), name), None


def check_no_rotated_page(document: DocxDocument, _results: ClassificationResults, expected: Any) -> CheckResult:
    """不得出现倒页：图片 / 文本框 / 形状被旋转约 180° 即违规；横向页面只提示不计；有图片时另需人工确认。"""
    unsupported = _switch_result(expected)
    if unsupported is not None:
        return unsupported
    violations: list[Violation] = []
    for obj in document.objects:
        rotation = object_rotation_deg(obj)
        if obj.parent_group is not None or not is_upside_down(rotation):
            continue
        label, section_index = _object_location(document, obj)
        name = _OBJECT_NAMES.get(obj.kind, obj.kind)
        violations.append(Violation(
            story=obj.story,
            section_index=section_index,
            paragraph_index=obj.paragraph_index if obj.story == MAIN_STORY else None,
            location_label=clip(label, LOCATION_MAX_CHARS),
            excerpt="",
            actual_value={"kind": obj.kind, "rotation_deg": rotation, "name": obj.name, "story": obj.story},
            actual_display="旋转 %s° 的%s" % (fmt_number(rotation % 360), name),
            detail="要求不得出现倒页；%s被旋转了 %s°（内容倒置）" % (label, fmt_number(rotation % 360)),
        ))
    landscape = [section.index for section in document.sections if _effective_orientation(section) == "landscape"]
    notes: tuple[str, ...] = (
        "倒页只查了文档里的显式旋转设置（旋转约 180° 的图片、文本框、形状）；打印、装订后页面颠倒的情况读 docx 判不了，需人工翻看",
    )
    if landscape:
        notes += ("%s是横向页面；横向页面本身不是倒页，未计违规" % section_label(landscape),)
    pictures = len(document.images)
    return CheckResult(
        violations=tuple(violations),
        actual_summary="旋转 180° 的图形 %d 个" % len(violations) if violations else "没有旋转 180° 的图形",
        notes=notes,
        undetermined=pictures,
        undetermined_what="张图片（图片内容是否倒置读 docx 判不了）",
    )


# 不允许插入超链接 ------------------------------------------------------------------------------


def check_no_hyperlink(document: DocxDocument, _results: ClassificationResults, expected: Any) -> CheckResult:
    """不允许插入超链接：指向文档外部的链接（网址、文件路径、邮件地址等，含 HYPERLINK 域）每处一条违规。

    指向文档内书签的链接（如目录条目的跳转）不离开文档，不算违规，只在说明里写明处数；既没有目标也没有书签的
    链接读不出指向，计入判不准。
    """
    unsupported = _switch_result(expected)
    if unsupported is not None:
        return unsupported
    violations: list[Violation] = []
    internal = unknown = 0
    for link in document.hyperlinks:
        if link.target is None:
            if link.anchor is not None:
                internal += 1
            else:
                unknown += 1
            continue
        paragraph_index = link.paragraph_index if link.story == MAIN_STORY else None
        section_index = None
        if paragraph_index is not None:
            location = "第 %d 段" % paragraph_index
            section_index = document.paragraph(paragraph_index).section_index
        else:
            location = _part_label(link.story, link.part)
        shown = clip(" ".join(link.display_text.split()), 120)
        violations.append(Violation(
            story=_story_of(document, link.story, link.part),
            section_index=section_index,
            paragraph_index=paragraph_index,
            char_start=link.char_start if paragraph_index is not None else None,
            char_end=link.char_end if paragraph_index is not None else None,
            location_label=clip(location, LOCATION_MAX_CHARS),
            excerpt=clip(" ".join(link.display_text.split()), EXCERPT_MAX_CHARS),
            actual_value={"target": link.target, "via_field": link.via_field, "story": link.story, "part": link.part},
            actual_display=clip("链接到 %s" % link.target, DISPLAY_MAX_CHARS),
            detail=clip(
                "要求不允许插入超链接；%s的%s链接到 %s" % (location, "「%s」" % shown if shown else "文字", link.target),
                DETAIL_MAX_CHARS,
            ),
        ))
    notes: tuple[str, ...] = ()
    if internal:
        notes += ("另有 %d 处指向文档内书签的链接（如目录条目的跳转），不离开文档，未计违规" % internal,)
    total = len(violations)
    if not total and not internal and not unknown:
        summary = "文档里没有超链接"
    else:
        summary = "超链接 %d 处%s%s" % (
            total + internal + unknown, "（%d 处指向文档外部）" % total if total else "",
            "、%d 处指向文档内书签" % internal if internal else "")
    return CheckResult(
        violations=tuple(violations),
        actual_summary=summary,
        notes=notes,
        undetermined=unknown,
        undetermined_what="处超链接（读不出指向）",
    )


# 不允许设置纸张底色 ----------------------------------------------------------------------------


#: 衬在文字下方、铺到页面这么大比例的图形可能是整页底色 / 底图
_BIG_BACKGROUND_RATIO = 0.4
_DEFAULT_PAGE_EMU = (11906 * _EMU_PER_TWIP, 16838 * _EMU_PER_TWIP)  # A4


def is_big_background_object(document: DocxDocument, obj: Any) -> bool:
    """衬在文字下方（或环绕方式为「衬于文字下方」）、面积不小于页面 40% 的图形对象（组合成员不单算）。"""
    if obj.parent_group is not None or obj.width_emu is None or obj.height_emu is None:
        return False
    if not (obj.behind_text or obj.wrap_type == "behind"):
        return False
    page = next(((s.page_width * _EMU_PER_TWIP, s.page_height * _EMU_PER_TWIP) for s in document.sections if _has_page_size(s)),
                _DEFAULT_PAGE_EMU)
    return obj.width_emu * obj.height_emu >= _BIG_BACKGROUND_RATIO * page[0] * page[1]


def check_no_page_color(document: DocxDocument, _results: ClassificationResults, expected: Any) -> CheckResult:
    """不允许设置纸张底色：文档设置了页面背景（w:background 的底色、主题色或背景图）即违规，全文一条。

    没有页面背景、但有衬在文字下方的大图形（可能是整页底色 / 底图）时不判通过，落需人工确认。
    """
    unsupported = _switch_result(expected)
    if unsupported is not None:
        return unsupported
    background = document.background
    violations: list[Violation] = []
    notes: tuple[str, ...] = ()
    if background is not None and (background.has_color or background.image_part):
        color = background.color
        if color is not None and color.rgb:
            display = "页面底色 %s" % color_label("rgb", color.rgb.upper())
        elif background.image_part:
            display = "页面背景图"
        else:
            display = "页面底色 主题色（%s）" % background.theme_color
        detail = "要求不允许设置纸张底色；文档设置了%s" % display
        if background.display_background_shape is False:
            detail += "（文档未开启「显示页面背景」，打印时不显示，但设置仍在）"
        violations.append(Violation(
            story=MAIN_STORY,
            section_index=None,
            location_label="全文档",
            excerpt="",
            actual_value={
                "rgb": color.rgb if color is not None else None,
                "theme_color": background.theme_color,
                "image_part": background.image_part,
                "display_background_shape": background.display_background_shape,
            },
            actual_display=display,
            detail=detail,
        ))
    big = [obj for obj in document.objects if is_big_background_object(document, obj)]
    if big:
        notes += ("有 %d 个衬在文字下方的大图形（可能是整页底色 / 底图），需人工确认" % len(big),)
    return CheckResult(
        violations=tuple(violations),
        actual_summary="设置了页面背景" if violations else "文档没有设置页面背景",
        notes=notes,
        undetermined=0 if violations else len(big),
        undetermined_what="个衬在文字下方的大图形（可能是页面底色）",
    )


# 页码类 ----------------------------------------------------------------------------------------
#
# 页码 = 各节生效的页眉 / 页脚部件（含其中的文本框）以及正文、正文文本框里的 PAGE 域。格式看域代码里的
# 数字格式开关（``\* ROMAN``、``\* Arabic`` …）；没有开关时跟随所在节的页码格式设置（``w:pgNumType/@w:fmt``）。
# 字号、字体、对齐看域所在段落的**有效格式**。文档里没有页码域时这些项落「不适用」。

_NON_FORMAT_SWITCHES: frozenset[str] = frozenset(  # 域里不是数字格式的 \* 开关
    {"mergeformat", "lower", "upper", "firstcap", "caps", "charformat"},
)
_FIELD_SWITCH_FORMATS: dict[str, str] = {  # 域开关（小写）→ 页码格式名
    "arabic": "decimal", "roman": "upperRoman", "alphabetic": "upperLetter", "ordinal": "ordinal",
    "cardtext": "cardinalText", "ordtext": "ordinalText", "hex": "hex",
}
_PAGE_FORMATS: dict[str, tuple[str, str]] = {  # 页码格式（小写）→ (arabic | other, 展示)
    "decimal": ("arabic", "阿拉伯数字（1、2、3）"),
    "decimalfullwidth": ("arabic", "全角阿拉伯数字（１、２、３）"),
    "decimalhalfwidth": ("arabic", "半角阿拉伯数字（1、2、3）"),
    "decimalzero": ("arabic", "补零的阿拉伯数字（01、02）"),
    "upperroman": ("other", "大写罗马数字（Ⅰ、Ⅱ、Ⅲ）"),
    "lowerroman": ("other", "小写罗马数字（ⅰ、ⅱ）"),
    "upperletter": ("other", "大写英文字母（A、B、C）"),
    "lowerletter": ("other", "小写英文字母（a、b、c）"),
    "ordinal": ("other", "英文序数（1st、2nd）"),
    "cardinaltext": ("other", "英文数词（one、two）"),
    "ordinaltext": ("other", "英文序数词（first、second）"),
    "hex": ("other", "十六进制数字"),
    "chicago": ("other", "芝加哥格式数字"),
    "numberindash": ("other", "两侧加短横的数字（- 1 -）"),
    "decimalenclosedcircle": ("other", "带圈数字（①、②）"),
    "decimalenclosedfullstop": ("other", "加句点的数字（1.、2.）"),
    "decimalenclosedparen": ("other", "加括号的数字（(1)、(2)）"),
    "decimalenclosedcirclechinese": ("other", "带圈数字（①、②）"),
}
#: 汉字、日文、韩文等文字记法的页码格式——都不是阿拉伯数字
_TEXT_NUMERAL_FORMATS: frozenset[str] = frozenset({
    "ideographdigital", "japanesecounting", "japanesedigitaltenthousand", "japaneselegal", "japanesedigital",
    "chinesecounting", "chinesecountingthousand", "chineselegalsimplified", "ideographenclosedcircle",
    "ideographtraditional", "ideographzodiac", "ideographzodiactraditional", "ideographlegaltraditional",
    "taiwanesecounting", "taiwanesecountingthousand", "taiwanesedigital", "vietnamesecounting",
    "koreancounting", "koreandigital", "koreandigital2", "koreanlegal", "ganada", "chosung",
    "aiueo", "iroha", "aiueofullwidth", "irohafullwidth", "russianlower", "russianupper",
    "hebrew1", "hebrew2", "arabicalpha", "arabicabjad", "hindivowels", "hindiconsonants", "hindinumbers",
    "hindicounting", "thailetters", "thainumbers", "thaicounting", "bullet",
})
_PAGE_ALIGN_VALUES: dict[str, tuple[str, str]] = {  # w:jc → (left | center | right, 展示)
    "left": ("left", "左对齐"), "start": ("left", "左对齐"), "center": ("center", "居中"), "right": ("right", "右对齐"),
    "end": ("right", "右对齐"),
}


def field_number_format(instr: str) -> tuple[Optional[str], str]:
    """域代码里的数字格式开关 → (页码格式名, 开关原文)。没有数字格式开关是 ``(None, "")``；
    开关不认识是 ``(None, 开关原文)``。"""
    for token in re.findall(r"\\\*\s*([A-Za-z0-9]+)", instr):
        if token.casefold() in _NON_FORMAT_SWITCHES:
            continue
        return _FIELD_SWITCH_FORMATS.get(token.casefold()), token
    return None, ""


def page_number_format_category(fmt: Optional[str]) -> tuple[Optional[str], str]:
    """页码格式名 → (arabic | other, 展示)；不认识的格式是 ``(None, 格式名)``。"""
    if not fmt:
        return None, "未设置"
    folded = fmt.casefold()
    if folded in _PAGE_FORMATS:
        return _PAGE_FORMATS[folded]
    if folded in _TEXT_NUMERAL_FORMATS:
        return "other", "汉字或其它文字记法的数字"
    return None, fmt


@dataclass
class _PageNumberSite:
    """一处页码域：所在故事、部件、生效的节，以及域所在段落。"""

    story: str
    part: Optional[str]
    sections: list[int]
    where: str  # 「页脚」「首页页脚」「正文」「文本框」
    paragraph: Paragraph
    field: Any

    @property
    def in_main(self) -> bool:
        return self.story == MAIN_STORY

    @property
    def location_label(self) -> str:
        if self.in_main:
            return location_of(self.paragraph)
        inner = "第 %d 段" % self.paragraph.index_in_story if self.paragraph.story in _KIND_NAME else ""
        return clip("%s%s（%s）" % (self.where, inner, section_label(self.sections) or "节未知"), LOCATION_MAX_CHARS)

    @property
    def excerpt(self) -> str:
        return clip(" ".join(self.paragraph.visible_text.split()), EXCERPT_MAX_CHARS)

    def sections_text(self) -> str:
        return section_label(self.sections) if self.sections else self.where

    def violation(
        self, *, section_index: Optional[int], actual_value: Any, actual_display: str, detail: str, per_section: bool = False,
    ) -> Violation:
        # 按节逐个判的项（页码格式）：同一个页码域被多节共用、只报其中某一节时，位置标签只写这一节
        label = self.location_label
        if per_section and section_index is not None and len(self.sections) > 1:
            label = clip(label.replace(section_label(self.sections), section_label([section_index])), LOCATION_MAX_CHARS)
        return Violation(
            story=self.story,
            section_index=section_index,
            paragraph_index=self.paragraph.index if self.in_main else None,
            char_start=self.field.char_start if self.in_main else None,
            char_end=self.field.char_end if self.in_main else None,
            location_label=label,
            excerpt=self.excerpt,
            actual_value=actual_value,
            actual_display=actual_display,
            detail=clip(detail, DETAIL_MAX_CHARS),
        )


def page_number_sites(document: DocxDocument) -> list[_PageNumberSite]:
    """文档里全部页码域（PAGE 域），按部件在文档里出现的先后；首页 / 偶数页部件只在对应的节开启了才生效。"""
    uses, _unused = effective_parts(document)
    ordinal: Counter = Counter()
    sites: list[_PageNumberSite] = []
    seen: set[int] = set()
    for use in uses:
        ordinal[use.kind] += 1
        paragraphs = list(use.part.paragraphs) + [
            p for box in document.textboxes if box.story == use.kind and box.part == use.part.part for p in box.paragraphs
        ]
        for paragraph in paragraphs:
            seen.add(id(paragraph))
            for field in paragraph.fields:
                if field.name == "PAGE":
                    sites.append(_PageNumberSite(
                        story=story_name(use.kind, use.part.part, ordinal[use.kind]), part=use.part.part,
                        sections=list(use.sections), where="、".join(sorted(set(use.variants))), paragraph=paragraph, field=field,
                    ))
    for paragraph in document.iter_paragraphs((MAIN_STORY, "textbox")):
        if id(paragraph) in seen:
            continue
        for field in paragraph.fields:
            if field.name != "PAGE":
                continue
            if paragraph.story == MAIN_STORY:
                story, where = MAIN_STORY, "正文"
                sections = [paragraph.section_index] if paragraph.section_index is not None else []
            else:
                box = next((b for b in document.textboxes if any(p is paragraph for p in b.paragraphs)), None)
                anchor = document.paragraph(box.anchor_paragraph) if box is not None and box.anchor_paragraph is not None else None
                story, where = "textbox", "文本框"
                sections = [anchor.section_index] if anchor is not None and anchor.section_index is not None else []
            sites.append(_PageNumberSite(
                story=story, part=paragraph.part, sections=sections, where=where, paragraph=paragraph, field=field,
            ))
    return sites


def _no_page_number(document: DocxDocument, label: str) -> CheckResult:
    return CheckResult(not_applicable_note="文档里没有页码域，%s没有可检查的对象" % label)


def check_no_page_number(document: DocxDocument, _results: ClassificationResults, expected: Any) -> CheckResult:
    """不允许设置页码：任何生效的页眉 / 页脚（或正文、文本框）里有页码域即违规，每个含页码域的段落一条。"""
    unsupported = _switch_result(expected)
    if unsupported is not None:
        return unsupported
    sites = page_number_sites(document)
    if not sites:
        return CheckResult(actual_summary="文档里没有页码域")
    violations = [
        site.violation(
            section_index=min(site.sections) if site.sections else None,
            actual_value={
                "sections": site.sections, "part": site.part, "field": site.field.instr.strip(),
                "text": site.excerpt[:200],
            },
            actual_display=clip("「%s」" % site.excerpt if site.excerpt else "页码域（没有显示文字）", DISPLAY_MAX_CHARS),
            detail="要求不允许设置页码；%s有页码域%s" % (
                site.sections_text(), "「%s」" % site.excerpt if site.excerpt else ""),
        )
        for site in sites
    ]
    return CheckResult(violations=tuple(violations), actual_summary="页码域 %d 处" % len(violations))


def check_page_num_arabic(document: DocxDocument, _results: ClassificationResults, expected: Any) -> CheckResult:
    """页码必须为阿拉伯数字：域代码指定了罗马数字、字母等格式，或所在节的页码格式不是十进制，即违规。"""
    unsupported = _switch_result(expected)
    if unsupported is not None:
        return unsupported
    sites = page_number_sites(document)
    if not sites:
        return _no_page_number(document, "页码格式")
    totals: Counter = Counter()
    violations: list[Violation] = []
    undetermined = 0
    for site in sites:
        switch_format, switch_text = field_number_format(site.field.instr)
        counted: set[str] = set()  # 概况按页码域计数：一个域被多节共用、逐节判时每种格式只记一次
        # 域开关指定了格式：与节无关，这一处记一条；否则逐节看页码格式设置
        targets = [site.sections[0]] if switch_text and site.sections else (site.sections or [None])
        for section_index in targets:
            source = "域代码指定"
            if switch_text:
                fmt = switch_format
            elif section_index is not None:
                fmt = document.sections[section_index].page_number_format or "decimal"
                source = "节的页码格式设置"
            else:
                fmt = None
            category, shown = page_number_format_category(fmt)
            if category is None:
                undetermined += 1
                shown = "判不准"
            if shown not in counted:
                counted.add(shown)
                totals[shown] += 1
            if category is None:
                continue
            if category == "arabic":
                continue
            violations.append(site.violation(
                section_index=section_index,
                actual_value={"format": fmt, "source": source, "field": site.field.instr.strip(), "sections": site.sections},
                actual_display=shown,
                detail="要求页码为阿拉伯数字；%s的页码格式是%s（%s）" % (
                    section_label([section_index]) if section_index is not None else site.where, shown, source),
                per_section=True,
            ))
    return CheckResult(
        violations=tuple(violations),
        actual_summary=share_summary(totals, label_of=str, unit="处"),
        undetermined=undetermined,
        undetermined_what="处页码（格式判不准）",
    )


def check_page_num_continuous(document: DocxDocument, _results: ClassificationResults, expected: Any) -> CheckResult:
    """页码须连续：任何一节设置了「起始页码」（w:pgNumType/@w:start）都是重新编号，记该节一条违规；
    第一节从 1 起以外的数字开始同样算。各节都没写起始页码 = 续前节，通过。"""
    unsupported = _switch_result(expected)
    if unsupported is not None:
        return unsupported
    if not page_number_sites(document):
        return _no_page_number(document, "页码连续性")
    violations: list[Violation] = []
    for section in document.sections:
        start = section.page_number_start
        if start is None or (section.index == 0 and start == 1):
            continue
        violations.append(_section_violation(
            section,
            actual_value={"start": start},
            actual_display="从 %d 开始编号" % start,
            detail="要求页码连续；第 %d 节的页码%s（没有续前节）" % (
                section.index + 1, "从 %d 开始" % start if section.index == 0 else "重新从 %d 开始编号" % start),
        ))
    total = len(document.sections)
    summary = "共 %d 节，%s" % (total, "页码未重新编号" if not violations else "%d 节重新编号" % len(violations))
    return CheckResult(violations=tuple(violations), actual_summary=summary)


def _field_runs(paragraph: Paragraph, field: Any) -> tuple[Any, ...]:
    """页码域结果文字所在的 run；域没有结果文字时取域起始处（``fldChar begin``）的 run——Word 让域结果沿用
    域代码第一个字符的格式，域代码中间的 run 不算。"""
    runs = tuple(
        run for run in paragraph.runs
        if run.char_end > run.char_start and run.char_start < field.char_end and run.char_end > field.char_start
    )
    if runs:
        return runs
    code_runs = sorted(
        (run for run in paragraph.runs if run.char_start == run.char_end and field.char_start <= run.char_start <= field.char_end),
        key=lambda run: run.char_start,
    )
    return code_runs[:1]


def _number_sites(document: DocxDocument, expected: Any, label: str) -> Optional[CheckResult]:
    """页码格式类（对齐 / 字号 / 字体）的共同入口：文档里没有页码域时落不适用，否则返回 None。"""
    if not page_number_sites(document):
        return _no_page_number(document, label)
    return None


def check_page_num_align(document: DocxDocument, _results: ClassificationResults, expected: Any) -> CheckResult:
    """页码对齐方式：页码域所在段落的对齐（left 左 / center 居中 / right 右）应符合要求。

    没写对齐按 Word 缺省的左对齐计；段落是两端对齐 / 分散对齐，或页码前面有制表符（位置由制表位决定）时判不准。
    """
    if not isinstance(expected, str) or expected not in {"left", "center", "right"}:
        return CheckResult(unsupported="页码对齐方式的机器值应是 left（左对齐）、center（居中）或 right（右对齐），暂不支持这种要求写法")
    empty = _number_sites(document, expected, "页码对齐")
    if empty is not None:
        return empty
    wanted = _PAGE_ALIGN_VALUES[expected][1]
    totals: Counter = Counter()
    violations: list[Violation] = []
    undetermined = 0
    for site in page_number_sites(document):
        paragraph = site.paragraph
        alignment = paragraph.props.alignment
        tabbed = TAB_CHAR in paragraph.text[: site.field.char_start]
        resolved = None if tabbed else _PAGE_ALIGN_VALUES.get(alignment or "left")
        if alignment is None and not tabbed:
            actual = ("left", "左对齐（未显式设置）")
        elif resolved is None:
            undetermined += 1
            totals["判不准"] += 1
            continue
        else:
            actual = resolved
        totals[actual[1]] += 1
        if actual[0] == expected:
            continue
        violations.append(site.violation(
            section_index=min(site.sections) if site.sections else None,
            actual_value={"alignment": alignment, "implicit": alignment is None},
            actual_display=actual[1],
            detail="要求页码%s；%s的页码实际是%s" % (wanted, site.sections_text(), actual[1]),
        ))
    return CheckResult(
        violations=tuple(violations),
        actual_summary=share_summary(totals, label_of=str, unit="处"),
        undetermined=undetermined,
        undetermined_what="处页码（对齐方式判不准）",
    )


def check_page_num_size(document: DocxDocument, _results: ClassificationResults, expected: Any) -> CheckResult:
    """页码字号：页码域结果文字的有效字号（半磅）应等于要求值；0 表示不检查。"""
    if isinstance(expected, bool) or not _is_number(expected):
        return CheckResult(unsupported="页码字号要求的机器值应是字号（半磅值），暂不支持这种要求写法")
    if expected == 0:
        return CheckResult(not_applicable_note="页码字号要求为 0（不检查），本项不检查")
    empty = _number_sites(document, expected, "页码字号")
    if empty is not None:
        return empty
    wanted = int(expected)
    wanted_display = size_label(wanted)
    totals: Counter = Counter()
    violations: list[Violation] = []
    undetermined = 0
    for site in page_number_sites(document):
        sizes: set[int] = set()
        for run in _field_runs(site.paragraph, site.field):
            if run.props.size is not None:
                sizes.add(run.props.size)
        mark = site.paragraph.mark_props
        if not sizes and mark is not None and mark.size is not None:
            sizes.add(mark.size)
        if not sizes:
            undetermined += 1
            totals["判不准"] += 1
            continue
        ordered = sorted(sizes)
        shown = "、".join(size_label(size) for size in ordered)
        totals[shown] += 1
        if ordered == [wanted]:
            continue
        violations.append(site.violation(
            section_index=min(site.sections) if site.sections else None,
            actual_value={"size_half_points": ordered},
            actual_display=shown,
            detail="要求页码字号%s；%s的页码实际是%s" % (wanted_display, site.sections_text(), shown),
        ))
    return CheckResult(
        violations=tuple(violations),
        actual_summary=share_summary(totals, label_of=str, unit="处"),
        undetermined=undetermined,
        undetermined_what="处页码（字号判不准）",
    )


def check_page_num_font(document: DocxDocument, _results: ClassificationResults, expected: Any) -> CheckResult:
    """页码字体：页码域结果文字的有效东亚字体应在要求的字体里。

    与正文 / 标题的字体项同一口径：「字体」按东亚字体槽位判，页码虽是数字，要求「宋体」时看的是中文字体设置；
    西文字体另记在 ``actual_value`` 里，不参与判定。
    """
    if not isinstance(expected, list) or not expected or not all(isinstance(name, str) and name.strip() for name in expected):
        return CheckResult(unsupported="页码字体要求的机器值应是非空的字体名列表，暂不支持这种要求写法")
    empty = _number_sites(document, expected, "页码字体")
    if empty is not None:
        return empty
    wanted_keys = {font_key(name) for name in expected}
    wanted_display = "、".join(expected)
    totals: Counter = Counter()
    violations: list[Violation] = []
    undetermined = 0
    for site in page_number_sites(document):
        east: set[str] = set()
        west: set[str] = set()
        runs = _field_runs(site.paragraph, site.field)
        for run in runs:
            if run.props.fonts.eastAsia:
                east.add(run.props.fonts.eastAsia)
            for name in (run.props.fonts.ascii, run.props.fonts.hAnsi):
                if name:
                    west.add(name)
        mark = site.paragraph.mark_props
        if not east and mark is not None and mark.fonts.eastAsia:
            east.add(mark.fonts.eastAsia)
        if not east:
            undetermined += 1
            totals["判不准"] += 1
            continue
        ordered = sorted(east)
        shown = "、".join(ordered)
        totals[shown] += 1
        if all(font_key(name) in wanted_keys for name in ordered):
            continue
        violations.append(site.violation(
            section_index=min(site.sections) if site.sections else None,
            actual_value={"fonts": ordered, "west_fonts": sorted(west)},
            actual_display=shown,
            detail="要求页码字体为%s；%s的页码实际是%s" % (wanted_display, site.sections_text(), shown),
        ))
    return CheckResult(
        violations=tuple(violations),
        actual_summary=share_summary(totals, label_of=str, unit="处"),
        undetermined=undetermined,
        undetermined_what="处页码（字体判不准）",
    )


__all__ = [
    "MARGIN_ITEMS",
    "MARGIN_TOLERANCE_CM",
    "check_margin_bottom",
    "check_margin_left",
    "check_margin_right",
    "check_margin_top",
    "check_no_header_footer",
    "effective_parts",
    # 任务 14
    "UPSIDE_DOWN_TOLERANCE_DEG",
    "check_chars_per_line",
    "check_footer_margin",
    "check_gutter",
    "check_header_margin",
    "check_lines_per_page",
    "check_margin_max",
    "check_margin_min",
    "check_no_hyperlink",
    "check_no_page_color",
    "check_no_page_number",
    "check_no_rotated_page",
    "check_orientation",
    "check_page_num_align",
    "check_page_num_arabic",
    "check_page_num_continuous",
    "check_page_num_font",
    "check_page_num_size",
    "check_paper",
    "field_number_format",
    "is_big_background_object",
    "is_upside_down",
    "page_number_format_category",
    "page_number_sites",
]
