"""编号定义（word/numbering.xml）：abstractNum（一个多级列表的各级定义）与 num（把 abstractNum 实例化成 numId）。

本任务只解析、**不计算**段落实际显示的编号（那是后续任务）。这里把计算要用的东西都摆好：
每级的起始值、编号格式（numFmt）、级别文本（lvlText，含 %1…%9 占位）、链接的段落样式、编号符号的
段落 / 字符属性，以及 num 上的级别覆盖（lvlOverride / startOverride）。

取级别定义一律走 ``Numbering.level_for(num_id, ilvl)``：它处理覆盖、以及通过编号样式间接引用的情况。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field, replace
from typing import Any, Callable, Mapping, Optional

from backend.services.blind_check_docx.styles import parse_ppr, parse_rpr
from backend.services.blind_check_docx.xmlutil import (
    W_ABSTRACTNUM,
    W_ILVL,
    W_LVL,
    W_LVLOVERRIDE,
    W_NUM,
    W_NUMID,
    W_NUMPR,
    W_PPR,
    W_RPR,
    W_VAL,
    first_child,
    on_off,
    to_int,
    w,
)

#: 级别文本里引用第 N 级编号的占位（%1 … %9）
_LEVEL_PLACEHOLDER = re.compile(r"%([1-9])")


@dataclass(frozen=True)
class NumberingLevel:
    """编号的一级。``ppr`` / ``rpr`` 是级别自带的段落 / 字符属性（styles.parse_ppr / parse_rpr 的结果）：
    段落属性在解析有效段落格式时当作「排在段落样式之后、直接格式之前」的一层；字符属性只作用于编号符号。
    """

    ilvl: int
    start: Optional[int] = None  # 起始编号
    num_fmt: Optional[str] = None  # decimal / chineseCounting / lowerLetter / bullet / none …
    lvl_text: Optional[str] = None  # 级别文本，如 "%1."、"%1.%2"、项目符号 "●"
    is_legal: Optional[bool] = None  # w:isLgl：所有级别都显示成阿拉伯数字
    suff: Optional[str] = None  # 编号后面跟什么：tab / space / nothing
    lvl_restart: Optional[int] = None  # w:lvlRestart：到哪一级之后重新从起始值编号
    p_style: Optional[str] = None  # 链接的段落样式 id
    lvl_jc: Optional[str] = None  # 编号对齐：left / center / right
    pic_bullet_id: Optional[str] = None  # 图片项目符号（指向 numbering.xml 里的 w:numPicBullet）
    legacy_space: Optional[int] = None  # twip
    legacy_indent: Optional[int] = None  # twip
    tentative: Optional[bool] = None
    ppr: Optional[Mapping[str, Any]] = None
    rpr: Optional[Mapping[str, Any]] = None
    ppr_element: Any = field(default=None, repr=False, compare=False)
    rpr_element: Any = field(default=None, repr=False, compare=False)

    @property
    def is_bullet(self) -> bool:
        return self.num_fmt == "bullet"

    def referenced_levels(self) -> tuple[int, ...]:
        """级别文本里引用了哪几级的编号（升序去重）；计算编号时这些级都要有计数值。"""
        if not self.lvl_text:
            return ()
        return tuple(sorted({int(m) for m in _LEVEL_PLACEHOLDER.findall(self.lvl_text)}))


@dataclass(frozen=True)
class LevelOverride:
    """num 对某一级的覆盖：整级替换（level）或只改起始值（start_override）。"""

    start_override: Optional[int] = None
    level: Optional[NumberingLevel] = None


@dataclass(frozen=True)
class AbstractNum:
    """一个多级列表定义。``levels`` 的下标就是 ilvl；文件里缺的级为 None。"""

    id: int
    multi_level_type: Optional[str] = None  # singleLevel / multilevel / hybridMultilevel
    num_style_link: Optional[str] = None  # 定义其实来自这个编号样式
    style_link: Optional[str] = None
    levels: tuple[Optional[NumberingLevel], ...] = ()
    nsid: Optional[str] = None

    def level(self, ilvl: int) -> Optional[NumberingLevel]:
        return self.levels[ilvl] if 0 <= ilvl < len(self.levels) else None


@dataclass(frozen=True)
class Num:
    """一个 numId。"""

    num_id: int
    abstract_num_id: Optional[int] = None
    num_style_link: Optional[str] = None
    overrides: Mapping[int, LevelOverride] = field(default_factory=dict)


@dataclass(frozen=True)
class Numbering:
    """整个 numbering 部件。"""

    abstract_nums: Mapping[int, AbstractNum] = field(default_factory=dict)
    nums: Mapping[int, Num] = field(default_factory=dict)
    parse_warnings: tuple[str, ...] = ()  # 解析时发现的断链（num 指向不存在的 abstractNum 等）

    def num(self, num_id: Optional[int]) -> Optional[Num]:
        return self.nums.get(num_id) if num_id is not None else None

    def abstract_num(self, num_id: Optional[int], num_id_for_style: Optional[Callable[[str], Optional[int]]] = None):
        """numId → (实际生效的 abstractNum, 出发时的 num)。顺着 numStyleLink 追下去；追不到返回 (None, num)。"""
        num = self.num(num_id)
        if num is None:
            return None, None
        seen: set[int] = {num.num_id}
        while num.abstract_num_id is None and num.num_style_link:
            target = num_id_for_style(num.num_style_link) if num_id_for_style is not None else None
            num = self.num(target)
            if num is None or num.num_id in seen:
                return None, None
            seen.add(num.num_id)
        abstract = self.abstract_nums.get(num.abstract_num_id)
        seen_abstract: set[int] = set()
        # abstractNum 自己只是指向编号样式的链接（没有级别定义）时，继续找那个样式带的 numId
        while abstract is not None and abstract.num_style_link and not any(abstract.levels):
            if abstract.id in seen_abstract:
                break
            seen_abstract.add(abstract.id)
            target = num_id_for_style(abstract.num_style_link) if num_id_for_style is not None else None
            linked = self.num(target)
            if linked is None or linked.abstract_num_id is None:
                break
            abstract = self.abstract_nums.get(linked.abstract_num_id)
        return abstract, num

    def level_for(
        self,
        num_id: Optional[int],
        ilvl: Optional[int],
        num_id_for_style: Optional[Callable[[str], Optional[int]]] = None,
    ) -> Optional[NumberingLevel]:
        """某个 numId 的第 ilvl 级（已套用 lvlOverride / startOverride）；numId=0 或定义不存在时返回 None。"""
        if num_id is None or num_id == 0:
            return None
        level_index = ilvl or 0
        abstract, num = self.abstract_num(num_id, num_id_for_style)
        if abstract is None:
            return None
        base = abstract.level(level_index)
        override = num.overrides.get(level_index) if num is not None else None
        if override is None:
            return base
        if override.level is not None:
            return override.level
        if base is None or override.start_override is None:
            return base
        return replace(base, start=override.start_override)


def _attr_value(element: Any, tag: str) -> Optional[str]:
    child = first_child(element, w(tag))
    value = child.get(W_VAL) if child is not None else None
    return value.strip() or None if value is not None else None


def _attr_int(element: Any, tag: str) -> Optional[int]:
    child = first_child(element, w(tag))
    return to_int(child.get(W_VAL)) if child is not None else None


def parse_level(lvl: Any, ilvl: int, unknown: Optional[dict[str, int]] = None) -> NumberingLevel:
    """一个 w:lvl 元素（abstractNum 下的，或 lvlOverride 下的整级覆盖）。"""
    ppr_element = first_child(lvl, W_PPR)
    rpr_element = first_child(lvl, W_RPR)
    legacy = first_child(lvl, w("legacy"))
    return NumberingLevel(
        ilvl=ilvl,
        start=_attr_int(lvl, "start"),
        num_fmt=_attr_value(lvl, "numFmt"),
        lvl_text=_attr_value(lvl, "lvlText"),
        is_legal=_flag(lvl, "isLgl"),
        suff=_attr_value(lvl, "suff"),
        lvl_restart=_attr_int(lvl, "lvlRestart"),
        p_style=_attr_value(lvl, "pStyle"),
        lvl_jc=_attr_value(lvl, "lvlJc"),
        pic_bullet_id=_attr_value(lvl, "lvlPicBulletId"),
        legacy_space=to_int(legacy.get(w("legacySpace"))) if legacy is not None else None,
        legacy_indent=to_int(legacy.get(w("legacyIndent"))) if legacy is not None else None,
        tentative=_flag(lvl, "tentative"),
        ppr=parse_ppr(ppr_element, unknown) if ppr_element is not None else None,
        rpr=parse_rpr(rpr_element, unknown) if rpr_element is not None else None,
        ppr_element=ppr_element,
        rpr_element=rpr_element,
    )


def _flag(element: Any, tag: str) -> Optional[bool]:
    child = first_child(element, w(tag))
    return on_off(child) if child is not None else None


def parse_numbering(root: Any, unknown: Optional[dict[str, int]] = None) -> Numbering:
    """numbering.xml 的根元素（w:numbering）→ Numbering。root 为 None 时给空定义。"""
    abstracts: dict[int, AbstractNum] = {}
    nums: dict[int, Num] = {}
    warnings: list[str] = []
    for element in root if root is not None else ():
        if element.tag == W_ABSTRACTNUM:
            abstract_id = to_int(element.get(w("abstractNumId")))
            if abstract_id is None:
                warnings.append("abstractNum 缺少 abstractNumId，已忽略")
                continue
            levels: dict[int, NumberingLevel] = {}
            for lvl in element:
                if lvl.tag == W_LVL:
                    ilvl = to_int(lvl.get(W_ILVL))
                    if ilvl is None:
                        continue
                    levels[ilvl] = parse_level(lvl, ilvl, unknown)
            size = max(levels) + 1 if levels else 0
            link = _attr_value(element, "numStyleLink")
            abstracts[abstract_id] = AbstractNum(
                id=abstract_id,
                multi_level_type=_attr_value(element, "multiLevelType"),
                num_style_link=link,
                style_link=_attr_value(element, "styleLink"),
                levels=tuple(levels.get(i) for i in range(size)),
                nsid=_attr_value(element, "nsid"),
            )
        elif element.tag == W_NUM:
            num_id = to_int(element.get(W_NUMID))
            if num_id is None:
                warnings.append("num 缺少 numId，已忽略")
                continue
            overrides: dict[int, LevelOverride] = {}
            for child in element:
                if child.tag != W_LVLOVERRIDE:
                    continue
                ilvl = to_int(child.get(W_ILVL))
                if ilvl is None:
                    continue
                lvl_element = first_child(child, W_LVL)
                overrides[ilvl] = LevelOverride(
                    start_override=_attr_int(child, "startOverride"),
                    level=parse_level(lvl_element, ilvl, unknown) if lvl_element is not None else None,
                )
            num = Num(
                num_id=num_id,
                abstract_num_id=_attr_int(element, "abstractNumId"),
                num_style_link=_attr_value(element, "numStyleLink"),
                overrides=overrides,
            )
            nums[num_id] = num
    for num in nums.values():
        if num.abstract_num_id is not None and num.abstract_num_id not in abstracts:
            warnings.append("numId=%s 指向不存在的 abstractNum %s" % (num.num_id, num.abstract_num_id))
        if num.abstract_num_id is None and not num.num_style_link:
            warnings.append("numId=%s 既没有 abstractNumId 也没有 numStyleLink" % num.num_id)
    return Numbering(abstract_nums=abstracts, nums=nums, parse_warnings=tuple(warnings))


def style_num_id(style_ppr_element: Any) -> Optional[int]:
    """从（编号）样式的 w:pPr 里取 numPr/numId。"""
    numpr = first_child(style_ppr_element, W_NUMPR) if style_ppr_element is not None else None
    num_el = first_child(numpr, W_NUMID) if numpr is not None else None
    return to_int(num_el.get(W_VAL)) if num_el is not None else None


__all__ = [
    "AbstractNum",
    "LevelOverride",
    "Num",
    "Numbering",
    "NumberingLevel",
    "parse_level",
    "parse_numbering",
    "style_num_id",
]
