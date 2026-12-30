"""标题编号（纯函数，任务 16）：标题序号规则、校验编号格式、标题编号连续性、编号不得跳级、标题必须编号、
不允许自动编号、各部分独立编号、附件 / 附表 / 附图标题序号。

每个检查函数的签名都是 ``(document, results, expected) -> CheckResult``（与 checks_text 相同）：输入文档模型、归类结果和
要求的机器值，输出全部违规 + 实际值概况；不碰数据库、不看等级，落库由 runner 做。

范围与级别：归 ``heading`` 且高 / 中置信、不在封面区的段落（``scope.heading_classes``，与任务 15 相同），级别取归类的
有效大纲级别；文档没有可靠标题时由 runner 落「需人工确认」。低置信的疑似标题（``scope.suspect_heading_classes``）
不在范围里：带手工编号的那部分算「判不准」，没有编号、只凭排版认出的那部分只在「必须编号 / 不允许自动编号」里算判不准。

编号的两种来源（统一成 :class:`Number`：形式、各段数值、收尾标点、括号）：

- **自动编号**（段落挂了编号定义 ``numPr``，含从段落样式继承的）：显示文本按编号定义推算（见 :func:`auto_numbers`，
  规则写在它自己的说明里）。推不出时算判不准，不猜。
- **手工编号**（标题文字自己以编号开头）：按 :func:`parse_number` 识别。

9 个选项的写法表（:data:`STYLE_FORMS`；级别 → 编号形式，括号全角半角都认、数字全角半角都认）：

=================  ======  ======  ======  ======  ===========================
选项                一级    二级    三级    四级    更深各级
=================  ======  ======  ======  ======  ===========================
std7               一、     （一）   1.     （1）    五级 1） 六级 a. 七级 a）；八级起没有写法
arabic             1.      1.1    1.1.1  1.1.1.1 每深一级多一段（也接受「、」或空格收尾）
arabic_dun         1、     1.1    1.1.1  1.1.1.1 每深一级多一段
chapter            第1章    2.1    2.1.1  2.1.1.1 每深一级多一段
hybrid             一、     1、     1.1    1.1.1   二级起比级别少一段，不加收尾标点
hybrid_dun         一、     1、     1.1、   1.1.1、 顿号收尾
hybrid_dot_dun     一、     1.1、   1.1.1、 1.1.1.1、 顿号收尾
hybrid_dot         一、     1.1    1.1.1  1.1.1.1 不加收尾标点
none               不检测
=================  ======  ======  ======  ======  ===========================

几条口径：

- 「标题序号规则」只比**写法**（形式、括号、收尾标点、段数），数值连不连续归「标题编号连续性」；没编号的标题不在这里报
  （归「标题必须编号」）。「附件一、」「附表二、」这类标题自成一类，不按序号规则比，归「校验附件序号」那一项。
- 「校验编号格式」是开关，检查函数拿不到「标题序号规则」的取值，所以判的是不依赖方案的那一部分：**同一级标题的编号写法
  应当一致**，以及既有自动编号又手打了编号（编号重复）。「一、」误写成别样这类与方案不符的偏差由「标题序号规则」报。
- 「标题编号连续性」：同级编号在上一级标题之后从 1 重新开始，其余逐个加 1；多段编号（1.1.1）的前几段要跟当前上级编号
  对得上。「编号不得跳级」：标题级别最多比上一个标题深一级（每个节开头的第一个标题应是一级）。
- 「各部分独立编号」：按分节符（连续分节符不算）把标题流切成部分；判断不了边界（文档没有分节符）或某一节开头不是一级
  标题（看不出是新的部分还是上一部分的延续）时算判不准。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from typing import Any, Callable, Optional, Sequence

from backend.services.blind_check_docx.classify import ClassificationResults
from backend.services.blind_check_docx.model import DocxDocument, Paragraph

from backend.services.blind_check_engine import checks_heading as _heading
from backend.services.blind_check_engine import checks_para as _para
from backend.services.blind_check_engine.scope import excerpt_of, heading_classes, pick, suspect_heading_classes
from backend.services.blind_check_engine.types import CheckResult, Violation

CN, DECIMAL, LETTER, CHAPTER, ATTACHMENT = "cn", "decimal", "letter", "chapter", "attachment"
#: 三种括号：不带括号 / 两边都有（（一）） / 只有右括号（1））
PLAIN, PAREN, PAREN_RIGHT = "", "paren", "paren_right"
SPACE = " "
_NONE_TAILS: tuple[str, ...] = ("", SPACE)


@dataclass(frozen=True)
class LevelForm:
    """某一级标题编号应有的写法。``parts`` 是编号里有几段数字（1.1 是 2 段）；``tails`` 是编号后面允许的收尾
    （``""`` 直接接标题文字、``" "`` 空白、标点原样）。"""

    kind: str
    wrapper: str = PLAIN
    parts: int = 1
    tails: tuple[str, ...] = ("",)

    def signature(self) -> tuple[str, str, int]:
        return (self.kind, self.wrapper, self.parts)

    def example(self, level: int) -> str:
        """按这一级的写法生成的示例编号（多段数字各级都是 1；字母从 a 起）。"""
        if self.kind == CHAPTER:
            return "第1章"
        first = 1
        body = ".".join(format_value(self.kind, value) or "?" for value in [first] * self.parts)
        tail = "" if self.wrapper or self.tails[0] == SPACE else self.tails[0]
        if self.wrapper == PAREN:
            return "（%s）" % body
        return body + ("）" if self.wrapper == PAREN_RIGHT else tail)


def _std7(level: int) -> Optional[LevelForm]:
    forms = (
        LevelForm(CN, PLAIN, 1, ("、",)),
        LevelForm(CN, PAREN, 1, _NONE_TAILS),
        LevelForm(DECIMAL, PLAIN, 1, (".",)),
        LevelForm(DECIMAL, PAREN, 1, _NONE_TAILS),
        LevelForm(DECIMAL, PAREN_RIGHT, 1, _NONE_TAILS),
        LevelForm(LETTER, PLAIN, 1, (".",)),
        LevelForm(LETTER, PAREN_RIGHT, 1, _NONE_TAILS),
    )
    return forms[level - 1] if 1 <= level <= 7 else None


def _multi(level: int, first: LevelForm, deeper: Callable[[int], LevelForm]) -> Optional[LevelForm]:
    """多级编号的方案：一级用 ``first``，更深的各级由 ``deeper(级别)`` 给出。"""
    if level < 1:
        return None
    return first if level == 1 else deeper(level)


def _hybrid_like(level: int, second: LevelForm, deeper: Callable[[int], LevelForm]) -> Optional[LevelForm]:
    """一级「一、」、二级 ``second``、三级起 ``deeper``。"""
    if level < 1:
        return None
    if level == 1:
        return LevelForm(CN, PLAIN, 1, ("、",))
    return second if level == 2 else deeper(level)


def _dotted(parts: int, tails: tuple[str, ...]) -> LevelForm:
    return LevelForm(DECIMAL, PLAIN, parts, tails)


#: 选项值 → (名称, 各级写法函数, 一至四级的示例)
STYLE_FORMS: dict[str, tuple[str, Callable[[int], Optional[LevelForm]], tuple[str, ...]]] = {
    "std7": ("一级「一、」二级「（一）」三级「1.」四级「（1）」五级「1）」六级「a.」七级「a）」", _std7,
             ("一、", "（一）", "1.", "（1）")),
    "arabic": ("全阿拉伯多级：一级「1.」二级「1.1」三级「1.1.1」",
               lambda level: _multi(level, _dotted(1, (".", "、", SPACE)), lambda n: _dotted(n, ("", "、", SPACE))),
               ("1.", "1.1", "1.1.1", "1.1.1.1")),
    "arabic_dun": ("阿拉伯数字顿号式：一级「1、」二级「1.1」三级「1.1.1」",
                   lambda level: _multi(level, _dotted(1, ("、",)), lambda n: _dotted(n, _NONE_TAILS)),
                   ("1、", "1.1", "1.1.1", "1.1.1.1")),
    "chapter": ("章节式：一级「第1章」二级「2.1」三级「2.1.1」",
                lambda level: _multi(level, LevelForm(CHAPTER, PLAIN, 1, _NONE_TAILS), lambda n: _dotted(n, _NONE_TAILS)),
                ("第1章", "2.1", "2.1.1", "2.1.1.1")),
    "hybrid": ("混合式：一级「一、」二级「1、」三级「1.1」四级「1.1.1」",
               lambda level: _hybrid_like(level, _dotted(1, ("、",)), lambda n: _dotted(n - 1, _NONE_TAILS)),
               ("一、", "1、", "1.1", "1.1.1")),
    "hybrid_dun": ("混合顿号式：一级「一、」二级「1、」三级「1.1、」四级「1.1.1、」",
                   lambda level: _hybrid_like(level, _dotted(1, ("、",)), lambda n: _dotted(n - 1, ("、", SPACE))),
                   ("一、", "1、", "1.1、", "1.1.1、")),
    "hybrid_dot_dun": ("混合点号顿号式：一级「一、」二级「1.1、」三级「1.1.1、」",
                       lambda level: _hybrid_like(level, _dotted(2, ("、", SPACE)), lambda n: _dotted(n, ("、", SPACE))),
                       ("一、", "1.1、", "1.1.1、", "1.1.1.1、")),
    "hybrid_dot": ("混合点号式：一级「一、」二级「1.1」三级「1.1.1」",
                   lambda level: _hybrid_like(level, _dotted(2, _NONE_TAILS), lambda n: _dotted(n, _NONE_TAILS)),
                   ("一、", "1.1", "1.1.1", "1.1.1.1")),
}
#: 选项值 → 「不检测」之外共 8 个
NO_CHECK = "none"


def level_form(style: str, level: int) -> Optional[LevelForm]:
    """某个选项下第 ``level`` 级标题应有的写法；这一级没有写法（如 std7 的八级起）返回 None。"""
    return STYLE_FORMS[style][1](level)


def level_examples(style: str) -> str:
    """某个选项一至四级的示例，拼成一句话（写进要求说明）。"""
    return "、".join(STYLE_FORMS[style][2])


def form_example(style: str, level: int) -> str:
    """某个选项下第 ``level`` 级标题编号的示例：一至四级用方案自带的示例，更深的按写法生成。"""
    examples = STYLE_FORMS[style][2]
    form = level_form(style, level)
    if form is None:
        return ""
    return examples[level - 1] if level <= len(examples) and form.kind != LETTER else form.example(level)


# ---------------------------------------------------------------------------
# 编号：识别与数值
# ---------------------------------------------------------------------------

#: 中文数字里用到的字
_CN_CHARS = "一二三四五六七八九十百零〇两"
_CN_VALUE = {ch: value for value, ch in enumerate("一二三四五六七八九", start=1)}
_CN_VALUE.update({"两": 2})  # 「零 / 〇」只占位，在 cn_to_int 里单独处理
#: 全角数字 / 括号 / 句点按半角认
_FULLWIDTH = str.maketrans("０１２３４５６７８９（）．", "0123456789().")


def cn_to_int(text: str) -> Optional[int]:
    """中文数字 → 整数（一 ～ 九百九十九：「十一」11、「二十」20、「一百零一」101）；「零 / 〇」只占位不计值。
    按位写的（「二〇二六」）或别的写法认不出，返回 None。"""
    if not text:
        return None
    total = 0
    number: Optional[int] = None
    magnitude = 1000  # 上一个单位（百 / 十）：后面的单位必须更小，「十百」这种写法不认
    for ch in text:
        digit = _CN_VALUE.get(ch)
        if digit is not None:
            if number is not None:
                return None  # 两个数字相连：按位写的年份之类，不是序号的写法
            number = digit
        elif ch == "零" or ch == "〇":
            number = None
        elif ch == "十" or ch == "百":
            unit = 10 if ch == "十" else 100
            if unit >= magnitude:
                return None
            total += unit if number is None else number * unit
            number = None
            magnitude = unit
        else:
            return None
    return total + (number or 0)


def chinese_counting(value: int) -> Optional[str]:
    """1 ～ 999 的中文数字（Word 的 chineseCounting 写法：十、十一、二十、一百零一）；0 是「零」。"""
    if value == 0:
        return "零"
    if not 1 <= value <= 999:
        return None
    digits = "零一二三四五六七八九"
    hundreds, rest = divmod(value, 100)
    tens, ones = divmod(rest, 10)
    parts: list[str] = []
    if hundreds:
        parts.append(digits[hundreds] + "百")
        if rest and (rest < 10 or tens == 0):
            parts.append("零")
    if tens:
        parts.append(("" if tens == 1 and not hundreds else digits[tens]) + "十")
    if ones:
        parts.append(digits[ones])
    return "".join(parts)


def format_value(kind: str, value: int) -> Optional[str]:
    """一种编号形式下某个数值的写法（自动编号推算与示例共用）。"""
    if kind == DECIMAL:
        return str(value)
    if kind == CN:
        return chinese_counting(value)
    if kind == LETTER:
        return chr(96 + value) if 1 <= value <= 26 else None
    return None


@dataclass(frozen=True)
class Number:
    """一个标题的编号（手工的或自动的）。``values`` 是各段数值（「1.1.1」是 (1, 1, 1)、「（一）」是 (1,)），字母按
    a=1 折算；``tail`` 是编号后面的收尾（``""`` 直接接标题文字、``" "`` 空白、标点原样）；``wrapper`` 是括号。
    ``uncertain`` 非空表示认不出数值（如「附件」后面没有数字），这时 ``values`` 为空、不参与连续性判定。"""

    kind: str
    values: tuple[int, ...] = ()
    tail: str = ""
    wrapper: str = PLAIN
    text: str = ""
    unit: str = ""  # 章节式的单位（章 / 节 / 部分……）、附件类的前缀（附件 / 附表 / 附图）
    source: str = "manual"  # manual 手工 / auto 自动
    length: int = 0  # 手工编号在（去掉行首空白的）段落文字里占的字符数
    uncertain: str = ""
    cn_spelled: bool = False  # 序号是中文数字（「附件一」），不是阿拉伯数字（「附件1」）

    @property
    def signature(self) -> tuple[str, str, int]:
        return (self.kind, self.wrapper, len(self.values))

    @property
    def value(self) -> Optional[int]:
        """最后一段数值（连续性看它）。"""
        return self.values[-1] if self.values else None

    def same_form(self, form: LevelForm) -> bool:
        """写法（形式、括号、段数、收尾）是否符合某一级应有的写法。"""
        """写法（形式、括号、段数、收尾）是否符合某一级应有的写法。章节式的一级写的是「第1章」，「第一章」不算符合。"""
        if self.signature != form.signature() or self.tail not in form.tails:
            return False
        return form.kind != CHAPTER or not self.cn_spelled


_CN_RE = "[" + _CN_CHARS + "]{1,6}"
_DIGITS = r"[0-9]{1,3}"
_SEPARATOR = r"[、，,．.。:：；;）)]"
_ATTACH_RE = re.compile(r"^(附件|附表|附图)\s*(?:(?P<a>%s|%s)(?P<t>\s)?)?(?P<u>%s|\s)?" % (_DIGITS, _CN_RE, _SEPARATOR))
_CHAPTER_RE = re.compile(r"^第(?P<a>%s|%s)(?P<u>部分|章|节|篇|卷|册)(?P<t>\s)?" % (_DIGITS, _CN_RE))
_PAREN_CN_RE = re.compile(r"^[（(](?P<a>%s)[）)](?P<t>\s)?" % _CN_RE)
_PAREN_DEC_RE = re.compile(r"^[（(](?P<a>%s)[）)](?P<t>\s)?" % _DIGITS)
_PAREN_LET_RE = re.compile(r"^[（(](?P<a>[a-zA-Z])[）)](?P<t>\s)?")
#: 多段阿拉伯数字；后面紧跟数字、字母或右括号的都不算（「100MW」「1）」另有写法）
_DOTTED_RE = re.compile(r"^(?P<a>%s(?:\.%s)*)(?P<t>[、．.]|\s)?(?![0-9A-Za-z）)])" % (_DIGITS, _DIGITS))
_DEC_RIGHT_RE = re.compile(r"^(?P<a>%s)(?P<t>[）)])(?P<t2>\s)?" % _DIGITS)
_LETTER_RE = re.compile(r"^(?P<a>[a-zA-Z])(?P<t>[.．、）)]|\s)")
_CN_SEP_RE = re.compile(r"^(?:(?P<a>%s)(?P<t>%s|\s)|(?P<b>%s)(?=[0-9A-Za-z]))" % (_CN_RE, _SEPARATOR, _CN_RE))


def _tail(*pieces: Optional[str]) -> str:
    return SPACE if any(piece for piece in pieces) else ""


def parse_number(text: str) -> Optional[Number]:
    """段落文字（已去掉行首空白）开头的编号 → :class:`Number`；开头不是编号返回 None。

    依次认：附件 / 附表 / 附图 + 序号、第 X 章 / 节 / 部分、（一）、（1）、（a）、多段阿拉伯数字（1.1.1，后面可带「、」或句点）、
    1）、一、等中文数字加标点、a. 等字母编号。全角数字与括号按半角认；括号全角半角都记成同一种。
    「一」「1」这类后面直接跟着汉字的不算编号（「一体化」「十五五」）；后面直接跟字母的数字不算（「100MW」）。
    """
    flat = text.translate(_FULLWIDTH)
    found = _ATTACH_RE.match(flat)
    if found and (found.group("a") is not None or found.group("u") is not None):
        value = _raw_value(found.group("a"))
        unit_tail = found.group("u") or ""
        tail = unit_tail if unit_tail and not unit_tail.isspace() else _tail(found.group("t"), unit_tail)
        length = _trim_space(flat, found.end())
        return Number(
            ATTACHMENT, (value,) if value is not None else (), tail, PLAIN, text[:length],
            unit=found.group(1), length=length, cn_spelled=bool(found.group("a") and not found.group("a").isdigit()),
            uncertain="" if value is not None else "「%s」后面没有序号" % found.group(1),
        )
    found = _CHAPTER_RE.match(flat)
    if found:
        value = _raw_value(found.group("a"))
        tail = _tail(found.group("t"))
        length = found.end() - (1 if tail == SPACE else 0)
        return Number(
            CHAPTER, (value,) if value is not None else (), tail, PLAIN, text[:length], unit=found.group("u"), length=length,
            cn_spelled=bool(found.group("a") and not found.group("a").isdigit()),
            uncertain="" if value is not None else "章节序号「%s」认不出数值" % found.group("a"),
        )
    for pattern, kind, wrapper in ((_PAREN_CN_RE, CN, PAREN), (_PAREN_DEC_RE, DECIMAL, PAREN), (_PAREN_LET_RE, LETTER, PAREN)):
        found = pattern.match(flat)
        if found:
            raw = found.group("a")
            value = ord(raw.lower()) - 96 if kind == LETTER else _raw_value(raw)
            return _plain_number(text, flat, found, kind, wrapper, (value,) if value is not None else (),
                                 "" if value is not None else "括号里的序号「%s」认不出数值" % raw)
    found = _DOTTED_RE.match(flat)
    if found:
        values = tuple(int(part) for part in found.group("a").split("."))
        tail = _tail(found.group("t")) if found.group("t") and found.group("t").isspace() else (found.group("t") or "")
        length = found.end() - (1 if tail == SPACE else 0)
        return Number(DECIMAL, values, tail, PLAIN, text[:length], length=length)
    found = _DEC_RIGHT_RE.match(flat)
    if found:
        return _plain_number(text, flat, found, DECIMAL, PAREN_RIGHT, (int(found.group("a")),), "", _tail(found.group("t2")))
    found = _LETTER_RE.match(flat)
    if found:
        tail = SPACE if found.group("t").isspace() else found.group("t")
        length = found.end() - (1 if tail == SPACE else 0)
        right = tail in ("）", ")")
        return Number(LETTER, (ord(found.group("a").lower()) - 96,), "" if right else tail, PAREN_RIGHT if right else PLAIN,
                      text[:length], length=length)
    found = _CN_SEP_RE.match(flat)
    if found:
        value = _raw_value(found.group("a") or found.group("b"))
        tail = _tail(found.group("t")) if found.group("t") and found.group("t").isspace() else (found.group("t") or "")
        return _plain_number(text, flat, found, CN, PLAIN, (value,) if value is not None else (),
                             "" if value is not None else "中文序号「%s」认不出数值" % found.group(0), tail)
    return None


def _raw_value(raw: Optional[str]) -> Optional[int]:
    """一段序号文字（阿拉伯或中文数字）→ 数值；认不出返回 None。"""
    if not raw:
        return None
    return int(raw) if raw.isdigit() else cn_to_int(raw)


def _trim_space(flat: str, length: int) -> int:
    while length > 0 and flat[length - 1].isspace():
        length -= 1
    return length


def _plain_number(text: str, flat: str, found: "re.Match[str]", kind: str, wrapper: str, values: tuple[int, ...], uncertain: str,
                  tail: Optional[str] = None) -> Number:
    """把一次匹配整理成 :class:`Number`（括号类与中文数字加标点共用）。"""
    tail = _tail(found.group("t")) if tail is None else tail
    length = _trim_space(flat, found.end()) if tail == SPACE else found.end()
    return Number(kind, values, tail, wrapper, text[:length], length=length, uncertain=uncertain)


# ---------------------------------------------------------------------------
# 自动编号：按编号定义推算显示文本
# ---------------------------------------------------------------------------

#: 能推算显示文本的编号格式；不在这张表里的一律算判不准
_PLAIN_FORMATS = frozenset({"decimal", "decimalFullWidth", "decimalZero"})
_CN_FORMATS = frozenset({"chineseCounting", "chineseCountingThousand", "taiwaneseCounting", "japaneseCounting"})
_ROMAN = ((1000, "m"), (900, "cm"), (500, "d"), (400, "cd"), (100, "c"), (90, "xc"), (50, "l"), (40, "xl"), (10, "x"), (9, "ix"),
          (5, "v"), (4, "iv"), (1, "i"))
_CIRCLED = "①②③④⑤⑥⑦⑧⑨⑩⑪⑫⑬⑭⑮⑯⑰⑱⑲⑳"

AutoState = str  # ok 推出了显示文本 / bullet 项目符号 / none 定义为不显示编号 / unknown 推不出


@dataclass(frozen=True)
class AutoNumber:
    """一个挂了编号定义的段落的自动编号推算结果（``index`` 是正文段序号）。"""

    state: AutoState
    text: str = ""
    ilvl: Optional[int] = None
    reason: str = ""  # 推不出的原因


def format_counter(num_fmt: Optional[str], value: int) -> Optional[str]:
    """编号格式（numFmt）下某个数值的写法；不支持的格式返回 None。"""
    if num_fmt in _PLAIN_FORMATS:
        if num_fmt == "decimalZero":
            return "%02d" % value
        if num_fmt == "decimalFullWidth":
            return str(value).translate(str.maketrans("0123456789", "０１２３４５６７８９"))
        return str(value)
    if num_fmt in _CN_FORMATS:
        return chinese_counting(value)
    if num_fmt in ("lowerLetter", "upperLetter"):
        letter = format_value(LETTER, value)
        return letter.upper() if letter and num_fmt == "upperLetter" else letter
    if num_fmt in ("lowerRoman", "upperRoman"):
        rest = value
        pieces = []
        for unit, glyph in _ROMAN:
            while rest >= unit:
                pieces.append(glyph)
                rest -= unit
        roman = "".join(pieces)
        return roman.upper() if roman and num_fmt == "upperRoman" else roman
    if num_fmt == "decimalEnclosedCircle":
        return _CIRCLED[value - 1] if 1 <= value <= 20 else None
    return None


def _restarts(deeper_level: Any, trigger_ilvl: int) -> bool:
    """遇到第 ``trigger_ilvl`` 级（0 起）的段落之后，更深的一级（``deeper_level`` 是它的级别定义）下次出现要不要从起始值重来。
    默认：上一级出现就重来；``lvlRestart`` 为 0 是从不重来，为 k 时只在遇到第 k 级或更浅的级别时重来。"""
    rule = deeper_level.lvl_restart if deeper_level is not None else None
    if rule is None:
        return True
    return rule != 0 and trigger_ilvl + 1 <= rule


def auto_numbers(document: DocxDocument) -> dict[int, AutoNumber]:
    """正文故事里所有挂了编号定义的段落 → 自动编号的显示文本（按文档顺序推算；**未经 Word 实测**，规则如下）：

    - 同一个 ``numId`` 共用一套各级计数（正文里不相关联的列表项也占号）；不同的 ``numId`` 各算各的。
    - 遇到第 i 级的段落：该级计数加 1（第一次出现取起始值 ``start``，缺省 1；num 上的 ``startOverride`` 文档模型已并进
      ``start``），比 i 深的各级清空、下次出现时再从起始值起（受 ``lvlRestart`` 影响，见 :func:`_restarts`）。
    - 显示文本 = 级别文本 ``lvlText`` 里的 %1…%9 换成对应级的计数；``isLgl`` 时各级都按阿拉伯数字。
    - 推不出的（定义缺失、格式不支持、级别文本里没有占位、引用了还没出现过的上级编号）记 ``unknown`` 并写明原因；
      项目符号记 ``bullet``；``numFmt=none`` 记 ``none``（挂了定义但不显示编号）。
    """
    numbering = document.numbering
    out: dict[int, AutoNumber] = {}
    counters: dict[int, list[Optional[int]]] = {}
    for paragraph in document.paragraphs:
        props = paragraph.props
        if not props.num_id or paragraph.index is None:
            continue
        index = paragraph.index
        level = props.numbering_level
        if level is None:
            reason = "文档没有编号定义" if numbering is None or not numbering.nums else "编号定义取不到"
            out[index] = AutoNumber("unknown", ilvl=props.ilvl, reason="%s（numId=%s）" % (reason, props.num_id))
            continue
        ilvl = level.ilvl
        if level.is_bullet or level.num_fmt == "bullet":
            out[index] = AutoNumber("bullet", ilvl=ilvl)
            continue
        if level.num_fmt == "none":
            out[index] = AutoNumber("none", ilvl=ilvl)
            continue
        state = counters.setdefault(props.num_id, [None] * 9)
        for deeper in range(ilvl + 1, 9):
            if state[deeper] is not None and _restarts(numbering.level_for(props.num_id, deeper) if numbering else None, ilvl):
                state[deeper] = None
        start = level.start if level.start is not None else 1
        state[ilvl] = start if state[ilvl] is None else state[ilvl] + 1
        out[index] = _render(level, ilvl, state)
    return out


def _render(level: Any, ilvl: int, state: list[Optional[int]]) -> AutoNumber:
    text = ""
    reason = ""
    for piece in re.split(r"(%[1-9])", level.lvl_text or ""):
        match = re.fullmatch(r"%([1-9])", piece)
        if not match:
            text += piece
            continue
        wanted = int(match.group(1)) - 1
        count = state[wanted]
        if count is None:
            reason = "引用了前面没有出现过的第 %d 级编号" % (wanted + 1)
            break
        glyph = format_counter("decimal" if level.is_legal else level.num_fmt, count)
        if glyph is None:
            reason = "编号格式「%s」不支持" % (level.num_fmt or "未写")
            break
        text += glyph
    if reason:
        return AutoNumber("unknown", ilvl=ilvl, reason=reason)
    if "%" not in (level.lvl_text or ""):
        return AutoNumber("unknown", ilvl=ilvl, reason="级别文本「%s」里没有编号占位" % level.lvl_text)
    return AutoNumber("ok", text=text, ilvl=ilvl)


# ---------------------------------------------------------------------------
# 每个标题段的编号（自动的或手工的）
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class HeadingNumber:
    """范围里的一个标题段和它的编号。``source``：auto 自动编号（显示文本已推出）/ manual 手工编号 / none 没有编号 /
    bullet 只有项目符号 / unknown 有自动编号但推不出显示文本（``reason`` 写原因）。``double``：自动编号之外又手打了编号。"""

    paragraph: Paragraph
    level: Optional[int]
    number: Optional[Number]
    source: str
    reason: str = ""
    double: bool = False

    @property
    def section_index(self) -> Optional[int]:
        return self.paragraph.section_index

    def actual(self) -> dict[str, Any]:
        """违规记录的 ``actual_value``：编号来源、显示文本、级别、各段数值。"""
        number = self.number
        return {
            "source": self.source, "number": number.text if number else None, "level": self.level,
            "kind": number.kind if number else None, "values": list(number.values) if number else [],
            "tail": number.tail if number else "", "wrapper": number.wrapper if number else "",
        }


def heading_numbers(document: DocxDocument, results: ClassificationResults) -> tuple[HeadingNumber, ...]:
    """可靠标题（高 / 中置信、不在封面区，按段序号）各自的编号：先看有没有自动编号，没有再看文字开头的手工编号。"""
    auto = auto_numbers(document)
    entries: list[HeadingNumber] = []
    for item, paragraph in pick(document, heading_classes(results)):
        text = paragraph.text
        offset = len(text) - len(text.lstrip())
        manual = parse_number(text[offset:])
        shown = auto.get(paragraph.index) if paragraph.index is not None else None
        if shown is not None and shown.state in ("ok", "unknown"):
            number = parse_number(shown.text) if shown.state == "ok" else None
            if number is not None:
                number = replace(number, source="auto")
            entries.append(HeadingNumber(
                paragraph, item.level, number, "auto" if number is not None else "unknown",
                reason="" if number is not None else shown.reason or "自动编号的显示文本认不出", double=manual is not None,
            ))
            continue
        if shown is not None and shown.state == "bullet":
            entries.append(HeadingNumber(paragraph, item.level, None, "bullet"))
            continue
        if manual is not None and not text[offset + manual.length:].strip():
            manual = None  # 整段只有一个编号、没有标题文字：不算带编号的标题
        entries.append(HeadingNumber(paragraph, item.level, manual, "manual" if manual is not None else "none"))
    return tuple(entries)


# ---------------------------------------------------------------------------
# 共用的小工具
# ---------------------------------------------------------------------------


def _switch(expected: Any) -> Optional[CheckResult]:
    """开关类检查项的机器值必须是 True（False 由 runner 当「开关为否」跳过）；不是就返回「暂不支持」。"""
    if expected is True:
        return None
    return CheckResult(unsupported="本项要求的机器值应为开关（是 / 否），暂不支持这种要求写法")


def _suspect_counts(results: ClassificationResults) -> tuple[int, int]:
    """不在封面区的低置信疑似标题： (带手工编号的, 只凭排版认出、没有编号的)。"""
    numbered = layout = 0
    for item in suspect_heading_classes(results):
        if item.in_cover:
            continue
        if item.by_layout:
            layout += 1
        else:
            numbered += 1
    return numbered, layout


def _level_name(level: Optional[int]) -> str:
    return _heading.level_name(level) if level is not None else "标题"


def _violation(entry: HeadingNumber, *, actual_display: str, detail: str) -> Violation:
    """标题编号类违规记录：指向标题段，原文摘录带编号（自动编号不在文字里，补在前面），手工编号标出字符范围。"""
    paragraph = entry.paragraph
    number = entry.number
    start = end = None
    if number is not None and number.source == "manual":
        text = paragraph.text
        start = len(text) - len(text.lstrip())
        end = start + number.length
    violation = _para._violation(
        paragraph, actual_value=entry.actual(), actual_display=actual_display, detail=detail, char_start=start, char_end=end,
    )
    if number is not None and number.source == "auto":
        violation = replace(violation, excerpt="【自动编号 %s】%s" % (number.text, excerpt_of(paragraph)))
    return violation


def describe(number: Number, values: Optional[Sequence[int]] = None) -> str:
    """按某个编号的写法把（可能是应有的）数值写成编号文本。"""
    values = number.values if values is None else values
    if number.kind == CHAPTER:
        return "第%s%s" % (format_value(CN if number.cn_spelled else DECIMAL, values[0]) or "?", number.unit)
    body = ".".join(format_value(number.kind, value) or "?" for value in values)
    if number.wrapper == PAREN:
        return "（%s）" % body
    return body + ("）" if number.wrapper == PAREN_RIGHT else number.tail)


def _unknown_count(entries: tuple[HeadingNumber, ...]) -> int:
    return sum(1 for entry in entries if entry.source == "unknown")


_NUMBERED_NOTE = "另有 %d 段标题没有编号，本项没有比对（归「标题必须编号」那一项）"
#: 判不准的对象的量词短语（引擎会拼成「有 N 段……（判不准），需人工确认」，所以这里不重复写「判不准」）
_UNSURE_STYLE = "段标题的编号写法没判准（有自动编号但推不出显示文本、级别深于方案给出的写法，或正文里像手工编号标题的低置信段落）"
_UNSURE_SEQUENCE = "段标题的编号没判准（有自动编号但推不出显示文本，或正文里像手工编号标题的低置信段落）"
_UNSURE_LAYOUT = "段没套标题样式、没有编号的短行像标题（低置信，没算进标题范围）"


# ---------------------------------------------------------------------------
# 连续性：按标题顺序走一遍同级计数
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SequenceIssue:
    """一处编号不连续：应有的编号（按当前上级编号推）与说明。"""

    entry: HeadingNumber
    expected: str
    detail: str


def walk_sequence(entries: Sequence[HeadingNumber]) -> tuple[tuple[SequenceIssue, ...], int]:
    """按文档顺序走标题：每遇到一个标题，比它深的各级计数清空（下一处从 1 起）；它自己的编号最后一段应等于
    「本级上一个编号 + 1」（上一级标题之后是 1），多段编号的前几段应等于当前上级的编号。「附件一、」这类不查数值，
    但同样让更深的级重新开始。返回 (不连续之处, 判不准的标题数)。"""
    counters: dict[int, int] = {}
    shapes: dict[int, Number] = {}  # 各级最近一个编号的写法（写「上级标题的编号是「二、」」时用）
    issues: list[SequenceIssue] = []
    unsure = 0
    for entry in entries:
        level = entry.level
        if level is None:
            unsure += 1
            continue
        for deeper in [key for key in counters if key > level]:
            del counters[deeper]
            shapes.pop(deeper, None)
        number = entry.number
        if number is None or number.uncertain or not number.values:
            unsure += 1 if entry.source == "unknown" else 0
            continue
        if number.kind == ATTACHMENT:
            continue
        values = number.values
        parts = len(values)
        expected = list(values)
        reasons = []
        for index in range(parts - 1):  # 前几段对上级编号
            parent_level = level - parts + index + 1
            parent = counters.get(parent_level)
            if parent is not None and parent != values[index]:
                expected[index] = parent
                reasons.append("本段编号是「%s」，但当前上级标题的编号是「%s」，本段编号的前几段应与之一致" % (
                    number.text, describe(shapes[parent_level], (parent,)) if parent_level in shapes else parent))
        if level not in counters:
            if values[-1] != 1:
                expected[-1] = 1
                reasons.append("本级的编号应%s「%s」，本段是「%s」" % (
                    "在上一级标题之后重新从" if any(key < level for key in counters) else "从", describe(number, expected), number.text))
        elif values[-1] != counters[level] + 1:
            expected[-1] = counters[level] + 1
            reasons.append("本级的上一个编号是「%s」，本段应接「%s」，实际写成「%s」（%s）" % (
                describe(number, list(values[:-1]) + [counters[level]]), describe(number, expected), number.text,
                "重复或倒退" if values[-1] <= counters[level] else "跳号"))
        if reasons:
            issues.append(SequenceIssue(entry, describe(number, expected), "；".join(reasons)))
        counters[level] = values[-1]
        shapes[level] = number
    return tuple(issues), unsure


# ---------------------------------------------------------------------------
# 标题序号规则、校验编号格式、标题编号连续性
# ---------------------------------------------------------------------------


def _numbered(entries: Sequence[HeadingNumber]) -> list[HeadingNumber]:
    """带编号、且不是附件类的标题。"""
    return [entry for entry in entries if entry.number is not None and entry.number.kind != ATTACHMENT]


def _no_numbered(entries: Sequence[HeadingNumber]) -> CheckResult:
    return CheckResult(not_applicable_note="文档里 %d 段可靠标题都没有编号，本项没有可检查的对象" % len(entries))


def _unnumbered(entries: Sequence[HeadingNumber]) -> int:
    """没有编号的标题（含「附件一、」这类不按序号规则比的）。"""
    return sum(1 for entry in entries if entry.number is None)


def _nothing_to_compare(entries: Sequence[HeadingNumber]) -> bool:
    """没有任何带编号的标题，并且也没有「有自动编号但推不出」的——后者要算判不准，不能落不适用。"""
    return not _numbered(entries) and _unknown_count(entries) == 0


def check_number_style(document: DocxDocument, results: ClassificationResults, expected: Any) -> CheckResult:
    """标题序号规则（9 个选项）：带编号的标题（附件类除外）逐级比写法——形式、括号、收尾、段数要等于 :data:`STYLE_FORMS`
    里这一级的写法；数值连不连续不管。「不检测」是不适用；没编号的标题不在这里报。"""
    if expected == NO_CHECK:
        return CheckResult(not_applicable_note="要求为「不检测（不校验标题编号格式与连续性）」，本项不检查")
    if expected not in STYLE_FORMS:
        return CheckResult(unsupported="标题序号规则的机器值「%s」不在 9 个选项里，暂不支持这种要求写法" % (expected,))
    entries = heading_numbers(document, results)
    numbered = _numbered(entries)
    if _nothing_to_compare(entries):
        return _no_numbered(entries)
    violations = []
    matched = beyond = unsure = 0
    for entry in numbered:
        if entry.number.uncertain:
            unsure += 1
            continue
        form = level_form(expected, entry.level) if entry.level is not None else None
        if form is None:
            beyond += 1
            continue
        if entry.number.same_form(form):
            matched += 1
            continue
        violations.append(_violation(
            entry, actual_display=entry.number.text,
            detail="要求%s编号写成「%s」（%s）；本段实际是「%s」" % (
                _level_name(entry.level), form_example(expected, entry.level), STYLE_FORMS[expected][0], entry.number.text),
        ))
    suspects, _layout = _suspect_counts(results)
    notes = []
    if _unnumbered(entries):
        notes.append(_NUMBERED_NOTE % _unnumbered(entries))
    if beyond:
        notes.append("另有 %d 段标题的级别深于方案给出的写法（%s），没有比对" % (beyond, STYLE_FORMS[expected][0]))
    return CheckResult(
        violations=tuple(violations),
        actual_summary="共 %d 段带编号的标题：写法符合的 %d 段、不符合的 %d 段" % (len(numbered), matched, len(violations)),
        notes=tuple(notes),
        undetermined=beyond + unsure + _unknown_count(entries) + suspects,
        undetermined_what="段标题的编号写法判不准",
    )


def _spelling(number: Number) -> tuple[str, str, int, str]:
    """编号的写法（同级一致性的比较键）：形式、括号、段数、收尾标点；编号与标题文字之间的空格不算差别。"""
    return number.signature + ("" if number.tail == SPACE else number.tail,)


def check_number_format(document: DocxDocument, results: ClassificationResults, expected: Any) -> CheckResult:
    """校验编号格式（开关）：不依赖方案的两件事——同一级标题的编号写法（形式、括号、段数、收尾）应当一致，少数派各记一条；
    自动编号之外又手打了编号（编号重复）的标题各记一条。与「标题序号规则」方案是否相符由那一项报。"""
    early = _switch(expected)
    if early:
        return early
    entries = heading_numbers(document, results)
    numbered = [entry for entry in _numbered(entries) if not entry.number.uncertain]
    if _nothing_to_compare(entries):
        return _no_numbered(entries)
    groups: dict[int, dict[tuple[str, str, int, str], list[HeadingNumber]]] = {}
    for entry in numbered:
        if entry.level is not None:
            number = entry.number
            groups.setdefault(entry.level, {}).setdefault(_spelling(number), []).append(entry)
    violations = []
    uneven = 0
    for level in groups:
        members = groups[level]
        if len(members) < 2:
            continue
        common = max(members.values(), key=len)[0].number
        common_key = _spelling(common)
        for key, others in members.items():
            uneven += len(others) if key != common_key else 0
            violations.extend(
                _violation(entry, actual_display=entry.number.text,
                           detail="要求同一级标题的编号写法一致；本级其它标题写成「%s」，本段是「%s」" % (common.text, entry.number.text))
                for entry in others if key != common_key
            )
    doubled = 0
    for entry in numbered:
        manual = parse_number(entry.paragraph.text.lstrip())
        if entry.double and manual is not None:
            doubled += 1
            violations.append(_violation(
                entry, actual_display="%s + %s" % (entry.number.text, manual.text),
                detail="本段既有自动编号「%s」，文字里又手打了编号「%s」，编号重复" % (entry.number.text, manual.text),
            ))
    violations.sort(key=lambda violation: violation.paragraph_index or 0)
    suspects, _layout = _suspect_counts(results)
    return CheckResult(
        violations=tuple(violations),
        actual_summary="共 %d 段带编号的标题，写法与同级其它标题不一致的 %d 段，编号重复的 %d 段" % (len(numbered), uneven, doubled),
        notes=("本项按「同一级标题的编号写法一致」判（编号与标题文字之间有没有空格不算差别）；与所选「标题序号规则」是否相符由那一项判",),
        undetermined=_unknown_count(entries) + suspects,
        undetermined_what=_UNSURE_STYLE,
    )


def check_number_sequence(document: DocxDocument, results: ClassificationResults, expected: Any) -> CheckResult:
    """标题编号连续性（开关）：见 :func:`walk_sequence`。"""
    early = _switch(expected)
    if early:
        return early
    entries = heading_numbers(document, results)
    numbered = _numbered(entries)
    if _nothing_to_compare(entries):
        return _no_numbered(entries)
    issues, unsure = walk_sequence(entries)
    suspects, _layout = _suspect_counts(results)
    notes = []
    if _unnumbered(entries):
        notes.append(_NUMBERED_NOTE % _unnumbered(entries))
    return CheckResult(
        violations=tuple(
            _violation(issue.entry, actual_display=issue.entry.number.text, detail="要求同级标题编号连续；%s" % issue.detail)
            for issue in issues
        ),
        actual_summary="共 %d 段带编号的标题，编号不连续的 %d 段" % (len(numbered), len(issues)),
        notes=tuple(notes),
        undetermined=unsure + suspects,
        undetermined_what=_UNSURE_SEQUENCE,
    )


# ---------------------------------------------------------------------------
# 编号不得跳级、标题必须编号、不允许自动编号
# ---------------------------------------------------------------------------


def check_no_level_jump(document: DocxDocument, results: ClassificationResults, expected: Any) -> CheckResult:
    """编号不得跳级（开关）：按标题顺序，每个标题的级别最多比上一个标题深一级（一级「一、」之后直接出现三级「1.」就是跳级）。
    级别取归类的有效大纲级别；文档的第一个标题不是一级不在这里报（前面没有可比的标题）。没编号的标题同样按级别算。"""
    early = _switch(expected)
    if early:
        return early
    entries = heading_numbers(document, results)
    violations = []
    previous: Optional[int] = None
    unsure = 0
    for entry in entries:
        level = entry.level
        if level is None:
            unsure += 1
            continue
        if previous is not None and level > previous + 1:
            violations.append(_violation(
                entry, actual_display=entry.number.text if entry.number else "无编号",
                detail="要求编号不得跳级；上一个标题是%s，本段是%s，中间少了 %d 级" % (
                    _level_name(previous), _level_name(level), level - previous - 1),
            ))
        previous = level
    suspects, _layout = _suspect_counts(results)
    return CheckResult(
        violations=tuple(violations),
        actual_summary="共 %d 段标题，跳级的 %d 段" % (len(entries), len(violations)),
        undetermined=unsure + suspects,
        undetermined_what="段标题的级别没判准（或正文里像手工编号标题的低置信段落）",
    )


def check_require_number(document: DocxDocument, results: ClassificationResults, expected: Any) -> CheckResult:
    """标题必须编号（开关）：每个可靠标题都要有编号（自动编号或文字开头的手工编号）；没有的、只有项目符号的各记一条。"""
    early = _switch(expected)
    if early:
        return early
    entries = heading_numbers(document, results)
    violations = []
    bullets = 0
    for entry in entries:
        if entry.source == "none":
            violations.append(_violation(entry, actual_display="无编号", detail="要求每个标题都必须带序号；本段没有编号"))
        elif entry.source == "bullet":
            bullets += 1
            violations.append(_violation(
                entry, actual_display="只有项目符号", detail="要求每个标题都必须带序号；本段的自动编号是项目符号，不是序号"))
    _numbered_suspects, layout = _suspect_counts(results)
    return CheckResult(
        violations=tuple(violations),
        actual_summary="共 %d 段标题，没有编号的 %d 段（其中只有项目符号的 %d 段）" % (len(entries), len(violations), bullets),
        undetermined=layout,
        undetermined_what=_UNSURE_LAYOUT,
    )


def check_no_auto_number(document: DocxDocument, results: ClassificationResults, expected: Any) -> CheckResult:
    """不允许自动编号（开关）：标题段落挂了编号定义（``numPr``，含从段落样式继承的）就算，一段一条。都没有时结论是「不适用」
    （这是一条禁令，没有可报的对象不等于编号写法合规）。"""
    early = _switch(expected)
    if early:
        return early
    entries = heading_numbers(document, results)
    violations = []
    for entry in entries:
        props = entry.paragraph.props
        if not props.num_id:
            continue
        shown = entry.number.text if entry.number else ""
        violations.append(replace(
            _violation(entry, actual_display="自动编号「%s」" % shown if shown else "自动编号（显示文本推不出）",
                       detail="要求标题不得使用 Word 自动编号；本段挂了自动编号（numId=%s%s）%s" % (
                           props.num_id, "、第 %d 级" % (props.ilvl + 1) if props.ilvl is not None else "",
                           "，显示为「%s」" % shown if shown else "")),
            actual_value={**entry.actual(), "num_id": props.num_id, "ilvl": props.ilvl},
        ))
    _numbered_suspects, layout = _suspect_counts(results)
    return CheckResult(
        violations=tuple(violations),
        actual_summary="共 %d 段标题，挂了自动编号的 %d 段" % (len(entries), len(violations)),
        not_applicable_note=None if violations else
        "标题段落都没有挂自动编号（共看了 %d 段），本项没有可报的违规；编号写法是否合规要看其它编号检查项的结论" % len(entries),
        undetermined=layout,
        undetermined_what=_UNSURE_LAYOUT,
    )


# ---------------------------------------------------------------------------
# 附件 / 附表 / 附图标题序号
# ---------------------------------------------------------------------------


def check_attachment_number(document: DocxDocument, results: ClassificationResults, expected: Any) -> CheckResult:
    """校验附件 / 附表 / 附图标题序号（开关）：文字以「附件 / 附表 / 附图」开头的可靠标题，序号应是中文数字加顿号
    （「附件一、」「附表二、」），并且同一种前缀的依次递增（附件一、附件二、附件三……），不跳号不重复。
    格式与连续性各写进同一条记录的原因里。"""
    early = _switch(expected)
    if early:
        return early
    entries = [entry for entry in heading_numbers(document, results) if entry.number is not None and entry.number.kind == ATTACHMENT]
    if not entries:
        return CheckResult(not_applicable_note="文档的标题里没有以「附件 / 附表 / 附图」开头的，本项没有可检查的对象")
    violations = []
    last: dict[str, int] = {}
    for entry in entries:
        number = entry.number
        problems = []
        if number.uncertain:
            problems.append("「%s」后面没有序号" % number.unit)
        else:
            if not number.cn_spelled:
                problems.append("序号应用中文数字（如「%s一、」），本段写的是阿拉伯数字" % number.unit)
            if number.tail != "、":
                problems.append("序号后面应加顿号「、」%s" % ("，本段后面是「%s」" % number.tail if number.tail.strip() else ""))
            wanted = last.get(number.unit, 0) + 1
            if number.value != wanted:
                problems.append("「%s」标题的序号应依次递增：本段应是「%s%s、」" % (
                    number.unit, number.unit, format_value(CN, wanted) or wanted))
            if number.value is not None:
                last[number.unit] = number.value
        if problems:
            violations.append(_violation(
                entry, actual_display=number.text,
                detail="要求附件 / 附表 / 附图标题的序号写成「附件一、」这样（中文数字加顿号）并依次递增；本段是「%s」：%s" % (
                    number.text, "；".join(problems)),
            ))
    return CheckResult(
        violations=tuple(violations),
        actual_summary="共 %d 段附件 / 附表 / 附图标题，序号不合要求的 %d 段" % (len(entries), len(violations)),
    )


# ---------------------------------------------------------------------------
# 各部分独立编号
# ---------------------------------------------------------------------------


def _split_parts(document: DocxDocument, entries: Sequence[HeadingNumber]) -> list[list[HeadingNumber]]:
    """按分节符把标题流切成部分：连续分节符（多半只是换了页面设置）不算边界；没有标题的节不算一个部分。"""
    parts: list[list[HeadingNumber]] = []
    previous: Optional[HeadingNumber] = None
    for entry in entries:
        boundary = False
        if previous is not None and entry.section_index != previous.section_index:
            section = document.sections[previous.section_index] if previous.section_index is not None and previous.section_index < len(document.sections) else None
            boundary = section is None or section.break_type != "continuous"
        if not parts or boundary:
            parts.append([])
        parts[-1].append(entry)
        previous = entry
    return parts


def check_restart_per_section(document: DocxDocument, results: ClassificationResults, expected: Any) -> CheckResult:
    """各部分独立编号（开关）：按分节符把标题流切成部分（连续分节符不算，见 :func:`_split_parts`），每个部分里各级编号都应
    从起始值重新开始——只看每个部分里**每级的第一个**标题（其余由「标题编号连续性」管）。

    判不准（转需人工确认）：文档只有一节里有标题（分不出「各部分」）；某一节开头的第一个标题不是一级标题（看不出是新的
    部分还是上一部分的延续）。"""
    early = _switch(expected)
    if early:
        return early
    entries = heading_numbers(document, results)
    parts = _split_parts(document, entries)
    suspects, _layout = _suspect_counts(results)
    if len(parts) < 2:
        return CheckResult(
            actual_summary="文档只有一节里有标题（共 %d 段），分不出各部分" % len(entries),
            notes=("文档没有把标题分开的分节符，分不出「各部分」，无法判断各部分是否各自从「一、」重新编号；需人工确认",),
            undetermined=len(entries) + suspects,
            undetermined_what="段标题是否按部分独立编号没判准（分不出各部分）",
        )
    violations = []
    unsure = 0
    notes = []
    for ordinal, part in enumerate(parts[1:], start=2):
        first = part[0]
        if first.level != 1:
            unsure += len(part)
            notes.append("第 %d 个部分开头的第一个标题是%s，看不出它是新的部分还是上一部分的延续（共 %d 段标题）" % (
                ordinal, _level_name(first.level), len(part)))
            continue
        seen: set[int] = set()
        firsts = set()
        for entry in part:
            if entry.level not in seen and entry.level is not None:
                seen.add(entry.level)
                firsts.add(id(entry))
        issues, _unsure = walk_sequence(tuple(part))
        for issue in issues:
            if id(issue.entry) in firsts:
                violations.append(_violation(
                    issue.entry, actual_display=issue.entry.number.text,
                    detail="要求各部分独立编号（每个部分的标题从「一、」重新开始）；这是第 %d 个部分里%s的第一个标题，%s" % (
                        ordinal, _level_name(issue.entry.level), issue.detail),
                ))
    return CheckResult(
        violations=tuple(violations),
        actual_summary="文档按分节符分成 %d 个有标题的部分，开头的编号没有重新开始的 %d 处" % (len(parts), len(violations)),
        notes=tuple(notes),
        undetermined=unsure + suspects,
        undetermined_what="段标题是否按部分独立编号没判准（所在部分开头不是一级标题，或正文里像手工编号标题的低置信段落）",
    )



__all__ = [
    "ATTACHMENT", "AutoNumber", "CN", "CHAPTER", "DECIMAL", "HeadingNumber", "LETTER", "LevelForm", "NO_CHECK", "Number",
    "STYLE_FORMS", "SequenceIssue",
    "auto_numbers", "check_attachment_number", "check_no_auto_number", "check_no_level_jump", "check_number_format",
    "check_number_sequence", "check_number_style", "check_require_number", "check_restart_per_section", "cn_to_int",
    "describe", "format_counter", "form_example", "heading_numbers", "level_examples", "level_form", "parse_number",
    "walk_sequence",
]
