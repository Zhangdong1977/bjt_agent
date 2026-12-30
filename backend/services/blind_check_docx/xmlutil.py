"""OOXML 命名空间、常用标签与 XML 小工具（纯常量 + 纯函数）。

本包只认 **Transitional** OOXML（Word 默认保存的命名空间）。标签常量是 lxml 的 Clark 记法
（``{命名空间}标签``），比较标签时用 ``is``/``==`` 比 ``qname()`` 快得多——13,000 段的文档里
逐元素走的循环就靠它。
"""

from __future__ import annotations

import posixpath
from typing import Any, Callable, Optional
from urllib.parse import unquote

from lxml import etree

from backend.services.blind_check_docx.errors import DocxLoadError

# ---------------------------------------------------------------------------
# 命名空间
# ---------------------------------------------------------------------------

NS_W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
NS_R = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
NS_PACKAGE_REL = "http://schemas.openxmlformats.org/package/2006/relationships"
NS_CONTENT_TYPES = "http://schemas.openxmlformats.org/package/2006/content-types"
NS_WP = "http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing"
NS_A = "http://schemas.openxmlformats.org/drawingml/2006/main"
NS_PIC = "http://schemas.openxmlformats.org/drawingml/2006/picture"
NS_CHART = "http://schemas.openxmlformats.org/drawingml/2006/chart"
NS_V = "urn:schemas-microsoft-com:vml"
NS_O = "urn:schemas-microsoft-com:office:office"
NS_W10 = "urn:schemas-microsoft-com:office:word"
NS_WPS = "http://schemas.microsoft.com/office/word/2010/wordprocessingShape"
NS_WPG = "http://schemas.microsoft.com/office/word/2010/wordprocessingGroup"
NS_W14 = "http://schemas.microsoft.com/office/word/2010/wordml"
NS_MC = "http://schemas.openxmlformats.org/markup-compatibility/2006"
NS_MATH = "http://schemas.openxmlformats.org/officeDocument/2006/math"
NS_DC = "http://purl.org/dc/elements/1.1/"
NS_DCTERMS = "http://purl.org/dc/terms/"
NS_CP = "http://schemas.openxmlformats.org/package/2006/metadata/core-properties"
NS_VT = "http://schemas.openxmlformats.org/officeDocument/2006/docPropsVTypes"
NS_EP = "http://schemas.openxmlformats.org/officeDocument/2006/extended-properties"

# Strict OOXML 用另一套命名空间（http://purl.oclc.org/ooxml/...）；本包不认，见到即报错。
STRICT_NS_W = "http://purl.oclc.org/ooxml/wordprocessingml/main"

# 关系类型（按后缀匹配，Strict 包的类型 URI 不同但后缀相同）
REL_OFFICE_DOCUMENT = "/officeDocument"
REL_STYLES = "/styles"
REL_NUMBERING = "/numbering"
REL_SETTINGS = "/settings"
REL_THEME = "/theme"
REL_HEADER = "/header"
REL_FOOTER = "/footer"
REL_COMMENTS = "/comments"
REL_FOOTNOTES = "/footnotes"
REL_ENDNOTES = "/endnotes"
REL_HYPERLINK = "/hyperlink"
REL_IMAGE = "/image"

# 命名空间 → 常见前缀（只用于拼 warnings 文案）
_PREFIXES = {
    NS_W: "w",
    NS_R: "r",
    NS_WP: "wp",
    NS_A: "a",
    NS_PIC: "pic",
    NS_CHART: "c",
    NS_V: "v",
    NS_O: "o",
    NS_W10: "w10",
    NS_WPS: "wps",
    NS_WPG: "wpg",
    NS_W14: "w14",
    NS_MC: "mc",
    NS_MATH: "m",
    NS_CP: "cp",
    NS_DC: "dc",
    NS_DCTERMS: "dcterms",
    NS_VT: "vt",
    NS_EP: "ep",
}


def qn(ns: str, tag: str) -> str:
    """Clark 记法的标签：``qn(NS_W, "p")`` → ``{http://…/main}p``。"""
    return "{%s}%s" % (ns, tag)


def w(tag: str) -> str:
    """WordprocessingML 命名空间下的标签。"""
    return "{%s}%s" % (NS_W, tag)


# w: 命名空间下的常用标签（按用途分组）
W_DOCUMENT, W_BODY, W_BACKGROUND = w("document"), w("body"), w("background")
W_P, W_PPR, W_RPR, W_RPRCHANGE, W_PPRCHANGE = w("p"), w("pPr"), w("rPr"), w("rPrChange"), w("pPrChange")
W_R, W_T, W_DELTEXT, W_TAB, W_PTAB, W_BR, W_CR = w("r"), w("t"), w("delText"), w("tab"), w("ptab"), w("br"), w("cr")
W_LAST_RENDERED_PAGE_BREAK, W_NO_BREAK_HYPHEN, W_SOFT_HYPHEN, W_SYM = (
    w("lastRenderedPageBreak"), w("noBreakHyphen"), w("softHyphen"), w("sym"))
W_FLDCHAR, W_INSTRTEXT, W_DELINSTRTEXT, W_FLDSIMPLE = w("fldChar"), w("instrText"), w("delInstrText"), w("fldSimple")
W_HYPERLINK, W_DRAWING, W_PICT, W_OBJECT, W_SUBDOC = w("hyperlink"), w("drawing"), w("pict"), w("object"), w("subDoc")
W_SDT, W_SDTPR, W_SDTCONTENT, W_SMARTTAG, W_CUSTOMXML, W_ALTCHUNK = (
    w("sdt"), w("sdtPr"), w("sdtContent"), w("smartTag"), w("customXml"), w("altChunk"))
W_TBL, W_TBLPR, W_TBLGRID, W_GRIDCOL, W_TR, W_TC = w("tbl"), w("tblPr"), w("tblGrid"), w("gridCol"), w("tr"), w("tc")
W_TRPR, W_TCPR, W_TBLPPR, W_TBLPRCHANGE, W_TRPRCHANGE, W_TCPRCHANGE = (
    w("trPr"), w("tcPr"), w("tblpPr"), w("tblPrChange"), w("trPrChange"), w("tcPrChange"))
W_TBLGRIDCHANGE, W_TBLPREXCHANGE, W_CELLINS, W_CELLDEL, W_CELLMERGE = (
    w("tblGridChange"), w("tblPrExChange"), w("cellIns"), w("cellDel"), w("cellMerge"))
W_INS, W_DEL, W_MOVEFROM, W_MOVETO = w("ins"), w("del"), w("moveFrom"), w("moveTo")
W_SECTPR, W_SECTPRCHANGE, W_NUMBERINGCHANGE = w("sectPr"), w("sectPrChange"), w("numberingChange")
W_BOOKMARKSTART, W_BOOKMARKEND, W_PROOFERR = w("bookmarkStart"), w("bookmarkEnd"), w("proofErr")
W_COMMENTRANGESTART, W_COMMENTRANGEEND, W_COMMENTREFERENCE = w("commentRangeStart"), w("commentRangeEnd"), w("commentReference")
W_FOOTNOTEREFERENCE, W_ENDNOTEREFERENCE, W_FOOTNOTEREF, W_ENDNOTEREF, W_ANNOTATIONREF = (
    w("footnoteReference"), w("endnoteReference"), w("footnoteRef"), w("endnoteRef"), w("annotationRef"))
W_SEPARATOR, W_CONTINUATIONSEPARATOR = w("separator"), w("continuationSeparator")
W_RUBY, W_RUBYBASE, W_RT = w("ruby"), w("rubyBase"), w("rt")
W_TXBXCONTENT = w("txbxContent")
W_DIR, W_BDO = w("dir"), w("bdo")  # 双向文字容器（ISO Strict / 2010 版命名空间扩展）
# 段落属性
W_PSTYLE, W_KEEPNEXT, W_KEEPLINES, W_PAGEBREAKBEFORE, W_FRAMEPR, W_WIDOWCONTROL = (
    w("pStyle"), w("keepNext"), w("keepLines"), w("pageBreakBefore"), w("framePr"), w("widowControl"))
W_NUMPR, W_NUMID, W_ILVL, W_PBSDR, W_SHD, W_TABS, W_TAB, W_SPACING, W_IND, W_JC = (
    w("numPr"), w("numId"), w("ilvl"), w("pBdr"), w("shd"), w("tabs"), w("tab"), w("spacing"), w("ind"), w("jc"))
W_TEXTDIRECTION, W_TEXTALIGNMENT, W_OUTLINELVL, W_CNFSTYLE, W_CONTEXTUALSPACING, W_SNAPTOGRID = (
    w("textDirection"), w("textAlignment"), w("outlineLvl"), w("cnfStyle"), w("contextualSpacing"), w("snapToGrid"))
# 字符属性
W_RSTYLE, W_RFONTS, W_B, W_BCS, W_I, W_ICS, W_CAPS, W_SMALLCAPS = (
    w("rStyle"), w("rFonts"), w("b"), w("bCs"), w("i"), w("iCs"), w("caps"), w("smallCaps"))
W_STRIKE, W_DSTRIKE, W_OUTLINE, W_SHADOW, W_EMBOSS, W_IMPRINT, W_VANISH, W_WEBHIDDEN = (
    w("strike"), w("dstrike"), w("outline"), w("shadow"), w("emboss"), w("imprint"), w("vanish"), w("webHidden"))
W_COLOR, W_SZ, W_SZCS, W_HIGHLIGHT, W_U, W_BDR, W_KERN, W_POSITION, W_W = (
    w("color"), w("sz"), w("szCs"), w("highlight"), w("u"), w("bdr"), w("kern"), w("position"), w("w"))
W_VERTALIGN, W_RTL, W_CS, W_EM, W_LANG, W_DEFRPR = w("vertAlign"), w("rtl"), w("cs"), w("em"), w("lang"), w("defRPr")
# 节属性
W_HEADERREFERENCE, W_FOOTERREFERENCE, W_TYPE, W_PGSZ, W_PGMAR, W_PGNUMTYPE, W_DOCCGRID, W_TITLEPG = (
    w("headerReference"), w("footerReference"), w("type"), w("pgSz"), w("pgMar"), w("pgNumType"), w("docGrid"), w("titlePg"))
# 样式 / 编号 / 设置
W_STYLES, W_DOCDEFAULTS, W_RPRDEFAULT, W_PPRDEFAULT, W_STYLE, W_NAME, W_BASEDON, W_TBLSTYLEPR, W_LATENTSTYLES = (
    w("styles"), w("docDefaults"), w("rPrDefault"), w("pPrDefault"), w("style"), w("name"), w("basedOn"),
    w("tblStylePr"), w("latentStyles"))
W_NUMBERING, W_ABSTRACTNUM, W_LVL, W_NUM, W_LVLOVERRIDE, W_STARTOVERRIDE, W_START = (
    w("numbering"), w("abstractNum"), w("lvl"), w("num"), w("lvlOverride"), w("startOverride"), w("start"))
W_COMPAT, W_COMPATSETTING, W_TRACKREVISIONS, W_DOCUMENTPROTECTION, W_EVENANDODDHEADERS = (
    w("compat"), w("compatSetting"), w("trackRevisions"), w("documentProtection"), w("evenAndOddHeaders"))
W_FOOTNOTE, W_ENDNOTE, W_COMMENTS, W_COMMENT = w("footnote"), w("endnote"), w("comments"), w("comment")
# 通用属性
W_VAL, W_ID, W_AUTHOR, W_DATE = w("val"), w("id"), w("author"), w("date")
W_FLDCHARTYPE, W_TYPE, W_CHAR, W_FONT, W_INSTR, W_ANCHOR, W_COLOR = (
    w("fldCharType"), w("type"), w("char"), w("font"), w("instr"), w("anchor"), w("color"))
R_ID = qn(NS_R, "id")

# mc:AlternateContent
MC_ALTERNATE_CONTENT = qn(NS_MC, "AlternateContent")
MC_CHOICE = qn(NS_MC, "Choice")
MC_FALLBACK = qn(NS_MC, "Fallback")
# 数学
M_OMATHPARA, M_OMATH, M_T = qn(NS_MATH, "oMathPara"), qn(NS_MATH, "oMath"), qn(NS_MATH, "t")

XML_SPACE = "{http://www.w3.org/XML/1998/namespace}space"

# ---------------------------------------------------------------------------
# 取值小工具
# ---------------------------------------------------------------------------

_TRUE_VALUES = frozenset({"true", "t", "1", "on"})
_FALSE_VALUES = frozenset({"false", "f", "0", "off"})
_XML_WHITESPACE = " \t\r\n"


def local_name(tag: Any) -> str:
    """标签的本地名：``{ns}p`` → ``p``；非字符串（注释等）返回空串。"""
    if not isinstance(tag, str):
        return ""
    return tag.rsplit("}", 1)[-1]


def display_tag(tag: Any) -> str:
    """拼给用户看的标签名：``w:p``、``w14:checkbox``；不认识的命名空间写全 URI。"""
    if not isinstance(tag, str):
        return repr(tag)
    if tag.startswith("{"):
        ns, name = tag[1:].rsplit("}", 1)
        prefix = _PREFIXES.get(ns)
        return "%s:%s" % (prefix, name) if prefix else "{%s}%s" % (ns, name)
    return tag


def on_off(element: Any, attr: str = W_VAL) -> Optional[bool]:
    """开关属性（ST_OnOff）的取值。

    属性缺省 = 开；``true/t/1/on`` = 开；``false/f/0/off`` = 关；其它非法取值按开处理。
    元素本身为 None 时返回 None（表示没有这个属性）。

    只适合「元素在即开」的开关元素（``<w:b/>``）。判断**可有可无的属性**（如 ``w:style/@w:default``、
    ``w:tblLook`` 的各选项）要用 attr_on_off——这里把「没写这个属性」也当成开。
    """
    if element is None:
        return None
    value = element.get(attr)
    if value is None:
        return True
    value = value.strip().lower()
    if value in _TRUE_VALUES:
        return True
    if value in _FALSE_VALUES:
        return False
    return True


def attr_on_off(element: Any, attr: str) -> Optional[bool]:
    """可有可无的开关**属性**：没写这个属性返回 None（没表态），写了按 ST_OnOff 解析。"""
    if element is None:
        return None
    value = element.get(attr)
    if value is None:
        return None
    value = value.strip().lower()
    if value in _TRUE_VALUES:
        return True
    if value in _FALSE_VALUES:
        return False
    return True


def to_int(value: Optional[str]) -> Optional[int]:
    """字符串 → 整数；空串、None、非数字都返回 None（不猜默认值）。"""
    if value is None:
        return None
    text = value.strip()
    if not text:
        return None
    try:
        return int(text)
    except ValueError:
        try:
            # 个别生成器会写成 "21.0"
            return int(float(text))
        except ValueError:
            return None


def to_float(value: Optional[str]) -> Optional[float]:
    if value is None:
        return None
    text = value.strip()
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        return None


def hex_color(value: Optional[str]) -> Optional[str]:
    """颜色属性 → 大写 ``RRGGBB``；``auto`` / 空 / 非法 → None。"""
    if not value:
        return None
    text = value.strip()
    if text.lower() == "auto":
        return None
    if len(text) == 6:
        try:
            int(text, 16)
        except ValueError:
            return None
        return text.upper()
    if len(text) == 8:  # 带 alpha 的 AABBGGRR（极少见）：取低三位 BGR → RGB
        try:
            int(text, 16)
        except ValueError:
            return None
        b, g, r, _a = (text[i : i + 2] for i in (0, 2, 4, 6))
        return (r + g + b).upper()
    return None


# ---------------------------------------------------------------------------
# XML 解析
# ---------------------------------------------------------------------------


def make_parser() -> etree.XMLParser:
    """新建一个 XML 解析器。

    每次调用新建（lxml 的解析器不是线程安全的，文档模型可能在多线程里被并发加载）；
    不展开实体、不联网——docx 是用户上传件，按不可信输入对待。
    """
    return etree.XMLParser(
        resolve_entities=False,
        no_network=True,
        load_dtd=False,
        remove_comments=True,
        remove_pis=True,
        huge_tree=False,
        recover=False,
    )


def parse_xml(data: bytes, *, part: str, path: Optional[str] = None):
    """把一个部件的 XML 解析成元素树；格式错误统一抛 ``DocxLoadError``。"""
    try:
        return etree.fromstring(data, make_parser())
    except etree.XMLSyntaxError as exc:
        raise DocxLoadError(
            "文档部件 %s 的 XML 已损坏，无法解析（第 %s 行：%s）。请用 Word 重新另存后再试"
            % (part, getattr(exc, "position", ("?", "?"))[0], str(exc).strip()[:200]),
            path=path,
            part=part,
        ) from exc
    except ValueError as exc:  # 编码错误等
        raise DocxLoadError("文档部件 %s 无法解析：%s" % (part, exc), path=path, part=part) from exc


def iter_children(element: Any, tag: str):
    """迭代直接子元素里指定标签的那些（忽略其它命名空间）。"""
    for child in element:
        if child.tag == tag:
            yield child


def first_child(element: Any, tag: str) -> Any:
    """第一个指定标签的直接子元素，没有则 None。"""
    if element is None:
        return None
    for child in element:
        if child.tag == tag:
            return child
    return None


# ---------------------------------------------------------------------------
# 包内部件名 / 关系目标
# ---------------------------------------------------------------------------


def normalize_part_name(name: str) -> str:
    """包内部件名统一成不带前导斜杠、用 ``/`` 分隔、已做 URL 解码的形式。"""
    text = unquote(name.strip().replace("\\", "/"))
    while text.startswith("/"):
        text = text[1:]
    return posixpath.normpath(text) if text else text


def rels_part_name(part: str) -> str:
    """部件名 → 它的关系部件名：``word/document.xml`` → ``word/_rels/document.xml.rels``。"""
    folder, _, file_name = part.rpartition("/")
    return "%s_rels/%s.rels" % (folder + "/" if folder else "", file_name)


def resolve_target(source_part: str, target: str) -> str:
    """内部关系目标 → 包内部件名（相对源部件所在目录）。"""
    if target.startswith("/"):
        return normalize_part_name(target)
    folder, _, _ = source_part.rpartition("/")
    base = folder + "/" if folder else ""
    return normalize_part_name(base + target)


def is_type(rel_type: Optional[str], suffix: str) -> bool:
    """关系类型按后缀判断（Transitional 与 Strict 的类型 URI 不同、后缀相同）。"""
    return bool(rel_type) and rel_type.endswith(suffix)


# 便捷别名（少打字）
OptionalElement = Any
ElementPredicate = Callable[[Any], bool]

__all__ = [
    "MC_ALTERNATE_CONTENT",
    "MC_CHOICE",
    "MC_FALLBACK",
    "M_OMATH",
    "M_OMATHPARA",
    "M_T",
    "NS_A",
    "NS_CHART",
    "NS_CONTENT_TYPES",
    "NS_CP",
    "NS_DC",
    "NS_DCTERMS",
    "NS_EP",
    "NS_MATH",
    "NS_MC",
    "NS_O",
    "NS_PACKAGE_REL",
    "NS_PIC",
    "NS_R",
    "STRICT_NS_W",
    "NS_V",
    "NS_VT",
    "NS_W",
    "NS_W10",
    "NS_W14",
    "NS_WP",
    "NS_WPG",
    "NS_WPS",
    "REL_COMMENTS",
    "REL_ENDNOTES",
    "REL_FOOTER",
    "REL_FOOTNOTES",
    "REL_HEADER",
    "REL_HYPERLINK",
    "REL_IMAGE",
    "REL_NUMBERING",
    "REL_OFFICE_DOCUMENT",
    "REL_SETTINGS",
    "REL_STYLES",
    "REL_THEME",
    "XML_SPACE",
    "attr_on_off",
    "display_tag",
    "first_child",
    "hex_color",
    "is_type",
    "iter_children",
    "local_name",
    "make_parser",
    "normalize_part_name",
    "on_off",
    "parse_xml",
    "qn",
    "rels_part_name",
    "resolve_target",
    "to_float",
    "to_int",
    "w",
]
