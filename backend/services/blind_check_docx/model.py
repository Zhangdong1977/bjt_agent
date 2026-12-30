"""docx 文档模型（数据类）。

入口见 ``loader.load_docx``；这里只放数据，不放解析逻辑。约定：

- **不可变**：集合一律 tuple（只有 ``DocxDocument.warnings`` 按接口约定是 list）。装载过程中
  逐步填充的容器（Table / TableRow / TableCell / StoryPart / TextBox）不是 frozen——段落与单元格
  互相引用，只能边走边挂；装载完成后不再变化。
- **不猜默认值**：文件里没写、文档默认值也没有的属性保持 ``None``，由调用方决定怎么解释
  （比如不替用户补「宋体 / 五号」）。
- **单位写在字段注释里**：twip（缇）/ 半磅 / 八分之一磅 / 百分之一字符 / EMU，换算函数在 units.py。

段序号口径（与 Word 正文故事一致）：正文里的每个 ``w:p`` 按文档顺序从 1 起编号，**表格单元格里的
段落算、文本框里的段落不算**。页眉、页脚、脚注、尾注、批注、文本框里的段落 ``index`` 为 None，
用 ``index_in_story``（所在部件 / 文本框内从 1 起的序号）定位。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal, Mapping, Optional

from backend.services.blind_check_docx.units import (
    eighth_points_to_pt,
    emu_to_pt,
    half_points_to_pt,
    line_multiple,
    twips_to_cm,
    twips_to_pt,
)

if TYPE_CHECKING:  # 只为类型标注；运行期不导入，避免与 styles / numbering 循环引用
    from backend.services.blind_check_docx.numbering import Numbering, NumberingLevel
    from backend.services.blind_check_docx.styles import FormatResolver, StyleTable

#: 段落所在的故事。main = 正文故事（含表格内段落，段序号从 1 起）；header / footer = 页眉页脚部件；
#: textbox = 文本框（不计入正文段序号）；footnote / endnote / comment = 脚注、尾注、批注文字。
Story = Literal["main", "header", "footer", "textbox", "footnote", "endnote", "comment"]

MAIN: Story = "main"

#: 段落文本里代替非文字内容的记号（对照 Word 的 Range.Text 记法）
TAB_CHAR = "\t"  # w:tab / w:ptab
LINE_BREAK_CHAR = "\n"  # w:br（换行）/ w:cr
PAGE_BREAK_CHAR = "\x0c"  # w:br w:type="page"（分页符）
COLUMN_BREAK_CHAR = "\x0e"  # w:br w:type="column"（分栏符）
INLINE_OBJECT_CHAR = "\x01"  # 行内图片 / 嵌入对象
NOTE_REFERENCE_CHAR = "\x02"  # 脚注 / 尾注引用标记
COMMENT_REFERENCE_CHAR = "\x05"  # 批注引用标记
NON_BREAKING_HYPHEN_CHAR = "\u2011"  # w:noBreakHyphen（不间断连字符，按显示的字符记）
SOFT_HYPHEN_CHAR = "\u00ad"  # w:softHyphen（可选连字符）
MARKER_CHARS = frozenset(
    c for c in (
        TAB_CHAR, LINE_BREAK_CHAR, PAGE_BREAK_CHAR, COLUMN_BREAK_CHAR, INLINE_OBJECT_CHAR,
        NOTE_REFERENCE_CHAR, COMMENT_REFERENCE_CHAR,
    )
)


# ---------------------------------------------------------------------------
# 字符格式的取值对象
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Fonts:
    """四套字体槽位，都已是**实际字体名**（主题字体已按 theme 部件解析；解析不出为 None）。

    哪个字符用哪个槽位由 Word 按字符的 Unicode 区段决定：ASCII 用 ascii、东亚文字用 eastAsia、
    复杂文字用 cs、其余（拉丁扩展、希腊、西里尔、一般标点等）用 hAnsi；见 for_char。
    """

    ascii: Optional[str] = None
    hAnsi: Optional[str] = None
    eastAsia: Optional[str] = None
    cs: Optional[str] = None
    hint: Optional[str] = None  # w:hint：eastAsia / default——两可的符号按它选东亚还是西文字体

    def for_char(self, ch: str) -> Optional[str]:
        """某个字符最终显示用的字体名（Word 的区段表的近似实现，空串返回 None）。

        两可字符（一般标点、Latin-1 里的符号等）在 ``hint="eastAsia"`` 时用东亚字体，否则用西文字体。
        """
        if not ch:
            return None
        cp = ord(ch[0])
        if cp < 0x20 or cp == 0x7F:  # 制表符、换行等控制字符按 Word 记法属于 ascii 字体
            return self.ascii
        if _in_ranges(cp, _EAST_ASIAN_RANGES):
            return self.eastAsia
        if _in_ranges(cp, _COMPLEX_SCRIPT_RANGES):
            return self.cs
        if _in_ranges(cp, _AMBIGUOUS_RANGES) and self.hint == "eastAsia":
            return self.eastAsia
        if cp < 0x80:
            return self.ascii
        return self.hAnsi


# 东亚文字区段（中日韩统一表意文字、注音、假名、谚文、兼容区、全半角形…）
_EAST_ASIAN_RANGES = (
    (0x1100, 0x11FF), (0x2E80, 0x303F), (0x3040, 0x309F), (0x30A0, 0x30FF), (0x3100, 0x312F),
    (0x3130, 0x318F), (0x3190, 0x319F), (0x31A0, 0x31BF), (0x31C0, 0x31EF), (0x31F0, 0x31FF),
    (0x3200, 0x32FF), (0x3300, 0x33FF), (0x3400, 0x4DBF), (0x4E00, 0x9FFF), (0xAC00, 0xD7AF),
    (0xF900, 0xFAFF), (0xFE10, 0xFE1F), (0xFE30, 0xFE4F), (0xFF00, 0xFFEF),
    (0x20000, 0x2A6DF), (0x2A700, 0x2B73F), (0x2B740, 0x2B81F), (0x2B820, 0x2CEAF),
    (0x2CEB0, 0x2EBEF), (0x2F800, 0x2FA1F), (0x30000, 0x3134F),
)
# 复杂文字区段（阿拉伯、希伯来、叙利亚、泰米尔等泰系文字、藏文、缅甸文、高棉文、蒙古文…）
_COMPLEX_SCRIPT_RANGES = (
    (0x0590, 0x05FF), (0x0600, 0x06FF), (0x0700, 0x074F), (0x0750, 0x077F), (0x0780, 0x07BF),
    (0x07C0, 0x07FF), (0x0800, 0x083F), (0x0840, 0x085F), (0x08A0, 0x08FF), (0x0E00, 0x0E7F),
    (0x0E80, 0x0EFF), (0x0F00, 0x0FFF), (0x1000, 0x109F), (0x1700, 0x171F), (0x1780, 0x17FF),
    (0x1800, 0x18AF), (0xFB1D, 0xFB4F), (0xFB50, 0xFDFF), (0xFE70, 0xFEFF), (0x1E900, 0x1E95F),
)
# 两可区段：拉丁补充里的符号（¡¿«»°±µ¶· 等，含 × ÷）与一般标点（破折号、省略号、引号、项目符号…）
_AMBIGUOUS_RANGES = ((0x00A1, 0x00BF), (0x00D7, 0x00D7), (0x00F7, 0x00F7), (0x2010, 0x2027), (0x2030, 0x205E))


def _in_ranges(cp: int, ranges: tuple[tuple[int, int], ...]) -> bool:
    for start, end in ranges:
        if cp < start:
            return False
        if cp <= end:
            return True
    return False


@dataclass(frozen=True)
class Color:
    """颜色。

    ``rgb`` 是大写 ``RRGGBB``；``auto`` 为真表示「自动」（黑字白底，rgb 为 None）。主题色能算出
    RGB 时只留 ``rgb``；算不出时 ``rgb`` 为 None 并用 ``theme_color``（及 shade / tint）记下主题色引用。
    """

    rgb: Optional[str] = None
    auto: bool = False
    theme_color: Optional[str] = None
    theme_shade: Optional[str] = None
    theme_tint: Optional[str] = None


@dataclass(frozen=True)
class Shading:
    """底纹（字符 / 段落 / 单元格 / 表格通用）。``val`` 是图案（clear 纯色填充、nil 无、pct5 点纹…）。

    ``color`` 是图案线条色、``fill`` 是填充底色（auto 记为 None）。``theme_*`` 是文件里写的主题色引用，
    只在算不出具体颜色时保留（能算出时已折进 ``fill`` / ``color``）。
    """

    val: Optional[str] = None
    color: Optional[str] = None
    fill: Optional[str] = None
    theme_fill: Optional[str] = None
    theme_fill_shade: Optional[str] = None
    theme_fill_tint: Optional[str] = None

    @property
    def is_visible(self) -> bool:
        """是否设了看得见的底色（``val="nil"`` 或填充为 auto / 未写都算没有）。"""
        return self.val not in (None, "nil") and self.fill is not None


@dataclass(frozen=True)
class Border:
    """一条边框线。``size`` 单位是八分之一磅；``space`` 单位磅。

    ``theme_color`` 是文件里写的主题色引用，只在算不出具体颜色时保留（能算出时已折进 ``color``）。
    """

    val: Optional[str] = None  # single / double / dotted / dashed / wave / nil / none …
    size: Optional[int] = None
    color: Optional[str] = None
    theme_color: Optional[str] = None
    space: Optional[int] = None
    shadow: Optional[bool] = None

    @property
    def is_visible(self) -> bool:
        """是否画线（nil / none 是「明确没有边框」）。"""
        return self.val not in (None, "nil", "none")

    @property
    def width_pt(self) -> Optional[float]:
        return eighth_points_to_pt(self.size)


@dataclass(frozen=True)
class RunBorders:
    """字符边框（w:bdr）。"""

    top: Optional[Border] = None
    left: Optional[Border] = None
    bottom: Optional[Border] = None
    right: Optional[Border] = None

    @property
    def has_visible(self) -> bool:
        return any(side is not None and side.is_visible for side in (self.top, self.left, self.bottom, self.right))


@dataclass(frozen=True)
class ParaBorders:
    """段落边框（w:pBdr）：between / bar 用于相邻段落之间。"""

    top: Optional[Border] = None
    left: Optional[Border] = None
    bottom: Optional[Border] = None
    right: Optional[Border] = None
    between: Optional[Border] = None
    bar: Optional[Border] = None

    @property
    def has_visible(self) -> bool:
        return any(side is not None and side.is_visible for side in (self.top, self.left, self.bottom, self.right, self.between, self.bar))


@dataclass(frozen=True)
class TableBorders:
    """表格边框（w:tblBorders）：insideH / insideV 是内框线。"""

    top: Optional[Border] = None
    left: Optional[Border] = None
    bottom: Optional[Border] = None
    right: Optional[Border] = None
    inside_h: Optional[Border] = None
    inside_v: Optional[Border] = None

    @property
    def has_visible(self) -> bool:
        return any(
            side is not None and side.is_visible
            for side in (self.top, self.left, self.bottom, self.right, self.inside_h, self.inside_v)
        )


@dataclass(frozen=True)
class CellBorders:
    """单元格边框（w:tcBorders）；tl2br / tr2bl 是斜线。"""

    top: Optional[Border] = None
    left: Optional[Border] = None
    bottom: Optional[Border] = None
    right: Optional[Border] = None
    inside_h: Optional[Border] = None
    inside_v: Optional[Border] = None
    tl2br: Optional[Border] = None
    tr2bl: Optional[Border] = None

    @property
    def has_visible(self) -> bool:
        return any(
            side is not None and side.is_visible
            for side in (self.top, self.left, self.bottom, self.right, self.inside_h, self.inside_v, self.tl2br, self.tr2bl)
        )


@dataclass(frozen=True)
class TabStop:
    """制表位。``pos`` 单位 twip。"""

    kind: str  # left / right / center / decimal / bar / num
    pos: int
    leader: Optional[str] = None  # none / dot / hyphen / underscore / heavy / middleDot


@dataclass(frozen=True)
class Frame:
    """文本框架（w:framePr，旧式的「框」段落）。长度单位 twip。"""

    width: Optional[int] = None
    height: Optional[int] = None
    drop_cap: Optional[str] = None
    lines: Optional[int] = None
    wrap: Optional[str] = None
    h_anchor: Optional[str] = None
    v_anchor: Optional[str] = None
    x: Optional[int] = None
    y: Optional[int] = None
    x_align: Optional[str] = None
    y_align: Optional[str] = None
    h_space: Optional[int] = None
    v_space: Optional[int] = None
    h_rule: Optional[str] = None


# ---------------------------------------------------------------------------
# 有效格式
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RunProps:
    """一个 run（或一个文字片段）最终显示的字符格式——各层样式合并后的结果。

    开关类属性（bold / italic / strike …）三态：``None`` = 哪一层都没写（显示上即「否」）；
    ``True`` / ``False`` = 合并后的结果。没写的数值属性保持 ``None``。
    """

    fonts: Fonts = Fonts()
    size: Optional[int] = None  # 字号，半磅（24 = 12 磅）
    size_cs: Optional[int] = None  # 复杂文字字号，半磅
    bold: Optional[bool] = None
    bold_cs: Optional[bool] = None
    italic: Optional[bool] = None
    italic_cs: Optional[bool] = None
    caps: Optional[bool] = None
    small_caps: Optional[bool] = None
    strike: Optional[bool] = None  # 删除线
    double_strike: Optional[bool] = None  # 双删除线
    outline: Optional[bool] = None
    shadow: Optional[bool] = None
    emboss: Optional[bool] = None
    imprint: Optional[bool] = None
    hidden: Optional[bool] = None  # 隐藏文字（w:vanish）
    web_hidden: Optional[bool] = None
    underline: Optional[str] = None  # single / double / words / wave … / none；None = 未设置
    underline_color: Optional[Color] = None
    color: Optional[Color] = None
    #: 文字填充色（w14:textFill，Word 2010 / WPS 的「文本填充」）。填充会盖过 ``w:color``：有填充时 ``color`` 就是填充色
    text_fill: Optional[Color] = None
    highlight: Optional[str] = None  # yellow / green / … / none（荧光笔）
    emphasis: Optional[str] = None  # 着重号（w:em）：dot / comma / circle / underDot
    shading: Optional[Shading] = None  # 字符底纹
    borders: Optional[RunBorders] = None  # 字符边框
    char_spacing: Optional[int] = None  # 字符间距 w:spacing，twip（可负）
    char_scale: Optional[int] = None  # 字符缩放 w:w，百分比（100 = 标准）
    vert_align: Optional[str] = None  # superscript / subscript / baseline
    position: Optional[int] = None  # 文字升降，半磅（正值上移）
    kern: Optional[int] = None  # 字距调整的起始字号，半磅
    rtl: Optional[bool] = None
    complex_script: Optional[bool] = None

    @property
    def size_pt(self) -> Optional[float]:
        """字号（磅）。"""
        return half_points_to_pt(self.size)

    @property
    def char_spacing_pt(self) -> Optional[float]:
        """字符间距（磅）。"""
        return twips_to_pt(self.char_spacing)

    def font_for(self, ch: str) -> Optional[str]:
        """某个字符最终显示用的字体名。"""
        return self.fonts.for_char(ch)


@dataclass(frozen=True)
class ParaProps:
    """一个段落最终显示的段落格式——文档默认值、表格样式、段落样式链、编号级别、直接格式合并后的结果。

    ``style_id`` 是实际用于解析的段落样式（没写 pStyle 时是默认段落样式）。
    """

    style_id: Optional[str] = None
    alignment: Optional[str] = None  # w:jc：left / center / right / both（两端对齐）/ distribute …
    outline_level: Optional[int] = None  # 大纲级别，0 起（0 = 大纲 1 级）
    space_before: Optional[int] = None  # 段前，twip
    space_after: Optional[int] = None  # 段后，twip
    space_before_lines: Optional[int] = None  # 段前，百分之一行
    space_after_lines: Optional[int] = None  # 段后，百分之一行
    space_before_auto: Optional[bool] = None
    space_after_auto: Optional[bool] = None
    line: Optional[int] = None  # 行距：line_rule=auto 时是 1/240 行，exact / atLeast 时是 twip
    line_rule: Optional[str] = None  # auto / exact / atLeast；未写按 auto 理解
    indent_left: Optional[int] = None  # 左缩进，twip
    indent_right: Optional[int] = None  # 右缩进，twip
    first_line_indent: Optional[int] = None  # 首行缩进，twip
    hanging_indent: Optional[int] = None  # 悬挂缩进，twip（与首行缩进互斥，同时有时以悬挂为准）
    # 左缩进，百分之一字符（有值时以它为准）。文件里写 0 = 这一层关闭字符单位、按缇值算（Word 的行为），解析成 None
    indent_left_chars: Optional[int] = None
    indent_right_chars: Optional[int] = None
    first_line_chars: Optional[int] = None
    hanging_chars: Optional[int] = None
    num_id: Optional[int] = None  # 编号定义号（含从样式继承的；0 与 None 都表示无编号）
    ilvl: Optional[int] = None  # 编号级别，0 起
    numbering_level: Optional["NumberingLevel"] = field(default=None, compare=False, repr=False)  # num_id / ilvl 对应的级别定义
    page_break_before: Optional[bool] = None
    keep_next: Optional[bool] = None
    keep_lines: Optional[bool] = None
    widow_control: Optional[bool] = None
    snap_to_grid: Optional[bool] = None
    contextual_spacing: Optional[bool] = None
    mirror_indents: Optional[bool] = None
    suppress_overlap: Optional[bool] = None
    suppress_auto_hyphens: Optional[bool] = None
    suppress_line_numbers: Optional[bool] = None
    kinsoku: Optional[bool] = None
    word_wrap: Optional[bool] = None
    overflow_punct: Optional[bool] = None
    top_line_punct: Optional[bool] = None
    auto_space_de: Optional[bool] = None
    auto_space_dn: Optional[bool] = None
    adjust_right_ind: Optional[bool] = None
    bidi: Optional[bool] = None
    shading: Optional[Shading] = None  # 段落底纹
    borders: Optional[ParaBorders] = None  # 段落边框
    tab_stops: tuple[TabStop, ...] = ()  # 制表位（按位置排序）
    text_direction: Optional[str] = None  # lrTb / tbRl / btLr …
    text_alignment: Optional[str] = None  # 行内文字垂直位置 w:textAlignment：auto / center / baseline / top / bottom
    textbox_tight_wrap: Optional[str] = None
    frame: Optional[Frame] = None  # w:framePr

    @property
    def tabs_count(self) -> int:
        return len(self.tab_stops)

    @property
    def line_multiple(self) -> Optional[float]:
        """行距倍数（仅 ``line_rule`` 为 auto / 未写时有意义）。"""
        return line_multiple(self.line) if (self.line_rule or "auto") == "auto" else None

    @property
    def line_pt(self) -> Optional[float]:
        """固定 / 最小行距的磅值（仅 exact / atLeast 时有意义）。"""
        return twips_to_pt(self.line) if self.line_rule in ("exact", "atLeast") else None


# ---------------------------------------------------------------------------
# 编号 / 域 / 超链接 / 修订 / 批注
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Field:
    """一个域（复杂域 w:fldChar…w:fldChar end 或 w:fldSimple）。

    ``instr`` 是去首尾空白的域代码（如 ``PAGE  \\* MERGEFORMAT``）；``char_start`` / ``char_end``
    是域**结果**文字在段落文本里的范围（半开区间）；没有结果的域两者相等。
    """

    instr: str = ""
    char_start: int = 0
    char_end: int = 0
    simple: bool = False

    @property
    def name(self) -> str:
        """域代码的名字（第一个词，大写）：PAGE / NUMPAGES / TOC / HYPERLINK / REF …"""
        parts = self.instr.split(None, 1)
        return parts[0].upper() if parts else ""


@dataclass(frozen=True)
class Hyperlink:
    """超链接（w:hyperlink 或 HYPERLINK 域）。外部链接的 ``target`` 是 URL，书签链接的 ``anchor`` 是书签名。"""

    target: Optional[str] = None
    anchor: Optional[str] = None
    display_text: str = ""
    paragraph_index: Optional[int] = None  # 正文段序号；不在正文时为 None
    story: Story = MAIN
    part: Optional[str] = None
    char_start: int = 0
    char_end: int = 0
    rel_id: Optional[str] = None
    via_field: bool = False  # 由 HYPERLINK 域实现


@dataclass(frozen=True)
class Revision:
    """一处修订痕迹。

    ``kind`` 取值：ins / del / moveFrom / moveTo（内容增删移动），rPrChange / pPrChange / tblPrChange /
    trPrChange / tcPrChange / tblGridChange / tblPrExChange / sectPrChange / numberingChange（属性变更），
    cellIns / cellDel / cellMerge（单元格增删合并）。``where`` 说明改的是什么：run（文字）、mark（段落标记）、
    block（整段 / 整表）、row、cell、table、section、paragraph（段落属性）、numbering。
    ``text`` 是被插入 / 删除的文字（属性变更为 None）；``char_start`` / ``char_end`` 是它在段落文本里的位置。
    """

    kind: str
    where: str
    story: Story = MAIN
    part: Optional[str] = None
    paragraph_index: Optional[int] = None
    char_start: Optional[int] = None
    char_end: Optional[int] = None
    text: Optional[str] = None
    author: Optional[str] = None
    date: Optional[str] = None
    revision_id: Optional[str] = None


@dataclass(frozen=True)
class DeletedText:
    """被修订删除（或移走）的文字——不进段落正文文本，但保留在这里。

    ``char_offset`` 是这段文字原本在段落文本中的位置（接受修订后会在这里插回去）。
    """

    text: str
    char_offset: int
    kind: str  # del / moveFrom
    author: Optional[str] = None
    date: Optional[str] = None


@dataclass(frozen=True)
class Revisions:
    """全文档修订痕迹的汇总。``counts`` 按 kind 计数，``paragraph_indexes`` 列出每种修订涉及的正文段序号。"""

    items: tuple[Revision, ...] = ()
    counts: Mapping[str, int] = field(default_factory=dict)
    paragraph_indexes: Mapping[str, tuple[int, ...]] = field(default_factory=dict)

    @property
    def total(self) -> int:
        return len(self.items)

    @property
    def has_any(self) -> bool:
        return bool(self.items)

    @property
    def authors(self) -> tuple[str, ...]:
        return tuple(sorted({item.author for item in self.items if item.author}))

    @property
    def affected_paragraphs(self) -> tuple[int, ...]:
        """出现任何修订的正文段序号（去重升序）。"""
        return tuple(sorted({item.paragraph_index for item in self.items if item.paragraph_index is not None}))


@dataclass(frozen=True)
class CommentAnchor:
    """批注在文档里的锚点：范围（起止字符偏移）或只是一个引用点。"""

    comment_id: int
    story: Story
    part: Optional[str]
    paragraph_index: Optional[int]  # 正文段序号；不在正文时为 None
    char_start: Optional[int] = None  # commentRangeStart 的位置；只有引用点时为 None
    char_end: Optional[int] = None  # commentRangeEnd 的位置（半开）
    reference_offset: Optional[int] = None  # commentReference 的位置


@dataclass(frozen=True)
class Comment:
    """一条批注。``text`` 是批注正文（各段以换行连接）。"""

    id: int
    author: Optional[str] = None
    initials: Optional[str] = None
    date: Optional[str] = None
    text: str = ""
    paragraphs: tuple["Paragraph", ...] = ()
    anchors: tuple[CommentAnchor, ...] = ()


@dataclass(frozen=True)
class Comments:
    """批注部件的解析结果；没有批注部件时 ``present`` 为 False。"""

    present: bool = False
    part: Optional[str] = None
    items: tuple[Comment, ...] = ()

    @property
    def count(self) -> int:
        return len(self.items)

    @property
    def paragraph_indexes(self) -> tuple[int, ...]:
        """有批注锚点的正文段序号（去重升序）。"""
        return tuple(sorted({a.paragraph_index for c in self.items for a in c.anchors if a.paragraph_index is not None}))


# ---------------------------------------------------------------------------
# 页面 / 表格 / 图形
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class DocGrid:
    """文档网格（w:docGrid）。``line_pitch`` 单位 twip；``char_space`` 是每行字符数的微调，单位 1/4096 个字符宽。"""

    type: Optional[str] = None  # default / lines / linesAndChars / snapToChars / none
    line_pitch: Optional[int] = None
    char_space: Optional[int] = None


@dataclass(frozen=True)
class HeaderFooterRef:
    """节引用的页眉 / 页脚部件。本节没写引用、沿用前一节时 ``inherited`` 为真。"""

    part: "StoryPart"
    inherited: bool = False
    inherited_from: Optional[int] = None  # 沿用自第几节（0 起）


@dataclass(frozen=True, eq=False)
class Section:
    """一节的页面设置。长度单位 twip；``*_cm`` 属性换算成厘米。

    第 k 节以带 ``w:sectPr`` 的段落结尾（``end_paragraph``），最后一节以正文末尾的 ``w:sectPr`` 为准
    （``end_paragraph`` 为正文最后一段）。节内正文段序号范围是 ``[start_paragraph, end_paragraph]``。
    """

    index: int
    start_paragraph: Optional[int] = None
    end_paragraph: Optional[int] = None
    page_width: Optional[int] = None
    page_height: Optional[int] = None
    orientation: str = "portrait"  # portrait / landscape（未写时按宽高推断）
    paper: Optional[str] = None  # A4 / A3 / A5 / Letter / Legal；认不出为 None
    margin_top: Optional[int] = None
    margin_right: Optional[int] = None
    margin_bottom: Optional[int] = None
    margin_left: Optional[int] = None
    margin_header: Optional[int] = None  # 页眉距页边
    margin_footer: Optional[int] = None  # 页脚距页边
    margin_gutter: Optional[int] = None  # 装订线
    title_pg: bool = False  # 首页不同
    even_and_odd_headers: bool = False  # 奇偶页不同（文档级设置，抄到这里方便取用）
    break_type: Optional[str] = None  # 本节结尾的分节符：nextPage / continuous / evenPage / oddPage
    page_number_format: Optional[str] = None  # w:pgNumType/@w:fmt：decimal / upperRoman / …
    page_number_start: Optional[int] = None  # w:pgNumType/@w:start
    doc_grid: Optional[DocGrid] = None
    columns: Optional[int] = None
    column_space: Optional[int] = None  # twip
    vertical_align: Optional[str] = None  # 页面垂直对齐 w:vAlign：top / center / both / bottom
    text_direction: Optional[str] = None
    bidi: Optional[bool] = None
    header_default: Optional[HeaderFooterRef] = None
    header_first: Optional[HeaderFooterRef] = None
    header_even: Optional[HeaderFooterRef] = None
    footer_default: Optional[HeaderFooterRef] = None
    footer_first: Optional[HeaderFooterRef] = None
    footer_even: Optional[HeaderFooterRef] = None

    @property
    def margin_top_cm(self) -> Optional[float]:
        return twips_to_cm(self.margin_top)

    @property
    def margin_bottom_cm(self) -> Optional[float]:
        return twips_to_cm(self.margin_bottom)

    @property
    def margin_left_cm(self) -> Optional[float]:
        return twips_to_cm(self.margin_left)

    @property
    def margin_right_cm(self) -> Optional[float]:
        return twips_to_cm(self.margin_right)

    @property
    def margin_header_cm(self) -> Optional[float]:
        return twips_to_cm(self.margin_header)

    @property
    def margin_footer_cm(self) -> Optional[float]:
        return twips_to_cm(self.margin_footer)

    @property
    def margin_gutter_cm(self) -> Optional[float]:
        return twips_to_cm(self.margin_gutter)

    def headers(self) -> dict[str, Optional[HeaderFooterRef]]:
        """default / first / even 三种页眉引用。"""
        return {"default": self.header_default, "first": self.header_first, "even": self.header_even}

    def footers(self) -> dict[str, Optional[HeaderFooterRef]]:
        """default / first / even 三种页脚引用。"""
        return {"default": self.footer_default, "first": self.footer_first, "even": self.footer_even}


@dataclass(frozen=True)
class TableLook:
    """表格的「样式选项」（w:tblLook）：哪些条件格式启用。``no_*_band`` 为真表示不显示相应的隔行 / 隔列底纹。"""

    first_row: bool = False
    last_row: bool = False
    first_col: bool = False
    last_col: bool = False
    no_h_band: bool = False
    no_v_band: bool = False


@dataclass(frozen=True)
class TableFloating:
    """浮动表定位（w:tblpPr）。偏移量单位 twip。"""

    horizontal_anchor: Optional[str] = None  # margin / page / column
    vertical_anchor: Optional[str] = None  # margin / page / paragraph
    left: Optional[int] = None
    top: Optional[int] = None
    right: Optional[int] = None
    bottom: Optional[int] = None
    x_spec: Optional[str] = None
    y_spec: Optional[str] = None
    overlap: Optional[str] = None  # never / overlap


@dataclass(frozen=True)
class TableWidth:
    """表格宽度：``unit`` 为 dxa（twip）/ pct（1/50 %）/ auto / nil。"""

    value: Optional[int] = None
    unit: Optional[str] = None


@dataclass(frozen=True)
class ShapeLine:
    """图形轮廓（a:ln 或 VML 的 stroke）。宽度单位 EMU。"""

    width_emu: Optional[int] = None
    color: Optional[str] = None
    theme_color: Optional[str] = None
    none: bool = False  # 无轮廓（a:noFill / stroked="f"）
    dash: Optional[str] = None
    start_arrow: Optional[str] = None
    end_arrow: Optional[str] = None

    @property
    def width_pt(self) -> Optional[float]:
        return emu_to_pt(self.width_emu)


@dataclass(frozen=True)
class ShapeFill:
    """图形填充（直接写在图形上的颜色；引用主题样式 fillRef 的记 unknown）。"""

    color: Optional[str] = None
    theme_color: Optional[str] = None
    none: bool = False
    kind: Optional[str] = None  # solid / grad / pattern / blip / group / unknown


@dataclass(frozen=True)
class AnchorPosition:
    """浮动对象的定位（wp:anchor）。偏移量单位 EMU。"""

    horizontal_relative: Optional[str] = None  # column / page / margin / char / insideMargin / outsideMargin / leftMargin / rightMargin
    vertical_relative: Optional[str] = None  # paragraph / page / margin / line / topMargin / bottomMargin / insideMargin / outsideMargin
    horizontal_offset: Optional[int] = None
    vertical_offset: Optional[int] = None
    horizontal_align: Optional[str] = None  # left / center / right / outside / inside
    vertical_align: Optional[str] = None  # top / center / bottom / inside / outside
    behind_doc: Optional[bool] = None
    allow_overlap: Optional[bool] = None
    layout_in_cell: Optional[bool] = None
    relative_height: Optional[int] = None
    dist_top: Optional[int] = None
    dist_bottom: Optional[int] = None
    dist_left: Optional[int] = None
    dist_right: Optional[int] = None


@dataclass(frozen=True)
class DrawingObject:
    """一个图形对象：图片、形状、文本框、组合、图表、OLE 对象等。

    ``kind`` 取值：inline_picture / anchored_picture / shape / text_box / word_art / group / chart /
    ole_object / diagram / picture_placeholder / other。尺寸单位 EMU；``line`` 是形状轮廓、``fill`` 是填充。
    ``paragraph_index`` 是锚点段的正文段序号（锚在页眉等非正文故事里时为 None，用 ``story`` + ``part`` 定位）。
    """

    kind: str
    inline: bool = False
    story: Story = MAIN
    part: Optional[str] = None
    paragraph_index: Optional[int] = None
    name: Optional[str] = None
    descr: Optional[str] = None  # 替代文字（wp:docPr/@descr 或 VML 的 alt / title）
    width_emu: Optional[int] = None
    height_emu: Optional[int] = None
    rotation_deg: Optional[float] = None
    wrap_type: Optional[str] = None  # inline / square / tight / through / topAndBottom / behind / inFront
    behind_text: Optional[bool] = None
    char_start: Optional[int] = None  # 行内对象在段落文本里的占位字符位置；浮动对象为 None
    char_end: Optional[int] = None
    textbox_id: Optional[int] = None  # kind 为 text_box 时对应的 TextBox 序号
    textbox_text: Optional[str] = None  # 文本框 / 艺术字里的文字（判断是否水印用）
    line: Optional[ShapeLine] = None
    fill: Optional[ShapeFill] = None
    geometry: Optional[str] = None  # 预设几何（a:prstGeom/@prst）或 VML 形状类型
    image_part: Optional[str] = None  # 图片所在的媒体部件名
    image_rel_id: Optional[str] = None
    crop: Optional[tuple[int, int, int, int]] = None  # 裁切（左、上、右、下，千分比）
    prog_id: Optional[str] = None  # OLE 对象的 ProgID
    anchor: Optional[AnchorPosition] = None
    group_members: tuple[int, ...] = ()  # 组合内成员在 DocxDocument.objects 里的下标
    parent_group: Optional[int] = None
    watermark_like: bool = False  # 页眉里像水印的形状（名称含 Watermark、旋转的页面级文字等）
    # 装载期中转：w:txbxContent 元素（由 loader 取走建 TextBox），装载完成后不再使用
    txbx_content: Any = field(default=None, repr=False, compare=False)
    element: Any = field(default=None, repr=False, compare=False)  # 源 w:drawing / w:pict / w:object / VML 元素


@dataclass
class TableCell:
    """表格单元格。``paragraphs`` 是**直接**放在格内的段落（不含嵌套表格里的段落——它们算在里层表格的
    单元格上，见 ``nested_tables``）；``grid_col_start`` 是它在网格里占的起始列（0 起）、
    ``grid_span`` 是横跨的列数；``v_merge`` 为 restart（纵向合并的起始格）/ continue（被并入的下方的格）。

    ``shading`` / ``borders`` / ``v_align`` 是**合并表格样式之后**的有效值（表格样式 → 条件格式 → 直接格式）；
    一层都没写时为 None。
    装载期间填充，装载完成后不再变化。
    """

    index: int
    row_index: int
    grid_col_start: int = 0
    grid_span: int = 1
    v_merge: Optional[str] = None
    h_merge: Optional[str] = None
    width: Optional[TableWidth] = None
    shading: Optional[Shading] = None
    borders: Optional[CellBorders] = None
    v_align: Optional[str] = None  # top / center / bottom / both
    text_direction: Optional[str] = None
    no_wrap: Optional[bool] = None
    hide_mark: Optional[bool] = None
    conditionals: tuple[str, ...] = ()  # 本格命中的表格样式条件格式（firstRow / band1Horz …），已套用格上 w:cnfStyle 的逐项覆盖
    cnf_flags: Optional[Mapping[str, bool]] = None  # w:tcPr/w:cnfStyle：本格对条件格式的逐项覆盖
    paragraphs: tuple["Paragraph", ...] = ()
    nested_tables: tuple["Table", ...] = ()
    merge_origin: Optional["TableCell"] = None  # v_merge=continue 时指向合并起始格
    revisions: tuple[Revision, ...] = ()
    table: Optional["Table"] = None

    @property
    def text(self) -> str:
        return "\n".join(p.text for p in self.paragraphs)


@dataclass
class TableRow:
    """表格行。``height`` 单位 twip。装载期间填充。"""

    index: int
    cells: tuple[TableCell, ...] = ()
    height: Optional[int] = None
    height_rule: Optional[str] = None  # auto / atLeast / exact
    cant_split: Optional[bool] = None
    is_header: Optional[bool] = None  # w:tblHeader：跨页重复的标题行
    hidden: Optional[bool] = None
    revisions: tuple[Revision, ...] = ()
    table: Optional["Table"] = None


@dataclass
class Table:
    """表格。``index`` 是全文档表格序号（正文故事优先、按文档顺序，其次是页眉页脚等故事），
    ``first_paragraph`` 是表内第一段的正文段序号。``borders`` / ``shading`` 是合并表格样式后的有效值。

    装载期间填充，装载完成后不再变化。
    """

    index: int
    story: Story = MAIN
    part: Optional[str] = None
    first_paragraph: Optional[int] = None
    last_paragraph: Optional[int] = None
    rows: tuple[TableRow, ...] = ()
    grid_widths: tuple[int, ...] = ()  # w:gridCol，twip
    style_id: Optional[str] = None
    width: Optional[TableWidth] = None
    alignment: Optional[str] = None  # w:jc：left / center / right
    layout: Optional[str] = None  # fixed / autofit
    borders: Optional[TableBorders] = None
    shading: Optional[Shading] = None
    floating: Optional[TableFloating] = None  # 有值即浮动表（文字环绕）
    indent: Optional[int] = None  # w:tblInd，twip
    look: Optional[TableLook] = None
    bidi_visual: Optional[bool] = None
    parent_table_index: Optional[int] = None  # 嵌套表：所在格属于的表序号
    revisions: tuple[Revision, ...] = ()

    @property
    def is_floating(self) -> bool:
        return self.floating is not None

    @property
    def column_count(self) -> int:
        """网格列数（按各行 gridSpan 展开后的列数）。"""
        if self.grid_widths:
            return len(self.grid_widths)
        return max((cell.grid_col_start + cell.grid_span for row in self.rows for cell in row.cells), default=0)

    def cell_at(self, row: int, col: int) -> Optional[TableCell]:
        """按网格坐标取单元格（行号、列号都从 0 起；横跨多列的格在它占的每一列都能取到）。"""
        if 0 <= row < len(self.rows):
            for cell in self.rows[row].cells:
                if cell.grid_col_start <= col < cell.grid_col_start + cell.grid_span:
                    return cell
        return None

    @property
    def text(self) -> str:
        return "\n".join(cell.text for row in self.rows for cell in row.cells)


@dataclass
class TextBox:
    """文本框。``anchor_paragraph`` 是锚点段的正文段序号（锚在页眉等非正文故事里时为 None）。
    框内段落 ``story`` 为 textbox，不计入正文段序号。装载期间填充。
    """

    id: int
    story: Story = MAIN  # 锚点所在的故事
    part: Optional[str] = None
    anchor_paragraph: Optional[int] = None
    parent_textbox: Optional[int] = None  # 框中框：外层文本框序号
    paragraphs: tuple["Paragraph", ...] = ()

    @property
    def text(self) -> str:
        return "\n".join(p.text for p in self.paragraphs)


@dataclass
class StoryPart:
    """页眉 / 页脚 / 脚注 / 尾注部件（一个「故事」）。``text`` 是各段文本以换行连接。
    装载期间填充，装载完成后不再变化。
    """

    part: str
    story: Story
    paragraphs: tuple["Paragraph", ...] = ()
    object_count: int = 0
    table_count: int = 0

    @property
    def text(self) -> str:
        return "\n".join(p.text for p in self.paragraphs)

    @property
    def has_visible_text(self) -> bool:
        """有没有看得见的文字（忽略空白；域代码不算，域结果算）。"""
        return any(_visible_chars(p.text) for p in self.paragraphs)

    @property
    def fields(self) -> tuple[Field, ...]:
        return tuple(f for p in self.paragraphs for f in p.fields)

    @property
    def field_instructions(self) -> tuple[str, ...]:
        return tuple(f.instr for f in self.fields)

    def has_field(self, name: str) -> bool:
        """是否含有某个名字的域（如 PAGE、NUMPAGES），不区分大小写。"""
        wanted = name.upper()
        return any(f.name == wanted for f in self.fields)


def _visible_chars(text: str) -> bool:
    return any(not ch.isspace() for ch in text)


# ---------------------------------------------------------------------------
# 段落 / 文本片段
# ---------------------------------------------------------------------------


@dataclass(frozen=True, eq=False, repr=False)
class TextRun:
    """段落里的一个 ``w:r``：文字 + 它在段落文本里的范围 + 最终显示的字符格式。

    ``char_start`` / ``char_end`` 是半开区间 ``[char_start, char_end)``，按 Python 字符串下标
    （码点）计——CJK、零宽字符各算 1 个；BMP 外的字符（如部分 emoji）也按 1 个算。
    只含域代码、分页缓存标记或浮动图形的 run 文字为空、两端相等。

    ``prop_sources`` 给出每个有效属性来自哪一层（docDefaults / table-style:… / para-style:… /
    char-style:… / direct），要查没建进 RunProps 的属性用 ``Paragraph.run_layers`` 取原始层。
    """

    text: str
    char_start: int
    char_end: int
    props: RunProps
    char_style_id: Optional[str] = None
    char_style_name: Optional[str] = None
    prop_sources: Mapping[str, str] = field(default_factory=dict)
    revision: Optional[str] = None  # ins / moveTo：这段文字是修订插入的
    hyperlink_index: Optional[int] = None  # DocxDocument.hyperlinks 的下标
    element: Any = field(default=None, repr=False, compare=False)  # 源 w:r 元素（批注锚定用）

    def __repr__(self) -> str:  # 数据类默认 repr 会把 props 全打出来，太长
        return "TextRun([%d, %d) %r)" % (self.char_start, self.char_end, self.text[:30])


@dataclass(frozen=True, eq=False, repr=False)
class Paragraph:
    """一个段落（正文、表格单元格、文本框、页眉页脚、脚注、批注里都一样）。

    ``text`` 是段落文字：``w:t`` 的文字，加上若干记号——制表符 ``\\t``、换行 ``\\n``、分页符 ``\\x0c``、
    分栏符 ``\\x0e``、行内图片 / 嵌入对象 ``\\x01``、脚注尾注引用 ``\\x02``、批注引用 ``\\x05``；
    不间断连字符与可选连字符按显示的字符记（U+2011、U+00AD）。域代码不进文本、域结果进；
    被修订删除的文字不进文本（见 ``deleted_runs``）。段落标记不在内。

    ``index``：正文段序号（1 起，含表格内段落；其它故事为 None）。``index_in_story``：所在正文 /
    部件 / 文本框内的序号（1 起；正文里与 index 相同）。
    """

    story: Story
    index: Optional[int]
    index_in_story: int
    text: str
    runs: tuple[TextRun, ...]
    props: ParaProps
    style_id: Optional[str] = None
    style_name: Optional[str] = None
    style_chain: tuple[str, ...] = ()  # 段落样式链（根祖先 → 自己）的样式 id
    mark_props: Optional[RunProps] = None  # 段落标记的有效字符格式（空段的「段落格式」看这个）
    part: Optional[str] = None  # 页眉页脚等部件名；正文为 None
    section_index: Optional[int] = None  # 所属节（0 起）；仅正文
    ends_section: bool = False  # 本段带段落级 w:sectPr，是一个节的最后一段
    table_index: Optional[int] = None  # 表格内段落：所在表格序号
    row_index: Optional[int] = None
    cell: Optional[TableCell] = None
    textbox_id: Optional[int] = None  # 文本框内段落：所在文本框序号
    deleted_runs: tuple[DeletedText, ...] = ()
    revisions: tuple[Revision, ...] = ()
    mark_revision: Optional[str] = None  # 段落标记被修订：ins / del / moveFrom / moveTo
    block_revision: Optional[str] = None  # 整段被修订插入 / 删除 / 移动：ins / del / moveFrom / moveTo
    fields: tuple[Field, ...] = ()
    hyperlinks: tuple[Hyperlink, ...] = ()
    comment_ids: tuple[int, ...] = ()  # 本段里有批注范围或批注引用的批注 id
    object_indexes: tuple[int, ...] = ()  # 本段里的图形对象在 DocxDocument.objects 的下标
    contains_page_break: bool = False  # 段内有手动分页符（w:br w:type="page"）
    formats: Optional["FormatResolver"] = field(default=None, repr=False, compare=False)
    ppr: Any = field(default=None, repr=False, compare=False)  # 源 w:pPr 元素（查原始层用；没有则为 None）

    def __repr__(self) -> str:
        where = "#%d" % self.index if self.index is not None else "%s:%d" % (self.story, self.index_in_story)
        return "Paragraph(%s %r)" % (where, self.text[:40])

    @property
    def deleted_text(self) -> str:
        """被修订删除（或移走）的文字，按原位置拼接。"""
        return "".join(item.text for item in self.deleted_runs)

    @property
    def visible_text(self) -> str:
        """去掉记号字符后的文字（给用户看「原文摘录」用）。"""
        return "".join(ch for ch in self.text if ch not in MARKER_CHARS)

    @property
    def is_empty(self) -> bool:
        """文本为空（只有行内图片记号 ``\\x01`` 的段不算空——它有一张图）。"""
        return not self.text

    @property
    def in_table(self) -> bool:
        return self.table_index is not None

    def run_layers(self, run: TextRun) -> tuple[tuple[str, Any], ...]:
        """按由低到高列出这个 run 字符格式的原始层：``(来源, w:rPr 元素或 None)``。

        来源依次是 docDefaults、table-style:<样式>[<条件>]、para-style:<样式>（根祖先在前）、
        char-style:<样式>、direct。用来查 RunProps 没建进去的属性。
        """
        if self.formats is None:
            return ()
        return self.formats.run_layers(self, run)

    def para_layers(self) -> tuple[tuple[str, Any], ...]:
        """按由低到高列出段落格式的原始层：``(来源, w:pPr 元素或 None)``。"""
        if self.formats is None:
            return ()
        return self.formats.para_layers(self)


# ---------------------------------------------------------------------------
# 文档级
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class DocDefaults:
    """文档默认值（w:styles/w:docDefaults）。``run_props`` / ``para_props`` 是解析后的有效值，
    ``rpr`` / ``ppr`` 是原始元素。没有 docDefaults 时 ``present`` 为 False、各项为全空值。"""

    present: bool = False
    run_props: RunProps = RunProps()
    para_props: ParaProps = ParaProps()
    rpr: Any = field(default=None, repr=False, compare=False)
    ppr: Any = field(default=None, repr=False, compare=False)


@dataclass(frozen=True)
class DocumentProtection:
    """文档保护（w:documentProtection）。``edit`` 是限制类型（readOnly / comments / forms / trackedChanges）。"""

    edit: Optional[str] = None
    enforcement: bool = False
    cryptography_provider_type: Optional[str] = None
    hash: Optional[str] = None


@dataclass(frozen=True)
class ThemeFontLang:
    """主题字体用的语言（w:themeFontLang）。``eastAsia`` 决定东亚主题字体按哪个文种（Hans / Hant / Jpan…）取。"""

    value: Optional[str] = None
    east_asia: Optional[str] = None
    bidi: Optional[str] = None


@dataclass(frozen=True, eq=False, repr=False)
class Settings:
    """文档设置（w:settings）里与检查有关的几项，加上一份完整的顶层元素清单 ``raw``。

    ``compat`` 是 w:compat 下的兼容开关名（如 doNotExpandShiftReturn），只记录、不改变本模块行为。
    """

    track_revisions: Optional[bool] = None
    document_protection: Optional[DocumentProtection] = None
    even_and_odd_headers: Optional[bool] = None
    mirror_margins: Optional[bool] = None
    display_background_shape: Optional[bool] = None
    theme_font_lang: Optional[ThemeFontLang] = None
    default_tab_stop: Optional[int] = None  # twip
    character_spacing_control: Optional[str] = None
    do_not_track_moves: Optional[bool] = None
    do_not_track_formatting: Optional[bool] = None
    attached_template: Optional[str] = None  # 挂接的模板路径（常带本机路径或用户名）
    remove_personal_information: Optional[bool] = None
    default_table_style: Optional[str] = None  # 新建表格默认用的表格样式 id
    compat: tuple[str, ...] = ()
    compat_settings: tuple[tuple[str, str, str], ...] = ()  # (name, uri, value)
    raw: Mapping[str, tuple[Mapping[str, str], ...]] = field(default_factory=dict)  # 顶层元素名 → 每次出现的属性

    def flag(self, name: str) -> Optional[bool]:
        """按名字查任意开关类设置（元素存在且未写 val = True，val=false = False，不存在 = None）。"""
        occurrences = self.raw.get(name)
        if not occurrences:
            return None
        value = occurrences[0].get("val")
        if value is None:
            return True
        return value.strip().lower() not in ("false", "f", "0", "off")

    def __repr__(self) -> str:
        return "Settings(track_revisions=%r, even_and_odd_headers=%r, compat=%d)" % (
            self.track_revisions, self.even_and_odd_headers, len(self.compat))


@dataclass(frozen=True)
class CoreProperties:
    """核心属性（docProps/core.xml）。时间保持文件里的原样（W3CDTF 字符串）。"""

    creator: Optional[str] = None  # 作者
    last_modified_by: Optional[str] = None  # 最后修改者
    title: Optional[str] = None
    subject: Optional[str] = None
    keywords: Optional[str] = None
    description: Optional[str] = None  # 备注 / 摘要
    category: Optional[str] = None
    content_status: Optional[str] = None
    identifier: Optional[str] = None
    language: Optional[str] = None
    version: Optional[str] = None
    revision: Optional[str] = None
    created: Optional[str] = None
    modified: Optional[str] = None


@dataclass(frozen=True)
class AppProperties:
    """扩展属性（docProps/app.xml）。计数类字段保持字符串原样。"""

    application: Optional[str] = None  # 生成程序，如 "Microsoft Office Word"
    app_version: Optional[str] = None
    company: Optional[str] = None  # 单位
    template: Optional[str] = None
    pages: Optional[str] = None
    words: Optional[str] = None
    characters: Optional[str] = None
    characters_with_spaces: Optional[str] = None
    lines: Optional[str] = None
    paragraphs: Optional[str] = None
    total_time: Optional[str] = None  # 编辑总时长，分钟
    doc_security: Optional[str] = None
    presentation_format: Optional[str] = None
    manager: Optional[str] = None
    hyperlinks_changed: Optional[bool] = None
    other: Mapping[str, str] = field(default_factory=dict)  # 其余没建字段的子元素


@dataclass(frozen=True)
class CustomProperty:
    """自定义属性（docProps/custom.xml）。"""

    name: str
    value: Optional[str] = None  # 统一按字符串给；布尔为 "true"/"false"，时间是 W3CDTF 字符串
    value_type: Optional[str] = None  # string / int / bool / float / date / datetime / unknown
    fmt_id: Optional[str] = None
    pid: Optional[str] = None


@dataclass(frozen=True)
class Background:
    """文档背景（w:background）：页面底色或背景图。"""

    color: Optional[Color] = None
    theme_color: Optional[str] = None
    image_part: Optional[str] = None  # 背景图所在的媒体部件名
    display_background_shape: Optional[bool] = None  # 设置里是否「显示页面背景」

    @property
    def has_color(self) -> bool:
        return self.color is not None and (self.color.rgb is not None or self.color.theme_color is not None)


@dataclass(frozen=True)
class ThemeFonts:
    """主题字体方案里的一组（标题 majorFont / 正文 minorFont）。``scripts`` 是按文种（Hans / Jpan …）给的字体。"""

    latin: Optional[str] = None
    ea: Optional[str] = None
    cs: Optional[str] = None
    scripts: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class Theme:
    """主题部件（word/theme/theme1.xml）里的字体方案与配色方案。``colors`` 的键是 dk1 / lt1 / dk2 / lt2 /
    accent1…accent6 / hlink / folHlink，值是大写 ``RRGGBB``。"""

    part: str
    name: Optional[str] = None
    major: Optional[ThemeFonts] = None
    minor: Optional[ThemeFonts] = None
    colors: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class MediaPart:
    """嵌入的媒体文件（word/media/…）。``size`` 是字节数。"""

    part: str
    content_type: Optional[str] = None
    size: int = 0

    @property
    def is_image(self) -> bool:
        return bool(self.content_type and self.content_type.startswith("image/"))


@dataclass(frozen=True, eq=False, repr=False)
class DocxDocument:
    """一份 docx 读出来的文档模型（见 loader.load_docx）。

    ``paragraphs`` 是正文故事的段落，下标 = 段序号 − 1。``warnings`` 列出没能完整解析的东西
    （未知元素、缺失的样式、解析不出的主题字体…），**不空就说明模型有不完整之处**。
    """

    path: str
    paragraphs: tuple[Paragraph, ...]
    sections: tuple[Section, ...]
    tables: tuple[Table, ...]
    textboxes: tuple[TextBox, ...]
    story_parts: tuple[StoryPart, ...]
    numbering: Optional["Numbering"]
    comments: Comments
    revisions: Revisions
    hyperlinks: tuple[Hyperlink, ...]
    objects: tuple[DrawingObject, ...]
    media_parts: tuple[MediaPart, ...]
    core_properties: CoreProperties
    app_properties: AppProperties
    custom_properties: tuple[CustomProperty, ...]
    settings: Settings
    background: Optional[Background]
    doc_defaults: DocDefaults
    styles: Optional["StyleTable"]
    theme: Optional[Theme]
    formats: Optional["FormatResolver"]
    warnings: list[str] = field(default_factory=list)

    def __repr__(self) -> str:
        return "DocxDocument(%d 段, %d 节, %d 表, %d 文本框, %d 个图形, warnings=%d)" % (
            len(self.paragraphs), len(self.sections), len(self.tables), len(self.textboxes), len(self.objects),
            len(self.warnings))

    # -- 段落 ---------------------------------------------------------------------------

    def paragraph(self, index: int) -> Paragraph:
        """按正文段序号（1 起）取段落；越界抛 IndexError。"""
        if not 1 <= index <= len(self.paragraphs):
            raise IndexError("正文段序号超出范围：%r（共 %d 段）" % (index, len(self.paragraphs)))
        return self.paragraphs[index - 1]

    def iter_paragraphs(self, stories: Optional[tuple[Story, ...]] = None) -> tuple[Paragraph, ...]:
        """所有故事里的段落：正文、文本框、页眉页脚、脚注尾注、批注。可按故事过滤。"""
        picked: list[Paragraph] = []
        for paragraph in self.paragraphs:
            if stories is None or paragraph.story in stories:
                picked.append(paragraph)
        for box in self.textboxes:
            picked.extend(p for p in box.paragraphs if stories is None or p.story in stories)
        for part in self.story_parts:
            picked.extend(p for p in part.paragraphs if stories is None or p.story in stories)
        for comment in self.comments.items:
            picked.extend(p for p in comment.paragraphs if stories is None or p.story in stories)
        return tuple(picked)

    def section_of(self, paragraph_index: int) -> Optional[Section]:
        """某个正文段所在的节。"""
        for section in self.sections:
            if section.start_paragraph is None or section.end_paragraph is None:
                continue
            if section.start_paragraph <= paragraph_index <= section.end_paragraph:
                return section
        return None

    # -- 图形 ---------------------------------------------------------------------------

    @property
    def images(self) -> tuple[DrawingObject, ...]:
        """图片对象（行内 + 浮动；不含 OLE 预览图）。"""
        return tuple(obj for obj in self.objects if obj.kind in ("inline_picture", "anchored_picture"))

    @property
    def shapes(self) -> tuple[DrawingObject, ...]:
        """形状、艺术字、文本框、组合（不含图片）。"""
        return tuple(
            obj for obj in self.objects
            if obj.kind in ("shape", "text_box", "word_art", "group")
        )

    @property
    def watermark_like_objects(self) -> tuple[DrawingObject, ...]:
        return tuple(obj for obj in self.objects if obj.watermark_like)


__all__ = [
    "COLUMN_BREAK_CHAR",
    "COMMENT_REFERENCE_CHAR",
    "INLINE_OBJECT_CHAR",
    "LINE_BREAK_CHAR",
    "MAIN",
    "MARKER_CHARS",
    "NON_BREAKING_HYPHEN_CHAR",
    "NOTE_REFERENCE_CHAR",
    "PAGE_BREAK_CHAR",
    "SOFT_HYPHEN_CHAR",
    "Story",
    "TAB_CHAR",
    "AnchorPosition",
    "AppProperties",
    "Background",
    "Border",
    "CellBorders",
    "Color",
    "Comment",
    "CommentAnchor",
    "Comments",
    "CoreProperties",
    "CustomProperty",
    "DeletedText",
    "DocDefaults",
    "DocGrid",
    "DocxDocument",
    "DocumentProtection",
    "DrawingObject",
    "Field",
    "Fonts",
    "Frame",
    "HeaderFooterRef",
    "Hyperlink",
    "MediaPart",
    "ParaBorders",
    "ParaProps",
    "Paragraph",
    "Revision",
    "Revisions",
    "RunBorders",
    "RunProps",
    "Section",
    "Settings",
    "Shading",
    "ShapeFill",
    "ShapeLine",
    "StoryPart",
    "TabStop",
    "Table",
    "TableBorders",
    "TableCell",
    "TableFloating",
    "TableLook",
    "TableRow",
    "TableWidth",
    "TextBox",
    "TextRun",
    "Theme",
    "ThemeFontLang",
    "ThemeFonts",
]
