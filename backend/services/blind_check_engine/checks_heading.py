"""标题层级与分级格式（纯函数，任务 15）：标题通用对齐 / 缩进 / 行距、一至七级标题的字体 / 字号 / 对齐 / 缩进、
标题级数与大纲级别、每章另起一页、标题空格，以及几个决定「标题怎么认」的开关。

每个检查函数的签名都是 ``(document, results, expected) -> CheckResult``（与 checks_text 相同）：输入文档模型、归类结果和
要求的机器值，输出全部违规 + 实际值概况；不碰数据库、不看等级，落库由 runner 做。

实际值口径（同任务 07 / 13）：

- **范围**：归 ``heading`` 且高 / 中置信、不在封面区的段落（``scope.heading_classes``）；分级项只取那一级。
  级别取归类的有效大纲级别 / 标题样式级别。文档里没有可靠标题时标题类项由 runner 落「需人工确认」。
- **一律按有效格式判**：样式带来的对齐、缩进、行距、字体、字号已合并进 ``Paragraph.props`` / 片段的 ``RunProps``。
  字体看东亚字体（中日韩文字），字号看全部可见字符；对齐、缩进（首行缩进，字符）、行距按段判，一段一条记录。
- **继承**（「继承通用设置 / 同正文」）：由调度器在检查那一刻按同一方案里被继承项的取值解析
  （``runner.resolve_inherited_value``，被继承项缺失、停用或没填取值时落「需人工确认」），到这里拿到的 ``expected``
  已经是解析后的机器值。「二级及以下标题按正文口径检测」开启时二级及以上分级项该继承哪一项，见 :func:`inherit_target`。
- **开关类**（``sub_levels_follow_body`` / ``detect_by_style`` / ``short_line_detect``）本身不查格式，只说明它们怎么影响
  标题范围与继承，结论是「不适用」加覆盖说明；``no_word_heading_style`` 查的是「有没有段落靠 Word 标题样式或大纲级别
  当标题」，查到才是违规。
"""

from __future__ import annotations

import re
from typing import Any, Iterable, Optional

from backend.services.blind_check_docx.classify import COVER, ClassificationResults
from backend.services.blind_check_docx.model import PAGE_BREAK_CHAR, DocxDocument, Paragraph
from backend.services.blind_check_values import INHERIT_TARGETS

from backend.services.blind_check_engine import checks_para as _para
from backend.services.blind_check_engine import checks_text as _text
from backend.services.blind_check_engine.scope import heading_classes, heading_classes_of_level
from backend.services.blind_check_engine.types import CheckResult, item_field

#: 一至七级的中文名
LEVEL_NAMES = ("", "一级", "二级", "三级", "四级", "五级", "六级", "七级")
#: 分级覆盖项的四种格式
LEVEL_ATTRS = ("font", "size", "align", "indent_chars")
#: 继承时可能被引用的检测项的中文名（方案里的检查项没带 label 时用）
LABELS: dict[tuple[str, str], str] = {
    ("heading", "font_names"): "标题通用字体",
    ("heading", "size_half_points"): "标题通用字号",
    ("heading", "align"): "标题通用对齐方式",
    ("heading", "indent_chars"): "标题通用缩进",
    ("heading", "sub_levels_follow_body"): "二级及以下标题按正文口径检测",
    ("body", "font_names"): "正文字体",
    ("body", "size_half_points"): "正文字号",
    ("body", "align"): "正文对齐方式",
    ("body", "first_line_indent_chars"): "正文首行缩进",
}


def level_name(level: int) -> str:
    return "%s标题" % LEVEL_NAMES[level]


# ---------------------------------------------------------------------------
# 继承目标（纯函数；与 runner.resolve_inherited_value 的规则一致，真实路径以调度器为准，这里只用于单测和说明）
# ---------------------------------------------------------------------------

#: 「二级及以下标题按正文口径检测」开启时，二至七级标题这些分级项写「继承通用设置」改按正文对应项。
#: 缩进不在此列：标题的缩进是整段缩进，正文只有首行缩进，不是同一个属性。
SUB_LEVEL_BODY_TARGETS: dict[str, tuple[str, str]] = {
    "size_half_points": ("body", "size_half_points"),
    "font_names": ("body", "font_names"),
    "align": ("body", "align"),
}


def sub_levels_follow_body_on(items: Optional[Iterable[Any]]) -> bool:
    """方案里「二级及以下标题按正文口径检测」是否启用且为「是」。"""
    for entry in items or ():
        if (item_field(entry, "group_key"), item_field(entry, "item_key")) == ("heading", "sub_levels_follow_body"):
            return item_field(entry, "enabled", True) is not False and item_field(entry, "value") is True
    return False


def inherit_target(key: tuple[str, str], item: Any, items: Optional[Iterable[Any]]) -> Optional[tuple[str, str]]:
    """一个分级项留空时按哪一项的取值判 → (分组, 检测项)；不是分级项时为 None。

    - 检查项上写的 ``inherit_from``（规范化给出的「同正文 / 继承通用设置」目标）是基准；
    - 「二级及以下标题按正文口径检测」开启、本项是二至七级的字号 / 字体 / 对齐、且写的是「继承标题通用项」时，
      改按**正文**对应项（:data:`SUB_LEVEL_BODY_TARGETS`）；一级标题、缩进、开关关闭时不变；
    - 检查项上没写继承目标时按 ``blind_check_values.INHERIT_TARGETS`` 的通用项。
    """
    targets = INHERIT_TARGETS.get(key)
    if targets is None:
        return None
    written = item_field(item, "inherit_from")
    target = (str(written[0]), str(written[1])) if isinstance(written, (list, tuple)) and len(written) == 2 else targets.generic
    if target is None:
        return targets.body
    item_key = key[1]
    retarget = SUB_LEVEL_BODY_TARGETS.get(target[1]) if target[0] == "heading" else None
    if retarget and key[0] == "heading" and item_key[:3] in tuple("lv%d" % n for n in range(2, 8)) and sub_levels_follow_body_on(items):
        return retarget
    return target


# ---------------------------------------------------------------------------
# 四种格式在给定范围上的判定（标题通用项与分级项共用）
# ---------------------------------------------------------------------------


def _number_value(value: Any) -> Any:
    """缩进要求的机器值：目录选项是字符串（'0' / '1' / '2'）时转成数字；其余原样。"""
    if isinstance(value, str) and value.strip():
        try:
            return float(value)
        except ValueError:
            return value
    return value


def _picked_font(picked, value: Any, name: str) -> CheckResult:
    names = _text._expected_fonts(value)
    if names is None:
        return CheckResult(unsupported="字体要求的机器值不是字体名列表，暂不支持这种要求写法")
    if not _text.has_cjk_font(names):
        return CheckResult(unsupported="要求里只有西文字体名（%s）：只按东亚字体判，请补写中文字体后重新发起" % _text.fonts_display(names))
    allowed = {_text.font_key(font) for font in names}
    return _text._scan(
        picked,
        attr=_text._east_asia_font,
        weight=_text._weight_east_asia,
        accept=lambda key: key in allowed,
        expected_display="%s用%s" % (name, _text.fonts_display(names)),
        unit="字",
        value_of=lambda _key, display, count: {"font": display, "chars": count},
        unknown_what="个字的字体解析不出来",
        empty_note="%s里没有用东亚字体显示的字符（中日韩文字、全角符号），没有可检查的对象" % name,
    )


def _picked_size(picked, value: Any, name: str) -> CheckResult:
    size = _text._expected_size(value)
    if size is None:
        return CheckResult(unsupported="字号要求的机器值不是半磅值，暂不支持这种要求写法")
    return _text._scan(
        picked,
        attr=_text._size,
        weight=_text._weight_all,
        accept=lambda key: key == size,
        expected_display="%s%s" % (name, _text.size_label(size)),
        unit="字",
        value_of=lambda key, _display, count: {"half_points": key, "chars": count},
        unknown_what="个字的字号解析不出来",
        empty_note="%s里没有文字，没有可检查的对象" % name,
    )


def _picked_align(picked, value: Any, name: str) -> CheckResult:
    if value not in ("left", "center", "right", "both"):
        return CheckResult(unsupported="对齐方式要求的机器值不是「左对齐 / 居中 / 右对齐 / 两端对齐」之一，暂不支持这种要求写法")
    return _para._align_check(picked, value, scope_name=name)


def _picked_indent(picked, document: DocxDocument, value: Any, name: str) -> CheckResult:
    bounds = _para.expected_chars(_number_value(value))
    if bounds is None:
        return CheckResult(unsupported="缩进要求的机器值不是字符数或区间，暂不支持这种要求写法")
    return _para._indent_check(
        picked, document, _number_value(value),
        expected_display="%s%s" % (name, _para._indent_expected_display(*bounds, "首行缩进")),
        empty_note="%s里没有可检查的段落" % name,
        actual_of=_para._first_line_actual,
    )


def _picked_spacing(picked, document: DocxDocument, value: Any, name: str) -> CheckResult:
    want = _text._expected_spacing(value)
    if want is None:
        return CheckResult(unsupported="行距要求的机器值不是「单倍 / 倍数 / 固定值」三种之一，暂不支持这种要求写法")
    expected_display = _text.spacing_display(want)
    totals: dict[str, int] = {}
    violations = []
    for _item, paragraph in picked:
        actual, display, kind = _text.line_spacing_actual(paragraph.props)
        totals[display] = totals.get(display, 0) + 1
        if _text._spacing_matches(want, actual, kind):
            continue
        violations.append(
            _para._violation(
                paragraph, actual_value=actual, actual_display=display,
                detail="要求%s%s；本段实际是%s" % (name, expected_display, display),
            )
        )
    return CheckResult(
        violations=tuple(violations),
        actual_summary=_text.share_summary(totals, label_of=lambda key: str(key), unit="段"),
    )


#: 分级覆盖的四种格式 → 在给定范围上判定
_FORMAT_CHECKS = {
    "font": lambda picked, document, value, name: _picked_font(picked, value, name),
    "size": lambda picked, document, value, name: _picked_size(picked, value, name),
    "align": lambda picked, document, value, name: _picked_align(picked, value, name),
    "indent_chars": lambda picked, document, value, name: _picked_indent(picked, document, value, name),
}


def _format_check(picked, document: DocxDocument, expected: Any, *, attr: str, name: str, empty_note: str) -> CheckResult:
    """一个格式项的完整判定：要求写法不支持 → 范围里没有对象（不适用）→ 判定。"""
    check = _FORMAT_CHECKS[attr]
    probe = check([], document, expected, name)
    if probe.unsupported:
        return probe
    if not picked:
        return CheckResult(not_applicable_note=empty_note)
    return check(picked, document, expected, name)


def _level_check(level: int, attr: str):
    """「N 级标题字体 / 字号 / 对齐 / 缩进」：范围是这一级的标题（没有这一级的标题时不适用）。"""
    name = level_name(level)

    def check(document: DocxDocument, results: ClassificationResults, expected: Any) -> CheckResult:
        return _format_check(
            _text.pick(document, heading_classes_of_level(results, level)), document, expected,
            attr=attr, name=name, empty_note="文档里没有可判定的%s段落，本项没有可检查的对象" % name,
        )

    check.__doc__ = "%s%s" % (name, {"font": "字体", "size": "字号", "align": "对齐方式", "indent_chars": "缩进"}[attr])
    return check


def _generic_check(attr: str, name: str, label: str):
    """标题通用对齐 / 缩进：范围是各级标题（高 / 中置信、不在封面区）。"""

    def check(document: DocxDocument, results: ClassificationResults, expected: Any) -> CheckResult:
        return _format_check(
            _text.pick(document, heading_classes(results)), document, expected,
            attr=attr, name=name, empty_note="文档里没有可判定的标题段落，本项没有可检查的对象",
        )

    check.__doc__ = label
    return check


check_heading_indent_chars = _generic_check("indent_chars", "标题", "标题通用缩进")
check_heading_align = _generic_check("align", "标题", "标题通用对齐方式")


def check_heading_line_spacing(document: DocxDocument, results: ClassificationResults, expected: Any) -> CheckResult:
    """标题行距：各级标题（高 / 中置信）的有效行距都应是要求的单倍 / 倍数 / 固定值（一段一处）。"""
    picked = _text.pick(document, heading_classes(results))
    if not picked:
        return CheckResult(not_applicable_note="文档里没有可判定的标题段落，本项没有可检查的对象")
    return _picked_spacing(picked, document, expected, "标题")


#: 「N 级标题字体 / 字号 / 对齐 / 缩进」共 28 项：check_heading_lv1_font … check_heading_lv7_indent_chars
for _level in range(1, 8):
    for _attr in LEVEL_ATTRS:
        globals()["check_heading_lv%d_%s" % (_level, _attr)] = _level_check(_level, _attr)
del _level, _attr


# ---------------------------------------------------------------------------
# 标题级数与大纲级别（比的是文档里实际出现的级别）
# ---------------------------------------------------------------------------


def _whole_number(expected: Any, minimum: int) -> Optional[int]:
    """数值要求的机器值 → 不小于 ``minimum`` 的整数；不是就返回 None（暂不支持）。"""
    if isinstance(expected, bool) or not isinstance(expected, (int, float)) or expected != int(expected) or expected < minimum:
        return None
    return int(expected)


def check_heading_max_levels(document: DocxDocument, results: ClassificationResults, expected: Any) -> CheckResult:
    """标题级数：文档里出现的标题级别不得超过要求的级数，超出的每个标题段各一条记录。"""
    limit = _whole_number(expected, 1)
    if limit is None:
        return CheckResult(unsupported="标题级数要求的机器值应是不小于 1 的整数（级），暂不支持这种要求写法")
    picked = _text.pick(document, heading_classes(results))
    if not picked:
        return CheckResult(not_applicable_note="文档里没有可判定的标题段落，本项没有可检查的对象")
    violations = []
    for item, paragraph in picked:
        if item.level is None or item.level <= limit:
            continue
        violations.append(
            _para._violation(
                paragraph,
                actual_value={"level": item.level},
                actual_display=level_name(item.level),
                detail="要求标题不超过 %d 级；本段是%s，超出 %d 级" % (limit, level_name(item.level), item.level - limit),
            )
        )
    levels = sorted({item.level for item, _paragraph in picked if item.level is not None})
    return CheckResult(
        violations=tuple(violations),
        actual_summary="文档里出现 %d–%d 级标题（共 %d 段），超出 %d 级的 %d 段"
        % (levels[0], levels[-1], len(picked), limit, len(violations)),
    )


def _outline_check(document: DocxDocument, results: ClassificationResults, limit: int, expected_display: str) -> CheckResult:
    """前 ``limit`` 级标题（9 = 各级）都应有有效的大纲级别。像标题但只认出手工编号的段落（低置信）判不准。"""
    picked = _text.pick(document, heading_classes(results))
    if not picked:
        return CheckResult(not_applicable_note="文档里没有可判定的标题段落，本项没有可检查的对象")
    violations = []
    checked = 0
    for item, paragraph in picked:
        if item.level is None or item.level > limit:
            continue
        checked += 1
        level = paragraph.props.outline_level
        if level is not None and level < 9:
            continue
        violations.append(
            _para._violation(
                paragraph,
                actual_value={"level": item.level, "outline_level": None},
                actual_display="%s未设置大纲级别" % level_name(item.level),
                detail="要求%s；本段是%s，没有设置大纲级别" % (expected_display, level_name(item.level)),
            )
        )
    unsure = [item for item in results.main if item.category == "heading" and item.confidence == "low" and not item.in_cover]
    return CheckResult(
        violations=tuple(violations),
        actual_summary="前 %d 级标题共 %d 段，未设置大纲级别的 %d 段" % (limit, checked, len(violations)),
        undetermined=len(unsure),
        undetermined_what="段像标题但只认出手工编号、没设大纲级别（低置信，判不准）",
    )


def check_heading_min_outline_levels(document: DocxDocument, results: ClassificationResults, expected: Any) -> CheckResult:
    """标题大纲级别（前几级标题必须设置 Word 大纲级别）：0 = 不限，1 = 一级标题必须设，……最大 8 级。"""
    limit = _whole_number(expected, 0)
    if limit is None or limit > 8:
        return CheckResult(unsupported="大纲级别要求的机器值应是 0–8 的整数（级），暂不支持这种要求写法")
    if limit == 0:
        return CheckResult(not_applicable_note="要求为 0（不限），本项未检查")
    return _outline_check(document, results, limit, "前 %d 级标题设置大纲级别" % limit)


def check_heading_require_outline_level(document: DocxDocument, results: ClassificationResults, expected: Any) -> CheckResult:
    """标题须设大纲级别（旧口径）：开启等价于「标题大纲级别」填 8——各级标题都必须设大纲级别。"""
    if expected is not True:
        return CheckResult(unsupported="本项要求的机器值应为开关（是 / 否），暂不支持这种要求写法")
    return _outline_check(document, results, 9, "各级标题设置大纲级别")


# ---------------------------------------------------------------------------
# 识别方式的开关与每章另起一页
# ---------------------------------------------------------------------------

#: Word 内置标题样式的名字 / id：heading N / 标题 N / N 级标题
_BUILTIN_HEADING_RE = re.compile(r"^(?:heading|标题)\s*([1-9一二三四五六七八九])$|^([1-9一二三四五六七八九])级标题$")


def _word_heading_mark(document: DocxDocument, paragraph: Paragraph) -> Optional[str]:
    """这段靠什么被 Word 当作标题：段落样式链上的内置标题样式，或有效大纲级别（9 级是正文文本，不算）；都不是返回 None。"""
    table = document.styles
    for style_id in paragraph.style_chain:
        definition = table.styles.get(style_id) if table is not None else None
        if definition is None:
            continue
        for candidate in (definition.name or "", definition.style_id or ""):
            if _BUILTIN_HEADING_RE.match("".join(candidate.split()).casefold()):
                return "套用了 Word 标题样式「%s」" % (definition.name or definition.style_id)
    level = paragraph.props.outline_level
    if level is not None and level < 9:
        return "设置了 Word 大纲 %d 级" % (level + 1)
    return None


def _flow_classes(results: ClassificationResults) -> list:
    """正文流里的段落归类：封面区、表格单元格里、文本框里的都不算。"""
    return [item for item in results.main
            if item.index and not item.in_cover and not item.in_table and item.category != COVER and not item.blank]


def check_heading_no_word_heading_style(document: DocxDocument, results: ClassificationResults, expected: Any) -> CheckResult:
    """不得用 Word 标题样式：正文流里不应有段落套用 Word 内置的「标题 N」样式或设置大纲级别。
    查到的每段一条记录；一处都没有时结论是「不适用」（这是一条禁令，没有可报的对象不等于其它标题要求已满足）。"""
    if expected is not True:
        return CheckResult(unsupported="本项要求的机器值应为开关（是 / 否），暂不支持这种要求写法")
    violations = []
    seen = 0
    for item in _flow_classes(results):
        paragraph = document.paragraphs[item.index - 1]
        if paragraph.textbox_id is not None:
            continue
        seen += 1
        mark = _word_heading_mark(document, paragraph)
        if mark is None:
            continue
        violations.append(
            _para._violation(paragraph, actual_value={"word_heading_mark": True}, actual_display=mark,
                             detail="要求不得用 Word 标题样式或大纲级别标记标题；本段%s" % mark)
        )
    return CheckResult(
        violations=tuple(violations),
        actual_summary="正文里共 %d 段，用 Word 标题样式或大纲级别标记的 %d 段" % (seen, len(violations)),
        not_applicable_note=None if violations else
        "正文流里没有套用 Word 内置标题样式、也没有设置大纲级别的段落（共看了 %d 段），本项没有可报的违规；"
        "标题是否合规要看其它标题检查项的结论" % seen,
    )


def check_heading_detect_by_style(document: DocxDocument, results: ClassificationResults, expected: Any) -> CheckResult:
    """按标题样式识别：引擎本来就把套用标题样式（或设了大纲级别）的段落认作标题，本开关不改变标题范围。"""
    if expected is not True:
        return CheckResult(unsupported="本项要求的机器值应为开关（是 / 否），暂不支持这种要求写法")
    count = len(heading_classes(results))
    return CheckResult(
        not_applicable_note="引擎固定把套用标题样式或设了大纲级别的段落认作标题（本文档认出 %d 段），"
                            "本开关开启后标题范围不变，本项自身没有可检查的对象" % count
    )


#: 短行标题的线索：独立成行、字数很短、没有句读（「一、总则」这类带编号的段落归类时已是标题候选，不在正文里）
_SHORT_LINE_MAX = 20
_SENTENCE_MARKS = frozenset("，。；！？：:,.;:!?")


def _looks_like_short_heading(text: str) -> bool:
    body = "".join(text.split())
    if not 2 <= len(body) <= _SHORT_LINE_MAX or any(ch in body for ch in _SENTENCE_MARKS):
        return False
    # 至少两个字：「……」「表-16」这类符号 / 编号行不是标题
    return sum(1 for ch in body if "\u4e00" <= ch <= "\u9fff") >= 2


def check_heading_short_line_detect(document: DocxDocument, results: ClassificationResults, expected: Any) -> CheckResult:
    """短行标题识别：开启后，正文里独立成行、字数很短且没有句读的段落本该按标题检查，引擎没有把它们当标题，
    这些段落判不准（转需人工确认）；一处都没有时结论是「不适用」。"""
    if expected is not True:
        return CheckResult(unsupported="本项要求的机器值应为开关（是 / 否），暂不支持这种要求写法")
    picked = _text.pick(document, _para.body_classes(results))
    unsure = [paragraph for _item, paragraph in picked if _looks_like_short_heading(paragraph.visible_text)]
    if not unsure:
        return CheckResult(
            not_applicable_note="已按「独立成行、字数很短且没有句读」的线索看过正文（共 %d 段），没有疑似漏认的短行标题，"
                                "本项没有需要人工确认的段落" % len(picked)
        )
    samples = "、".join("「%s」" % paragraph.visible_text[:12] for paragraph in unsure[:5])
    return CheckResult(
        actual_summary="正文里有 %d 段像短行标题（未按标题检查）" % len(unsure),
        undetermined=len(unsure),
        undetermined_what="段像短行标题、但引擎没有把它们当标题检查（判不准）",
        notes=("这些段落可能是没认出来的标题：%s%s；请人工按标题的格式要求核对" % (samples, "等" if len(unsure) > 5 else ""),),
    )


def check_heading_sub_levels_follow_body(document: DocxDocument, results: ClassificationResults, expected: Any) -> CheckResult:
    """二级及以下标题按正文口径检测：本身不查格式，只决定二级及以上分级项留空时继承正文还是标题通用
    （见 :func:`inherit_target`）。"""
    if expected is not True:
        return CheckResult(unsupported="本项要求的机器值应为开关（是 / 否），暂不支持这种要求写法")
    return CheckResult(
        not_applicable_note="这是一个继承方式的开关，本项自身没有可检查的对象：开启后，二级至七级标题的字号、字体、对齐"
                            "在没有单独填写时按方案里「正文字号」「正文字体」「正文对齐方式」检测（缩进不随正文，仍按标题通用缩进）；"
                            "一级标题与单独填写了要求的分级项不受影响"
    )


def check_heading_chapter_new_page(document: DocxDocument, results: ClassificationResults, expected: Any) -> CheckResult:
    """每章另起一页：每个一级标题（高 / 中置信、在正文流里）都应另起一页——段落设了「段前分页」、标题段落里带手动分页符、
    或它前面最近的段落带手动分页符 / 分节符；文档正文流的第一段本身就在页首，不算违规。"""
    if expected is not True:
        return CheckResult(unsupported="本项要求的机器值应为开关（是 / 否），暂不支持这种要求写法")
    picked = _text.pick(document, heading_classes_of_level(results, 1))
    if not picked:
        return CheckResult(not_applicable_note="文档里没有可判定的一级标题段落，本项没有可检查的对象")
    first = min(item.index for item in _flow_classes(results) if item.index) if any(_flow_classes(results)) else None
    violations = []
    for _item, paragraph in picked:
        if _starts_new_page(document, paragraph, first):
            continue
        violations.append(
            _para._violation(paragraph, actual_value={"page_break_before": False}, actual_display="没有另起一页",
                             detail="要求每章另起一页；本章标题前没有分页符、分节符，也没有设置「段前分页」")
        )
    return CheckResult(
        violations=tuple(violations),
        actual_summary="共 %d 个一级标题，没有另起一页的 %d 个" % (len(picked), len(violations)),
    )


def _starts_new_page(document: DocxDocument, paragraph: Paragraph, first: Optional[int]) -> bool:
    if paragraph.props.page_break_before or PAGE_BREAK_CHAR in paragraph.text:
        return True
    if paragraph.index is None or (first is not None and paragraph.index <= first):
        return True  # 正文流的第一段：本身就在页首
    for previous in reversed(document.paragraphs[: paragraph.index - 1]):
        if previous.textbox_id is not None:
            continue
        if previous.ends_section or PAGE_BREAK_CHAR in previous.text:
            return True
        if previous.visible_text or previous.object_indexes:
            return False  # 往回遇到第一段有内容的段落，它后面没有分页 / 分节：这一章没有另起一页
    return True


# ---------------------------------------------------------------------------
# 标题不得有空格（口径同任务 13 的正文空格：只看可见字符里的空格，一段一条记录，每处都报）
# ---------------------------------------------------------------------------


def check_heading_no_spaces(document: DocxDocument, results: ClassificationResults, expected: Any) -> CheckResult:
    """标题不得有空格：标题段的可见文字里不应有空格（半角、不换行、全角各算一种）。"""
    if expected is not True:
        return CheckResult(unsupported="本项要求的机器值应为开关（是 / 否），暂不支持这种要求写法")
    picked = _text.pick(document, heading_classes(results))
    if not picked:
        return CheckResult(not_applicable_note="文档里没有可判定的标题段落，本项没有可检查的对象")
    totals: dict[str, int] = {}
    violations = []
    for _item, paragraph in picked:
        found: dict[str, list[tuple[int, int]]] = {}
        chars: dict[str, str] = {}
        count = 0
        run_start = None
        run_name = None
        for offset, ch in enumerate(paragraph.text):
            name = _para._space_name(ch)
            if name is None:
                if run_name is not None:
                    found.setdefault(run_name, []).append((run_start, offset))
                run_name = None
                continue
            if run_name != name:
                if run_name is not None:
                    found.setdefault(run_name, []).append((run_start, offset))
                run_name, run_start = name, offset
            chars.setdefault(name, ch)
            count += 1
        if run_name is not None:
            found.setdefault(run_name, []).append((run_start, len(paragraph.text)))
        totals["无空格" if not count else "有空格"] = totals.get("无空格" if not count else "有空格", 0) + 1
        if not count:
            continue
        spans = {name: _para._merge(places) for name, places in found.items()}
        char_count = {name: sum(end - start for start, end in places) for name, places in spans.items()}
        order = sorted(spans, key=lambda name: -char_count[name])
        names_text = "、".join("%s %d 个" % (name, char_count[name]) for name in order)
        violations.append(
            _para._violation(
                paragraph,
                actual_value=[{"kind": name, "char": chars[name], "chars": char_count[name], "spans": spans[name]} for name in order],
                actual_display=names_text,
                detail="要求标题不得有空格；本段有 %s（共 %d 处）" % (names_text, sum(len(spans[name]) for name in order)),
                char_start=min(spans[name][0][0] for name in order),
                char_end=max(spans[name][-1][1] for name in order),
            )
        )
    return CheckResult(
        violations=tuple(violations),
        actual_summary=_text.share_summary(totals, label_of=lambda key: str(key), unit="段"),
    )


#: 本模块的检查函数：(分组, 检测项) → 函数。登记表 registry 按它追加；``lv1–lv7_must_bold`` 是任务 12 的 checks_glyph 里的
#: 函数，不在这里。
LEVEL_CHECKS: dict[tuple[str, str], Any] = {
    ("heading", "lv%d_%s" % (level, attr)): globals()["check_heading_lv%d_%s" % (level, attr)]
    for level in range(1, 8) for attr in LEVEL_ATTRS
}

__all__ = [
    "LABELS", "LEVEL_ATTRS", "LEVEL_CHECKS", "LEVEL_NAMES", "SUB_LEVEL_BODY_TARGETS",
    "check_heading_align",
    "check_heading_chapter_new_page",
    "check_heading_detect_by_style",
    "check_heading_indent_chars",
    "check_heading_line_spacing",
    "check_heading_max_levels",
    "check_heading_min_outline_levels",
    "check_heading_no_spaces",
    "check_heading_no_word_heading_style",
    "check_heading_require_outline_level",
    "check_heading_short_line_detect",
    "check_heading_sub_levels_follow_body",
] + ["check_heading_lv%d_%s" % (level, attr) for level in range(1, 8) for attr in LEVEL_ATTRS] + [
    "inherit_target", "level_name", "sub_levels_follow_body_on",
]
