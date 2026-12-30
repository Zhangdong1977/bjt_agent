"""上传的暗标要求文档 → 检查项（doc/workspace/49-blind-check-web-scheme.md §4.2「上传要求文档」/ §4.8，任务 10）。

用户上传一份暗标要求文档，甚至整本招标文件（200 页以上）。流程：直接抽文字 → 按关键词窗口定位
暗标相关的章节 → 定位到的原文交给粘贴解析（任务 05 的 ``parse_requirement``：同一套提示词与
逐项核对；检查项不分等级，一律按废标项计）→ 各块结果按检测项合并。结果进入与粘贴解析同一张可编辑列表（``CheckItem`` +
``unparsed``），每项带原文出处：``source.kind = "upload"``，``source.where`` 是「第 N 段」或「第 N 页」。

与草稿上传链路的区别（2026-12-17 定）：文档**不落库、不建 documents 行、不进 Celery、不做 OCR**，
同步处理，文件只落系统临时目录、用完即删（落盘与删除在接口层）。解析不计费；模型调用照任务 05 的
``call_parse_model`` 走，每一块的用量各记一笔。

三步都是「代码定范围、模型只整理」：

* **抽文本**（:func:`extract_document`）：docx 按文档顺序取段落与表格（含嵌套表格）里的文字，
  文本框里的文字单独取；pdf 取 PyMuPDF 的文字层；txt 识别 utf-8 / gbk / utf-16。pdf 没有文字层的页
  占到六成以上按扫描件处理（:class:`SchemeDocumentError`），不做 OCR；txt 解出来大半不是文字的
  （繁体 Big5、日文这类认不出编码的）按乱码拒绝，不让它报成「未找到暗标要求」。
* **定位**（:func:`locate`）：带「暗标 / 盲评 / 匿名」这类词的行是锚点；从锚点向后生长，直到连续
  500 字或 15 行没有格式要求词（字体、字号、行距、页边距、页码……与后果词），前后各带几行上下文，
  列举条目往上找写明后果的引导句；相接或重叠的窗口并成一处，按相关度排序。全文没有锚点就是
  「未找到暗标要求」，不调模型。
* **分块解析再合并**（:func:`parse_chunks` / :func:`merge_chunk_results`）：值得解析的几处（至少带一个格式要求词、
  不止一行两行——目录条目不算）按 ``CHUNK_CHARS`` 分块（不把以冒号结尾的引导句和它的条目切开），超过
  ``MAX_CHUNKS`` 块时只解析相关度最高的几块并标 ``truncated``。各块结果按 ``(group_key, item_key)`` 去重：
  取值相同并成一条，取值不同留文档里先出现的、写进 ``notes``；``unparsed`` 按原句去重。

模块里的抽文本、定位、分块、合并都是纯计算（只读文件、不调模型），单测用假模型覆盖；
:func:`parse_requirement_document` 是组合入口。
"""

from __future__ import annotations

import asyncio
import codecs
import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Awaitable, Callable

from backend.schemas.blind_check_scheme import (
    MAX_ITEMS,
    MAX_NOTES,
    MAX_UNPARSED,
    MAX_WARNINGS,
    REQUIREMENT_TEXT_MAX_LENGTH,
    CheckItem,
    SchemeDocRegion,
    SchemeDocumentInfo,
    SchemeDocumentParseResponse,
    UnparsedSentence,
)
from backend.services import blind_check_scheme_parse as parse
from backend.services.blind_check_scheme_catalog import SchemeCatalog
from backend.services.blind_check_scheme_parse import SchemeParseResult

SUPPORTED_KINDS = ("docx", "pdf", "txt")

# 抽文本
# pdf：一页的非空白字符少于这个数，算没有文字层（扫描页 / 图片页 / 空白页）
SCANNED_EMPTY_PAGE_CHARS = 10
# 没有文字层的页占到这个比例：疑似扫描件（响应里标出来、说明里提示读不到这些页）
SCANNED_SUSPECT_RATIO = 0.2
# 占到这个比例：按扫描件处理，不解析
SCANNED_REJECT_RATIO = 0.6
# 整份文档的非空白字符少于这个数：等于没读到文字
MIN_TEXT_CHARS = 20
# txt：开头这么多字里抽样，看解出来的是不是文字
GARBLE_SAMPLE_CHARS = 200_000
# 抽样里「不像常用文字」的字符（替换符、生僻字、私用区字符、日文假名、韩文……）占到这个比例：认定是乱码。
# 正常的简体中文不到 1%，繁体中文约 26%（繁体字不在 GB2312 一级字库里）；Big5 / Shift-JIS 被错当成
# GBK 解出来在 80% 以上
GARBLE_SUSPECT_RATIO = 0.6

# 定位
# 锚点前面顺带带上的行数 = 最后一个命中之后留的行数（小标题、上一条要求的后半句、不带关键词的尾巴）
CONTEXT_LINES = 3
# 锚点在表格单元格 / pdf 的一页里时，最多往前带这么多行（到这一格的开头为止）
CONTAINER_BACK_LINES = 40
# 向后生长时，连续这么多行、或这么多非空白字符没有命中任何词就停
GAP_LINES = 15
GAP_CHARS = 500
# 一个窗口从锚点起最多长多少行、多少字
FORWARD_MAX_LINES = 150
FORWARD_MAX_CHARS = 8_000
# 列举条目的开头：「4.」「（一）」「B1.21」「第 3 条」；往上找引导句时隔在中间的行都得长这样
_LIST_ENTRY_RE = re.compile(
    r"^\s*(?:[（(][^（）()]{1,8}[)）]|\d{1,3}(?:\.\d+)*[.．、]?|[一二三四五六七八九十]{1,3}[、.．]"
    r"|[A-Z]{1,3}\d{0,3}(?:[.．]\d+)*(?=[^\w]|$)|第[一二三四五六七八九十\d]+[章节条款项])"
)
# 从锚点往上找引导句，最多隔着这么多行
_LEAD_IN_MAX_LINES = 40
# 引导句里写明的后果（否决 / 无效 / 废标 / 零分 / 扣分 / 细微偏差 / 建议……）。只用来认「这一句是带后果的列举引导句」，
# 好把「有下列情形之一的，其投标作否决投标处理：」下面的条目连同这一句一起交给模型；检查项不分等级，不从它定级
_CONSEQUENCE_RE = re.compile(
    r"否决(?:其|该)?投标|其投标(?:作|应|应予|应当|将)?(?:被)?否决|予以否决|否决投标处理"
    r"|(?:作|按|应|应当|予以|认定|视为|记为|判为|属)[^，。；、]{0,10}(?:无效标|无效投标|投标无效|废标|作废|零分|不予受理|自动剔除)"
    r"|无效标处理|按无效投标处理|投标无效|投标文件无效|投标作废|不予受理|自动剔除"
    r"|按零分(?:计算|处理)?|计零分|该项评审为零分|技术标(?:评审)?零分"
    r"|扣(?:\d+(?:\.\d+)?)?分|细微偏差|非实质性偏差|一般偏差|建议|鼓励|提倡|倡导|一般不超过"
)

# 分块
# 定位到的一处至少要有这么多格式要求词命中、这么多非空白字符才交给模型（目录里的条目、一句评审方式的说明不算）
REGION_MIN_WEAK_HITS = 1
REGION_MIN_CHARS = 40
# 一块交给模型的非空白字符数：粘贴解析超过 8,000 字输出容易被截断，留出余量
CHUNK_CHARS = 6_000
# 一次上传最多解析多少块；超出的只取相关度最高的块（有界：不丢项是目标，但不能没有上限）
MAX_CHUNKS = 8
# 同时在途的模型调用数（每一块一次调用；都过集群限流器）
MAX_CONCURRENT_CHUNKS = 4
# 全部分块解析的总时限：每块最长「等限流 30 秒 + 模型 120 秒」（任务 05 的两个超时），8 块分两批最坏 300 秒，
# 与前端 5 分钟的超时撞在一起。这里给整批一个更早的死线，到点取消剩下的调用、按超时报错（504）
PARSE_DEADLINE_SECONDS = 240.0

# 暗标词：出现即为锚点
_STRONG_RE = re.compile(
    r"暗标|盲评|盲审|匿名评|匿名审|匿名标|隐名评|隐藏投标人|隐去投标人|隐瞒投标人|无标识投标"
)
# 格式要求词与后果词：决定窗口往后长到哪里。格式要素沿用任务 05 查漏用的那张词表，另补几类
_HINT_RE = re.compile(
    parse._REQUIREMENT_HINT_RE.pattern
    + r"|排版|版式|分页|编排|章节|编制要求|格式要求|否决|废标|作废|无效|零分|扣分|不得分"
    r"|投标人的?名称|可识别投标人|徽标|涂改|\d+\s*页",
    re.IGNORECASE,
)

Generate = Callable[[list[dict[str, str]]], Awaitable[Any]]

NOT_FOUND_NOTE = "未找到暗标要求：全文没有出现「暗标 / 盲评 / 匿名评审」这类字样。请确认上传的是含暗标编制要求的文件，或把要求文字粘贴进来"


class SchemeDocumentError(Exception):
    """这份文档解析不了（扫描件 / 读不到文字 / 文件损坏 / 加密）。``str(exc)`` 是给用户看的文案。"""

    def __init__(self, message: str, *, kind: str):
        super().__init__(message)
        # scanned / no_text / unreadable / encrypted：接口层都映射成 422
        self.kind = kind


@dataclass
class Line:
    """抽出的一行文字与它在原文里的位置。

    ``unit``：docx / txt 是第几段，pdf 是第几页（都从 1 起）。``container``：所在「格子」的编号——
    docx 是表格单元格（前附表的一格常把整条要求放在一个格子里），pdf 是页；正文段落、txt 为 None。
    """

    unit: int
    text: str
    container: int | None = None


@dataclass
class ExtractedDocument:
    """抽出来的全文：非空行按文档顺序排列。"""

    kind: str
    # pdf：页数；docx / txt：非空段数
    unit_count: int
    lines: list[Line]
    # 非空白字符数
    chars: int
    # pdf：没有文字层的页数
    pages_without_text: int | None = None
    # docx：从文本框里读进来的段数
    text_box_paragraphs: int | None = None
    # 疑似扫描件（没有文字层的页占到 SCANNED_SUSPECT_RATIO）
    likely_scanned: bool = False

    @property
    def where_word(self) -> str:
        """出处叫「第 N 页」还是「第 N 段」。"""
        return "页" if self.kind == "pdf" else "段"

    def unit_label(self, unit: int) -> str:
        return f"第 {unit} {self.where_word}"

    def region_label(self, first_unit: int, last_unit: int) -> str:
        """「第 12 段」或「第 12～48 段」。"""
        if first_unit == last_unit:
            return self.unit_label(first_unit)
        return f"第 {first_unit}～{last_unit} {self.where_word}"


@dataclass
class Region:
    """定位到的一处暗标相关章节：主体是连续的 ``[start, end)`` 行，可能另带一行引导句（在 start 之前）。"""

    start: int
    end: int
    # 暗标词命中次数、格式要求词命中次数、相关度（暗标词记 3 分、格式要求词记 1 分）
    anchors: int = 0
    weak: int = 0
    score: int = 0
    # 列举引导句所在的行（写明后果、以冒号结尾，隔着一串列举条目在锚点上方）；没有为 None
    lead_in: int | None = None

    @property
    def line_indexes(self) -> list[int]:
        """这一处的全部行，升序。"""
        return ([self.lead_in] if self.lead_in is not None else []) + list(range(self.start, self.end))

    def label(self, document: ExtractedDocument) -> str:
        """主体的区间标签（不含另带的引导句）。"""
        return document.region_label(document.lines[self.start].unit, document.lines[self.end - 1].unit)


@dataclass
class Chunk:
    """交给模型的一块：某一处里连续的几行。"""

    region: int
    # 在全部块里按文档顺序的序号
    order: int
    line_indexes: list[int]
    text: str
    chars: int
    relevance: int

    @property
    def key(self) -> tuple[int, int]:
        """排序键：相关度高的在前，相关度相同时文档顺序靠前的在前。"""
        return (self.relevance, -self.order)

    def label(self, document: ExtractedDocument) -> str:
        return document.region_label(document.lines[self.line_indexes[0]].unit, document.lines[self.line_indexes[-1]].unit)


@dataclass
class ChunkResult:
    """一块的解析结果，连同「块内第几行 → 原文位置」的对照。"""

    chunk: Chunk
    result: SchemeParseResult
    # 块内第 k 个非空物理行（从 1 起）在原文里的位置标签
    line_labels: list[str]


# ---------------------------------------------------------------------------
# 抽文本
# ---------------------------------------------------------------------------

SCANNED_MESSAGE = "扫描件暂不支持，请把要求文字粘贴进来"
NO_TEXT_MESSAGE = "没有从文档里读到文字（可能是扫描件或图片），请把要求文字粘贴进来"
UNREADABLE_MESSAGE = "文件无法读取（不是有效的 docx / PDF），请重新导出后上传"
GARBLE_MESSAGE = "文件不是 UTF-8 或 GBK 编码的纯文本，读出来是乱码（或文件已损坏）：请用记事本打开后另存为 UTF-8 再上传"

_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
_MC = "{http://schemas.openxmlformats.org/markup-compatibility/2006}"
_PARAGRAPH = _W + "p"
_TEXT = _W + "t"
_TAB = _W + "tab"
_BREAK = _W + "br"
_CARRIAGE = _W + "cr"
_TEXT_BOX = _W + "txbxContent"
_FALLBACK = _MC + "Fallback"
# 旧版 Office 文档与 zip 包的首部：.txt 扩展名下遇到就是改过扩展名的二进制文件
_OLE_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
_ZIP_MAGIC = b"PK\x03\x04"


def _text_chars(text: str) -> int:
    return sum(1 for char in text if not char.isspace())


def _inside(node, stop, tag) -> bool:
    """``node`` 的祖先里（到 ``stop`` 为止、不含它）有没有 ``tag`` 元素。"""
    parent = node.getparent()
    while parent is not None and parent is not stop:
        if parent.tag == tag:
            return True
        parent = parent.getparent()
    return False


def _paragraph_text(paragraph, *, skip_text_box: bool) -> str:
    """一个 ``w:p`` 的文字：``w:t`` 逐个接起来，制表符与换行保留。

    文本框里的内容不在这里取（单独处理）；``skip_text_box`` 为假时文档里没有文本框，省去逐字上溯。
    """
    pieces: list[str] = []
    for node in paragraph.iter():
        if node.tag == _TEXT:
            if skip_text_box and _inside(node, paragraph, _TEXT_BOX):
                continue
            pieces.append(node.text or "")
        elif node.tag == _TAB:
            pieces.append("\t")
        elif node.tag in (_BREAK, _CARRIAGE):
            pieces.append("\n")
    return "".join(pieces).strip()


def _build(kind: str, unit_count: int, lines: list[Line], **extra: Any) -> ExtractedDocument:
    return ExtractedDocument(kind=kind, unit_count=unit_count, lines=lines, chars=sum(_text_chars(line.text) for line in lines), **extra)


def extract_docx(path: Path) -> ExtractedDocument:
    """docx → 按文档顺序的非空段落：正文、表格（含嵌套表格）、内容控件里的都算，合并单元格只取一次。

    文本框（``w:txbxContent``）里的段落紧跟在它所在的段落后面取出来；``mc:Fallback`` 里的那份
    与 ``mc:Choice`` 重复，不取。段号 = 非空段落从 1起的序号。
    """
    import docx

    try:
        document = docx.Document(str(path))
    except Exception as exc:  # noqa: BLE001 — python-docx 对坏文件的异常种类很多
        raise SchemeDocumentError(UNREADABLE_MESSAGE, kind="unreadable") from exc
    body = document.element.body
    skip_text_box = body.find(".//" + _TEXT_BOX) is not None
    texts: list[tuple[str, int | None]] = []
    text_box_paragraphs = 0
    taken: set = set()
    cell_ids: dict[Any, int] = {}

    def container_of(paragraph) -> int | None:
        cells = paragraph.xpath("ancestor::w:tc[1]")
        if not cells:
            return None
        return cell_ids.setdefault(cells[0], len(cell_ids))

    for node in body.iter():
        if node.tag == _TEXT_BOX:
            if _inside(node, body, _FALLBACK):
                continue
            for inner in node.iter(_PARAGRAPH):
                text = _paragraph_text(inner, skip_text_box=True)
                if text:
                    texts.append((text, None))
                    text_box_paragraphs += 1
                    taken.add(inner)
        elif node.tag == _PARAGRAPH and node not in taken and not _inside(node, body, _TEXT_BOX):
            text = _paragraph_text(node, skip_text_box=skip_text_box)
            if text:
                texts.append((text, container_of(node)))
    lines = [Line(unit=number, text=text, container=container) for number, (text, container) in enumerate(texts, start=1)]
    return _build("docx", len(lines), lines, text_box_paragraphs=text_box_paragraphs)


def extract_pdf(path: Path) -> ExtractedDocument:
    """pdf → 文字层的每个非空行各算一行，位置记页码；没有文字层的页记数、不占行。

    行按版面从上到下、同一行从左到右排（``sort=True``），表格类页面读出来是按行扫的。
    """
    import fitz

    try:
        pdf = fitz.open(str(path))
    except Exception as exc:  # noqa: BLE001
        raise SchemeDocumentError(UNREADABLE_MESSAGE, kind="unreadable") from exc
    lines: list[Line] = []
    pages_without_text = 0
    try:
        if pdf.needs_pass:
            raise SchemeDocumentError("PDF 文件已加密，请解除密码保护后再上传", kind="encrypted")
        if pdf.page_count == 0:
            raise SchemeDocumentError(NO_TEXT_MESSAGE, kind="no_text")
        for number, page in enumerate(pdf, start=1):
            text = page.get_text(sort=True)
            if _text_chars(text) < SCANNED_EMPTY_PAGE_CHARS:
                pages_without_text += 1
                continue
            lines.extend(Line(unit=number, text=line.strip(), container=number) for line in text.split("\n") if line.strip())
    except SchemeDocumentError:
        raise
    except Exception as exc:  # noqa: BLE001 — 页面损坏等
        raise SchemeDocumentError(UNREADABLE_MESSAGE, kind="unreadable") from exc
    finally:
        page_count = pdf.page_count
        pdf.close()
    document = _build("pdf", page_count, lines, pages_without_text=pages_without_text)
    document.likely_scanned = bool(pages_without_text) and pages_without_text / page_count >= SCANNED_SUSPECT_RATIO
    return document


def _utf16_zero_pattern(data: bytes) -> str | None:
    """不带 BOM 的 utf-16：文本里总有 ASCII 字母、数字或换行，于是每两个字节里固定有 0。看不出返回 None。"""
    sample = data[:8192]
    if len(sample) < 4:
        return None
    pairs = len(sample) // 2
    even_zeros = sum(1 for index in range(0, 2 * pairs, 2) if sample[index] == 0)
    odd_zeros = sum(1 for index in range(1, 2 * pairs, 2) if sample[index] == 0)
    if even_zeros / pairs > 0.3 and odd_zeros / pairs < 0.05:
        return "utf-16-be"
    if odd_zeros / pairs > 0.3 and even_zeros / pairs < 0.05:
        return "utf-16-le"
    return None


def _plausible_text(text: str) -> bool:
    """解出来九成以上是常用文字（中文、ASCII、常见标点、空白）才算——排除「碰巧能按 utf-16 解开」的二进制。"""
    if not text:
        return False
    common = sum(
        1
        for char in text
        if (char.isprintable() or char.isspace())
        and (char.isascii() or "\u4e00" <= char <= "\u9fff" or "\u3000" <= char <= "\u303f" or "\uff00" <= char <= "\uffef")
    )
    return common / len(text) >= 0.9


def _gb2312_level1() -> frozenset[str]:
    """GB2312 一级字库的 3755 个常用汉字（区位 16～55 区）。"""
    chars: list[str] = []
    for lead in range(0xB0, 0xD8):
        for trail in range(0xA1, 0xFF):
            try:
                chars.append(bytes((lead, trail)).decode("gb2312"))
            except UnicodeDecodeError:
                continue
    return frozenset(chars)


# 常用文字：ASCII、拉丁字母、通用符号（箭头、制表符、数学符号）、中文标点、汉字区、全半角
_COMMON_RE = re.compile(r"[\x20-\x7e\u00a0-\u024f\u2000-\u2bff\u3000-\u303f\u4e00-\u9fff\uff00-\uffef]")
_LEVEL1 = _gb2312_level1()


def _garble_ratio(text: str) -> float:
    """开头一段抽样里「不像常用文字」的字符占非空白字符的比例。

    乱码解出来多是替换符、生僻字、私用区字符、假名、西里尔字母……正常中文里这些几乎没有。
    只看开头 ``GARBLE_SAMPLE_CHARS`` 个字（编码问题是整份的），免得超大文件逐字算太久。
    """
    sample = "".join(text[:GARBLE_SAMPLE_CHARS].split())
    if not sample:
        return 0.0
    suspect = 0
    for char in sample:
        if char == "\ufffd" or not _COMMON_RE.match(char):
            suspect += 1
        elif "\u4e00" <= char <= "\u9fff" and char not in _LEVEL1:
            suspect += 1
    return suspect / len(sample)


def decode_txt(data: bytes) -> tuple[str, str]:
    """纯文本字节 → (文字, 编码名)。

    先看 BOM（utf-8 / utf-16）；没有 BOM 时按 utf-8 → gb18030（兼容 gbk / gb2312）严格解，都不行再试不带 BOM 的
    utf-16，解出来得像一段文字才算（字节里 0 的位置有规律时把它提到 gb18030 前面试）。
    都试不通（夹了个别坏字节）时按 utf-8 容错解码，编码名记 ``unknown``。
    """
    for bom, encoding in ((codecs.BOM_UTF8, "utf-8-sig"), (codecs.BOM_UTF16_LE, "utf-16"), (codecs.BOM_UTF16_BE, "utf-16")):
        if data.startswith(bom):
            return data.decode(encoding, errors="replace"), encoding
    candidates = ["utf-8", "gb18030", "utf-16-le", "utf-16-be"]
    detected = _utf16_zero_pattern(data)
    if detected:
        candidates.remove(detected)
        candidates.insert(1, detected)
    for encoding in candidates:
        try:
            text = data.decode(encoding)
        except UnicodeDecodeError:
            continue
        if encoding.startswith("utf-16") and not _plausible_text(text):
            continue
        return text, encoding
    return data.decode("utf-8", errors="replace"), "unknown"


def extract_txt(path: Path) -> ExtractedDocument:
    """txt → 非空行各算一段。内容其实是二进制文件（旧版 .doc、zip 包改了扩展名、带 NUL 字节）的拒绝；
    解出来大半不是文字（编码认不出：繁体 Big5、日文、损坏的文件）的也拒绝——不拒绝的话会报成「未找到暗标要求」。"""
    data = path.read_bytes()
    text, _encoding = decode_txt(data)
    if data.startswith((_OLE_MAGIC, _ZIP_MAGIC)) or "\x00" in text:
        raise SchemeDocumentError(
            "文件不是纯文本（内容像 Word 文档或其他二进制文件），请另存为 .docx、.pdf 或纯文本后上传", kind="not_text"
        )
    if _garble_ratio(text) >= GARBLE_SUSPECT_RATIO:
        raise SchemeDocumentError(GARBLE_MESSAGE, kind="garbled")
    texts = [line.strip() for line in text.splitlines() if line.strip()]
    lines = [Line(unit=number, text=line) for number, line in enumerate(texts, start=1)]
    return _build("txt", len(lines), lines)


def extract_document(path: Path, kind: str) -> ExtractedDocument:
    """抽出全文，并拦下读不了的情况：扫描件（pdf 没有文字层的页占到大半）、几乎没读到文字。

    ``kind`` 是 docx / pdf / txt；其余情况一律抛 :class:`SchemeDocumentError`。
    """
    if kind == "docx":
        document = extract_docx(path)
    elif kind == "pdf":
        document = extract_pdf(path)
    elif kind == "txt":
        document = extract_txt(path)
    else:
        raise SchemeDocumentError(f"暂不支持 {kind or '未知'} 格式", kind="unsupported")
    if document.pages_without_text and document.pages_without_text / document.unit_count >= SCANNED_REJECT_RATIO:
        raise SchemeDocumentError(SCANNED_MESSAGE, kind="scanned")
    if document.chars < MIN_TEXT_CHARS:
        raise SchemeDocumentError(NO_TEXT_MESSAGE, kind="no_text")
    return document


# ---------------------------------------------------------------------------
# 定位：暗标词是锚点，窗口顺着格式要求词生长
# ---------------------------------------------------------------------------


def _grow_forward(anchor: int, strong: list[int], weak: list[int], sizes: list[int]) -> int:
    """从锚点的下一行向后生长，返回窗口终点（不含）。

    窗口里连续 ``GAP_LINES`` 行或 ``GAP_CHARS`` 个非空白字符没有命中任何词就停，从锚点起最长
    ``FORWARD_MAX_LINES`` 行、``FORWARD_MAX_CHARS`` 字；最后一个命中之后只留 ``CONTEXT_LINES`` 行上下文。
    """
    end = anchor + 1
    last_hit = anchor
    gap_chars = total = 0
    while end < len(strong):
        if end - last_hit > GAP_LINES or gap_chars > GAP_CHARS or end - anchor > FORWARD_MAX_LINES or total > FORWARD_MAX_CHARS:
            break
        total += sizes[end]
        if strong[end] or weak[end]:
            last_hit = end
            gap_chars = 0
        else:
            gap_chars += sizes[end]
        end += 1
    return min(end, last_hit + 1 + CONTEXT_LINES)


def _lead_in(anchor: int, lines: list[Line]) -> int | None:
    """锚点上方以冒号结尾、写明后果的列举引导句所在的行（往上隔着的都必须是列举条目）；找不到返回 None。

    「有下列情形之一的，其投标作否决投标处理：」下面逐条列到 B1.20 才提到暗标——后果写在引导句里，
    这一句要跟着锚点一起交给模型（带后果的引导句说明下面一串条目是编制要求，漏了它这一串就定位不到）。
    """
    steps = 0
    for index in range(anchor - 1, -1, -1):
        steps += 1
        if steps > _LEAD_IN_MAX_LINES:
            return None
        line = lines[index].text.strip()
        if line.endswith((":", "：")):
            return index if _CONSEQUENCE_RE.search(line) else None
        if not _LIST_ENTRY_RE.match(line):
            return None
    return None


def _back_start(anchor: int, lines: list[Line]) -> int:
    """窗口起点：锚点前 ``CONTEXT_LINES`` 行；锚点在表格单元格 / pdf 的一页里时，往前带到这一格的开头。

    前附表的一格常把整条要求放在一个格子里，而「暗标」几个字可能出现在格子中间（pdf 按版面排序后，
    条款名称那一格还会排到编列内容中间）；最多往前 ``CONTAINER_BACK_LINES`` 行。
    """
    start = max(0, anchor - CONTEXT_LINES)
    container = lines[anchor].container
    while container is not None and start > 0 and anchor - start < CONTAINER_BACK_LINES and lines[start - 1].container == container:
        start -= 1
    return start


def locate(document: ExtractedDocument) -> list[Region]:
    """定位暗标相关的章节，按相关度从高到低（相关度相同按文档顺序）；一处都没有返回空列表。

    带暗标词（暗标 / 盲评 / 匿名……）的行是锚点。每个锚点前后各带 ``CONTEXT_LINES`` 行、向后按
    :func:`_grow_forward` 生长；相接或重叠的窗口并成一处。全文一个锚点都没有，就是「未找到暗标要求」。
    """
    lines = document.lines
    strong = [len(_STRONG_RE.findall(line.text)) for line in lines]
    weak = [len(_HINT_RE.findall(line.text)) for line in lines]
    sizes = [_text_chars(line.text) for line in lines]
    windows: list[list[int]] = []
    for anchor, count in enumerate(strong):
        if not count:
            continue
        start = _back_start(anchor, lines)
        end = _grow_forward(anchor, strong, weak, sizes)
        if windows and start <= windows[-1][1]:
            windows[-1][1] = max(windows[-1][1], end)
        else:
            windows.append([start, end])
    regions: list[Region] = []
    for start, end in windows:
        region = Region(start=start, end=end)
        region.anchors = sum(strong[start:end])
        first_anchor = next(index for index in range(start, end) if strong[index])
        lead_in = _lead_in(first_anchor, lines)
        if lead_in is not None and lead_in < start:
            region.lead_in = lead_in
        region.weak = sum(weak[index] for index in region.line_indexes)
        region.score = 3 * region.anchors + region.weak
        regions.append(region)
    return sorted(regions, key=lambda region: (-region.score, region.start))


# ---------------------------------------------------------------------------
# 分块：一处里的文字按字数切块，超过上限只留相关度高的
# ---------------------------------------------------------------------------


def build_chunks(document: ExtractedDocument, regions: list[Region], chunk_chars: int = CHUNK_CHARS) -> list[Chunk]:
    """每处的文字按 ``chunk_chars`` 切成若干块（在行边界切），按文档顺序编号。

    不让一块以冒号结尾的引导句收尾（它和下面的条目要在一起）；单独一行就超限的（超长的一页 / 一段）自成一块。
    """
    chunks: list[Chunk] = []
    for region_index, region in enumerate(regions):
        indexes = region.line_indexes
        position = 0
        while position < len(indexes):
            picked: list[int] = []
            chars = 0
            while position < len(indexes) and (not picked or chars + _text_chars(document.lines[indexes[position]].text) <= chunk_chars):
                picked.append(indexes[position])
                chars += _text_chars(document.lines[picked[-1]].text)
                position += 1
            if position < len(indexes) and len(picked) > 1 and document.lines[picked[-1]].text.rstrip().endswith((":", "：")):
                position -= 1
                picked.pop()
            text = "\n".join(document.lines[index].text for index in picked)
            chunks.append(
                Chunk(
                    region=region_index,
                    order=len(chunks),
                    line_indexes=picked,
                    text=text,
                    chars=sum(_text_chars(document.lines[index].text) for index in picked),
                    relevance=region.score,
                )
            )
    return chunks


def pick_chunks(chunks: list[Chunk], max_chunks: int = MAX_CHUNKS) -> tuple[list[Chunk], list[Chunk]]:
    """块数在上限内全解析；超了只留相关度最高的 ``max_chunks`` 块。返回 (留下的块，丢掉的块)，都按文档顺序。"""
    if len(chunks) <= max_chunks:
        return chunks, []
    ranked = sorted(chunks, key=lambda chunk: chunk.key, reverse=True)
    dropped = set(id(chunk) for chunk in ranked[max_chunks:])
    return [chunk for chunk in chunks if id(chunk) not in dropped], [chunk for chunk in chunks if id(chunk) in dropped]


# ---------------------------------------------------------------------------
# 解析：各块交给粘贴解析，结果并成一份
# ---------------------------------------------------------------------------

# 任务 05 给出的位置是「块内第几段」；块内行号换不出来时排到最后
_WHERE_LINE_RE = re.compile(r"第 (\d+) 段")
_AFTER_LAST_LINE = 1 << 30


def _line_labels(document: ExtractedDocument, chunk: Chunk) -> list[str]:
    """块内第 k 个非空物理行（从 1 起，与任务 05 的「段」同口径）在原文里的位置标签。"""
    labels: list[str] = []
    for index in chunk.line_indexes:
        physical = sum(1 for piece in document.lines[index].text.split("\n") if piece.strip())
        labels.extend([document.unit_label(document.lines[index].unit)] * physical)
    return labels


def _relocator(labels: list[str]) -> Callable[[str], str]:
    """把一段文字里的「第 k 段」（块内行号）换成原文位置（「第 N 段」/「第 N 页」）；换不出来的原样留着。"""

    def relocate(text: str) -> str:
        return _WHERE_LINE_RE.sub(lambda match: labels[int(match.group(1)) - 1] if 0 < int(match.group(1)) <= len(labels) else match.group(0), text)

    return relocate


def _line_number(where: str | None) -> int:
    """任务 05 给的位置「第 k 段」里的 k；没有位置时排到最后。"""
    match = _WHERE_LINE_RE.match(where or "")
    return int(match.group(1)) if match else _AFTER_LAST_LINE


async def parse_chunks(
    document: ExtractedDocument,
    chunks: list[Chunk],
    *,
    generate: Generate,
    catalog: SchemeCatalog,
) -> list[ChunkResult]:
    """每一块各调一次粘贴解析（任务 05 的 ``parse_requirement``：同一套提示词、核对与定级），按文档顺序返回。

    同时在途的调用不超过 ``MAX_CONCURRENT_CHUNKS`` 个；任何一块失败整份失败（其余的调用一并取消），
    错误原样抛出（:class:`~backend.services.blind_check_scheme_parse.SchemeParseError`）。
    """
    semaphore = asyncio.Semaphore(MAX_CONCURRENT_CHUNKS)

    async def run(chunk: Chunk) -> ChunkResult:
        async with semaphore:
            result = await parse.parse_requirement(chunk.text, generate=generate, catalog=catalog)
        return ChunkResult(chunk=chunk, result=result, line_labels=_line_labels(document, chunk))

    try:
        async with asyncio.TaskGroup() as group:
            tasks = [group.create_task(run(chunk)) for chunk in chunks]
    except* Exception as errors:
        raise errors.exceptions[0] from None
    return [task.result() for task in tasks]


def _same_requirement(first: CheckItem, second: CheckItem) -> bool:
    return json.dumps([first.value, first.inherit_from], sort_keys=True, ensure_ascii=False) == json.dumps(
        [second.value, second.inherit_from], sort_keys=True, ensure_ascii=False
    )


def merge_chunk_results(
    document: ExtractedDocument,
    outcomes: list[ChunkResult],
    catalog: SchemeCatalog,
    *,
    extra_notes: list[str] | None = None,
) -> SchemeParseResult:
    """各块的结果并成一份（纯函数）：出处换回原文位置，同一检测项去重，未解析原句去重。

    同一检测项在几块里都出现：取值相同并成一条；取值不同留文档里先出现的一处，另一处的原句进「未解析」
    并写一条说明。某一块什么都没识别出时，任务 05 那句「请确认粘贴的是编制要求那一段」的套话不带过来。
    """
    placed: list[tuple[tuple[int, int], CheckItem]] = []
    sentences: list[tuple[tuple[int, int], UnparsedSentence]] = []
    for outcome in outcomes:
        order, relocate = outcome.chunk.order, _relocator(outcome.line_labels)
        for item in outcome.result.items:
            placed.append(((order, _line_number(item.source.where)), item))
            item.source.kind = "upload"
            item.source.where = relocate(item.source.where) if item.source.where else None
            item.warnings = [relocate(warning) for warning in item.warnings]
        for sentence in outcome.result.unparsed:
            sentences.append(
                (
                    (order, _line_number(sentence.where)),
                    UnparsedSentence(text=sentence.text, reason=relocate(sentence.reason), where=relocate(sentence.where) if sentence.where else None),
                )
            )
    placed.sort(key=lambda entry: entry[0])

    kept: dict[tuple[str, str], CheckItem] = {}
    conflicts = 0
    for position, item in placed:
        previous = kept.get((item.group_key, item.item_key))
        if previous is None:
            kept[(item.group_key, item.item_key)] = item
            continue
        same_text = f"原文多处对本项提出同一要求（{previous.source.where}、{item.source.where}）"
        if _same_requirement(previous, item):
            previous.note = previous.note or item.note
            previous.warnings.append(same_text)
            del previous.warnings[MAX_WARNINGS:]
            continue
        conflicts += 1
        sentences.append(
            (
                position,
                UnparsedSentence(
                    text=item.source.quote or "（空）",
                    reason=f"检测项「{item.label}」已有一条要求「{previous.raw}」（{previous.source.where}），这一处的「{item.raw}」没有并入，请人工确认",
                    where=item.source.where,
                ),
            )
        )

    rank = {entry.key: index for index, entry in enumerate(catalog.entries)}
    ordered = sorted(kept.values(), key=lambda item: rank.get((item.group_key, item.item_key), len(rank)))
    items, overflow = ordered[:MAX_ITEMS], ordered[MAX_ITEMS:]
    for item in overflow:
        sentences.append(
            ((1 << 20, 0), UnparsedSentence(text=item.source.quote or "（空）", reason=f"检查项超过 {MAX_ITEMS} 条上限，这一条没有进列表", where=item.source.where))
        )

    sentences.sort(key=lambda entry: entry[0])
    seen: dict[str, UnparsedSentence] = {}
    for _position, sentence in sentences:
        first = seen.get(sentence.text)
        if first is None:
            seen[sentence.text] = sentence
            continue
        # 同一句列了几次：并成一行，理由都留着（查漏的套话只在没有别的理由时才留；几次都是套话时套话留着，不并成空理由）
        reasons = list(dict.fromkeys(reason for reason in (*first.reason.split("；"), *sentence.reason.split("；")) if reason))
        reasons = [reason for reason in reasons if reason != parse.UNCOVERED_REASON] or [parse.UNCOVERED_REASON]
        first.reason = "；".join(reasons)[:500]
        first.where = first.where or sentence.where

    notes: list[str] = []
    empty = 0
    for outcome in outcomes:
        if not outcome.result.items and not outcome.result.unparsed:
            empty += 1
            continue
        relocate = _relocator(outcome.line_labels)
        notes.extend(f"【{outcome.chunk.label(document)}】{relocate(note)}" for note in outcome.result.notes)
    if outcomes and empty == len(outcomes):
        notes.append(f"定位到的 {len({outcome.chunk.region for outcome in outcomes})} 处内容里没有识别出对投标文件（暗标部分）的格式要求；请核对，或把要求文字直接粘贴进来")
    if conflicts:
        notes.append(f"有 {conflicts} 个检测项在文档多处提出了不同的要求：保留了先出现的一处，另一处的原句列在「未解析」里，请人工确认")
    notes.extend(extra_notes or [])
    return SchemeParseResult(items=items, unparsed=list(seen.values())[:MAX_UNPARSED], notes=notes[:MAX_NOTES])


def _requirement_text(document: ExtractedDocument, chunks: list[Chunk]) -> tuple[str, str | None]:
    """解析过的那几块原文，按文档顺序拼起来（整行地截到 ``REQUIREMENT_TEXT_MAX_LENGTH`` 以内）。

    返回 (原文, 没存进去的那几块的位置标签)；没截返回 (原文, None)。
    """
    indexes = sorted({index for chunk in chunks for index in chunk.line_indexes})
    pieces: list[str] = []
    total = 0
    cut_at: int | None = None
    for index in indexes:
        text = document.lines[index].text
        if total + len(text) + 1 > REQUIREMENT_TEXT_MAX_LENGTH:
            cut_at = index
            break
        pieces.append(text)
        total += len(text) + 1
    if cut_at is None:
        return "\n".join(pieces), None
    dropped = "、".join(dict.fromkeys(chunk.label(document) for chunk in chunks if chunk.line_indexes[-1] >= cut_at))
    return "\n".join(pieces), dropped


def _textless_note(document: ExtractedDocument) -> str | None:
    if not document.pages_without_text:
        return None
    return f"文档有 {document.pages_without_text} 页没有文字层（扫描页、图片页或空白页），这些页里的要求读不到；如果要求在其中，请把文字粘贴进来"


async def parse_requirement_document(
    path: Path,
    *,
    kind: str,
    filename: str,
    generate: Generate,
    catalog: SchemeCatalog,
) -> SchemeDocumentParseResponse:
    """上传的要求文档 → 检查项（组合入口）。``generate`` 负责调模型（生产用任务 05 的 ``call_parse_model``）。

    ``kind`` 是 docx / pdf / txt，``filename`` 只用于回显。读不了（扫描件、坏文件）抛
    :class:`SchemeDocumentError`；模型调用失败抛任务 05 的 ``SchemeParseError``。没定位到暗标要求是正常
    响应（``document.located`` 为假），不调模型。

    抽文本与定位是纯 CPU 的活（两三百页的 PDF、四五千段的 docx 要一两秒），放到线程里做，不卡事件循环；
    各块的模型调用另有总时限 ``PARSE_DEADLINE_SECONDS``，到点取消剩下的调用、按超时报错。
    """
    document, regions = await asyncio.to_thread(_read_and_locate, path, kind)
    is_pdf = document.kind == "pdf"
    info = SchemeDocumentInfo(
        filename=filename[:255],
        kind=document.kind,
        pages=document.unit_count if is_pdf else None,
        paragraphs=None if is_pdf else document.unit_count,
        chars=document.chars,
        likely_scanned=document.likely_scanned,
        pages_without_text=document.pages_without_text,
        text_box_paragraphs=document.text_box_paragraphs,
        located=bool(regions),
        regions=[
            SchemeDocRegion(
                label=region.label(document),
                chars=sum(_text_chars(document.lines[index].text) for index in region.line_indexes),
                relevance=region.score,
            )
            for region in regions
        ],
    )
    textless = _textless_note(document)
    if not regions:
        return SchemeDocumentParseResponse(
            items=[], unparsed=[], notes=[note for note in (NOT_FOUND_NOTE, textless) if note], document=info, requirement_text=""
        )

    # 只是提到「暗标」、旁边没有格式要求词的几处（目录里的条目、评审方式的一句说明）不交给模型
    candidates = [index for index, region in enumerate(regions) if _worth_parsing(document, region)]
    mentioned = "、".join(region.label(document) for index, region in enumerate(regions) if index not in candidates)
    extra_notes: list[str] = []
    if not candidates:
        for region_info in info.regions:
            region_info.parsed = False
        note = f"文档里有 {len(regions)} 处提到「暗标」，但旁边没有字体、字号、行距、页边距这类格式要求，没有解析；如果要求写在别处，请把那一段文字粘贴进来"
        return SchemeDocumentParseResponse(
            items=[], unparsed=[], notes=[note, *([textless] if textless else [])], document=info, requirement_text=""
        )

    chunks = build_chunks(document, [regions[index] for index in candidates], CHUNK_CHARS)
    kept, dropped = pick_chunks(chunks, MAX_CHUNKS)
    parsed_regions = {candidates[chunk.region] for chunk in kept}
    for index, region_info in enumerate(info.regions):
        region_info.parsed = index in parsed_regions
    requirement_text, cut = _requirement_text(document, kept)
    info.truncated = bool(dropped) or cut is not None
    if mentioned:
        extra_notes.append(f"另有 {len(regions) - len(candidates)} 处只是提到「暗标」、没有格式要求的内容，没有解析：{mentioned}")
    if dropped:
        skipped = "、".join(dict.fromkeys(chunk.label(document) for chunk in dropped))
        extra_notes.append(f"文档里定位到的暗标相关内容较多，只解析了相关度最高的 {len(kept)} 块；这几处没有解析：{skipped}")
    if textless:
        extra_notes.append(textless)
    if cut:
        extra_notes.append(f"定位到的原文超过 {REQUIREMENT_TEXT_MAX_LENGTH:,} 字，方案快照里只存了前面的部分（{cut} 没有存）")

    try:
        async with asyncio.timeout(PARSE_DEADLINE_SECONDS):
            outcomes = await parse_chunks(document, kept, generate=generate, catalog=catalog)
    except TimeoutError:
        raise parse.SchemeParseError(
            f"AI 解析超时（定位到的 {len(kept)} 块内容没能在 {PARSE_DEADLINE_SECONDS:.0f} 秒内解析完），"
            "请稍后重试，或只上传暗标要求所在的那几页",
            kind="timeout",
        ) from None
    result = merge_chunk_results(document, outcomes, catalog, extra_notes=extra_notes)
    return SchemeDocumentParseResponse(
        items=result.items, unparsed=result.unparsed, notes=result.notes, document=info, requirement_text=requirement_text
    )


def _read_and_locate(path: Path, kind: str) -> tuple[ExtractedDocument, list[Region]]:
    """抽文本 + 定位（同步、纯 CPU）：给 :func:`parse_requirement_document` 放到线程里跑。"""
    document = extract_document(path, kind)
    return document, locate(document)


def _worth_parsing(document: ExtractedDocument, region: Region) -> bool:
    """这一处值不值得交给模型：至少命中一个格式要求词、并且不止一行两行（目录条目、一句评审方式的说明不算）。"""
    return region.weak >= REGION_MIN_WEAK_HITS and sum(_text_chars(document.lines[index].text) for index in region.line_indexes) >= REGION_MIN_CHARS
