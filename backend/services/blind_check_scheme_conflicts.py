"""检查方案里互相矛盾的检查项：互斥表与冲突清单（任务 11）。

一条方案里有的检查项不能同时生效。比如「不允许设置页码」为「是」时文档里不该有页码，
「页码对齐方式」就无从检查。官方方案很少同时写出这类矛盾，但用户在编辑器里「添加检查项」时
可以任意组合，粘贴解析也可能把一段写法特别的要求拆成互相矛盾的两条。本模块只负责**找出来并
给出建议**：校验接口把它放进响应的 ``conflicts``，编辑器在相关的两行旁边提示；发起检查不因此拒绝
（检查内容可增删、启用停用，由用户定）。

什么算冲突：互斥表里成对的两项**同时生效**。一项「生效」的口径与检查引擎一致
（``services/blind_check_engine/runner.evaluate_item`` 的前四步）：没有停用、要求不是空的、
机器值不是空、也不是「开关为否」。所以「不允许设置页码」为「否」、或者其中一项停用、
或者「页码对齐方式」还没填要求，都不算冲突。

互斥表只在后端维护（前端不硬编码）。每条规则 = 一个「把关项」（不允许……的开关项）+ 与它矛盾的项，
或者两个只能留一项的开关项。每一对同时生效的矛盾项报一条：两项的下标与 key、为什么冲突、
建议怎么办、建议停用哪一项。每对矛盾只报一次（下标取最先出现的两项）。

「不允许有页眉，页脚只允许有页码」是另一种要求，要等检测项目录把页眉、页脚分开才表达得了；
在那之前，「不允许插入页眉页脚」按字面判（页眉、页脚里出现任何内容都不符合，见 49 号 §二），
它与页码类项同时启用时照报冲突，提示里说明这种情况只能人工核对。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Sequence

from backend.schemas.blind_check_scheme import CheckItem, SchemeConflict, SchemeItemError

logger = logging.getLogger(__name__)

# (group_key, item_key)
ItemKey = tuple[str, str]

# 页码格式类项：都以「文档里有页码」为前提
PAGE_NUMBER_ITEMS: tuple[ItemKey, ...] = (
    ("pagesetup", "page_num_align"),
    ("pagesetup", "page_num_size"),
    ("pagesetup", "page_num_font"),
    ("pagesetup", "page_num_arabic"),
    ("pagesetup", "page_num_continuous"),
)
# 页眉、页脚到页面边缘的距离
HEADER_FOOTER_MARGIN_ITEMS: tuple[ItemKey, ...] = (("pagesetup", "header_margin_cm"), ("pagesetup", "footer_margin_cm"))
# 目录的格式类项：目录组里除「不允许设置目录」「要求设置目录」之外的全部
TOC_FORMAT_ITEMS: tuple[ItemKey, ...] = (
    ("toc", "toc_font"),
    ("toc", "toc_size"),
    ("toc", "toc_line_spacing_pt"),
    ("toc", "toc_no_underline"),
    ("toc", "toc_no_color"),
    ("toc", "toc_no_shading"),
    ("toc", "toc_no_bold"),
    ("toc", "toc_no_italic"),
    ("toc", "toc_no_strike"),
    ("toc", "toc_no_emphasis"),
    ("toc", "toc_no_custom_char_spacing"),
)
# 对图片提要求的项（图片怎么环绕、图片是不是彩色、图片里有没有徽标）
IMAGE_ITEMS: tuple[ItemKey, ...] = (
    ("figure", "img_wrap"),
    ("figure", "check_image_color"),
    ("content", "check_image_logo"),
)
# 封面的格式类项。「封面必须为空白页」「封底必须为空白页」说的是平台模板自带的封面页留空，不在这里
COVER_ITEMS: tuple[ItemKey, ...] = (
    ("pagesetup", "cover_font"),
    ("pagesetup", "cover_size"),
    ("pagesetup", "cover_color"),
    ("pagesetup", "cover_align"),
    ("pagesetup", "cover_valign"),
    ("pagesetup", "cover_no_page_number"),
    ("pagesetup", "cover_no_spaces"),
)
# 图形线条的项
SHAPE_LINE_ITEMS: tuple[ItemKey, ...] = (
    ("figure", "shape_line_width_pt"),
    ("figure", "shape_line_exact_pt"),
    ("figure", "shape_line_color"),
)


@dataclass(frozen=True)
class ConflictRule:
    """互斥表的一条：``gate`` 与 ``others`` 里的每一项都不能同时生效。"""

    # 规则代号（日志与测试用）
    code: str
    # 把关的那一项：通常是「不允许……」的开关项
    gate: ItemKey
    others: tuple[ItemKey, ...]
    # 为什么冲突；``{a}`` 是 gate 的名称、``{b}`` 是与它矛盾的那一项的名称
    why: str
    # 建议怎么办
    advice: str
    # 建议停用哪一侧：True = ``others`` 里那一项；False = 两项只能留一个，不替用户定
    disable_other: bool


_CHOOSE_ONE = "请按招标原文停用其中一项，或把它改为「否」。"

CONFLICT_RULES: tuple[ConflictRule, ...] = (
    ConflictRule(
        code="no_page_number",
        gate=("pagesetup", "no_page_number"),
        others=PAGE_NUMBER_ITEMS,
        why="「{a}」为「是」时文档里不应有页码，「{b}」却对页码提了要求，两项同时启用会互相矛盾。",
        advice="建议停用「{b}」；如果招标文件其实允许页码，请把「{a}」改为「否」或停用它。",
        disable_other=True,
    ),
    ConflictRule(
        code="no_header_footer.margin",
        gate=("pagesetup", "no_header_footer"),
        others=HEADER_FOOTER_MARGIN_ITEMS,
        why="「{a}」为「是」时页眉、页脚里不应有任何内容，「{b}」却规定了页眉或页脚到页面边缘的距离。",
        advice="建议停用「{b}」；如果招标文件其实允许页眉页脚，请把「{a}」改为「否」或停用它。",
        disable_other=True,
    ),
    ConflictRule(
        code="no_header_footer.page_number",
        gate=("pagesetup", "no_header_footer"),
        others=PAGE_NUMBER_ITEMS,
        why="「{a}」按字面判定：页眉、页脚里出现任何内容（包括页码）都不符合，「{b}」却对页码提了要求。",
        advice=(
            "建议停用「{b}」。如果招标原文写的是「不允许有页眉，页脚只允许有页码」，"
            "现有检测项分不开页眉和页脚，这一处只能人工核对。"
        ),
        disable_other=True,
    ),
    ConflictRule(
        code="no_toc.require_toc",
        gate=("toc", "no_toc"),
        others=(("toc", "require_toc"),),
        why="「{a}」与「{b}」同时启用，对目录的要求互相矛盾，只能保留一项。",
        advice=_CHOOSE_ONE,
        disable_other=False,
    ),
    ConflictRule(
        code="no_toc.format",
        gate=("toc", "no_toc"),
        others=TOC_FORMAT_ITEMS,
        why="「{a}」为「是」时文档里不应有目录，「{b}」却对目录的格式提了要求。",
        advice="建议停用「{b}」；如果招标文件其实要求有目录，请把「{a}」改为「否」或停用它。",
        disable_other=True,
    ),
    ConflictRule(
        code="no_image",
        gate=("content", "no_image"),
        others=IMAGE_ITEMS,
        why="「{a}」为「是」时文档里不应有图片，「{b}」却对图片提了要求。",
        advice="建议停用「{b}」；如果招标文件其实允许图片，请把「{a}」改为「否」或停用它。",
        disable_other=True,
    ),
    ConflictRule(
        code="heading.bold",
        gate=("heading", "no_bold"),
        others=(("heading", "must_bold"),),
        why="「{a}」与「{b}」同时启用，对标题加不加粗的要求互相矛盾，只能保留一项。",
        advice=_CHOOSE_ONE,
        disable_other=False,
    ),
    ConflictRule(
        code="no_cover",
        gate=("pagesetup", "no_cover"),
        others=COVER_ITEMS,
        why="「{a}」为「是」时文档里不应有封面，「{b}」却对封面提了要求。",
        advice="建议停用「{b}」；如果招标文件其实要求有封面，请把「{a}」改为「否」或停用它。",
        disable_other=True,
    ),
    ConflictRule(
        code="no_shapes",
        gate=("figure", "no_shapes"),
        others=SHAPE_LINE_ITEMS,
        why="「{a}」为「是」时文档里不应有图形，「{b}」却对图形的线条提了要求。",
        advice="建议停用「{b}」；如果招标文件其实允许图形，请把「{a}」改为「否」或停用它。",
        disable_other=True,
    ),
)


def is_in_effect(item: CheckItem) -> bool:
    """这一项会不会真的被检查：与引擎 ``runner.evaluate_item`` 的前四步同一口径。

    停用的、要求为空的、机器值为空的（含「同正文」这类还没解析的继承）、开关为「否」的，都不会被检查，
    也就不会与别的项矛盾。
    """
    if item.enabled is False:
        return False
    if not (item.raw or "").strip():
        return False
    return item.value is not None and item.value is not False


def _key_text(item: CheckItem) -> str:
    return f"{item.group_key}.{item.item_key}"


def _name(item: CheckItem) -> str:
    """提示里用的名字：检测项的中文名；没有名称时退回「分组.检测项」。"""
    return item.label or _key_text(item)


def find_conflicts(items: Sequence[CheckItem], *, indexes: Sequence[int] | None = None) -> list[SchemeConflict]:
    """在一批规范化后的检查项（带机器值）里找同时生效的矛盾项。

    ``indexes[i]`` 是 ``items[i]`` 在提交列表里的下标，报出来的冲突用它指回提交的那一项；
    不传就按 ``items`` 里的位置。结果按互斥表的顺序排；同一条规则下同一对检测项只报第一条
    （下标取最先出现的两项）。
    """
    positions = list(range(len(items))) if indexes is None else list(indexes)
    if len(positions) != len(items):
        raise ValueError(f"下标与检查项的条数不一致：{len(positions)} 对 {len(items)}")
    in_effect = [(position, item) for position, item in zip(positions, items) if is_in_effect(item)]
    conflicts: list[SchemeConflict] = []
    reported: set[tuple[str, str, str]] = set()
    for rule in CONFLICT_RULES:
        for gate_position, gate in in_effect:
            if (gate.group_key, gate.item_key) != rule.gate:
                continue
            for other_position, other in in_effect:
                if (other.group_key, other.item_key) not in rule.others:
                    continue
                pair = (rule.code, _key_text(gate), _key_text(other))
                if pair in reported:
                    continue
                reported.add(pair)
                names = {"a": _name(gate), "b": _name(other)}
                conflicts.append(
                    SchemeConflict(
                        index_a=gate_position,
                        index_b=other_position,
                        key_a=_key_text(gate),
                        key_b=_key_text(other),
                        message=f"{rule.why.format(**names)}{rule.advice.format(**names)}",
                        disable_index=other_position if rule.disable_other else None,
                        disable_key=_key_text(other) if rule.disable_other else None,
                    )
                )
    return conflicts


def conflicts_after_validation(
    items: Sequence[CheckItem], errors: Sequence[SchemeItemError], total: int
) -> list[SchemeConflict]:
    """``validate_items`` 的产出 → 冲突清单：通过的检查项对回它们在提交列表里的下标。

    ``validate_items`` 对提交的每一项要么记一条错误（带下标）要么给一条规范化结果、顺序不变，
    所以没出错的那几个下标依次对应 ``items``。对不上时不报冲突并记日志：冲突只是提示，
    不能让它拖垮校验。
    """
    failed = {error.index for error in errors}
    passed = [index for index in range(total) if index not in failed]
    if len(passed) != len(items):
        logger.warning(
            "[blind-check-scheme] 校验结果与提交的检查项对不上（提交 %s 项、出错 %s 项、通过 %s 项），这次不报矛盾项",
            total,
            len(errors),
            len(items),
        )
        return []
    return find_conflicts(items, indexes=passed)
