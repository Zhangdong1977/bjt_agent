"""段落归类：把文档模型里的每一段归到一类，供检查项按范围取段落（任务 04，doc/workspace/49 §4.3）。

**只给信号，不做合规判定。** 每段得到 ``(类别, 级别, 置信, 依据)``：高 / 中置信的段落检查项可直接用；
低置信与 ``unknown`` 的段落由调用方把对应检查项转「需人工确认」——归不出类不等于合规。

先来后到（先命中的先定，后面的规则不再管）：

1. **非正文故事**按故事定类（结构上确定）：文本框 ``textbox``、页眉 ``header``、页脚 ``footer``、脚注尾注 ``note``、
   批注 ``comment``。正文里带 ``w:framePr`` 的文本框架段落也归 ``textbox``（中置信；首字下沉的按正文）。
2. **表格单元格里的段落**一律 ``table_text``，含空段落、表内套了标题 / 题注 / 目录样式的段落：「在表里」是确定的，
   表内的「标题」是不是文档标题说不准；信号写进依据和 ``ClassificationResults.table_roles``，不进对应类别。
3. 其余正文段落：``empty`` 空段落 → ``figure`` 只有图形没有文字 → ``toc`` 目录 → ``heading`` 标题 → ``caption`` 题注
   → ``cover`` 封面 → ``body`` 正文；几条弱信号互相打架、又没有上下文的归 ``unknown``。
   封面区、目录域里的空段落跟着所在区域走（封面上的空行不算「正文空行」；``blank_indices`` 能取到全部空段落）。

各类怎么认、置信怎么给：

- **标题**：有效大纲级别 1–9 级（段落直接设的 > 段落样式链上的 > 编号级别带的），或样式名 / id 像「heading N / 标题 N」
  （自定义样式继承自标题样式的跟祖先走）→ 高。级别取**有效大纲级别**：「标题 4 样式 + 直接设大纲 3 级」按 3 级计。
  文档默认值、默认段落样式带的大纲级别不算信号。只靠文字编号（「第一章」「一、」「1.1」）或「短行 + 居中 / 加粗」
  看出来的 → **低**，级别按编号形式的相对深浅推断，不可靠。大纲级别出现在一半以上正文段落时它分不出标题与正文：
  只靠它的段落归 ``unknown``，带标题样式的照常算标题。
- **目录**：TOC 域（fldSimple / instrText 以 TOC 开头）的结果范围（按 run 里的 fldChar 追到域结束）、目录样式
  （toc N / 目录 N / TOC Heading）→ 高；目录标题（「目录」「附图目录」「Contents」…）之后带页码 / 书签链接的条目 → 中；
  连续 ≥ 3 行「引导点 + 页码」→ 中；孤立的 → 低。``level`` 是目录样式给的条目深度，没有为 None。
  只靠文字认出的目录标题，后面（可以隔着空段落）得跟着目录条目才算中置信的目录标题；后面没有条目的（格式篇里留给
  投标人填的空「目录」页）按目录标题算但只给低置信——不进可靠的目录范围，也不当正文。
- **题注**：题注样式（Caption / 题注 / 图题 / 表题…）或含 SEQ 域 → 高；「图 N / 表 N」字样且本段或紧挨着的上 / 下一段
  有图片、或紧挨着表格 → 中；只有字样、前后没有图表 → 低；同时像目录条目又没有图表可依 → ``unknown``。
- **封面**：封面样式（Title / Subtitle / 封面 / 扉页…）→ 高。封面区按**结构信号**认：先用显式分页符、分节符（连续分节符不算）、
  段前分页把文档开头切成页，封面只可能出现在第一个可靠标题 / 第一个目录段落之前（150 段以内），不看字号——
  - 一页里还没归类的文字行都是短行（不超过 60 字、不以句读收尾；居中的行不限长度）→ 整页是封面，中置信；第一页之后的页
    要用严格口径（以逗号 / 冒号收尾的也不算），而且只在第一页认出了封面时才算。封面不一定只有一页（范本的封面、使用说明、
    正式的封面可以各占一页），所以封面区是几段连续的范围，``cover_end`` 是最后一段。
  - 第一页的封面后面紧跟着成句的文字、中间没有分页符：只把开头连续的短行当封面（至少 3 行、有一行居中）→ 低置信。
  - 文档里没有任何分页：只把开头的短行当封面（至少两行，或有一行 18 磅以上的大字）→ 低置信（兜底，这是唯一用到字号的地方）。
  分页符所在的那一段整段算在前一页。手工编号的标题候选即使在封面区里也留给标题。认不出就不设封面区（宁可少认）。
- **正文**：按排除法归入。文档里有可靠的结构信号（标题样式、目录样式 / 目录域、题注样式）时为高，否则为中。

拿不准的地方：

- 手工编号的标题（低置信）在文档**有**可靠标题时更严：「1、」「（1）」「一、」要另有居中 / 加粗 / 大字号的证据才算候选，
  否则按正文（更像列举项）；「1 概述」（编号与文字之间只有空格）任何时候都要证据。文档**没有**可靠标题时一律算候选。
- **疑似标题**（任务 39）：没套标题样式、只凭文字和排版认出来的低置信标题，既不进正文范围也不进可靠标题范围
  （``ClassificationResults.suspect_headings``）。除了上面带手工编号的，还有**不带编号的居中短行**：去掉空白后 2～40 字
  （上限 ``_SUSPECT_HEADING_MAX = 40``），没有句读（逗号、句号、分号、冒号、叹号、问号）和换行，居中，并且后面紧跟正文 / 表格 /
  图形或分页（文档的最后一段不算）。这类段落（标了 ``by_layout``）在文档**有**可靠标题时同样认——任务 04 的「短行 + 居中 / 加粗」
  只在没有可靠标题的文档里认，有可靠标题的文档里它们被当成正文，报出假的正文字体 / 字号违规（没套样式的「使用说明」
  「开标记录表」都是这样）。排版证据只认居中，不加粗 / 字号偏大不算（正文里整段加粗的短句很常见）。长度与句读是硬条件：
  以编号开头的正文长句、带句读的行不会认成标题；表格里的照常按表格内文字计，目录条目在这之前就已归目录。
- 封面区靠结构信号：成句的文字过不了「短行」判断，所以第一页是投标函这类文字的不算封面；封面用文本框排的，框里的文字仍归
  ``textbox``（锚点在封面区时 ``in_cover`` 为真）；用整页表格排的，表里的段落归 ``table_text``（``in_cover`` 为真）。
  文档里没有显式分页符 / 分节符时（WPS 保存的文档常把分页留给了自然排版），只能靠开头的短行兜底（低置信）。
- 题注的「邻近」只看紧挨着的上一段 / 下一段 / 本段，隔一个空段就不算。
- 正文 / 表格 / 文本框里的段落如果整段是修订删除的文字，照常归类（不看修订）。

接口：``classify_document(document)`` 一次算好全文，结果按正文段序号取（``ClassificationResults.get`` / ``indices_of``），
非正文故事单独取（``of_story``）；``classification_report`` 出归类统计；``heading_checks_available``（及通用的
``checks_available``）给出「这一类检查项没有可靠对象」时的说明文字，可用时返回 None。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field, replace
from typing import Any, Iterable, Iterator, Literal, Mapping, Optional

from backend.services.blind_check_docx.model import (
    COLUMN_BREAK_CHAR, INLINE_OBJECT_CHAR, LINE_BREAK_CHAR, MAIN, MARKER_CHARS, PAGE_BREAK_CHAR, TAB_CHAR, DocxDocument,
    Paragraph, Story,
)
from backend.services.blind_check_docx.styles import ORIGIN_DEFAULTS, ORIGIN_DIRECT, StyleDef
from backend.services.blind_check_docx.xmlutil import W_FLDCHAR, W_FLDCHARTYPE, W_OUTLINELVL, first_child

#: 段落类别
Category = Literal[
    "heading", "body", "table_text", "textbox", "caption", "toc", "cover", "empty", "figure",
    "header", "footer", "note", "comment", "unknown",
]
#: 置信：high / medium 检查项可直接用；low 由调用方转「需人工确认」
Confidence = Literal["high", "medium", "low"]

HEADING: Category = "heading"  # 标题，level = 1–9 级
BODY: Category = "body"  # 正文
TABLE_TEXT: Category = "table_text"  # 表格内文字（含单元格里的空段落、表内的「标题」）
TEXTBOX: Category = "textbox"  # 文本框内文字（含正文故事里的文本框架段落）
CAPTION: Category = "caption"  # 题注（图 N / 表 N）
TOC: Category = "toc"  # 目录（目录标题、条目、目录域里的空段落），level = 目录深度
COVER: Category = "cover"  # 封面（封面区里的文字与空段落）
EMPTY: Category = "empty"  # 空段落（正文流里；表格、封面区、目录域里的不算）
FIGURE: Category = "figure"  # 只有图形、没有文字的段落
HEADER: Category = "header"  # 页眉
FOOTER: Category = "footer"  # 页脚
NOTE: Category = "note"  # 脚注、尾注
COMMENT: Category = "comment"  # 批注文字
UNKNOWN: Category = "unknown"  # 归不出类

CATEGORIES: tuple[str, ...] = (
    HEADING, BODY, TABLE_TEXT, TEXTBOX, CAPTION, TOC, COVER, EMPTY, FIGURE, HEADER, FOOTER, NOTE, COMMENT, UNKNOWN,
)
HIGH: Confidence = "high"
MEDIUM: Confidence = "medium"
LOW: Confidence = "low"
CONFIDENCE_RANK: Mapping[str, int] = {LOW: 1, MEDIUM: 2, HIGH: 3}

EXCERPT_CHARS = 40  # 摘录长度（字）
_CHECK_CATEGORIES = (HEADING, BODY, TABLE_TEXT, TEXTBOX, CAPTION, TOC, COVER)  # 要做降级判断的类别


@dataclass(frozen=True)
class ParagraphClass:
    """一段的归类结果。前四项给检查项用，其余是定位信息。

    ``level``：标题是 1–9 级，目录是条目的目录深度，其它类别为 None。
    ``index`` 是正文段序号（1 起）；非正文故事的段落为 None，用 ``story`` + ``ordinal`` + ``location`` 定位。
    ``blank``：段里没有看得见的文字也没有行内图片（表格、封面区、目录域里的空段落也为真）。
    ``in_cover``：这段落在封面区里（文本框按锚点段算）。
    ``by_layout``：低置信的疑似标题里，没套标题样式、也不带手工编号，只凭「短行 + 居中 + 后面紧跟正文 / 分页」
    认出来的那种（任务 39）；其它段落恒为 False。
    """

    category: Category
    level: Optional[int] = None
    confidence: Confidence = HIGH
    reason: str = ""
    story: Story = MAIN
    index: Optional[int] = None
    ordinal: int = 0
    location: str = ""
    excerpt: str = ""
    blank: bool = False
    in_table: bool = False
    in_cover: bool = False
    by_layout: bool = False

    @property
    def reliable(self) -> bool:
        """高 / 中置信（检查项可直接用）。"""
        return CONFIDENCE_RANK[self.confidence] >= CONFIDENCE_RANK[MEDIUM]


@dataclass(frozen=True)
class ClassificationResults:
    """``classify_document`` 的结果（不可变）。

    ``main`` 与 ``DocxDocument.paragraphs`` 一一对应（下标 = 段序号 − 1）；``others`` 是非正文故事的段落
    （文本框、页眉页脚、脚注尾注、批注）。``cover_end`` 是封面区最后一段的正文段序号（封面区可能不止一页、中间隔着别的页；
    没有封面区为 None；逐段看 ``in_cover``）；
    ``notes`` 是文档级的归类说明；``unavailable`` 是需要降级的类别 → 说明文字（见 ``checks_available``）；
    ``table_roles`` 数的是表格单元格里的段落带着哪些信号（heading / caption / toc）——它们按表格内文字计。
    """

    main: tuple[ParagraphClass, ...]
    others: tuple[ParagraphClass, ...]
    cover_end: Optional[int] = None
    notes: tuple[str, ...] = ()
    unavailable: Mapping[str, str] = field(default_factory=dict)
    table_roles: Mapping[str, int] = field(default_factory=dict)

    def get(self, index: int) -> ParagraphClass:
        """按正文段序号（1 起）取归类结果；越界抛 IndexError。"""
        if not 1 <= index <= len(self.main):
            raise IndexError("正文段序号超出范围：%r（共 %d 段）" % (index, len(self.main)))
        return self.main[index - 1]

    def of_story(self, story: str) -> tuple[ParagraphClass, ...]:
        """某个故事的段落归类结果（正文故事就是 ``main``）。"""
        return self.main if story == MAIN else tuple(item for item in self.others if item.story == story)

    def indices_of(self, category: str, *, level: Optional[int] = None, min_confidence: str = MEDIUM) -> tuple[int, ...]:
        """正文故事里某类的段序号（升序）。``level`` 指定时只取这一级；``min_confidence`` 是置信下限，
        默认不含低置信（要含低置信写 ``min_confidence="low"``）。"""
        floor = CONFIDENCE_RANK[min_confidence]
        return tuple(
            item.index for item in self.main
            if item.category == category and level in (None, item.level) and CONFIDENCE_RANK[item.confidence] >= floor
        )

    def classes_of(
        self, category: str, *, level: Optional[int] = None, min_confidence: str = MEDIUM, story: Optional[str] = None
    ) -> tuple[ParagraphClass, ...]:
        """某类的全部段落（含非正文故事，顺序同 ``iter``）；``story`` 指定时只取这个故事的。"""
        floor = CONFIDENCE_RANK[min_confidence]
        return tuple(
            item for item in self
            if item.category == category and level in (None, item.level)
            and CONFIDENCE_RANK[item.confidence] >= floor and (story is None or item.story == story)
        )

    def __iter__(self) -> Iterator[ParagraphClass]:
        yield from self.main
        yield from self.others

    def __len__(self) -> int:
        return len(self.main) + len(self.others)

    def counts(self, *, story: Optional[str] = None) -> dict[str, int]:
        """各类段数（没出现的类别记 0，键的顺序同 ``CATEGORIES``）；``story`` 指定时只数这个故事的段落。"""
        return {
            category: sum(1 for item in self if item.category == category and (story is None or item.story == story))
            for category in CATEGORIES
        }

    def confidence_counts(self) -> dict[str, int]:
        """高 / 中 / 低置信各多少段（所有故事）。"""
        return {name: sum(1 for item in self if item.confidence == name) for name in (HIGH, MEDIUM, LOW)}

    def heading_levels(self, *, min_confidence: str = MEDIUM) -> dict[str, int]:
        """正文故事里各级标题的段数 ``{"1": n, …, "9": n}``（按 ``min_confidence`` 过滤）。"""
        floor = CONFIDENCE_RANK[min_confidence]
        counts = {str(level): 0 for level in range(1, 10)}
        for item in self.main:
            if item.category == HEADING and item.level is not None and CONFIDENCE_RANK[item.confidence] >= floor:
                counts[str(item.level)] += 1
        return counts

    @property
    def low_confidence(self) -> tuple[ParagraphClass, ...]:
        """低置信的段落（所有故事，按文档顺序；不含 ``unknown``）。"""
        return tuple(item for item in self if item.confidence == LOW and item.category != UNKNOWN)

    @property
    def unknown(self) -> tuple[ParagraphClass, ...]:
        """归不出类的段落（所有故事，按文档顺序）。"""
        return tuple(item for item in self if item.category == UNKNOWN)

    @property
    def suspect_headings(self) -> tuple[ParagraphClass, ...]:
        """疑似标题：正文故事里低置信的标题（带手工编号的 + 只凭排版认出的 ``by_layout`` 那种），按段序号；不进正文范围，
        也不进可靠标题范围（任务 39）。"""
        return tuple(item for item in self.main if item.category == HEADING and item.confidence == LOW)

    @property
    def blank_indices(self) -> tuple[int, ...]:
        """正文故事里所有空段落的段序号（含表格、封面区、目录域里的——那些段落的类别不是 ``empty``）。"""
        return tuple(item.index for item in self.main if item.blank and item.index is not None)


# ---------------------------------------------------------------------------
# 文本小工具与正则
# ---------------------------------------------------------------------------

#: 看不见的格式字符（零宽空格、零宽连接符、BOM、方向控制…）：单独出现不算「有文字」
_INVISIBLE_RE = re.compile(
    "[\u00ad\u0600-\u0605\u061c\u06dd\u070f\u08e2\u180e\u200b-\u200f\u202a-\u202e\u2060-\u2064\u2066-\u206f\ufeff\ufff9-\ufffb]"
)
_MARKER_TABLE = str.maketrans({ch: None for ch in MARKER_CHARS if ch != TAB_CHAR})  # 去掉记号字符（制表符留着：目录条目靠它认）
_FULLWIDTH_DIGITS = str.maketrans("０１２３４５６７８９", "0123456789")
#: 标题行不该有的收尾标点（句子 / 引出语才会这样收尾）
_TERMINAL = "，,。；;：:！？、"

#: 题注字样：「图 1」「表 2-1」「附图 3」「Figure 1」，编号后面必须是空白、分隔符或行尾（「表1所列」「图3所示」不算）
_CAPTION_RE = re.compile(
    r"^\s*(附图|附表|图|表|[Ff]ig(?:ure)?\.?|[Tt]able)\s*(\d{1,4}|[一二三四五六七八九十]{1,3})"
    r"(?:\s*[-－—.．]\s*\d{1,4})*(?=\s|[:：、，,．.\-－—]|$)"
)
#: 目录条目：引导点 + 页码（强）；制表符 + 页码（弱，只在目录上下文里用）
_TOC_STRONG_RE = re.compile(r"[.…·・⋯。．]{2,}\s*(?:\d{1,4}|[IVXLCivxlc]{1,7})\s*$")
_TOC_WEAK_RE = re.compile(r"\t\s*(?:\d{1,4}|[IVXLCivxlc]{1,7})\s*$")
#: 目录标题（去掉全部空白后匹配）：目录 / 附图目录 / Contents …
_TOC_TITLE_RE = re.compile(
    r"^(?:目录|(?:附图|附表|图表|图|表|内容)目录|contents?|tableofcontents|listoffigures|listoftables)$",
    re.IGNORECASE,
)

_CN = "一二三四五六七八九十"
#: 手工编号的形式：(名字, 相对深浅, 正则)；最后一个捕获组是编号后面的标题文字。依次匹配，先具体后一般
_MANUAL_FORMS: tuple[tuple[str, int, "re.Pattern[str]"], ...] = (
    ("chapter", 0, re.compile(r"^第[0-9" + _CN + r"百千零〇两]+(?:章|篇|部分|卷|册|部)(.*)$")),
    ("section", 1, re.compile(r"^第[0-9" + _CN + r"百千零〇两]+(?:节|条)(.*)$")),
    ("decimal3", 6, re.compile(r"^[0-9]{1,3}(?:\.[0-9]{1,3}){2,4}(.*)$")),
    ("decimal2", 5, re.compile(r"^[0-9]{1,3}\.[0-9]{1,3}(.*)$")),
    ("cn_paren", 3, re.compile(r"^[（(][" + _CN + r"]{1,3}[）)](.*)$")),
    ("arabic_paren", 7, re.compile(r"^(?:[（(][0-9]{1,3}[）)]|[0-9]{1,3}[）)]|[0-9]{1,3}[、．.][（(])(.*)$")),
    ("cn", 2, re.compile(r"^[" + _CN + r"]{1,3}[、，,](.*)$")),
    ("arabic", 4, re.compile(r"^[0-9]{1,3}[、．.](?![0-9])(.*)$")),
    ("arabic_space", 4, re.compile(r"^[0-9]{1,3}\s+(?![0-9])(.*)$")),
)
#: 文档里有可靠标题时，这些编号形式更像正文里的列举（「1、」「（1）」「一、」），要另有居中 / 加粗 / 大字号才算标题候选
_WEAK_FAMILIES = frozenset({"arabic", "arabic_paren", "cn"})


def _plain(text: str) -> str:
    """段落文字去掉记号字符（换行、分页符、行内对象占位…；制表符留着）与看不见的格式字符。"""
    result = text.translate(_MARKER_TABLE)
    if _INVISIBLE_RE.search(result):
        result = _INVISIBLE_RE.sub("", result)
    return result


def _excerpt(plain: str) -> str:
    """原文摘录：空白压成一个空格，取前 ``EXCERPT_CHARS`` 字。"""
    return " ".join(plain[: EXCERPT_CHARS * 8].split())[:EXCERPT_CHARS]


def _normalize_name(value: Optional[str]) -> str:
    """样式名 / id 归一：去首尾空白、压空白、转小写。"""
    return re.sub(r"\s+", " ", value.strip()).lower() if value else ""


def _compact(plain: str) -> str:
    return re.sub(r"\s+", "", plain)


def _heading_like_title(title: str) -> bool:
    """编号后面的文字像不像标题：2～40 字，不含句号 / 分号，不以句子标点收尾。"""
    title = title.strip()
    if not 2 <= len(title) <= 40 or "。" in title or "；" in title:
        return False
    return title[-1] not in _TERMINAL


def _manual_form(plain: str) -> Optional[tuple[str, int, str]]:
    """文字的手工编号形式 → ``(名字, 相对深浅, 编号后的文字)``；没有编号返回 None。"""
    text = plain.strip().translate(_FULLWIDTH_DIGITS)
    if not text or len(text) > 60:
        return None
    for family, rank, pattern in _MANUAL_FORMS:
        match = pattern.match(text)
        if match:
            return family, rank, match.group(match.lastindex).strip()
    return None


# ---------------------------------------------------------------------------
# 样式角色与大纲级别的来源
# ---------------------------------------------------------------------------

_HEADING_NAME_RE = re.compile(r"^(?:heading|标题)\s*([1-9])$")
_HEADING_NAME_CN_RE = re.compile(r"^(?:heading|标题)\s*([" + _CN + r"])$")
_LEVEL_NAME_RE = re.compile(r"^([1-9" + _CN + r"])级标题$")
_TOC_NAME_RE = re.compile(r"^(?:toc|目录)\s*([1-9])$")
_TOC_TITLE_NAMES = frozenset({"toc", "目录", "toc title", "toc heading", "目录标题", "table of contents", "contents"})
_CAPTION_NAMES = frozenset({
    "图题", "表题", "图标题", "表标题", "图表标题", "图片标题", "表格标题", "图片题注", "表格题注", "图表题注", "图题注", "表题注",
})
_COVER_NAMES = frozenset({
    "title", "subtitle", "封面", "封面标题", "封面副标题", "封皮", "扉页", "文档标题", "cover", "cover title", "cover page",
})


@dataclass(frozen=True)
class _StyleRole:
    """一个段落样式像什么（见 ``_own_role``）。"""

    heading_level: Optional[int] = None  # 名字 / id 像「heading N / 标题 N」时的级别
    toc_level: Optional[int] = None  # 名字 / id 像「toc N / 目录 N」时的目录深度
    is_toc_title: bool = False  # 目录标题样式（TOC Heading / 目录标题）
    is_caption: bool = False  # 题注样式（Caption / 题注 / 图题 / 表题…）
    is_cover: bool = False  # 封面样式（Title / Subtitle / 封面 / 扉页…）


def _level_of(token: str) -> int:
    return int(token) if token.isdigit() else _CN.index(token) + 1


def _own_role(definition: StyleDef) -> _StyleRole:
    """按样式名（优先）和 id 判断这个样式自己像什么。名字、id 都归一成小写压空白后匹配。"""
    name = _normalize_name(definition.name)
    style_id = _normalize_name(definition.style_id)
    heading_level = None
    toc_level = None
    toc_title = False
    for candidate in (name, style_id):
        if not candidate:
            continue
        match = _HEADING_NAME_RE.match(candidate) or _HEADING_NAME_CN_RE.match(candidate) or _LEVEL_NAME_RE.match(candidate)
        if heading_level is None and match:
            heading_level = _level_of(match.group(1))
        toc_match = _TOC_NAME_RE.match(candidate)
        if toc_level is None and toc_match:
            toc_level = int(toc_match.group(1))
        elif candidate in _TOC_TITLE_NAMES:
            toc_title = True
    return _StyleRole(
        heading_level=heading_level,
        toc_level=toc_level,
        is_toc_title=toc_title,
        is_caption=name.startswith(("caption", "题注")) or name in _CAPTION_NAMES or style_id == "caption",
        is_cover=name in _COVER_NAMES or name.startswith(("封面", "封皮", "扉页")) or style_id in ("title", "subtitle"),
    )


def _style_roles(document: DocxDocument) -> dict[str, _StyleRole]:
    """每个段落样式的角色：自己的；自己没表态的项取样式链上最近的祖先的（自定义样式继承自标题 / 题注样式时跟祖先走）。"""
    table = document.styles
    if table is None:
        return {}
    own = {style_id: _own_role(item) for style_id, item in table.styles.items() if item.style_type in (None, "paragraph")}
    resolved: dict[str, _StyleRole] = {}
    for style_id in own:
        merged = _StyleRole()
        for definition in table.chain(style_id):  # 根祖先 → 自己
            role = own.get(definition.style_id)
            if role is None:
                continue
            merged = _StyleRole(
                heading_level=role.heading_level if role.heading_level is not None else merged.heading_level,
                toc_level=role.toc_level if role.toc_level is not None else merged.toc_level,
                is_toc_title=role.is_toc_title or merged.is_toc_title,
                is_caption=role.is_caption or merged.is_caption,
                is_cover=role.is_cover or merged.is_cover,
            )
        resolved[style_id] = merged
    return resolved


def _outline_origin(paragraph: Paragraph) -> Optional[str]:
    """有效大纲级别来自哪一层（由高到低第一个写了 w:outlineLvl 的层）；返回 ``Paragraph.para_layers`` 的来源名：
    ``direct``（段落直接设）/ ``para-style:<id>`` / ``numbering:<numId>/<ilvl>`` / ``docDefaults`` / ``table-style:…``。"""
    for origin, element in reversed(paragraph.para_layers()):
        if first_child(element, W_OUTLINELVL) is not None:
            return origin
    return None


# ---------------------------------------------------------------------------
# 内部归类器
# ---------------------------------------------------------------------------

#: 图片类图形对象
_PICTURES = ("inline_picture", "anchored_picture")
#: 封面区的扫描上限：封面页的结尾超过这个段下标（第一个可靠标题 / 目录段落更靠前时以它为准）就不按「封面区」处理
_COVER_SCAN_LIMIT = 150
#: 封面区里的文字行超过这个长度（且不居中）就不像封面
_COVER_LINE_LIMIT = 60
#: 行尾是这些标点的是句子，不是封面上的文字
_SENTENCE_END = "。；！？"
#: 严格口径（第一页之后的封面页、首页的短行块）：以逗号收尾的也不是封面上的文字（冒号不算：封面上的「招标人：」「日期：」很多）
_STRICT_END = _SENTENCE_END + "，"
#: 首页没有分页符把封面和后面的文字隔开时，开头的短行至少要有这么多行、且有一行居中，才按封面（低置信）算
_COVER_BLOCK_MIN_LINES = 3
#: 没有任何东西把封面和正文隔开时，只看文档开头这么多段
_COVER_FALLBACK_LIMIT = 40
#: 带大纲级别的正文段落超过这个比例，大纲级别就分不出标题与正文（至少要有 _OUTLINE_PERVASIVE_MIN 段才判）
_OUTLINE_PERVASIVE_RATIO = 0.5
_OUTLINE_PERVASIVE_MIN = 20
#: 手工目录至少连续这么多行才敢按目录（中置信）算
_TOC_RUN_MIN = 3
#: 疑似标题（不带编号的短行）去掉空白后的长度上限（字）；下限同 ``_heading_like_title`` 的 2 字
_SUSPECT_HEADING_MAX = 40
#: 疑似标题（不带编号的短行）里不许出现的句读：有其中任何一个就是句子 / 引出语 / 落款行，不是标题
_SUSPECT_PUNCT = "，。；：！？,;:!"
#: 靠「字体与正文主字体不同」认出的疑似标题：同一种字体至少出现在这么多条短行上才算（文档另有可靠标题、
#: 且那种字体正是可靠标题用的字体时，一条就算）。门槛是为了不把正文里偶尔换个字体的短句当成标题
_SUSPECT_FONT_MIN_LINES = 3


def _font_fold(name: Optional[str]) -> Optional[str]:
    """字体名的比较键：去空白、NFKC 归一、不分大小写（与引擎 ``measure.font_key`` 同样的折法，这里不反向依赖引擎包）。"""
    if not name:
        return None
    import unicodedata

    return "".join(unicodedata.normalize("NFKC", name).split()).casefold()


class _Classifier:
    """一份文档的归类过程（见模块说明）。只读 ``document``，不改它。"""

    def __init__(self, document: DocxDocument) -> None:
        self.document = document
        self.paragraphs: tuple[Paragraph, ...] = document.paragraphs
        self.roles = _style_roles(document)
        self.default_style_id = document.styles.default_paragraph_id if document.styles is not None else None
        self.plain: list[str] = []  # 去掉记号字符的段落文字
        self.excerpts: list[str] = []
        self.has_text: list[bool] = []  # 有看得见的文字
        self.blank: list[bool] = []  # 没有文字、也没有行内图片
        self.figure: list[bool] = []  # 没有文字，但段里有图形对象
        self.in_table: list[bool] = []
        self.has_picture: list[bool] = []
        self.before_table: set[int] = set()  # 紧挨在某个表格上方的段下标
        self.after_table: set[int] = set()  # 紧挨在某个表格下方的段下标
        self.outline: list[Optional[tuple[int, Optional[str]]]] = []  # (0 起的大纲级别, 来源层)；没有或不可信为 None
        self.classes: list[Optional[ParagraphClass]] = []
        # 正文主字体与「像标题字体」的统计（``_learn_body_font`` 在归剩下的段落之前算，供 ``_font_heading_evidence`` 用）
        self._body_font_name: Optional[str] = None
        self._body_font_key: Optional[str] = None
        self._short_line_fonts: dict[str, int] = {}
        self._title_font_keys: set[str] = set()
        self.manual: dict[int, tuple[str, int, str]] = {}  # 手工编号的标题候选：段下标 → (名字, 相对深浅, 标题文字)
        self.manual_ranks: list[int] = []
        self.toc_anchors: list[int] = []
        self.notes: list[str] = []
        self.table_roles: dict[str, int] = {}
        self.outline_pervasive = False
        self.structured = False
        self.body_size: Optional[int] = None  # 正文段落最常用的字号（半磅）

    # -- 事实 -------------------------------------------------------------------------------

    def _facts(self) -> None:
        """每段的基本事实：文字、是否空、是否只有图形、是否在表格里、是否带图片；顺便取正文常用字号。

        ``blank``：没有看得见的文字，也没有行内图片 / 对象的占位字符（只有浮动图形的段落算空，同时 ``figure`` 为真）。
        ``figure``：没有文字，但段里有图形对象（行内的或浮动的）。
        """
        sizes: dict[int, int] = {}
        for paragraph in self.paragraphs:
            plain = _plain(paragraph.text)
            self.plain.append(plain)
            self.excerpts.append(_excerpt(plain))
            has_text = bool(plain.strip())
            blank = not has_text and INLINE_OBJECT_CHAR not in paragraph.text
            self.has_text.append(has_text)
            self.blank.append(blank)
            self.figure.append(not has_text and bool(paragraph.object_indexes))
            self.in_table.append(paragraph.in_table)
            self.has_picture.append(any(self.document.objects[n].kind in _PICTURES for n in paragraph.object_indexes))
            if has_text and not paragraph.in_table and paragraph.runs:
                size = paragraph.runs[0].props.size
                if size is not None:
                    sizes[size] = sizes.get(size, 0) + 1
        if sizes:
            self.body_size = max(sizes, key=sizes.get)

    def _outline_facts(self) -> None:
        """每段的有效大纲级别及其来源；文档默认值、默认段落样式给的不算信号。顺带判断「大纲级别泛滥」。"""
        total = outlined = 0
        for i, paragraph in enumerate(self.paragraphs):
            info = None
            level = paragraph.props.outline_level
            if level is not None and 0 <= level <= 8 and not self.in_table[i] and self.has_text[i]:
                origin = _outline_origin(paragraph)
                ambient = origin == ORIGIN_DEFAULTS or (
                    origin is not None and origin.startswith("para-style:")
                    and origin[len("para-style:"):] == self.default_style_id
                )
                if not ambient:
                    info = (level, origin)
            self.outline.append(info)
            if not self.in_table[i] and self.has_text[i]:
                total += 1
                outlined += info is not None
        if total >= _OUTLINE_PERVASIVE_MIN and outlined > total * _OUTLINE_PERVASIVE_RATIO:
            self.outline_pervasive = True
            self.notes.append(
                "全文 %d 段正文文字里有 %d 段带大纲级别，大纲级别分不出标题与正文：只靠大纲级别认出来的段落归「归不出类」，"
                "带标题样式的照常算标题" % (total, outlined))

    def _make(self, i: int, category: Category, level: Optional[int], confidence: Confidence, reason: str) -> ParagraphClass:
        paragraph = self.paragraphs[i]
        return ParagraphClass(
            category=category, level=level, confidence=confidence, reason=reason, story=MAIN, index=paragraph.index,
            ordinal=paragraph.index_in_story, location="第 %d 段" % paragraph.index, excerpt=self.excerpts[i],
            blank=self.blank[i], in_table=self.in_table[i],
        )

    def _style_label(self, paragraph: Paragraph) -> str:
        return paragraph.style_name or paragraph.style_id or "（无样式）"

    # -- 强信号：样式、域、大纲级别 -----------------------------------------------------------

    def _strong(self) -> None:
        """靠样式、域、大纲级别能直接确定的段落（高 / 中置信），并记下目录锚点。

        表格里的段落（表格范围优先）和没有文字的段落（空段落 / 只有图形 / 封面区）不在这里定；
        例外是 TOC 域——它的开始标记可能单独落在一个空段落里，有没有文字都要记成目录锚点。"""
        self.classes = [None] * len(self.paragraphs)
        for i, paragraph in enumerate(self.paragraphs):
            if self.in_table[i]:
                continue
            if any(f.name == "TOC" for f in paragraph.fields):
                self.toc_anchors.append(i)  # 域的范围在 _toc_regions 里按 fldChar 追
                continue
            if not self.has_text[i]:
                continue
            role = self.roles.get(paragraph.style_id)
            label = self._style_label(paragraph)
            if role is not None and (role.toc_level is not None or role.is_toc_title):
                self.classes[i] = self._make(i, TOC, role.toc_level, HIGH, "目录样式「%s」" % label)
                self.toc_anchors.append(i)
                continue
            seq = next((f for f in paragraph.fields if f.name == "SEQ"), None)
            if seq is not None:
                words = seq.instr.split()
                self.classes[i] = self._make(i, CAPTION, None, HIGH, "含题注域（SEQ %s）" % (words[1] if len(words) > 1 else ""))
                continue
            if role is not None and role.is_caption:
                self.classes[i] = self._make(i, CAPTION, None, HIGH, "题注样式「%s」" % label)
                continue
            if role is not None and role.is_cover:
                self.classes[i] = self._make(i, COVER, None, HIGH, "封面样式「%s」" % label)
                continue
            title = _compact(self.plain[i])
            is_toc_title = _TOC_TITLE_RE.match(title) is not None
            heading = self._heading_class(i, role, label)
            if heading is not None:
                self.classes[i] = heading
            elif is_toc_title:
                if self._starts_toc(i):
                    self.classes[i] = self._make(
                        i, TOC, None, MEDIUM, "目录标题（文字是「%s」），其后的条目按目录算" % title)
                    self.toc_anchors.append(i)
                else:
                    # 只有「目录」两个字、后面没有目录条目（格式篇里留给投标人填的空目录页）：像目录标题但没有条目可依，
                    # 按目录标题算、只给低置信——不进可靠的目录范围，也不当正文
                    self.classes[i] = self._make(
                        i, TOC, None, LOW, "文字是「%s」，像目录标题，但后面没有目录条目" % title)

    def _starts_toc(self, i: int) -> bool:
        """目录标题之后（可以隔着空段落）第一段有文字的段落是不是目录条目（目录样式、PAGEREF 域、书签链接、页码结尾）。"""
        for j in range(i + 1, len(self.paragraphs)):
            if self.in_table[j] or self.blank[j]:
                if self.in_table[j]:
                    return False
                continue
            return self._toc_plausible(j)
        return False

    def _set_structured(self) -> None:
        """文档有没有可靠的结构信号（标题样式、目录样式 / 目录域、题注样式）——决定正文给的置信和手工编号候选的松紧。"""
        self.structured = any(
            c is not None and c.category in (HEADING, CAPTION, TOC) and c.confidence == HIGH for c in self.classes)

    def _heading_class(self, i: int, role: Optional[_StyleRole], label: str) -> Optional[ParagraphClass]:
        """按有效大纲级别或标题样式认标题；都不是返回 None（手工编号的在 ``_manual_candidates`` 里按低置信处理）。

        级别取**有效大纲级别**（直接格式 > 段落样式链 > 编号级别）：「标题 4 样式 + 直接设大纲 3 级」按 3 级计。
        文档默认值、默认段落样式带的大纲级别不是信号（在 ``_outline_facts`` 里已剔除）；大纲级别泛滥时只靠它的归 unknown。
        """
        paragraph = self.paragraphs[i]
        name_level = role.heading_level if role is not None else None
        info = self.outline[i]
        if info is not None:
            level, origin = info
            own = level + 1
            if self.outline_pervasive and name_level is None:
                return self._make(i, UNKNOWN, None, LOW, "带大纲 %d 级，但全文的大纲级别泛滥，分不出是标题还是正文" % own)
            if origin == ORIGIN_DIRECT:
                if name_level is not None and name_level != own:
                    reason = "标题样式「%s」自带 %d 级，段落直接设大纲 %d 级，按 %d 级计" % (label, name_level, own, own)
                elif name_level is not None:
                    reason = "标题样式「%s」，段落直接设大纲 %d 级" % (label, own)
                else:
                    reason = "段落直接设大纲 %d 级（样式「%s」不是标题样式）" % (own, label)
            elif origin is not None and origin.startswith("para-style:"):
                source = origin[len("para-style:"):]
                source_label = (self.document.styles.name_of(source) if self.document.styles is not None else None) or source
                if source == paragraph.style_id:
                    reason = "样式「%s」带大纲 %d 级" % (source_label, own)
                else:
                    reason = "样式「%s」继承「%s」的大纲 %d 级" % (label, source_label, own)
            elif origin is not None and origin.startswith("numbering:"):
                reason = "列表编号的级别带大纲 %d 级（样式「%s」不是标题样式）" % (own, label)
            else:
                reason = "带大纲 %d 级" % own
            return self._make(i, HEADING, own, HIGH, reason)
        if name_level is None:
            return None
        if paragraph.props.outline_level == 9:
            return self._make(
                i, HEADING, name_level, MEDIUM, "标题样式「%s」，但大纲级别被改成「正文」（9），不出现在导航窗格和目录里" % label)
        suffix = "" if paragraph.props.outline_level is not None else "（样式本身没设大纲级别）"
        return self._make(i, HEADING, name_level, HIGH, "标题样式「%s」%s" % (label, suffix))

    # -- 目录 ---------------------------------------------------------------------------------

    def _toc_plausible(self, j: int) -> bool:
        """第 j 段像不像目录条目（目录样式 / PAGEREF 域 / 书签链接 / 页码结尾）。已经是目录的段落直接算；
        标题样式、题注样式、封面样式、带大纲级别的段落一律不算——目录到那里为止。"""
        if self.in_table[j] or not self.has_text[j]:
            return False
        current = self.classes[j]
        if current is not None:
            return current.category == TOC
        role = self.roles.get(self.paragraphs[j].style_id)
        if role is not None and (role.heading_level is not None or role.is_cover or role.is_caption):
            return False
        if role is not None and (role.toc_level is not None or role.is_toc_title):
            return True
        if self.outline[j] is not None:
            return False
        paragraph = self.paragraphs[j]
        if any(f.name in ("PAGEREF", "TOC") for f in paragraph.fields):
            return True
        if any(h.anchor for h in paragraph.hyperlinks):
            return True
        return _TOC_WEAK_RE.search(paragraph.text) is not None or _TOC_STRONG_RE.search(paragraph.text) is not None

    def _has_field_char(self, i: int) -> bool:
        return any(run.element is not None and first_child(run.element, W_FLDCHAR) is not None for run in self.paragraphs[i].runs)

    def _field_close(self, start: int) -> Optional[int]:
        """从 start 段里的域开始标记（w:fldChar begin）起，按 run 里的 fldChar 追到配对的结束标记，返回结束标记所在的段下标。

        TOC 域的结果跨多个段落，文档模型里的 ``Field`` 只按段落记、结束标记在末段——所以要从 run 的源元素追。
        域没闭合，或中途遇到不像目录条目的段落，返回 None。
        """
        depth = 0
        for j in range(start, len(self.paragraphs)):
            for run in self.paragraphs[j].runs:
                node = first_child(run.element, W_FLDCHAR) if run.element is not None else None
                if node is None:
                    continue
                kind = node.get(W_FLDCHARTYPE)
                if kind == "begin":
                    depth += 1
                elif kind == "end":
                    depth -= 1
                    if depth <= 0:
                        return j
            if j > start and self.has_text[j] and not self._toc_plausible(j):
                return None  # 域没闭合就撞上不像目录条目的文字；空段落是目录域里常见的，放行
        return None

    def _mark_toc(self, j: int, confidence: Confidence, reason: str, *, force: bool = False) -> None:
        """把第 j 段归目录。已经归了别的类的不动；``force``（TOC 域范围内）时盖掉别的类，并把低一档的目录条目升上来。"""
        current = self.classes[j]
        if current is not None and not (
            force and (current.category != TOC or CONFIDENCE_RANK[current.confidence] < CONFIDENCE_RANK[confidence])
        ):
            return
        role = self.roles.get(self.paragraphs[j].style_id)
        self.classes[j] = self._make(j, TOC, role.toc_level if role is not None else None, confidence, reason)

    def _toc_strong(self, i: int) -> bool:
        return self.has_text[i] and _TOC_STRONG_RE.search(self.paragraphs[i].text) is not None

    def _toc_regions(self) -> None:
        """目录的三种来源：TOC 域的范围（高置信）、目录标题 / 目录样式之后连续的条目（中）、孤立的手敲条目（中 / 低）。"""
        anchors = sorted(set(self.toc_anchors))
        count = len(self.paragraphs)
        reached = -1  # 已经由前面的锚点延伸到的段下标（含）
        for a in anchors:
            paragraph = self.paragraphs[a]
            if any(f.name == "TOC" for f in paragraph.fields):
                end = self._field_close(a) if self._has_field_char(a) else a
                if end is None:  # 域没闭合：至少域开始的那一段是目录，后面的条目靠下面的延伸
                    self.notes.append("第 %d 段的目录域没有找到结束标记，目录条目按样式和文字形态往后延伸" % (a + 1))
                    end = a
                for j in range(a, end + 1):
                    if self.in_table[j]:
                        break
                    if self.has_text[j]:
                        self._mark_toc(j, HIGH, "TOC 域（目录域）里的结果文字", force=True)
                    else:
                        self._mark_toc(j, HIGH, "目录域里的空段落", force=True)
                reached = max(reached, end)
            j = max(a + 1, reached + 1)
            while j < count and self._toc_plausible(j):
                self._mark_toc(j, MEDIUM, "目录条目（紧跟目录标题 / 目录域，带页码或书签链接）")
                j += 1
            reached = max(reached, j - 1)
        # 孤立的手敲目录：没有任何目录锚点，只能看连续多行「引导点 + 页码」
        i = 0
        while i < count:
            if self.classes[i] is not None or not self._toc_strong(i) or self.in_table[i]:
                i += 1
                continue
            j = i
            while j < count and (
                (self.classes[j] is not None and self.classes[j].category == TOC)
                or (self.classes[j] is None and not self.in_table[j] and self._toc_strong(j))
            ):
                j += 1
            if j - i >= _TOC_RUN_MIN:
                for k in range(i, j):
                    self._mark_toc(k, MEDIUM, "连续 %d 行以引导点加页码结尾，像手敲的目录条目" % (j - i))
            i = max(j, i + 1)

    # -- 手工编号的标题候选 -------------------------------------------------------------------

    def _emphasized(self, paragraph: Paragraph) -> bool:
        """段落有没有「像标题」的排版证据：居中、首个文字 run 加粗、字号比正文常用字号大。"""
        if paragraph.props.alignment == "center":
            return True
        run = next((r for r in paragraph.runs if r.text.strip()), None)
        if run is None:
            return False
        if run.props.bold:
            return True
        return run.props.size is not None and self.body_size is not None and run.props.size > self.body_size + 1

    def _manual_candidates(self) -> None:
        """找手工编号的标题候选（低置信）：编号后面的文字得像标题行（短、没有句末标点、不是目录条目）。

        文档里有可靠标题时，「1、」「（1）」「一、」这些更像正文列举的形式要另有居中 / 加粗 / 大字号的证据；
        「1 概述」这种（编号和文字之间只有空格）任何时候都要证据。
        """
        for i in range(len(self.paragraphs)):
            if self.in_table[i] or not self.has_text[i] or self.classes[i] is not None:
                continue
            found = _manual_form(self.plain[i])
            text = self.paragraphs[i].text
            if found is None or not _heading_like_title(found[2]):
                continue
            if _TOC_STRONG_RE.search(text) or _TOC_WEAK_RE.search(text):
                continue  # 以「引导点 / 制表符 + 页码」收尾的行是目录条目的样子，不当标题候选
            family = found[0]
            weak = family == "arabic_space" or (self.structured and family in _WEAK_FAMILIES)
            if weak and not self._emphasized(self.paragraphs[i]):
                continue
            self.manual[i] = found
        self.manual_ranks = sorted({rank for _family, rank, _title in self.manual.values()})

    def _manual_level(self, rank: int) -> int:
        """手工编号的级别 = 按相对深浅排位（全文出现过的编号形式各占一级），只是推测。"""
        return min(9, self.manual_ranks.index(rank) + 1)

    # -- 封面区 -------------------------------------------------------------------------------

    def _cover_like(self, start: int, end: int, *, strict: bool = False) -> bool:
        """第 start..end 段（下标，含）里还没归类的文字行像不像封面：不超过 ``_COVER_LINE_LIMIT`` 字、不以句读收尾
        （居中的行不限长度）。``strict`` 时以逗号收尾的行也不算。表格里、没有文字、已经归了别的类的段落不看。"""
        endings = _STRICT_END if strict else _SENTENCE_END
        for i in range(start, end + 1):
            if self.in_table[i] or not self.has_text[i] or self.classes[i] is not None:
                continue
            if self.paragraphs[i].props.alignment == "center":
                continue
            text = self.plain[i].strip()
            if len(text) > _COVER_LINE_LIMIT or text[-1:] in endings:
                return False
        return True

    def _has_page_content(self, start: int, end: int) -> bool:
        """这一页里有没有东西（文字或表格）：文档一开头就是空行带分页符的不算一页封面。"""
        return any((not self.blank[k]) or self.in_table[k] for k in range(start, end + 1))

    def _break_after(self, i: int) -> bool:
        """第 i 段之后是不是一页的结束：段后有分节符（连续分节符不算）、段里有分页符、下一段「段前分页」。
        分页符所在的那一段整段算在前一页（分页符后面还有文字的也跟着前一页）。"""
        paragraph = self.paragraphs[i]
        if paragraph.ends_section:
            section = self.document.section_of(paragraph.index) if paragraph.index is not None else None
            if section is None or section.break_type != "continuous":
                return True
        if PAGE_BREAK_CHAR in paragraph.text or paragraph.contains_page_break:
            return True
        return i + 1 < len(self.paragraphs) and self.paragraphs[i + 1].props.page_break_before is True

    def _front_limit(self) -> int:
        """封面只可能出现在第一个可靠标题 / 第一个目录段落之前：返回它的段下标（没有时是扫描上限）。"""
        first = next(
            (i for i, c in enumerate(self.classes)
             if c is not None and (c.category == TOC or (c.category == HEADING and c.confidence == HIGH))), None)
        if first is None:
            return min(len(self.paragraphs), _COVER_SCAN_LIMIT)
        return min(first, len(self.paragraphs))

    def _front_pages(self, limit: int) -> list[tuple[int, int]]:
        """文档开头由显式分页符 / 分节符 / 段前分页隔开的页 ``[(起始下标, 结束下标)]``，只收整个落在 ``limit`` 之前的页。"""
        pages: list[tuple[int, int]] = []
        start = 0
        for i in range(min(limit, len(self.paragraphs))):
            if self._break_after(i):
                pages.append((start, i))
                start = i + 1
        return pages

    def _big_font(self, paragraph: Paragraph) -> bool:
        """首个文字 run 的字号 ≥ 18 磅，且居中或加粗（封面上的大字标题）。只在「文档里没有任何分页」的兜底里用。"""
        run = next((r for r in paragraph.runs if r.text.strip()), None)
        return run is not None and run.props.size is not None and run.props.size >= 36 and (
            paragraph.props.alignment == "center" or bool(run.props.bold))

    def _cover_fallback(self) -> tuple[Optional[int], Optional[Confidence], Optional[str]]:
        """没有任何东西把封面和正文隔开时：只把文档开头连续的短行当封面（低置信）。

        至少要像一页封面：两行以上的短行，或一行 18 磅以上的大字，或者带封面样式——单独一行居中的短文字更像首个标题，
        不算。遇到表格、标题 / 目录 / 题注、手工编号、长行、句子就停。
        """
        explicit = big = False
        lines = 0
        last = -1
        for i in range(min(len(self.paragraphs), _COVER_FALLBACK_LIMIT)):
            if self.in_table[i] or self.figure[i]:
                break
            current = self.classes[i]
            if not self.blank[i] and current is not None and current.category != COVER:
                break
            if current is not None:
                explicit = True
            elif not self.blank[i]:
                text = self.plain[i].strip()
                numbered = _manual_form(self.plain[i]) is not None
                if len(text) > 40 or text[-1:] in "。；，！？：" or numbered or _TOC_STRONG_RE.search(self.paragraphs[i].text):
                    break
                lines += 1
                big = big or self._big_font(self.paragraphs[i])
            last = i
        while last >= 0 and self.blank[last]:
            last -= 1
        if last < 0 or not (explicit or lines >= 2 or big):
            return None, None, None
        return last, LOW, "封面区：第 1–%d 段（没有分页符 / 分节符 / 标题把封面和正文隔开，只按文档开头的短行推断）" % (last + 1)

    def _leading_cover_block(self, end: int) -> Optional[int]:
        """第 0..end 段里开头连续的短行（封面的文字）→ 最后一段的下标（含短行块后面的空段落）；不够像封面返回 None。

        首页的封面后面紧跟着别的文字、中间没有分页符时用。要像一页封面：至少 ``_COVER_BLOCK_MIN_LINES`` 行文字、
        其中有一行居中。遇到表格、只有图形的段落、已归成标题 / 目录 / 题注的段落、带编号的行、长行、以句读收尾的行就停。
        """
        last: Optional[int] = None
        lines = 0
        centered = False
        for i in range(end + 1):
            if self.in_table[i] or self.figure[i]:
                break
            current = self.classes[i]
            if not self.blank[i] and current is not None and current.category != COVER:
                break
            if current is not None:
                continue
            if self.blank[i]:
                continue
            text = self.plain[i].strip()
            if (len(text) > _COVER_LINE_LIMIT or text[-1:] in _STRICT_END or _manual_form(self.plain[i]) is not None
                    or _TOC_STRONG_RE.search(self.paragraphs[i].text)):
                break
            lines += 1
            centered = centered or self.paragraphs[i].props.alignment == "center"
            last = i
        if last is None or lines < _COVER_BLOCK_MIN_LINES or not centered:
            return None
        while (last + 1 <= end and self.blank[last + 1] and not self.in_table[last + 1]
               and self.classes[last + 1] is None):
            last += 1
        return last

    def _cover_region(self) -> list[tuple[int, int, Confidence, str]]:
        """封面区：按显式分页符 / 分节符 / 段前分页把文档开头切成页，封面只可能出现在第一个可靠标题 / 第一个目录段落之前。

        - **整页都是封面**（中置信）：一页里还没归类的文字行都是短行、不以句读收尾（第一页沿用它后面的第一个可靠标题 /
          目录段落作为尽头）。第一页之后的页要用严格口径，而且只在第一页认出了封面时才算（封面在文档最前面）。
        - **首页开头的短行块**（低置信）：第一页后面还有成句的文字、中间没有分页符，只把开头连续的短行当封面。
        - **没有任何分页**：退到 ``_cover_fallback``（低置信）。

        返回 ``[(起始下标, 结束下标, 置信, 说明)]``，按文档顺序。认不出时为空（宁可少认，不把正文当封面）。
        """
        count = len(self.paragraphs)
        if count == 0:
            return []
        limit = self._front_limit()
        pages = self._front_pages(limit)
        if not pages:
            end, confidence, note = self._cover_fallback()
            if end is None or confidence is None or note is None:
                return []
            return [(0, end, confidence, note)]
        regions: list[tuple[int, int, Confidence, str]] = []
        start, end = pages[0]
        first_end = min(end, limit - 1)  # 第一页的尽头最晚到第一个可靠标题 / 目录段落之前
        if first_end >= 0 and self._has_page_content(start, first_end) and self._cover_like(start, first_end):
            regions.append((start, first_end, MEDIUM, "封面区：第 1–%d 段（到第一个标题 / 目录 / 分页符为止）" % (first_end + 1)))
        else:
            block = self._leading_cover_block(first_end)
            if block is not None:
                regions.append((start, block, LOW, (
                    "封面区：第 1–%d 段（首页开头的短行；封面和后面的文字之间没有分页符 / 分节符，只按开头的短行推断）"
                    % (block + 1))))
        if not regions:
            return regions
        for start, end in pages[1:]:
            if not self._has_page_content(start, end) or not self._cover_like(start, end, strict=True):
                continue
            regions.append((start, end, MEDIUM, "封面区：第 %d–%d 段（这一页在分页符 / 分节符之间，文字行都是短行）" % (
                start + 1, end + 1)))
        return regions

    def _assign_cover(self, regions: list[tuple[int, int, Confidence, str]]) -> None:
        """把封面区里还没归类的段落归封面（空段落也跟着走）；手工编号的标题候选留给标题。"""
        for start, end, confidence, note in regions:
            self.notes.append(note)
            if confidence == LOW:
                reason = "文档开头的短行，按封面区的文字推断"
            elif start > 0:
                reason = "封面区里的文字（这一页在分页符 / 分节符之间，文字行都是短行）"
            else:
                reason = "封面区里的文字（第一个标题 / 目录 / 分页符之前）"
            for i in range(start, end + 1):
                if self.in_table[i] or self.figure[i]:
                    continue
                if self.blank[i]:
                    self.classes[i] = self._make(i, COVER, None, confidence, "封面区的空段落")
                elif self.classes[i] is None and i not in self.manual:
                    self.classes[i] = self._make(i, COVER, None, confidence, reason)

    # -- 其余段落 -----------------------------------------------------------------------------

    def _adjacency(self, i: int) -> Optional[str]:
        """题注与图表的邻近关系：这段的旁边有没有图片或表格（紧挨着的上一段 / 下一段 / 本段 / 表格的前后）。"""
        count = len(self.paragraphs)
        if self.has_picture[i]:
            return "本段带图片"
        if i > 0 and self.has_picture[i - 1] and not self.in_table[i - 1]:
            return "上一段是图片"
        if i + 1 < count and self.has_picture[i + 1] and not self.in_table[i + 1]:
            return "下一段是图片"
        if i in self.before_table:
            return "下方紧邻表格"
        if i in self.after_table:
            return "上方紧邻表格"
        return None

    def _caption_like(self, i: int) -> Optional[str]:
        """段落文字像不像题注（「图 1 …」「表 2-1 …」）；像的话返回题注字样。整句引用图表的（「图 1 所示为……。」）不算。"""
        match = _CAPTION_RE.match(self.plain[i])  # 用去掉记号的文字：图片和图题同段时段首是行内对象的占位记号
        if match is None:
            return None
        plain = self.plain[i].strip()
        if len(plain) > 60 or plain[-1:] in "。；！？":
            return None
        return match.group(0).strip()

    def _looks_like_heading(self, i: int) -> bool:
        """没有编号的短行像不像手工排版的标题：2～25 字、没有句读和冒号、不是右对齐（落款 / 日期行）、居中 / 加粗 / 字号偏大。
        只在文档没有可靠标题时用。"""
        paragraph = self.paragraphs[i]
        text = self.plain[i].strip()
        if not 2 <= len(text) <= 25 or any(ch in text for ch in "，。；：！？,;:!"):
            return False
        if paragraph.props.alignment == "right":
            return False
        if _TOC_STRONG_RE.search(paragraph.text) or _CAPTION_RE.match(text):
            return False
        return self._emphasized(paragraph)

    def _layout_heading_evidence(self, i: int) -> Optional[str]:
        """不带编号的短行像不像没套样式的标题（任务 39）：像的话返回排版证据，否则 None。

        硬条件（长度与句读）：去掉空白后 2～``_SUSPECT_HEADING_MAX`` 字、没有句读、没有换行 / 分栏符（独立成行）；
        题注字样的、目录条目样式的都不算。证据有两种：

        * **居中**：页首那种居中的标题（「使用说明」「开标记录表」）；右对齐的（落款 / 日期行）不算。
        * **字体与正文主字体不同**（2026-12-18 补）：左对齐、只靠黑体这类字体区分的标题（「投标人须知前附表」）。
          不拿加粗 / 字号偏大当证据——正文里整段加粗的短句很常见（任务 04 的合成大文档里每几百段就有一段）。
          同一种字体至少要出现在 ``_SUSPECT_FONT_MIN_LINES`` 条短行上，或者它正是本文档可靠标题用的字体。

        最后看后面是否紧跟正文 / 表格 / 图形或分页（文档的最后一段不算标题）。文档有没有可靠标题都一样认。
        """
        paragraph = self.paragraphs[i]
        raw = paragraph.text
        text = self.plain[i].strip()
        if LINE_BREAK_CHAR in raw or COLUMN_BREAK_CHAR in raw:
            return None
        if not 2 <= len(_compact(text)) <= _SUSPECT_HEADING_MAX or any(ch in text for ch in _SUSPECT_PUNCT):
            return None
        if _CAPTION_RE.match(text) or _TOC_STRONG_RE.search(raw) or _TOC_WEAK_RE.search(raw):
            return None
        if paragraph.props.alignment == "center":
            return "居中"
        if paragraph.props.alignment == "right":
            return None
        # 带编号 / 项目符号的段落是列表项：列表样式常给一种单独的字体（合成大文档里的项目符号段用楷体），不是标题
        if paragraph.props.num_id:
            return None
        if not self._preceded_by_boundary(i):
            return None
        return self._font_heading_evidence(i)

    def _preceded_by_boundary(self, i: int) -> bool:
        """这一段前面是不是一个「边界」：文档开头、空段落、分页 / 分节、另一个标题 / 题注 / 表格。

        靠字体认标题比靠居中更容易误伤——正文里换个字体的短句也有。标题通常另起一处（前面留空或分页），
        紧跟在正文句子后面的短行不按字体认。"""
        if i == 0:
            return True
        previous = self.classes[i - 1]
        if self.blank[i - 1] or self._break_after(i - 1):
            return True
        return previous is not None and (
            previous.category in (HEADING, CAPTION, TEXTBOX) or self.in_table[i - 1]
        )

    def _font_heading_evidence(self, i: int) -> Optional[str]:
        """这一段整段用的是一种「不是正文主字体」的字体，且那种字体像标题字体：返回证据文字，否则 None。"""
        if self._body_font_key is None:
            return None
        font = self._single_font(i)
        if font is None:
            return None
        key = _font_fold(font)
        if key is None or key == self._body_font_key:
            return None
        if key not in self._title_font_keys and self._short_line_fonts.get(key, 0) < _SUSPECT_FONT_MIN_LINES:
            return None
        return "用「%s」、与正文主字体「%s」不同" % (font, self._body_font_name)

    def _single_font(self, i: int) -> Optional[str]:
        """这一段的文字（九成以上）用的是哪一种东亚字体；没有文字或不止一种各占一截时返回 None。"""
        weights: dict[str, int] = {}
        for run in self.paragraphs[i].runs:
            name = run.props.fonts.eastAsia
            length = len(run.text.strip())
            if name and length:
                weights[name] = weights.get(name, 0) + length
        if not weights:
            return None
        best = max(weights, key=weights.get)
        return best if weights[best] * 10 >= sum(weights.values()) * 9 else None

    def _learn_body_font(self) -> None:
        """剩下待归类的段落里，**像正文的段落**（长句或带句读的）字数最多的东亚字体算正文主字体；
        同时数清每种字体出现在多少条短行上、可靠标题用的是哪些字体（供 ``_font_heading_evidence`` 用）。
        主字体只看像正文的段落：短行标题多的时候，不能让标题字体反过来当主字体。"""
        weights: dict[str, int] = {}
        short_lines: dict[str, int] = {}
        for i in range(len(self.paragraphs)):
            if self.classes[i] is not None or self.in_table[i] or self.blank[i] or self.figure[i]:
                continue
            font = self._single_font(i)
            if font is None:
                continue
            length = len(_compact(self.plain[i]))
            text = self.plain[i].strip()
            if length > _SUSPECT_HEADING_MAX or any(ch in text for ch in _SUSPECT_PUNCT):
                weights[font] = weights.get(font, 0) + length
            elif length >= 2:
                key = _font_fold(font)
                short_lines[key] = short_lines.get(key, 0) + 1
        self._body_font_name = max(weights, key=weights.get) if weights else None
        self._body_font_key = _font_fold(self._body_font_name)
        self._short_line_fonts = short_lines
        self._title_font_keys = {
            key for key in (
                _font_fold(self._single_font(c.index - 1)) for c in self.classes if c is not None
                and c.category == HEADING and c.confidence in (HIGH, MEDIUM) and c.index
            ) if key
        }

    def _followed_by_content(self, i: int) -> bool:
        """第 i 段后面是不是紧跟正文 / 表格 / 图形（可以隔着空段落），或者这一段之后就分页 / 分节。

        文档的最后一段不算：正文最后一段带着全文档的节属性（``ends_section`` 为真），那不是「后面分页」。"""
        if i + 1 >= len(self.paragraphs):
            return False
        if self._break_after(i):
            return True
        for j in range(i + 1, len(self.paragraphs)):
            if self.blank[j] and not self.in_table[j]:
                continue
            return True
        return False

    def _rest(self) -> None:
        """剩下的正文段落：题注字样、手工编号、短行标题、孤立的目录条目、信号打架的归 unknown，其余是正文。"""
        count = len(self.paragraphs)
        # 表格前后的段下标（Table.first_paragraph / last_paragraph 是 1 起的段序号，这里换成 0 起的下标）
        self.before_table = {t.first_paragraph - 2 for t in self.document.tables if t.story == MAIN and t.first_paragraph}
        self.after_table = {t.last_paragraph for t in self.document.tables if t.story == MAIN and t.last_paragraph}
        body_confidence: Confidence = HIGH if self.structured else MEDIUM
        body_reason = ("没有标题 / 目录 / 题注 / 封面特征，按正文计" if self.structured
                       else "文档没有用标题样式、题注样式或目录域，按排除法归为正文")
        self._learn_body_font()
        for i in range(count):
            if self.classes[i] is not None or self.in_table[i]:
                continue
            paragraph = self.paragraphs[i]
            if self.figure[i]:
                self.classes[i] = self._figure_class(i)
            elif self.blank[i]:
                self.classes[i] = self._empty_class(i)
                continue
            else:
                frame = paragraph.props.frame
                if frame is not None and frame.drop_cap not in ("drop", "margin"):
                    self.classes[i] = self._make(
                        i, TEXTBOX, None, MEDIUM, "文本框架（w:framePr）里的段落，不在正文流里，按文本框内文字计")
                    continue
                self._rest_text(i, body_confidence, body_reason)

    def _rest_text(self, i: int, body_confidence: Confidence, body_reason: str) -> None:
        """有文字、不在表格里、没有样式 / 域 / 大纲级别信号的正文段落。"""
        paragraph = self.paragraphs[i]
        caption = self._caption_like(i)
        toc_like = _TOC_STRONG_RE.search(paragraph.text) is not None
        if caption is not None:
            near = self._adjacency(i)
            if near is not None:
                item = self._make(i, CAPTION, None, MEDIUM, "文字以「%s」开头，%s" % (caption, near))
            elif toc_like:
                item = self._make(
                    i, UNKNOWN, None, LOW, "既像题注（以「%s」开头）又像目录条目（以引导点加页码结尾），前后又没有图 / 表，归不出类" % caption)
            else:
                item = self._make(i, CAPTION, None, LOW, "文字以「%s」开头，像题注，但前后没有图 / 表" % caption)
            self.classes[i] = item
            return
        found = self.manual.get(i)
        if found is not None:
            text = self.plain[i].strip().translate(_FULLWIDTH_DIGITS)
            token = text[: len(text) - len(found[2])].strip()
            level = self._manual_level(found[1])
            self.classes[i] = self._make(
                i, HEADING, level, LOW,
                "文字以「%s」开头、没有用标题样式，像手工编号的标题；级别按编号形式的相对深浅推断为 %d 级，不可靠" % (token, level))
            return
        if not self.structured and self._looks_like_heading(i):
            self.classes[i] = self._make(
                i, HEADING, None, LOW, "短行且居中 / 加粗 / 字号偏大，没有用标题样式，像手工排版的标题（级别看不出）")
            return
        evidence = self._layout_heading_evidence(i)
        if evidence is not None and self._followed_by_content(i):
            self.classes[i] = replace(
                self._make(
                    i, HEADING, None, LOW,
                    "疑似标题：没有用标题样式，独立成行的短行（%d 字）且%s，后面紧跟正文或分页；级别看不出，不可靠" % (
                        len(_compact(self.plain[i])), evidence)),
                by_layout=True)
            return
        if toc_like:
            self.classes[i] = self._make(i, TOC, None, LOW, "单行以引导点加页码结尾，像目录条目，但前后没有目录")
            return
        level = paragraph.props.numbering_level
        if level is not None and level.is_bullet:
            body_reason += "；带项目符号的列表项"
        elif paragraph.props.num_id:
            body_reason += "；带自动编号的列表项"
        self.classes[i] = self._make(i, BODY, None, body_confidence, body_reason)

    def _figure_class(self, i: int) -> ParagraphClass:
        names = []
        for kind in sorted({self.document.objects[n].kind for n in self.paragraphs[i].object_indexes}):
            names.append("图片" if kind in _PICTURES else _OBJECT_LABELS.get(kind, kind))
        return self._make(i, FIGURE, None, HIGH, "段内没有文字，只有图形对象（%s）" % "、".join(names))

    def _empty_class(self, i: int) -> ParagraphClass:
        paragraph = self.paragraphs[i]
        notes = []
        if paragraph.ends_section:
            notes.append("本段带分节符")
        if paragraph.contains_page_break:
            notes.append("本段带分页符")
        role = self.roles.get(paragraph.style_id)
        if role is not None and role.heading_level is not None:
            notes.append("虽然带着标题样式「%s」，空段落不算标题" % self._style_label(paragraph))
        reason = "空段落（没有文字，也没有图形）"
        return self._make(i, EMPTY, None, HIGH, reason + ("；" + "；".join(notes) if notes else ""))

    # -- 表格内文字、非正文故事、主流程 ---------------------------------------------------------

    def _table_class(self, i: int) -> ParagraphClass:
        """表格单元格里的段落一律按表格内文字计（在表里是确定的）；带着的标题 / 题注 / 目录信号写进依据、记进 ``table_roles``。"""
        paragraph = self.paragraphs[i]
        table = paragraph.cell.table if paragraph.cell is not None else None
        where = "表 %d" % paragraph.table_index if paragraph.table_index is not None else "表格"
        if table is not None and table.parent_table_index is not None:
            where = "嵌套在表 %d 里的%s" % (table.parent_table_index, where)
        if paragraph.row_index is not None:
            where += " 第 %d 行" % (paragraph.row_index + 1)
        notes: list[str] = []
        roles: set[str] = set()
        role = self.roles.get(paragraph.style_id)
        if role is not None and role.heading_level is not None:
            notes.append("带标题样式「%s」" % self._style_label(paragraph))
            roles.add(HEADING)
        elif paragraph.props.outline_level is not None and 0 <= paragraph.props.outline_level <= 8:
            notes.append("带大纲 %d 级" % (paragraph.props.outline_level + 1))
            roles.add(HEADING)
        if role is not None and (role.is_caption or role.toc_level is not None or role.is_toc_title):
            notes.append("带%s样式" % ("题注" if role.is_caption else "目录"))
            roles.add(CAPTION if role.is_caption else TOC)
        elif self.has_text[i] and (any(f.name == "SEQ" for f in paragraph.fields) or self._caption_like(i) is not None):
            notes.append("文字像题注")
            roles.add(CAPTION)
        for name in roles:
            self.table_roles[name] = self.table_roles.get(name, 0) + 1
        if HEADING in roles:
            notes.append("按表格内文字计，不算文档标题")
        reason = "%s，单元格里的%s" % (where, "空段落" if self.blank[i] else "文字")
        return self._make(i, TABLE_TEXT, None, HIGH, reason + ("；" + "；".join(notes) if notes else ""))

    def _other_class(
        self, paragraph: Paragraph, category: Category, place: str, reason: str, in_cover: bool
    ) -> ParagraphClass:
        plain = _plain(paragraph.text)
        role = self.roles.get(paragraph.style_id)
        if role is not None and role.heading_level is not None:
            reason += "；带标题样式「%s」，按所在故事计" % self._style_label(paragraph)
        return ParagraphClass(
            category=category, level=None, confidence=HIGH, reason=reason, story=paragraph.story, index=None,
            ordinal=paragraph.index_in_story, location="%s 第 %d 段" % (place, paragraph.index_in_story),
            excerpt=_excerpt(plain), blank=not plain.strip() and INLINE_OBJECT_CHAR not in paragraph.text,
            in_table=paragraph.in_table, in_cover=in_cover,
        )

    def _build_others(self, cover_indexes: frozenset[int]) -> tuple[ParagraphClass, ...]:
        """非正文故事的段落：文本框、页眉页脚、脚注尾注、批注文字，按故事定类（结构上确定）。锚定在封面区段落上的文本框算封面区。"""
        items: list[ParagraphClass] = []
        for box in self.document.textboxes:
            anchored = box.story == MAIN and box.anchor_paragraph is not None
            in_cover = anchored and (box.anchor_paragraph - 1) in cover_indexes  # type: ignore[operator]
            where = "，锚定在正文第 %d 段" % box.anchor_paragraph if anchored else (
                "，锚定在%s里" % _STORY_LABEL[box.story] if box.story in _STORY_LABEL else "")
            place = "文本框 %d" % box.id
            for paragraph in box.paragraphs:
                items.append(self._other_class(paragraph, TEXTBOX, place, place + " 里的段落" + where, in_cover))
        for part in self.document.story_parts:
            label = _STORY_LABEL.get(part.story, part.story)
            place = "%s部件 %s" % (label, part.part)
            for paragraph in part.paragraphs:
                items.append(self._other_class(paragraph, _STORY_CATEGORY.get(part.story, UNKNOWN), place, place + "的段落", False))
        for comment in self.document.comments.items:
            place = "批注 %d" % comment.id
            for paragraph in comment.paragraphs:
                items.append(self._other_class(paragraph, COMMENT, place, place + "的文字", False))
        return tuple(items)

    def _build_main(self, cover_indexes: frozenset[int]) -> tuple[ParagraphClass, ...]:
        items: list[ParagraphClass] = []
        for i in range(len(self.paragraphs)):
            item = self._table_class(i) if self.in_table[i] else self.classes[i]
            if item is None:
                item = self._make(i, UNKNOWN, None, LOW, "归类过程没有给出结果")
            if i in cover_indexes and not item.in_cover:
                suffix = "" if item.category == COVER else "；位于封面区"
                item = replace(item, in_cover=True, reason=item.reason + suffix)
            items.append(item)
        return tuple(items)

    def run(self) -> ClassificationResults:
        self._facts()
        self._outline_facts()
        self._strong()
        self._toc_regions()
        self._set_structured()
        self._manual_candidates()
        regions = self._cover_region()
        self._assign_cover(regions)
        self._rest()
        cover_indexes = frozenset(i for start, end, _confidence, _note in regions for i in range(start, end + 1))
        results = ClassificationResults(
            main=self._build_main(cover_indexes), others=self._build_others(cover_indexes),
            cover_end=max(cover_indexes) + 1 if cover_indexes else None, notes=tuple(note for note in self.notes if note),
            table_roles=dict(self.table_roles),
        )
        return replace(results, unavailable=_availability(self.document, results))


#: 非正文故事 → 类别（故事是确定的，整段归这一类）
_STORY_CATEGORY: Mapping[str, Category] = {
    "textbox": TEXTBOX, "header": HEADER, "footer": FOOTER, "footnote": NOTE, "endnote": NOTE, "comment": COMMENT,
}
_STORY_LABEL: Mapping[str, str] = {"header": "页眉", "footer": "页脚", "footnote": "脚注", "endnote": "尾注"}


_OBJECT_LABELS = {
    "text_box": "文本框的锚点", "shape": "形状", "word_art": "艺术字", "group": "组合", "chart": "图表",
    "ole_object": "嵌入对象", "diagram": "图示", "picture_placeholder": "图片占位", "other": "图形对象",
}


# ---------------------------------------------------------------------------
# 降级判断
# ---------------------------------------------------------------------------


def _category_unavailable(document: DocxDocument, results: ClassificationResults, category: str) -> Optional[str]:
    """某一类的检查项没有可靠对象时返回说明文字；有可靠对象、或这类不需要判断时返回 None。"""
    if category == HEADING:
        headings = [c for c in results.main if c.category == HEADING]
        if any(c.confidence != LOW for c in headings):
            return None
        parts = ["全文没有用标题样式或大纲级别标记的段落"]
        in_table = results.table_roles.get(HEADING, 0)
        if in_table:
            parts.append("只有 %d 段在表格单元格里带着标题样式或大纲级别（按表格内文字计，不算文档标题）" % in_table)
        if headings:
            numbered = [c for c in headings if not c.by_layout]
            layout = [c for c in headings if c.by_layout]
            if numbered:
                parts.append("有 %d 段像手工编号的标题（低置信，没算进去）" % len(numbered))
            if layout:
                # 任务 39：没套标题样式、只凭居中 / 加粗等排版认出的短行——告诉用户文档里有几处，好人工核对
                parts.append("%s %d 处没套标题样式的疑似标题（居中的短行，低置信，没算进去）" % (
                    "另有" if numbered else "文档里有", len(layout)))
        unknown = sum(1 for c in results.unknown if c.story == MAIN)
        if unknown:
            parts.append("另有 %d 段归不出类" % unknown)
        parts.append("标题类检查项需人工确认")
        return "；".join(parts)
    if category == TABLE_TEXT:
        if any(t.story == MAIN for t in document.tables):
            return None
        return "全文没有表格，表格类检查项没有可检查的对象"
    if category == TEXTBOX:
        if any(c.category == TEXTBOX for c in results):
            return None
        return "全文没有文本框，文本框类检查项没有可检查的对象"
    if category == CAPTION:
        captions = [c for c in results.main if c.category == CAPTION]
        if any(c.confidence != LOW for c in captions):
            return None
        tables = sum(1 for t in document.tables if t.story == MAIN)
        pictures = sum(1 for obj in document.objects if obj.story == MAIN and obj.kind in _PICTURES)
        if not tables and not pictures:
            return "全文没有图和表，也没有题注：题注类检查项没有可检查的对象"
        parts = [
            "未识别出题注：全文有 %d 个表、%d 张图，但没有带题注样式，或「图 N / 表 N」字样且紧邻图表的段落" % (tables, pictures)]
        if captions:
            parts.append("只有 %d 段文字像题注但前后没有图表（低置信，没算进去）" % len(captions))
        parts.append("题注类检查项需人工确认")
        return "；".join(parts)
    if category == TOC:
        entries = [c for c in results.main if c.category == TOC]
        if any(c.confidence != LOW for c in entries):
            return None
        parts = ["未识别出目录：没有 TOC 域或目录样式的段落，也没有紧挨着的带页码条目"]
        if entries:
            parts.append("只有 %d 行以引导点加页码结尾、但前后没有目录（低置信，没算进去）" % len(entries))
        parts.append("目录类检查项需人工确认")
        return "；".join(parts)
    if category == COVER:
        covers = [c for c in results.main if c.category == COVER]
        if any(c.confidence != LOW for c in covers):
            return None
        if covers:
            return ("封面区只能按文档开头的短行推断（低置信）：封面和后面的文字之间没有分页符 / 分节符隔开，"
                    "封面类检查项需人工确认")
        return "未识别出封面，封面类检查项没有可检查的对象"
    if category == BODY:
        if any(c.category == BODY for c in results.main):
            return None
        return "没有可识别的正文段落"
    return None


def _availability(
    document: DocxDocument, results: ClassificationResults, categories: Iterable[str] = _CHECK_CATEGORIES
) -> dict[str, str]:
    """需要降级的类别 → 说明文字（``ClassificationResults.unavailable``）。"""
    notes = {}
    for category in categories:
        note = _category_unavailable(document, results, category)
        if note is not None:
            notes[category] = note
    return notes


def classify_document(document: DocxDocument) -> ClassificationResults:
    """一次算好全文的段落归类：正文故事按段序号取（``get`` / ``main`` / ``indices_of``），
    非正文故事单独取（``others`` / ``of_story``）。不改 ``document``。"""
    return _Classifier(document).run()


# ---------------------------------------------------------------------------
# 归类统计
# ---------------------------------------------------------------------------


def _entry(item: ParagraphClass) -> dict[str, Any]:
    """报告里一行清单：段序号 + 定位 + 类别 + 文字摘录（前 ``EXCERPT_CHARS`` 字）+ 依据。"""
    return {
        "index": item.index, "location": item.location, "story": item.story, "category": item.category,
        "level": item.level, "confidence": item.confidence, "excerpt": item.excerpt, "reason": item.reason,
    }


def _span(items: Iterable[ParagraphClass]) -> Optional[dict[str, Any]]:
    """正文故事里某一类的范围：起止段序号、段数、最低的置信。"""
    main = [c for c in items if c.story == MAIN]
    if not main:
        return None
    return {
        "start": min(c.index for c in main), "end": max(c.index for c in main), "paragraphs": len(main),
        "confidence": min((c.confidence for c in main), key=lambda name: CONFIDENCE_RANK[name]),
    }


def classification_report(results: ClassificationResults) -> dict[str, Any]:
    """归类统计（全是普通 dict / list / str / int，可直接转 JSON）。

    - ``paragraphs``：各故事的段数；``categories`` / ``main_categories``：各类段数（全部故事 / 正文故事）；
    - ``confidence``：高 / 中 / 低置信各多少段；``heading_levels``：各级标题数（高 / 中置信）；
      ``heading_levels_low_confidence``：低置信标题按推断级别的段数（``unknown`` = 看不出级别）；
    - ``table_roles``：表格单元格里的段落带标题 / 题注 / 目录信号的各多少段（它们按表格内文字计）；
    - ``cover`` / ``toc``：封面、目录在正文故事里的范围（没有为 None）；
    - ``low_confidence`` / ``unknown``：低置信、归不出类的段落清单（段序号 + 摘录 + 依据）；
    - ``unavailable``：需要降级的类别 → 说明文字（见 ``checks_available``）；``notes``：文档级说明。
    """
    heading_levels = results.heading_levels()
    all_levels = results.heading_levels(min_confidence=LOW)
    low_levels = {level: all_levels[level] - heading_levels[level] for level in all_levels}
    low_levels["unknown"] = sum(1 for c in results.main if c.category == HEADING and c.confidence == LOW and c.level is None)
    stories = {
        name: sum(1 for item in results.others if item.story == name)
        for name in ("textbox", "header", "footer", "footnote", "endnote", "comment")
    }
    return {
        "paragraphs": {"main": len(results.main), **stories, "total": len(results)},
        "categories": results.counts(),
        "main_categories": results.counts(story=MAIN),
        "confidence": results.confidence_counts(),
        "heading_levels": heading_levels,
        "heading_levels_low_confidence": low_levels,
        "table_roles": dict(results.table_roles),
        "cover": _span(results.classes_of(COVER)),
        "toc": _span(results.classes_of(TOC)),
        "low_confidence": [_entry(item) for item in results.low_confidence],
        "unknown": [_entry(item) for item in results.unknown],
        "unavailable": dict(results.unavailable),
        "notes": list(results.notes),
    }


# ---------------------------------------------------------------------------
# 对外的降级判断
# ---------------------------------------------------------------------------


def heading_checks_available(document: DocxDocument, results: ClassificationResults) -> Optional[str]:
    """标题类检查项能不能自动判：全文至少有一段可靠标题（标题样式或大纲级别认出来的）时返回 None；
    否则返回说明文字，调用方据此把标题类检查项转「需人工确认」，不显示合规。

    以下情况都算不可用：全文没有标题样式 / 大纲级别（只有手工编号的低置信候选）、标题只出现在表格单元格里、
    大纲级别泛滥（只靠它的段落归了 unknown）。
    """
    return checks_available(HEADING, document, results)


def checks_available(category: str, document: DocxDocument, results: ClassificationResults) -> Optional[str]:
    """通用的降级判断：某一类的检查项有没有可靠对象。有 → None；没有 → 说明文字。

    - ``heading``：见 ``heading_checks_available``。
    - ``caption`` / ``toc`` / ``cover``：全文只有低置信的（或一个都没有）→ 说明文字，转「需人工确认」；
      题注另外区分「全文没有图和表」。
    - ``table_text`` / ``textbox`` / ``body``：全文没有表格 / 文本框 / 正文段落。这一条是结构上确定的
      （文档模型把表格、文本框都读全了），调用方可以显示「不适用」而不是「需人工确认」。
    - 其它类别不需要判断，恒返回 None。

    说明文字在归类时已按 ``document`` 算好（``ClassificationResults.unavailable``），这里现算一遍、结果一致。
    """
    if category not in _CHECK_CATEGORIES:
        return None
    return _category_unavailable(document, results, category)


__all__ = [
    "BODY", "CAPTION", "CATEGORIES", "Category", "ClassificationResults", "COMMENT", "Confidence", "COVER",
    "EMPTY", "FIGURE", "FOOTER", "HEADER", "HEADING", "NOTE", "TABLE_TEXT", "TEXTBOX", "TOC", "UNKNOWN",
    "ParagraphClass", "checks_available", "classification_report", "classify_document", "heading_checks_available",
]
