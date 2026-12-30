"""样式与有效格式的解析——回答「这段文字 / 这个段落最终显示成什么格式」。

有效格式按下面的层次合并，**后层覆盖前层**（逐属性）：

字符格式（RunProps）：
    文档默认值 docDefaults → 表格样式（整表 + 本格命中的条件格式）→ 段落样式链（根祖先 → 自己）
    → 字符样式链（根祖先 → 自己）→ 直接格式 w:rPr

段落格式（ParaProps）：
    文档默认值 → 表格样式 → 段落样式链 → 编号级别（w:lvl/w:pPr）→ 直接格式 w:pPr

几个按 OOXML 规则处理、容易写错的点（依据 ECMA-376 第 1 部分第 17.7 节 Styles 与 17.3 节 Run /
Paragraph Properties；拿不准的地方在报告里单列）：

- **开关属性在样式里是「翻转」**：b / bCs / i / iCs / caps / smallCaps / strike / dstrike / outline /
  shadow / emboss / imprint / vanish 在**样式层**里写 true 时把继承到的值取反，写 false 时**不起作用**；
  只有**直接格式**才按 true / false 绝对设置。所以「字符样式里取消加粗」盖不掉段落样式的加粗，
  而直接格式可以。文档默认值是翻转的起点（绝对值）。
- 段落样式里的字符属性（w:style/w:rPr）对该样式的段落里的每个 run 都生效，与 run 有没有字符样式无关
  （字符样式逐属性覆盖它）。核对过 WordprocessingML 的 XSD：**w 命名空间里没有 w:defRPr 元素**
  （那是 DrawingML 表格样式的元素）；万一遇到，按所在层的「默认字符属性」并入、同层后写的优先，
  并计入 warnings。
- 逐属性继承：w:spacing 的 before / after / line、w:ind 的各缩进量、w:rFonts 的四个槽位、边框的各边
  都是独立属性——上层只写其中一项时，其余仍来自下层。制表位按位置合并（clear 清除下层的）。
- 同一个 w:rFonts 元素里某个槽位同时写了字体名和主题字体（ascii + asciiTheme）时**按字体名**；
  主题字体通过 theme 部件解析成实际字体名，解析不出时该槽位为 None 并写 warnings。
- 颜色 / 底纹 / 边框：文件里写的具体值（w:val / w:fill / w:color）优先——那是保存它的程序算好的结果；
  只有具体值缺失（auto / 没写）而留有主题色引用时才按主题色自己算。
- 文字填充（w14:textFill，Word 2010 起 / WPS 的「文本填充」）盖过 w:color：实色填充（w14:solidFill）按
  ``srgbClr / schemeClr / sysClr`` 及明暗修饰算出颜色，``RunProps.color`` 取填充色、``RunProps.text_fill`` 单独记一份；
  渐变 / 图案 / 无填充算不出颜色，按「不认识的元素」进 warnings（颜色检查据此不判通过）。
- 没写的属性保持 None，不替用户补默认值（宋体 / 五号之类）；docDefaults 的内容在
  ``FormatResolver.doc_defaults`` 里能看到。

解析器内部有缓存（同一样式组合只合并一次），13,000 段的文档里每个 run 只多做一次「读直接格式 + 查缓存」。
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import Any, Callable, Mapping, Optional

from backend.services.blind_check_docx.model import (
    Border,
    Color,
    DocDefaults,
    Fonts,
    Frame,
    ParaBorders,
    ParaProps,
    RunBorders,
    RunProps,
    Shading,
    TabStop,
    TableLook,
    Theme,
)
from backend.services.blind_check_docx.xmlutil import (
    W_B,
    W_BCS,
    W_BDR,
    W_CAPS,
    W_COLOR,
    W_CS,
    W_DEFRPR,
    W_DSTRIKE,
    W_EM,
    W_EMBOSS,
    W_FRAMEPR,
    W_HIGHLIGHT,
    W_ICS,
    W_I,
    W_IMPRINT,
    W_IND,
    W_KERN,
    W_NUMID,
    W_NUMPR,
    W_OUTLINE,
    W_OUTLINELVL,
    W_PBSDR,
    W_PPR,
    W_POSITION,
    W_RFONTS,
    W_RSTYLE,
    W_RPR,
    W_RTL,
    W_SHADOW,
    W_SHD,
    W_SMALLCAPS,
    W_SPACING,
    W_STRIKE,
    W_SZ,
    W_SZCS,
    W_STYLE,
    W_TAB,
    W_TABS,
    W_U,
    W_VAL,
    W_VANISH,
    W_VERTALIGN,
    W_WEBHIDDEN,
    W_W,
    attr_on_off,
    first_child,
    hex_color,
    local_name,
    on_off,
    qn,
    to_int,
    w,
)
from backend.services.blind_check_docx.xmlutil import NS_W14

ORIGIN_DEFAULTS = "docDefaults"
ORIGIN_DIRECT = "direct"

Pairs = tuple[tuple[str, Any], ...]


# ---------------------------------------------------------------------------
# 取值解析：w:rPr / w:pPr → 扁平的「属性名 → 值」字典
#
# 键名与 RunProps / ParaProps 的字段名一一对应；复合属性拆成带前缀的多个键
# （font_eastAsia、border_top、underline_color、first_line_chars …），合并时逐键覆盖即可。
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class FontRef:
    """一个字体槽位的取值：直接写的字体名，或主题字体引用（majorEastAsia / minorHAnsi …）。

    同一个元素里两者都写时按字体名；合并时上层槽位整体替换下层槽位。
    """

    name: Optional[str] = None
    theme: Optional[str] = None


# 在**样式层**里按「翻转」处理的开关属性（ECMA-376 的 toggle properties）
TOGGLE_KEYS: frozenset[str] = frozenset(
    {"bold", "bold_cs", "italic", "italic_cs", "caps", "small_caps", "strike", "double_strike",
     "outline", "shadow", "emboss", "imprint", "hidden"}
)

# 认识但没建进模型的属性元素（遇到时跳过，不算「未知」）
_RPR_SKIPPED = frozenset(
    {w("noProof"), w("snapToGrid"), w("effect"), w("fitText"), w("eastAsianLayout"), w("specVanish"),
     w("oMath"), w("rPrChange"), w("ins"), w("del"), w("moveFrom"), w("moveTo"), w("lang")}
)
_PPR_SKIPPED = frozenset({w("divId"), w("sectPr"), w("pPrChange"), w("rPr")})


def _clean(value: Optional[str]) -> Optional[str]:
    return (value.strip() or None) if value is not None else None


def _flag(key: str) -> Callable[[Any], Pairs]:
    def handler(element: Any) -> Pairs:
        return ((key, on_off(element)),)

    return handler


def _enum(key: str) -> Callable[[Any], Pairs]:
    def handler(element: Any) -> Pairs:
        value = element.get(W_VAL)
        return ((key, _clean(value)),) if _clean(value) is not None else ()

    return handler


def _int_value(key: str) -> Callable[[Any], Pairs]:
    def handler(element: Any) -> Pairs:
        value = to_int(element.get(W_VAL))
        return ((key, value),) if value is not None else ()

    return handler


# w:rFonts 的四个槽位：(字体名属性, 键, 主题字体属性)。Clark 名预先算好——热路径里每个 run 都要走一遍
_FONT_SLOT_ATTRS: tuple[tuple[str, str, str], ...] = (
    (w("ascii"), "font_ascii", w("asciiTheme")),
    (w("hAnsi"), "font_hAnsi", w("hAnsiTheme")),
    (w("eastAsia"), "font_eastAsia", w("eastAsiaTheme")),
    (w("cs"), "font_cs", w("cstheme")),
)
_FONT_HINT_ATTR = w("hint")


def _parse_fonts(element: Any) -> Pairs:
    pairs: list[tuple[str, Any]] = []
    for attr_name, key, theme_attr in _FONT_SLOT_ATTRS:
        raw_name = element.get(attr_name)
        raw_theme = element.get(theme_attr)
        if raw_name is None and raw_theme is None:
            continue
        name = _clean(raw_name) if raw_name is not None else None
        theme = _clean(raw_theme) if raw_theme is not None else None
        if name is not None or theme is not None:
            pairs.append((key, FontRef(name=name, theme=theme)))
    raw_hint = element.get(_FONT_HINT_ATTR)
    if raw_hint is not None:
        hint = _clean(raw_hint)
        if hint is not None:
            pairs.append(("font_hint", hint))
    return tuple(pairs)


def _color_of(value: Optional[str], element: Any, *, with_tint: bool) -> Optional[Color]:
    """颜色属性 → Color；auto → ``Color(auto=True)``；非法且没有主题色引用 → None（当作没写）。"""
    text = _clean(value)
    if text is None and element.get(w("themeColor")) is None:
        return None
    lowered = (text or "").lower()
    color = Color(
        rgb=None if lowered in ("", "auto") else hex_color(text),
        auto=lowered == "auto",
        theme_color=_clean(element.get(w("themeColor"))),
    )
    if with_tint:
        color = replace(color, theme_shade=_clean(element.get(w("themeShade"))),
                        theme_tint=_clean(element.get(w("themeTint"))))
    if color.rgb is None and not color.auto and color.theme_color is None:
        return None
    return color


def _parse_color(element: Any) -> Pairs:
    color = _color_of(element.get(W_VAL), element, with_tint=True)
    return (("color", color),) if color is not None else ()


def _parse_underline(element: Any) -> Pairs:
    pairs = _enum("underline")(element)
    color = _color_of(element.get(w("color")), element, with_tint=True)
    return pairs + ((("underline_color", color),) if color is not None else ())


# w14:textFill（文字填充，Word 2010 起、WPS 也写）。填充画在 w:color 的位置上：有填充时文字显示的是填充色
W14_VAL = qn(NS_W14, "val")
W14_TEXTFILL, W14_SOLIDFILL, W14_SRGBCLR, W14_SCHEMECLR, W14_SYSCLR, W14_LASTCLR = (
    qn(NS_W14, name) for name in ("textFill", "solidFill", "srgbClr", "schemeClr", "sysClr", "lastClr"))
#: 颜色上可按通道线性算出来的明暗修饰（ECMA-376 第 5 卷 20.1.10.3）：(元素名, 算法, 千分比)
W14_LUMMOD, W14_LUMOFF, W14_SHADE, W14_TINT = (qn(NS_W14, name) for name in ("lumMod", "lumOff", "shade", "tint"))
W14_ALPHA = qn(NS_W14, "alpha")
#: w14:schemeClr 的名字 → 主题配色里的键（tx1 / bg1 … 是 DrawingML 的叫法）
_W14_SCHEME_KEYS: dict[str, str] = {
    "tx1": "dk1", "bg1": "lt1", "tx2": "dk2", "bg2": "lt2", "dk1": "dk1", "lt1": "lt1", "dk2": "dk2", "lt2": "lt2",
    "hyperlink": "hlink", "followedhyperlink": "folHlink", "hlink": "hlink", "folhlink": "folHlink",
    **{"accent%d" % n: "accent%d" % n for n in range(1, 7)},
}


def _w14_modifiers(color_element: Any) -> Optional[tuple[tuple[str, int], ...]]:
    """颜色上的明暗修饰 → ((lumMod / lumOff / shade / tint, 千分比), …)，按文件里的顺序；有算不出来的修饰（色相 / 饱和度…）返回 None。
    透明度不影响「是什么颜色」，忽略。"""
    result: list[tuple[str, int]] = []
    for child in color_element:
        if child.tag == W14_ALPHA:
            continue
        if child.tag not in (W14_LUMMOD, W14_LUMOFF, W14_SHADE, W14_TINT):
            return None
        value = to_int(child.get(W14_VAL))
        if value is None:
            return None
        result.append((local_name(child.tag), value))
    return tuple(result)


def _w14_base(color_element: Any) -> tuple[Optional[Color], bool]:
    """w14:solidFill 里的颜色元素 → (基色, 是否认识)。基色可以是主题色引用（由 ``resolve_theme_color`` 算）。"""
    if color_element is None:
        return None, False
    if color_element.tag == W14_SRGBCLR:
        return Color(rgb=hex_color(color_element.get(W14_VAL))), True
    if color_element.tag == W14_SYSCLR:
        return Color(rgb=hex_color(color_element.get(W14_LASTCLR))), True
    if color_element.tag == W14_SCHEMECLR:
        name = _clean(color_element.get(W14_VAL))
        key = _W14_SCHEME_KEYS.get((name or "").strip().lower())
        return (Color(theme_color=key), key is not None)
    return None, False


def _parse_text_fill(element: Any, unknown: Optional[dict[str, int]] = None) -> Pairs:
    """w14:textFill 元素 → ``("text_fill", TextFill)``；不是实色填充、或颜色算不出来时记进 ``unknown`` 并返回空。"""
    solid = first_child(element, W14_SOLIDFILL)
    if solid is None:
        note_unknown(unknown, next(iter(element), element).tag if len(element) else W14_TEXTFILL)
        return ()
    color_element = next(iter(solid), None)
    base, known = _w14_base(color_element)
    modifiers = _w14_modifiers(color_element) if color_element is not None else ()
    if not known or base is None or (base.rgb is None and base.theme_color is None) or (
            color_element is not None and modifiers is None):
        note_unknown(unknown, color_element.tag if color_element is not None else W14_SOLIDFILL)
        return ()
    return (("text_fill", TextFill(base=base, modifiers=modifiers or ())),)


@dataclass(frozen=True)
class TextFill:
    """实色文字填充：基色 + 明暗修饰。``resolve`` 按文件里的顺序逐通道线性计算（与 Word 的做法一致），
    主题色算不出（没有主题部件）时返回 None。"""

    base: Color
    modifiers: tuple[tuple[str, int], ...] = ()

    def resolve(self, theme: Optional[Theme]) -> Optional[Color]:
        if self.base.rgb is not None:
            rgb: Optional[str] = self.base.rgb
        elif self.base.theme_color is not None:
            rgb = resolve_theme_color(theme, self.base.theme_color)
        else:
            rgb = None
        if rgb is None:
            return None
        channels = [int(rgb[i : i + 2], 16) for i in (0, 2, 4)]
        for kind, value in self.modifiers:
            ratio = value / 100000.0
            if kind in ("lumMod", "shade"):
                channels = [c * ratio for c in channels]
            elif kind == "lumOff":
                channels = [c + 255 * ratio for c in channels]
            else:  # tint：向白靠
                channels = [c + (255 - c) * ratio for c in channels]
        return Color(rgb="".join("%02X" % max(0, min(255, round(c))) for c in channels), auto=False)


def _parse_shading(element: Any) -> Pairs:
    value = element.get(W_VAL)
    return (
        (
            "shading",
            Shading(
                val=_clean(value) or "clear",
                color=hex_color(element.get(w("color"))),
                fill=hex_color(element.get(w("fill"))),
                theme_fill=_clean(element.get(w("themeFill"))),
                theme_fill_shade=_clean(element.get(w("themeFillShade"))),
                theme_fill_tint=_clean(element.get(w("themeFillTint"))),
            ),
        ),
    )


# 供表格 / 单元格属性解析复用（同一个 w:shd / w:bdr 家族元素在 tcPr、tblPr 里也有）
def parse_shading(element: Any) -> Optional[Shading]:
    """w:shd 元素 → Shading。"""
    return _parse_shading(element)[0][1] if element is not None else None


def parse_border(element: Any) -> Optional[Border]:
    """单条边框元素 → Border。"""
    return _parse_border(element) if element is not None else None


def parse_border_sides(element: Any, sides: tuple[str, ...]) -> dict[str, Border]:
    """带边的边框容器 → ``{边名: Border}``（只含出现的边；边名不带前缀：top / insideH …）。"""
    if element is None:
        return {}
    return {key[len("border_"):]: value for key, value in _sides(element, sides)}


def _parse_border(element: Any) -> Border:
    raw = element.get(W_VAL)
    shadow = element.get(w("shadow"))
    return Border(
        val=_clean(raw),
        size=to_int(element.get(w("sz"))),
        color=hex_color(element.get(w("color"))),
        theme_color=_clean(element.get(w("themeColor"))),
        space=to_int(element.get(w("space"))),
        shadow=on_off(element, w("shadow")) if shadow is not None else None,
    )


def _sides(element: Any, sides: tuple[str, ...]) -> Pairs:
    """带边的边框容器（w:pBdr / w:tcBorders / w:tblBorders …）→ 每条边一个 ``border_<边>`` 键。"""
    pairs: list[tuple[str, Any]] = []
    for child in element:
        if isinstance(child.tag, str):
            name = child.tag.rsplit("}", 1)[-1]
            if name in sides:
                pairs.append(("border_" + name, _parse_border(child)))
    return tuple(pairs)


def _parse_run_border(element: Any) -> Pairs:
    """字符边框 w:bdr：它自己就是一条 CT_Border（四边同一个样式），没有 top / left 子元素。"""
    border = _parse_border(element)
    return tuple(("border_%s" % side, border) for side in ("top", "left", "bottom", "right"))


def _parse_numpr(element: Any) -> Pairs:
    pairs: list[tuple[str, Any]] = []
    num_el = first_child(element, W_NUMID)
    ilvl_el = first_child(element, w("ilvl"))
    num_id = to_int(num_el.get(W_VAL)) if num_el is not None else None
    ilvl = to_int(ilvl_el.get(W_VAL)) if ilvl_el is not None else None
    if num_id is not None:
        pairs.append(("num_id", num_id))
    if ilvl is not None:
        pairs.append(("ilvl", ilvl))
    return tuple(pairs)


def _parse_para_spacing(element: Any) -> Pairs:
    pairs: list[tuple[str, Any]] = []
    for attr_name, key in (
        ("before", "space_before"), ("beforeLines", "space_before_lines"),
        ("after", "space_after"), ("afterLines", "space_after_lines"), ("line", "line"),
    ):
        value = to_int(element.get(w(attr_name)))
        if value is not None:
            pairs.append((key, value))
    for attr_name, key in (("beforeAutospacing", "space_before_auto"), ("afterAutospacing", "space_after_auto")):
        if element.get(w(attr_name)) is not None:
            pairs.append((key, on_off(element, w(attr_name))))
    rule = _clean(element.get(w("lineRule")))
    if rule is not None:
        pairs.append(("line_rule", rule))
    return tuple(pairs)


#: ``w:ind`` 里按「字符」写的四个属性（百分之一字符）
_IND_CHAR_KEYS: frozenset[str] = frozenset(("indent_left_chars", "indent_right_chars", "first_line_chars", "hanging_chars"))


def _parse_ind(element: Any) -> Pairs:
    """``w:ind`` 的属性 → 键值对。

    「字符」值（``*Chars``）为 **0** 表示这一层的这项缩进不用字符单位，改按同一处（或下层）的缇值算——这是 Word 的
    行为（MS Word 16 / WPS 实测：``firstLineChars="0" w:firstLine="560"`` 读出 28 磅），WPS 按厘米设置缩进时就是这么写的
    （用户反馈的 217 段误报即此）。所以值为 0 时解析成**键在、值为 None**：合并时照样盖掉下层的字符值，判定时走缇值。
    """
    pairs: list[tuple[str, Any]] = []
    for attr_name, fallback, key in (
        ("left", "start", "indent_left"), ("right", "end", "indent_right"),
        ("firstLine", None, "first_line_indent"), ("hanging", None, "hanging_indent"),
        ("leftChars", "startChars", "indent_left_chars"), ("rightChars", "endChars", "indent_right_chars"),
        ("firstLineChars", None, "first_line_chars"), ("hangingChars", None, "hanging_chars"),
    ):
        value = to_int(element.get(w(attr_name)))
        if value is None and fallback is not None:
            value = to_int(element.get(w(fallback)))
        if value is not None:
            pairs.append((key, None if value == 0 and key in _IND_CHAR_KEYS else value))
    return tuple(pairs)


def _parse_tabs(element: Any) -> Pairs:
    stops: list[tuple[int, str, Optional[str]]] = []
    for tab in element:
        if tab.tag != W_TAB:
            continue
        pos = to_int(tab.get(w("pos")))
        kind = _clean(tab.get(W_VAL))
        if pos is None or kind is None:
            continue
        stops.append((pos, kind, _clean(tab.get(w("leader")))))
    return (("tabs", tuple(stops)),)


def _parse_frame(element: Any) -> Pairs:
    return (
        (
            "frame",
            Frame(
                width=to_int(element.get(W_W)),
                height=to_int(element.get(w("h"))),
                drop_cap=_clean(element.get(w("dropCap"))),
                lines=to_int(element.get(w("lines"))),
                wrap=_clean(element.get(w("wrap"))),
                h_anchor=_clean(element.get(w("hAnchor"))),
                v_anchor=_clean(element.get(w("vAnchor"))),
                x=to_int(element.get(w("x"))),
                y=to_int(element.get(w("y"))),
                x_align=_clean(element.get(w("xAlign"))),
                y_align=_clean(element.get(w("yAlign"))),
                h_space=to_int(element.get(w("hSpace"))),
                v_space=to_int(element.get(w("vSpace"))),
                h_rule=_clean(element.get(w("hRule"))),
            ),
        ),
    )


def _parse_cnf(element: Any) -> Pairs:
    """w:cnfStyle：本段 / 本格对表格样式条件格式的开关覆盖（哪几条生效）。"""
    flags: list[tuple[str, bool]] = []
    for name, _value in element.attrib.items():
        flags.append((name.rsplit("}", 1)[-1], on_off(element, name)))
    return (("cnf_style", tuple(flags)),)


def _build_rpr_dispatch() -> dict[str, Callable[[Any], Pairs]]:
    table: dict[str, Callable[[Any], Pairs]] = {}
    for tag, key in (
        (W_B, "bold"), (W_BCS, "bold_cs"), (W_I, "italic"), (W_ICS, "italic_cs"), (W_CAPS, "caps"),
        (W_SMALLCAPS, "small_caps"), (W_STRIKE, "strike"), (W_DSTRIKE, "double_strike"),
        (W_OUTLINE, "outline"), (W_SHADOW, "shadow"), (W_EMBOSS, "emboss"), (W_IMPRINT, "imprint"),
        (W_VANISH, "hidden"), (W_WEBHIDDEN, "web_hidden"), (W_RTL, "rtl"), (W_CS, "complex_script"),
    ):
        table[tag] = _flag(key)
    for tag, key in ((W_VERTALIGN, "vert_align"), (W_EM, "emphasis"), (W_HIGHLIGHT, "highlight"),
                     (W_RSTYLE, "r_style")):
        table[tag] = _enum(key)
    for tag, key in (
        (W_SZ, "size"), (W_SZCS, "size_cs"), (W_SPACING, "char_spacing"), (W_W, "char_scale"),
        (W_KERN, "kern"), (W_POSITION, "position"),
    ):
        table[tag] = _int_value(key)
    table[W_RFONTS] = _parse_fonts
    table[W_COLOR] = _parse_color
    table[W_SHD] = _parse_shading
    table[W_U] = _parse_underline
    table[W_BDR] = _parse_run_border
    return table


def _build_ppr_dispatch() -> dict[str, Callable[[Any], Pairs]]:
    table: dict[str, Callable[[Any], Pairs]] = {}
    for name, key in (
        ("keepNext", "keep_next"), ("keepLines", "keep_lines"), ("pageBreakBefore", "page_break_before"),
        ("widowControl", "widow_control"), ("suppressLineNumbers", "suppress_line_numbers"),
        ("suppressAutoHyphens", "suppress_auto_hyphens"), ("kinsoku", "kinsoku"), ("wordWrap", "word_wrap"),
        ("overflowPunct", "overflow_punct"), ("topLinePunct", "top_line_punct"),
        ("autoSpaceDE", "auto_space_de"), ("autoSpaceDN", "auto_space_dn"), ("bidi", "bidi"),
        ("adjustRightInd", "adjust_right_ind"), ("snapToGrid", "snap_to_grid"),
        ("contextualSpacing", "contextual_spacing"), ("mirrorIndents", "mirror_indents"),
        ("suppressOverlap", "suppress_overlap"),
    ):
        table[w(name)] = _flag(key)
    for name, key in (
        ("jc", "alignment"), ("textDirection", "text_direction"), ("textAlignment", "text_alignment"),
        ("textboxTightWrap", "textbox_tight_wrap"), ("pStyle", "p_style"),
    ):
        table[w(name)] = _enum(key)
    table[W_OUTLINELVL] = _int_value("outline_level")
    table[W_NUMPR] = _parse_numpr
    table[W_PBSDR] = lambda element: _sides(element, ("top", "left", "bottom", "right", "between", "bar"))
    table[W_SHD] = _parse_shading
    table[W_TABS] = _parse_tabs
    table[W_SPACING] = _parse_para_spacing
    table[W_IND] = _parse_ind
    table[W_FRAMEPR] = _parse_frame
    table[w("cnfStyle")] = _parse_cnf
    return table


_RPR_HANDLERS = _build_rpr_dispatch()
_PPR_HANDLERS = _build_ppr_dispatch()


def note_unknown(unknown: Optional[dict[str, int]], tag: Any) -> None:
    if unknown is not None and isinstance(tag, str):
        unknown[tag] = unknown.get(tag, 0) + 1


def parse_rpr(rpr: Any, unknown: Optional[dict[str, int]] = None) -> dict[str, Any]:
    """w:rPr 元素 → 字符属性字典（键见 RunProps 字段名，另有 r_style）。``unknown`` 用来累计不认识的元素。"""
    result: dict[str, Any] = {}
    if rpr is None:
        return result
    deferred: list[dict[str, Any]] = []
    for child in rpr:
        if child.tag == W14_TEXTFILL:
            # 文字填充：只有实色填充算得出来颜色；渐变 / 图案 / 无填充记成「不认识」，颜色检查据此不判通过
            filled = _parse_text_fill(child, unknown)
            if filled:
                result.update(filled)
            continue
        handler = _RPR_HANDLERS.get(child.tag)
        if handler is None:
            if child.tag in _RPR_SKIPPED:
                continue
            if child.tag == W_DEFRPR:
                # WordprocessingML 里本不该有它；按「本层默认字符属性」并入，本层后写的优先
                deferred.append(parse_rpr(child, unknown))
                note_unknown(unknown, child.tag)
                continue
            note_unknown(unknown, child.tag)
            continue
        for key, value in handler(child):
            result[key] = value
    for layer in deferred:
        for key, value in layer.items():
            result.setdefault(key, value)
    return result


def parse_ppr(ppr: Any, unknown: Optional[dict[str, int]] = None) -> dict[str, Any]:
    """w:pPr 元素 → 段落属性字典（键见 ParaProps 字段名，另有 p_style / cnf_style）。

    段落标记的 w:rPr（段落自己的字符格式）与 w:sectPr 不在这里：前者见 FormatResolver.mark_format，
    后者由 loader 直接读。``tabs`` 键是这一层的制表位（``(位置, 种类, 前导符)`` 的元组）。
    """
    result: dict[str, Any] = {}
    if ppr is None:
        return result
    for child in ppr:
        handler = _PPR_HANDLERS.get(child.tag)
        if handler is None:
            if child.tag not in _PPR_SKIPPED:
                note_unknown(unknown, child.tag)
            continue
        for key, value in handler(child):
            if key == "tabs":
                # 一个 pPr 只有一个 w:tabs：这里摊平成「一层」，合并时再把各层摞起来
                result["tabs"] = result.get("tabs", ()) + value
            else:
                result[key] = value
    return result


# w:tblLook 位掩码里各个选项所在的位（按 Word 2007 常见的 val 组合反推：0420 = 首行 + 无竖向条纹，
# 04A0 = 首行 + 首列 + 无竖向条纹，0520 = 首行 + 末行 + 无竖向条纹）
_TBL_LOOK_BITS = (
    ("first_row", 0x0400), ("last_row", 0x0100), ("first_col", 0x0080),
    ("last_col", 0x0040), ("no_h_band", 0x0200), ("no_v_band", 0x0020),
)


def parse_table_look(element: Any) -> TableLook:
    """w:tblLook → TableLook。属性写了的按属性（没写的选项 = 没启用）；只写了 w:val 位掩码（Word 2007 写法）时按位拆。"""
    if element is None:
        return TableLook()
    attrs = (
        ("first_row", "firstRow"), ("last_row", "lastRow"), ("first_col", "firstColumn"),
        ("last_col", "lastColumn"), ("no_h_band", "noHBand"), ("no_v_band", "noVBand"),
    )
    if any(element.get(w(attr)) is not None for _key, attr in attrs):
        return TableLook(**{key: attr_on_off(element, w(attr)) is True for key, attr in attrs})
    # Word 2007 只写 w:val 位掩码，按十六进制写（0420 / 04A0 …）；"0" 两种进制都是 0
    text = (element.get(W_VAL) or "").strip()
    try:
        mask = int(text, 16) if text else None
    except ValueError:
        mask = None
    if mask is None:
        return TableLook()
    return TableLook(**{key: bool(mask & bit) for key, bit in _TBL_LOOK_BITS})


# ---------------------------------------------------------------------------
# 样式表
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class StyleDef:
    """一个 w:style。``ppr`` / ``rpr`` 是样式里的段落 / 字符属性元素；``conditional`` 是表格样式的
    条件格式（w:tblStylePr），键是条件类型（firstRow / band1Horz …）。"""

    style_id: str
    name: Optional[str] = None
    style_type: Optional[str] = None  # paragraph / character / table / numbering
    based_on: Optional[str] = None
    next_style: Optional[str] = None
    link: Optional[str] = None
    is_default: bool = False
    ppr: Any = field(default=None, repr=False, compare=False)
    rpr: Any = field(default=None, repr=False, compare=False)
    tblpr: Any = field(default=None, repr=False, compare=False)
    tcpr: Any = field(default=None, repr=False, compare=False)
    conditional: Mapping[str, Any] = field(default_factory=dict, repr=False, compare=False)
    table_look: Optional[TableLook] = None  # 表格样式自带的样式选项（表格没写 w:tblLook 时用它）
    num_id: Optional[int] = None  # 编号样式（type=numbering）带的 numId


class StyleTable:
    """w:styles 部件里的全部样式。没有 styles 部件时是空表（只有文档默认值可依）。"""

    def __init__(self, root: Any) -> None:
        self.styles: dict[str, StyleDef] = {}
        self.default_paragraph_id: Optional[str] = None
        self.default_character_id: Optional[str] = None
        self.default_table_id: Optional[str] = None
        self._chain_cache: dict[Optional[str], tuple[StyleDef, ...]] = {}
        for style in root if root is not None else ():
            if style.tag != W_STYLE:
                continue
            style_id = style.get(w("styleId"))
            if not style_id:
                continue
            name_el = first_child(style, w("name"))
            based_el = first_child(style, w("basedOn"))
            next_el = first_child(style, w("next"))
            link_el = first_child(style, w("link"))
            ppr = first_child(style, W_PPR)
            rpr = first_child(style, W_RPR)
            tblpr = first_child(style, w("tblPr"))
            style_type = style.get(w("type"))
            num_id = None
            if style_type == "numbering" and ppr is not None:
                num_el = first_child(first_child(ppr, W_NUMPR), W_NUMID)
                num_id = to_int(num_el.get(W_VAL)) if num_el is not None else None
            conditional: dict[str, Any] = {}
            for child in style:
                # 条件格式的类型写在 w:type（OOXML 规范：firstRow / band1Horz / neCell …）；
                # 以前只读 w:val，真实文档的条件格式（首行底纹、隔行底纹、条件边框）全被漏掉（任务 17 发现，2026-12-18 修）。
                # w:val 仍然兼容：早先的测试夹具是这么写的
                if child.tag == w("tblStylePr"):
                    kind = child.get(w("type")) or child.get(W_VAL)
                    if kind:
                        conditional[kind] = child
            name_value = name_el.get(W_VAL) if name_el is not None else None
            definition = StyleDef(
                style_id=style_id,
                name=_clean(name_value),
                style_type=style_type,
                based_on=_clean(based_el.get(W_VAL)) if based_el is not None else None,
                next_style=_clean(next_el.get(W_VAL)) if next_el is not None else None,
                link=_clean(link_el.get(W_VAL)) if link_el is not None else None,
                # w:default 是可有可无的属性：没写的样式不是默认样式（不能套 on_off 的「没写即开」）
                is_default=attr_on_off(style, w("default")) is True,
                ppr=ppr,
                rpr=rpr,
                tblpr=tblpr,
                tcpr=first_child(style, w("tcPr")),
                conditional=conditional,
                table_look=parse_table_look(first_child(tblpr, w("tblLook"))) if tblpr is not None else None,
                num_id=num_id,
            )
            self.styles[style_id] = definition
            if definition.is_default:
                if style_type == "paragraph" and self.default_paragraph_id is None:
                    self.default_paragraph_id = style_id
                elif style_type == "character" and self.default_character_id is None:
                    self.default_character_id = style_id
                elif style_type == "table" and self.default_table_id is None:
                    self.default_table_id = style_id

    def get(self, style_id: Optional[str]) -> Optional[StyleDef]:
        return self.styles.get(style_id) if style_id is not None else None

    def name_of(self, style_id: Optional[str]) -> Optional[str]:
        definition = self.get(style_id)
        return definition.name if definition is not None else None

    def by_name(self, name: str) -> Optional[StyleDef]:
        for definition in self.styles.values():
            if definition.name == name:
                return definition
        return None

    def chain(self, style_id: Optional[str]) -> tuple[StyleDef, ...]:
        """样式链：根祖先在前、自己在后。没定义的样式 id 返回空元组；basedOn 成环时在重复处截断。"""
        cached = self._chain_cache.get(style_id)
        if cached is not None:
            return cached
        chain: list[StyleDef] = []
        seen: set[str] = set()
        current = style_id
        while current is not None and current not in seen:
            definition = self.styles.get(current)
            if definition is None:
                break
            seen.add(current)
            chain.append(definition)
            current = definition.based_on
        chain.reverse()
        result = tuple(chain)
        self._chain_cache[style_id] = result
        return result

    def __len__(self) -> int:
        return len(self.styles)

    def __contains__(self, style_id: object) -> bool:
        return style_id in self.styles


# ---------------------------------------------------------------------------
# 主题：字体与颜色
# ---------------------------------------------------------------------------

# 语言 → 主题字体里的文种（a:font/@script）。东亚主题字体（eastAsiaTheme）在主题没写 a:ea 时按这个文种取。
_LANG_SCRIPT: dict[str, str] = {
    "zh": "Hans", "zh-cn": "Hans", "zh-sg": "Hans", "zh-my": "Hans", "zh-hans": "Hans",
    "zh-tw": "Hant", "zh-hk": "Hant", "zh-mo": "Hant", "zh-hant": "Hant",
    "ja": "Jpan", "ko": "Hang", "th": "Thai", "vi": "Viet", "lo": "Laoo", "km": "Khmr", "my": "Mymr",
    "bo": "Tibt", "mn": "Mong", "mn-mn": "Cyrl", "ug": "Arab",
    "ar": "Arab", "fa": "Arab", "ur": "Arab", "ps": "Arab", "he": "Hebr", "yi": "Hebr", "syr": "Syrc",
    "hi": "Deva", "mr": "Deva", "ne": "Deva", "bn": "Beng", "ta": "Taml", "te": "Telu", "kn": "Knda",
    "ml": "Mlym", "gu": "Gujr", "pa": "Guru", "or": "Orya", "si": "Sinh", "ka": "Geor", "hy": "Armn",
    "am": "Ethi",
}


def east_asian_script(lang: Optional[str]) -> Optional[str]:
    """语言标记（zh-CN / ja / zh-TW …）→ 主题字体里的文种（Hans / Jpan / Hant …）；认不出返回 None。"""
    if not lang:
        return None
    key = lang.strip().lower().replace("_", "-")
    if key in _LANG_SCRIPT:
        return _LANG_SCRIPT[key]
    return _LANG_SCRIPT.get(key.split("-", 1)[0])


# w:color/@w:themeColor 的名字 → 主题配色里的键
_THEME_COLOR_KEYS: dict[str, str] = {
    "background1": "lt1", "text1": "dk1", "background2": "lt2", "text2": "dk2",
    "dark1": "dk1", "light1": "lt1", "dark2": "dk2", "light2": "lt2",
    "hyperlink": "hlink", "followedhyperlink": "folhlink",
}


def apply_shade_tint(rgb: str, shade: Optional[str], tint: Optional[str]) -> str:
    """按 ECMA-376 对 themeShade / themeTint 的定义逐通道线性计算（shade 变暗、tint 向白靠）。

    Word 自己保存时用的是它传统色板的算法，个别色阶可能与这里差几个单位；所以只在文件没写具体颜色时才用它。
    """
    channels = [int(rgb[i : i + 2], 16) for i in (0, 2, 4)]

    def _hex(value: Optional[str]) -> Optional[int]:
        try:
            return int(value, 16) if value else None
        except ValueError:
            return None

    shade_value = _hex(shade)
    if shade_value is not None:
        channels = [round(c * shade_value / 255) for c in channels]
    tint_value = _hex(tint)
    if tint_value is not None:
        channels = [round(c + (255 - c) * tint_value / 255) for c in channels]
    return "".join("%02X" % max(0, min(255, c)) for c in channels)


def resolve_theme_color(
    theme: Optional[Theme],
    color_name: Optional[str],
    shade: Optional[str] = None,
    tint: Optional[str] = None,
) -> Optional[str]:
    """主题色名（accent1 / text1 / background1 …）+ 明暗 → ``RRGGBB``；没有主题或该颜色时返回 None。"""
    if theme is None or not color_name or not theme.colors:
        return None
    key = color_name.strip().lower()
    rgb = theme.colors.get(_THEME_COLOR_KEYS.get(key, key))
    if rgb is None:
        return None
    return apply_shade_tint(rgb, shade, tint)


def theme_font_name(
    theme: Optional[Theme], theme_class: Optional[str], script: Optional[str]
) -> tuple[Optional[str], Optional[str]]:
    """主题字体类（majorEastAsia / minorHAnsi / majorBidi …）→ ``(实际字体名, 解析不出的原因)``。

    - xxxAscii / xxxHAnsi → latin 字体；
    - xxxBidi → cs 字体，cs 没写时退到 latin（Office 主题的常态，不算解析失败）；
    - xxxEastAsia → a:ea 字体；a:ea 为空时按东亚文种（script，如 Hans）取；都取不到退到 latin 并给出原因。
    没有主题部件、或主题里没有这一组字体时也给原因。
    """
    if theme is None:
        return None, "文档没有主题部件"
    lowered = (theme_class or "").lower()
    group = theme.major if lowered.startswith("major") else theme.minor if lowered.startswith("minor") else None
    if group is None:
        return None, "主题里没有「%s」这组字体" % (theme_class or "（空）")
    if "eastasia" in lowered:
        if group.ea:
            return group.ea, None
        if script and group.scripts.get(script):
            return group.scripts[script], None
        if group.latin is None:
            return None, "主题的东亚字体没有按文种 %s 给出" % (script or "（未知）")
        return group.latin, "主题没给%s东亚字体（文种 %s），已退到西文字体「%s」" % (
            "标题" if lowered.startswith("major") else "正文", script or "未知", group.latin)
    if "bidi" in lowered:
        return group.cs or group.latin, None
    return group.latin, None


# ---------------------------------------------------------------------------
# 有效格式解析器
# ---------------------------------------------------------------------------


def _apply_absolute(merged: dict[str, Any], sources: dict[str, str], layer: Mapping[str, Any], origin: str) -> None:
    """按绝对值套一层（文档默认值、编号级别、直接格式）：逐键覆盖。"""
    for key, value in layer.items():
        if key == "tabs":
            merged["tabs"] = merged.get("tabs", ()) + (value,)
        else:
            merged[key] = value
        sources[key] = origin


def _apply_style_layer(merged: dict[str, Any], sources: dict[str, str], layer: Mapping[str, Any], origin: str) -> None:
    """套一层**样式**：开关属性写 true 翻转、写 false 不起作用；其余逐键覆盖。"""
    for key, value in layer.items():
        if key in TOGGLE_KEYS:
            if value:
                merged[key] = not merged.get(key, False)
                sources[key] = origin
            continue
        if key == "tabs":
            merged["tabs"] = merged.get("tabs", ()) + (value,)
        else:
            merged[key] = value
        sources[key] = origin


def _merge_tabs(layers: Any) -> tuple[TabStop, ...]:
    stops: dict[int, TabStop] = {}
    for layer in layers or ():
        for pos, kind, leader in layer:
            if kind == "clear":
                stops.pop(pos, None)
            else:
                stops[pos] = TabStop(kind=kind, pos=pos, leader=leader)
    return tuple(stops[pos] for pos in sorted(stops))


_RUN_BORDER_KEYS = ("border_top", "border_left", "border_bottom", "border_right")
_PARA_BORDER_KEYS = _RUN_BORDER_KEYS + ("border_between", "border_bar")

#: 表格样式条件格式的应用顺序（后应用的覆盖先应用的；与 ST_TblStyleOverrideType 的枚举顺序一致）
CONDITIONAL_ORDER: tuple[str, ...] = (
    "firstRow", "lastRow", "firstCol", "lastCol", "band1Vert", "band2Vert", "band1Horz", "band2Horz",
    "neCell", "nwCell", "seCell", "swCell",
)


def table_style_key(style_id: Optional[str], conditionals: tuple[str, ...]) -> Optional[tuple]:
    """段落所在格的表格样式上下文键：``(表格样式 id, 命中的条件格式)``；表格没有样式时为 None。"""
    return (style_id, conditionals) if style_id else None


@dataclass(frozen=True)
class ParaContext:
    """一个段落的样式上下文（同一样式组合只算一次）：有效段落格式 + 该段 run 的继承底子。"""

    key: tuple
    style_id: Optional[str]
    style_name: Optional[str]
    style_chain: tuple[str, ...]
    table_key: Optional[tuple]
    props: ParaProps
    prop_sources: Mapping[str, str]
    run_base: Mapping[str, Any]  # 不含直接格式、不含字符样式的继承字符属性
    run_base_sources: Mapping[str, str]
    run_base_key: tuple


class FormatResolver:
    """有效格式的解析器（带缓存）。装载期由 loader 调用，装完后供 ``Paragraph.run_layers`` 等按需查询。"""

    def __init__(
        self,
        styles: Optional[StyleTable] = None,
        theme: Optional[Theme] = None,
        numbering: Any = None,
        doc_defaults_rpr: Any = None,
        doc_defaults_ppr: Any = None,
        east_asian_lang: Optional[str] = None,
        warn: Optional[Callable[[str], None]] = None,
    ) -> None:
        self.styles = styles if styles is not None else StyleTable(None)
        self.theme = theme
        self.numbering = numbering
        self.east_asian_lang = east_asian_lang
        self._warn = warn
        self._warned: set[tuple] = set()
        self.unknown: dict[str, int] = {}  # 不认识的属性元素 → 次数（由 loader 汇总进 warnings）
        self._defaults_rpr_element = doc_defaults_rpr
        self._defaults_ppr_element = doc_defaults_ppr
        self._defaults_run = parse_rpr(doc_defaults_rpr, self.unknown)
        self._defaults_para = parse_ppr(doc_defaults_ppr, self.unknown)
        self._east_asian_script = east_asian_script(east_asian_lang)
        self._style_ppr_parsed: dict[str, dict[str, Any]] = {}
        self._style_rpr_parsed: dict[str, dict[str, Any]] = {}
        self._table_cache: dict[tuple, tuple[tuple[dict[str, Any], str], ...]] = {}
        self._para_style_cache: dict[tuple, tuple[dict[str, Any], dict[str, str]]] = {}
        self._run_style_cache: dict[tuple, tuple[dict[str, Any], dict[str, str], tuple]] = {}
        self._para_cache: dict[tuple, ParaContext] = {}
        self._run_cache: dict[tuple, tuple[RunProps, dict[str, str]]] = {}
        self._mark_cache: dict[tuple, RunProps] = {}
        self._theme_font_cache: dict[tuple, Optional[str]] = {}
        self.doc_defaults = DocDefaults(
            present=doc_defaults_rpr is not None or doc_defaults_ppr is not None,
            run_props=self._build_run(self._defaults_run),
            para_props=self._build_para(self._defaults_para, None, None, None),
            rpr=doc_defaults_rpr,
            ppr=doc_defaults_ppr,
        )

    # -- 对外：装载期调用 -----------------------------------------------------------------

    def paragraph_context(self, ppr: Any, direct: Mapping[str, Any], table_key: Optional[tuple]) -> ParaContext:
        """算一个段落的样式上下文。``direct`` 是 parse_ppr(ppr) 的结果。"""
        style_id = direct.get("p_style")
        if style_id is not None and style_id not in self.styles:
            self._warn_once(("style", style_id), "段落样式「%s」在样式表里没有定义，已按默认段落样式解析" % style_id)
            style_id = None
        if style_id is None:
            style_id = self.styles.default_paragraph_id
        style_key = (style_id, table_key)
        base, base_sources = self._style_para_layers(style_key)
        num_id = direct.get("num_id", base.get("num_id"))
        if num_id == 0:
            num_id = None
        ilvl = direct.get("ilvl", base.get("ilvl"))
        if num_id is not None and ilvl is None:
            ilvl = 0
        key = (style_key, num_id, ilvl, tuple(direct.items()))
        context = self._para_cache.get(key)
        if context is None:
            context = self._build_para_context(key, style_id, table_key, base, base_sources, direct, num_id, ilvl)
            self._para_cache[key] = context
        return context

    def run_format(
        self, context: ParaContext, char_style_id: Optional[str], direct: Mapping[str, Any]
    ) -> tuple[RunProps, dict[str, str]]:
        """算一个 run 的有效字符格式。``direct`` 是 parse_rpr(该 run 的 w:rPr) 的结果。

        返回 ``(格式, 每个属性来自哪一层)``。
        """
        if char_style_id is not None and char_style_id not in self.styles:
            self._warn_once(("style", char_style_id), "字符样式「%s」在样式表里没有定义，已忽略" % char_style_id)
            char_style_id = None
        if char_style_id is None:
            inherited, sources, inherited_key = context.run_base, context.run_base_sources, context.run_base_key
        else:
            inherited, sources, inherited_key = self._run_style(context.style_id, context.table_key, char_style_id)
        cache_key = (inherited_key, tuple(direct.items()) if direct else None)
        hit = self._run_cache.get(cache_key)
        if hit is None:
            merged = dict(inherited)
            merged_sources = dict(sources)
            _apply_absolute(merged, merged_sources, direct, ORIGIN_DIRECT)
            hit = (self._build_run(merged), merged_sources)
            self._run_cache[cache_key] = hit
        return hit

    def mark_format(self, context: ParaContext, ppr: Any) -> RunProps:
        """段落标记（w:pPr/w:rPr）的有效字符格式——空段落的「段落格式」看这个。"""
        direct = parse_rpr(first_child(ppr, W_RPR) if ppr is not None else None, self.unknown)
        cache_key = (context.run_base_key, "mark", tuple(direct.items()))
        props = self._mark_cache.get(cache_key)
        if props is None:
            merged = dict(context.run_base)
            _apply_absolute(merged, {}, direct, ORIGIN_DIRECT)
            props = self._build_run(merged)
            self._mark_cache[cache_key] = props
        return props

    # -- 对外：装完后按需查询 -------------------------------------------------------------

    def theme_font(self, theme_class: Optional[str]) -> Optional[str]:
        """主题字体类 → 实际字体名（解析不出为 None，并写一次 warning）。"""
        key = (theme_class, self._east_asian_script)
        if key not in self._theme_font_cache:
            name, reason = theme_font_name(self.theme, theme_class, self._east_asian_script)
            if reason:
                # 没有主题部件时只提示一次；按文种 / 字体组缺字体时各提示一次
                self._warn_once(
                    ("theme-font", theme_class if self.theme is not None else None),
                    "主题字体 %s 没有解析出实际字体名：%s" % (theme_class, reason))
            self._theme_font_cache[key] = name
        return self._theme_font_cache[key]

    def run_layers(self, paragraph: Any, run: Any) -> tuple[tuple[str, Any], ...]:
        """由低到高列出某个 run 字符格式的原始层：``(来源, w:rPr 元素或 None)``。"""
        style_id = paragraph.style_id if paragraph.style_id is not None else self.styles.default_paragraph_id
        table_key = self._table_key_of(paragraph)
        layers: list[tuple[str, Any]] = [(ORIGIN_DEFAULTS, self._defaults_rpr_element)]
        if table_key is not None:
            layers.extend(self._table_layer_elements(table_key, W_RPR))
        for definition in self.styles.chain(style_id):
            layers.append(("para-style:%s" % definition.style_id, definition.rpr))
        if run.char_style_id is not None:
            for definition in self.styles.chain(run.char_style_id):
                layers.append(("char-style:%s" % definition.style_id, definition.rpr))
        layers.append((ORIGIN_DIRECT, first_child(run.element, W_RPR) if run.element is not None else None))
        return tuple(layers)

    def para_layers(self, paragraph: Any) -> tuple[tuple[str, Any], ...]:
        """由低到高列出某个段落段落格式的原始层：``(来源, w:pPr 元素或 None)``。"""
        style_id = paragraph.style_id if paragraph.style_id is not None else self.styles.default_paragraph_id
        layers: list[tuple[str, Any]] = [(ORIGIN_DEFAULTS, self._defaults_ppr_element)]
        table_key = self._table_key_of(paragraph)
        if table_key is not None:
            layers.extend(self._table_layer_elements(table_key, W_PPR))
        for definition in self.styles.chain(style_id):
            layers.append(("para-style:%s" % definition.style_id, definition.ppr))
        level = paragraph.props.numbering_level if paragraph.props is not None else None
        if level is not None:
            layers.append(("numbering:%s/%s" % (paragraph.props.num_id, paragraph.props.ilvl), level.ppr_element))
        layers.append((ORIGIN_DIRECT, paragraph.ppr))
        return tuple(layers)

    # -- 内部：缓存键与小工具 -------------------------------------------------------------

    def _warn_once(self, key: tuple, message: str) -> None:
        if key in self._warned:
            return
        self._warned.add(key)
        if self._warn is not None:
            self._warn(message)

    def _table_key_of(self, paragraph: Any) -> Optional[tuple]:
        cell = paragraph.cell
        table = cell.table if cell is not None else None
        style_id = table.style_id if table is not None else None
        return table_style_key(style_id, cell.conditionals if cell is not None else ())

    def _style_ppr(self, definition: StyleDef) -> dict[str, Any]:
        parsed = self._style_ppr_parsed.get(definition.style_id)
        if parsed is None:
            parsed = parse_ppr(definition.ppr, self.unknown)
            self._style_ppr_parsed[definition.style_id] = parsed
        return parsed

    def _style_rpr(self, definition: StyleDef) -> dict[str, Any]:
        parsed = self._style_rpr_parsed.get(definition.style_id)
        if parsed is None:
            parsed = parse_rpr(definition.rpr, self.unknown)
            self._style_rpr_parsed[definition.style_id] = parsed
        return parsed

    def _num_id_for_style(self, style_id: Optional[str]) -> Optional[int]:
        definition = self.styles.get(style_id)
        return definition.num_id if definition is not None else None

    # -- 内部：样式层 ---------------------------------------------------------------------

    def _table_layers(self, table_key: tuple, which: str) -> tuple[tuple[dict[str, Any], str], ...]:
        """表格样式给出的属性层：整表（样式自身的属性 + wholeTable 条件格式）在前，本格命中的条件格式在后。"""
        cache_key = (table_key, which)
        cached = self._table_cache.get(cache_key)
        if cached is not None:
            return cached
        style_id, conditionals = table_key
        chain = self.styles.chain(style_id)
        if not chain:
            self._warn_once(("table-style", style_id), "表格样式「%s」在样式表里没有定义，已按无表格样式解析" % style_id)
        parser, tag, own = (parse_ppr, W_PPR, "ppr") if which == "ppr" else (parse_rpr, W_RPR, "rpr")
        layers: list[tuple[dict[str, Any], str]] = []
        for definition in chain:
            origin = "table-style:%s[wholeTable]" % definition.style_id
            parsed = parser(getattr(definition, own), self.unknown)
            if parsed:
                layers.append((parsed, origin))
            whole = definition.conditional.get("wholeTable")
            if whole is not None:
                parsed = parser(first_child(whole, tag), self.unknown)
                if parsed:
                    layers.append((parsed, origin))
        for conditional in conditionals:
            for definition in chain:
                container = definition.conditional.get(conditional)
                if container is None:
                    continue
                parsed = parser(first_child(container, tag), self.unknown)
                if parsed:
                    layers.append((parsed, "table-style:%s[%s]" % (definition.style_id, conditional)))
        result = tuple(layers)
        self._table_cache[cache_key] = result
        return result

    def _table_layer_elements(self, table_key: tuple, tag: str) -> list[tuple[str, Any]]:
        """按需查询用：同 _table_layers，但给的是原始元素。"""
        style_id, conditionals = table_key
        chain = self.styles.chain(style_id)
        own = "ppr" if tag == W_PPR else "rpr"
        layers: list[tuple[str, Any]] = []
        for definition in chain:
            origin = "table-style:%s[wholeTable]" % definition.style_id
            layers.append((origin, getattr(definition, own)))
            whole = definition.conditional.get("wholeTable")
            if whole is not None:
                layers.append((origin, first_child(whole, tag)))
        for conditional in conditionals:
            for definition in chain:
                container = definition.conditional.get(conditional)
                if container is not None:
                    layers.append(("table-style:%s[%s]" % (definition.style_id, conditional), first_child(container, tag)))
        return layers

    def _style_para_layers(self, style_key: tuple) -> tuple[dict[str, Any], dict[str, str]]:
        """段落格式的继承部分（文档默认值 → 表格样式 → 段落样式链），不含编号级别与直接格式。"""
        cached = self._para_style_cache.get(style_key)
        if cached is not None:
            return cached
        style_id, table_key = style_key
        merged = dict(self._defaults_para)
        sources: dict[str, str] = {key: ORIGIN_DEFAULTS for key in merged}
        if table_key is not None:
            for layer, origin in self._table_layers(table_key, "ppr"):
                _apply_absolute(merged, sources, layer, origin)
        for definition in self.styles.chain(style_id):
            _apply_absolute(merged, sources, self._style_ppr(definition), "para-style:%s" % definition.style_id)
        result = (merged, sources)
        self._para_style_cache[style_key] = result
        return result

    def _run_style(self, style_id: Optional[str], table_key: Optional[tuple], char_style_id: Optional[str]):
        """字符格式的继承部分（文档默认值 → 表格样式 → 段落样式链 → 字符样式链），不含直接格式。"""
        key = ("run", style_id, table_key, char_style_id)
        cached = self._run_style_cache.get(key)
        if cached is not None:
            return cached
        merged = dict(self._defaults_run)
        sources: dict[str, str] = {name: ORIGIN_DEFAULTS for name in merged}
        if table_key is not None:
            for layer, origin in self._table_layers(table_key, "rpr"):
                _apply_style_layer(merged, sources, layer, origin)
        for definition in self.styles.chain(style_id):
            _apply_style_layer(merged, sources, self._style_rpr(definition), "para-style:%s" % definition.style_id)
        if char_style_id is not None:
            for definition in self.styles.chain(char_style_id):
                _apply_style_layer(merged, sources, self._style_rpr(definition), "char-style:%s" % definition.style_id)
        result = (merged, sources, key)
        self._run_style_cache[key] = result
        return result

    def _build_para_context(
        self,
        key: tuple,
        style_id: Optional[str],
        table_key: Optional[tuple],
        base: dict[str, Any],
        base_sources: dict[str, str],
        direct: Mapping[str, Any],
        num_id: Optional[int],
        ilvl: Optional[int],
    ) -> ParaContext:
        merged = dict(base)
        sources = dict(base_sources)
        level = None
        has_numbering = self.numbering is not None and bool(self.numbering.nums or self.numbering.abstract_nums)
        if num_id is not None and has_numbering:
            level = self.numbering.level_for(num_id, ilvl, num_id_for_style=self._num_id_for_style)
            if level is None:
                self._warn_once(
                    ("numbering", num_id, ilvl),
                    "编号定义 numId=%s 的第 %s 级不存在，段落按「有编号但取不到定义」解析" % (num_id, (ilvl or 0) + 1))
        elif num_id is not None:
            self._warn_once(
                ("numbering-part",),
                "文档没有编号定义（numbering.xml 缺失或为空），段落引用的编号（numId=%s 等）都取不到" % num_id)
        if level is not None and level.ppr:
            _apply_absolute(merged, sources, level.ppr, "numbering:%s/%s" % (num_id, ilvl))
        _apply_absolute(merged, sources, direct, ORIGIN_DIRECT)
        merged["style_id"] = style_id
        run_base, run_sources, run_key = self._run_style(style_id, table_key, None)
        return ParaContext(
            key=key,
            style_id=style_id,
            style_name=self.styles.name_of(style_id),
            style_chain=tuple(definition.style_id for definition in self.styles.chain(style_id)),
            table_key=table_key,
            props=self._build_para(merged, level, num_id, ilvl),
            prop_sources=sources,
            run_base=run_base,
            run_base_sources=run_sources,
            run_base_key=run_key,
        )

    # -- 内部：字典 → 数据类 --------------------------------------------------------------

    def _font_name(self, ref: Optional[FontRef]) -> Optional[str]:
        if ref is None:
            return None
        return ref.name if ref.name is not None else self.theme_font(ref.theme)

    def finish_color(self, color: Optional[Color]) -> Optional[Color]:
        """有具体颜色就用它；否则按主题色算；算不出保留主题色引用。"""
        if color is None:
            return None
        if color.theme_color is None:
            return color
        if color.rgb is not None or color.auto:
            return Color(rgb=color.rgb, auto=color.auto)
        rgb = resolve_theme_color(self.theme, color.theme_color, color.theme_shade, color.theme_tint)
        return Color(rgb=rgb, auto=False) if rgb is not None else color

    def finish_text_fill(self, fill: Any) -> Optional[Color]:
        """实色文字填充 → 显示的颜色；主题色算不出（没有主题部件）时返回 None，文字颜色退回 ``w:color``。"""
        return fill.resolve(self.theme) if isinstance(fill, TextFill) else None

    def finish_shading(self, shading: Optional[Shading]) -> Optional[Shading]:
        if shading is None or shading.theme_fill is None:
            return shading
        fill = shading.fill
        if fill is None and shading.theme_fill is not None:
            fill = resolve_theme_color(
                self.theme, shading.theme_fill, shading.theme_fill_shade, shading.theme_fill_tint)
        if fill is not None or shading.theme_fill is None:
            return Shading(val=shading.val, color=shading.color, fill=fill)
        return shading

    def finish_border(self, border: Optional[Border]) -> Optional[Border]:
        if border is None or border.theme_color is None:
            return border
        if border.color is not None:
            return replace(border, theme_color=None)
        if border.theme_color is not None:
            rgb = resolve_theme_color(self.theme, border.theme_color)
            if rgb is not None:
                return replace(border, color=rgb, theme_color=None)
        return border

    def theme_color_rgb(self, color_name: Optional[str]) -> Optional[str]:
        """主题色名 → ``RRGGBB``（主题里没有为 None）。"""
        return resolve_theme_color(self.theme, color_name)

    def _build_run(self, merged: Mapping[str, Any]) -> RunProps:
        return RunProps(
            fonts=Fonts(
                ascii=self._font_name(merged.get("font_ascii")),
                hAnsi=self._font_name(merged.get("font_hAnsi")),
                eastAsia=self._font_name(merged.get("font_eastAsia")),
                cs=self._font_name(merged.get("font_cs")),
                hint=merged.get("font_hint"),
            ),
            size=merged.get("size"),
            size_cs=merged.get("size_cs"),
            bold=merged.get("bold"),
            bold_cs=merged.get("bold_cs"),
            italic=merged.get("italic"),
            italic_cs=merged.get("italic_cs"),
            caps=merged.get("caps"),
            small_caps=merged.get("small_caps"),
            strike=merged.get("strike"),
            double_strike=merged.get("double_strike"),
            outline=merged.get("outline"),
            shadow=merged.get("shadow"),
            emboss=merged.get("emboss"),
            imprint=merged.get("imprint"),
            hidden=merged.get("hidden"),
            web_hidden=merged.get("web_hidden"),
            underline=merged.get("underline"),
            underline_color=self.finish_color(merged.get("underline_color")),
            # 文字填充盖过 w:color：有算得出颜色的填充时，文字颜色就是填充色
            color=self._effective_color(merged),
            text_fill=self.finish_text_fill(merged.get("text_fill")),
            highlight=merged.get("highlight"),
            emphasis=merged.get("emphasis"),
            shading=self.finish_shading(merged.get("shading")),
            borders=RunBorders(
                top=self.finish_border(merged.get("border_top")),
                left=self.finish_border(merged.get("border_left")),
                bottom=self.finish_border(merged.get("border_bottom")),
                right=self.finish_border(merged.get("border_right")),
            ) if any(key in merged for key in _RUN_BORDER_KEYS) else None,
            char_spacing=merged.get("char_spacing"),
            char_scale=merged.get("char_scale"),
            vert_align=merged.get("vert_align"),
            position=merged.get("position"),
            kern=merged.get("kern"),
            rtl=merged.get("rtl"),
            complex_script=merged.get("complex_script"),
        )

    def _effective_color(self, merged: Mapping[str, Any]) -> Optional[Color]:
        """文字最终显示的颜色：实色文字填充（w14:textFill）优先于 w:color；填充算不出颜色时用 w:color。"""
        fill = self.finish_text_fill(merged.get("text_fill"))
        return fill if fill is not None else self.finish_color(merged.get("color"))

    def _build_para(self, merged: Mapping[str, Any], level: Any, num_id: Optional[int], ilvl: Optional[int]) -> ParaProps:
        border = self.finish_border
        return ParaProps(
            style_id=merged.get("style_id"),
            alignment=merged.get("alignment"),
            outline_level=merged.get("outline_level"),
            space_before=merged.get("space_before"),
            space_after=merged.get("space_after"),
            space_before_lines=merged.get("space_before_lines"),
            space_after_lines=merged.get("space_after_lines"),
            space_before_auto=merged.get("space_before_auto"),
            space_after_auto=merged.get("space_after_auto"),
            line=merged.get("line"),
            line_rule=merged.get("line_rule"),
            indent_left=merged.get("indent_left"),
            indent_right=merged.get("indent_right"),
            first_line_indent=merged.get("first_line_indent"),
            hanging_indent=merged.get("hanging_indent"),
            indent_left_chars=merged.get("indent_left_chars"),
            indent_right_chars=merged.get("indent_right_chars"),
            first_line_chars=merged.get("first_line_chars"),
            hanging_chars=merged.get("hanging_chars"),
            num_id=num_id,
            ilvl=ilvl if num_id is not None else None,
            numbering_level=level,
            page_break_before=merged.get("page_break_before"),
            keep_next=merged.get("keep_next"),
            keep_lines=merged.get("keep_lines"),
            widow_control=merged.get("widow_control"),
            snap_to_grid=merged.get("snap_to_grid"),
            contextual_spacing=merged.get("contextual_spacing"),
            mirror_indents=merged.get("mirror_indents"),
            suppress_overlap=merged.get("suppress_overlap"),
            suppress_auto_hyphens=merged.get("suppress_auto_hyphens"),
            suppress_line_numbers=merged.get("suppress_line_numbers"),
            kinsoku=merged.get("kinsoku"),
            word_wrap=merged.get("word_wrap"),
            overflow_punct=merged.get("overflow_punct"),
            top_line_punct=merged.get("top_line_punct"),
            auto_space_de=merged.get("auto_space_de"),
            auto_space_dn=merged.get("auto_space_dn"),
            adjust_right_ind=merged.get("adjust_right_ind"),
            bidi=merged.get("bidi"),
            shading=self.finish_shading(merged.get("shading")),
            borders=ParaBorders(
                top=border(merged.get("border_top")),
                left=border(merged.get("border_left")),
                bottom=border(merged.get("border_bottom")),
                right=border(merged.get("border_right")),
                between=border(merged.get("border_between")),
                bar=border(merged.get("border_bar")),
            ) if any(key in merged for key in _PARA_BORDER_KEYS) else None,
            tab_stops=_merge_tabs(merged.get("tabs")),
            text_direction=merged.get("text_direction"),
            text_alignment=merged.get("text_alignment"),
            textbox_tight_wrap=merged.get("textbox_tight_wrap"),
            frame=merged.get("frame"),
        )


__all__ = [
    "CONDITIONAL_ORDER",
    "ORIGIN_DEFAULTS",
    "ORIGIN_DIRECT",
    "FontRef",
    "FormatResolver",
    "ParaContext",
    "StyleDef",
    "StyleTable",
    "TOGGLE_KEYS",
    "TextFill",
    "apply_shade_tint",
    "east_asian_script",
    "parse_border",
    "parse_border_sides",
    "parse_ppr",
    "parse_rpr",
    "parse_shading",
    "parse_table_look",
    "resolve_theme_color",
    "table_style_key",
    "theme_font_name",
]
