"""图形对象：w:drawing（DrawingML）、w:pict（VML）、w:object（OLE）的解析。

每个 w:drawing、w:pict 里的每个 VML 形状、w:object 里的形状都解析成一个 DrawingObject：种类、名称与
替代文字、尺寸（EMU）、环绕方式、锚点位置、轮廓与填充、图片关系、文本框内容。文本框里的段落由 loader
另行装载——这里只把 w:txbxContent 元素挂在对象的 ``txbx_content`` 上带回去。

mc:AlternateContent（同一个对象的 DrawingML 版 + VML 回退版）只读一枝：第一个 Requires 认识的 mc:Choice，
都不认识才读 mc:Fallback——否则文本框里的段落会被数两遍。组合里的成员对象跟在组合对象后面返回，
``parent_group`` 先记 -1，由 loader 换成组合对象在 DocxDocument.objects 里的实际下标。

主题色（a:schemeClr）在这里只记名字，由 loader 用文档主题换成具体颜色。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from typing import Any, Callable, Optional

from backend.services.blind_check_docx.model import AnchorPosition, DrawingObject, ShapeFill, ShapeLine
from backend.services.blind_check_docx.xmlutil import (
    MC_ALTERNATE_CONTENT,
    MC_CHOICE,
    MC_FALLBACK,
    NS_A,
    NS_O,
    NS_PIC,
    NS_R,
    NS_V,
    NS_W14,
    NS_WPG,
    NS_WPS,
    NS_WP,
    W_DRAWING,
    W_OBJECT,
    W_PICT,
    W_T,
    W_TXBXCONTENT,
    first_child,
    hex_color,
    local_name,
    qn,
    to_float,
    to_int,
)

WP_INLINE = qn(NS_WP, "inline")
WP_ANCHOR = qn(NS_WP, "anchor")
WP_EXTENT = qn(NS_WP, "extent")
WP_DOCPR = qn(NS_WP, "docPr")
WP_POSITION_H = qn(NS_WP, "positionH")
WP_POSITION_V = qn(NS_WP, "positionV")
WP_POS_OFFSET = qn(NS_WP, "posOffset")
WP_ALIGN = qn(NS_WP, "align")
WP_WRAP_SQUARE = qn(NS_WP, "wrapSquare")
WP_WRAP_TIGHT = qn(NS_WP, "wrapTight")
WP_WRAP_THROUGH = qn(NS_WP, "wrapThrough")
WP_WRAP_TOP_AND_BOTTOM = qn(NS_WP, "wrapTopAndBottom")
WP_WRAP_NONE = qn(NS_WP, "wrapNone")

A_GRAPHIC = qn(NS_A, "graphic")
A_GRAPHIC_DATA = qn(NS_A, "graphicData")
A_BLIP = qn(NS_A, "blip")
A_EXT = qn(NS_A, "ext")
A_XFRM = qn(NS_A, "xfrm")
A_PRST_GEOM = qn(NS_A, "prstGeom")
A_CUST_GEOM = qn(NS_A, "custGeom")
A_LN = qn(NS_A, "ln")
A_PRST_DASH = qn(NS_A, "prstDash")
A_HEAD_END = qn(NS_A, "headEnd")
A_TAIL_END = qn(NS_A, "tailEnd")
A_SRC_RECT = qn(NS_A, "srcRect")

PIC_PIC = qn(NS_PIC, "pic")
PIC_BLIP_FILL = qn(NS_PIC, "blipFill")
PIC_CNVPR = qn(NS_PIC, "cNvPr")

WPS_WSP = qn(NS_WPS, "wsp")
WPS_CNVPR = qn(NS_WPS, "cNvPr")
WPS_SPPR = qn(NS_WPS, "spPr")
WPS_TXBX = qn(NS_WPS, "txbx")
WPS_BODYPR = qn(NS_WPS, "bodyPr")
WPG_WGP = qn(NS_WPG, "wgp")
WPG_CNVPR = qn(NS_WPG, "cNvPr")
WPG_GRPSP = qn(NS_WPG, "grpSp")
WPG_GRPSPR = qn(NS_WPG, "grpSpPr")

R_EMBED = qn(NS_R, "embed")
R_LINK = qn(NS_R, "link")  # 外部链接的图片（文件不在包里）
R_ID = qn(NS_R, "id")
O_RELID = qn(NS_O, "relid")
O_TITLE = qn(NS_O, "title")

V_SHAPE = qn(NS_V, "shape")
V_GROUP = qn(NS_V, "group")
V_RECT = qn(NS_V, "rect")
V_ROUNDRECT = qn(NS_V, "roundrect")
V_OVAL = qn(NS_V, "oval")
V_LINE = qn(NS_V, "line")
V_POLYLINE = qn(NS_V, "polyline")
V_CURVE = qn(NS_V, "curve")
V_ARC = qn(NS_V, "arc")
V_IMAGE = qn(NS_V, "image")
V_BACKGROUND = qn(NS_V, "background")
V_TEXTBOX = qn(NS_V, "textbox")
V_IMAGEDATA = qn(NS_V, "imagedata")
V_STROKE = qn(NS_V, "stroke")
V_FILL = qn(NS_V, "fill")
V_TEXTPATH = qn(NS_V, "textpath")
V_SHAPE_TAGS = frozenset(
    {V_SHAPE, V_GROUP, V_RECT, V_ROUNDRECT, V_OVAL, V_LINE, V_POLYLINE, V_CURVE, V_ARC, V_IMAGE, V_BACKGROUND}
)
O_OLEOBJECT = qn(NS_O, "OLEObject")

#: mc:Choice 的 Requires 里本包认得的命名空间（其余一律走 mc:Fallback）
_KNOWN_CHOICE_NAMESPACES = frozenset({
    NS_WPS, NS_WPG, NS_W14,
    "http://schemas.microsoft.com/office/word/2012/wordml",
    "http://schemas.microsoft.com/office/word/2015/wordml",
    "http://schemas.microsoft.com/office/word/2015/wordml/symex",
    "http://schemas.microsoft.com/office/word/2010/wordprocessingCanvas",
    "http://schemas.microsoft.com/office/word/2010/wordprocessingInk",
    "http://schemas.microsoft.com/office/drawing/2010/main",
})


@dataclass(frozen=True)
class ObjectContext:
    """解析图形对象时要知道的上下文。``image_part`` 把图片关系 id 换成媒体部件名。"""

    story: str
    part: Optional[str]
    paragraph_index: Optional[int]
    offset: int  # 行内对象在段落文本里占位记号的位置
    image_part: Optional[Callable[[Optional[str]], Optional[str]]] = None


# ---------------------------------------------------------------------------
# 对外入口
# ---------------------------------------------------------------------------


def parse_objects(element: Any, ctx: ObjectContext) -> tuple[tuple[DrawingObject, ...], bool]:
    """解析 w:drawing / w:pict / w:object / mc:AlternateContent / 单个 VML 形状。

    返回 ``(对象列表, 是否在段落文本里占一个记号字符)``——行内对象（wp:inline、不带定位的 VML 形状、OLE）
    占，浮动对象（wp:anchor、带定位的 VML 形状）不占。
    """
    tag = element.tag
    if tag == MC_ALTERNATE_CONTENT:
        branch = choose_alternate_content(element)
        if branch is None:
            return (), False
        objects: list[DrawingObject] = []
        inline = False
        for child in branch:
            found, child_inline = parse_objects(child, ctx)
            objects.extend(found)
            inline = inline or child_inline
        return tuple(objects), inline
    if tag == W_DRAWING:
        objects = []
        inline = False
        for container in element:
            if container.tag in (WP_INLINE, WP_ANCHOR):
                objects.extend(_parse_drawingml(container, ctx))
                inline = inline or container.tag == WP_INLINE
        return tuple(objects), inline
    if tag == W_PICT:
        objects: list[DrawingObject] = []
        positioned = False
        seen = False
        for child in element:
            if child.tag not in V_SHAPE_TAGS:
                continue
            seen = True
            found = _parse_vml_group(child, ctx) if child.tag == V_GROUP else [_parse_vml(child, ctx)]
            objects.extend(found)
            positioned = positioned or not found[0].inline
        return tuple(objects), seen and not positioned
    if tag == W_OBJECT:
        ole = _find_descendant(element, O_OLEOBJECT)
        prog_id = (ole.get("ProgID") or ole.get("TypeProgID")) if ole is not None else None
        objects = [replace(_parse_vml(child, ctx), kind="ole_object", prog_id=prog_id)
                   for child in element if child.tag in V_SHAPE_TAGS]
        return tuple(objects), bool(objects)
    if tag in V_SHAPE_TAGS:
        obj = _parse_vml(element, ctx)
        return (obj,), obj.inline
    return (), False


def _find_descendant(element: Any, tag: str, *, skip_groups: bool = False) -> Optional[Any]:
    """后代里第一个指定标签的元素。``skip_groups``：不进内嵌的 v:group——成员自己的文本框、图片归成员。"""
    for node in element.iter(tag):
        if skip_groups and _in_nested_group(node, element):
            continue
        return node
    return None


def _in_nested_group(node: Any, root: Any) -> bool:
    parent = node.getparent()
    while parent is not None and parent is not root:
        if parent.tag == V_GROUP:
            return True
        parent = parent.getparent()
    return False


def _flag(value: Optional[str]) -> Optional[bool]:
    return value.strip().lower() in ("1", "true", "on") if value is not None else None


def choose_alternate_content(alternate: Any) -> Optional[Any]:
    """mc:AlternateContent 要读的那一枝（mc:Choice 或 mc:Fallback 元素）；两枝都没有返回 None。"""
    for child in alternate:
        if child.tag == MC_CHOICE:
            requires = (child.get("Requires") or "").split()
            if all(child.nsmap.get(prefix) in _KNOWN_CHOICE_NAMESPACES for prefix in requires):
                return child
    for child in alternate:
        if child.tag == MC_FALLBACK:
            return child
    return None


# ---------------------------------------------------------------------------
# DrawingML
# ---------------------------------------------------------------------------


def _kind_for_uri(uri: Optional[str], inline: bool) -> str:
    lowered = (uri or "").lower()
    if lowered.endswith("/picture"):
        return "inline_picture" if inline else "anchored_picture"
    if lowered.endswith("/wordprocessinggroup"):
        return "group"
    if lowered.endswith("/wordprocessingshape"):
        return "shape"
    if lowered.endswith("/chart"):
        return "chart"
    if lowered.endswith("/diagram"):
        return "diagram"
    if lowered.endswith("/oleobject"):
        return "ole_object"
    return "other"


def _anchor(container: Any) -> AnchorPosition:
    def position(axis_tag: str) -> tuple[Optional[str], Optional[int], Optional[str]]:
        node = first_child(container, axis_tag)
        if node is None:
            return None, None, None
        offset = first_child(node, WP_POS_OFFSET)
        align = first_child(node, WP_ALIGN)
        return (
            node.get("relativeFrom") or None,
            to_int(offset.text if offset is not None else None),
            align.get("val") if align is not None else None,
        )

    horizontal = position(WP_POSITION_H)
    vertical = position(WP_POSITION_V)
    return AnchorPosition(
        horizontal_relative=horizontal[0],
        horizontal_offset=horizontal[1],
        horizontal_align=horizontal[2],
        vertical_relative=vertical[0],
        vertical_offset=vertical[1],
        vertical_align=vertical[2],
        behind_doc=_flag(container.get("behindDoc")),
        allow_overlap=_flag(container.get("allowOverlap")),
        layout_in_cell=_flag(container.get("layoutInCell")),
        relative_height=to_int(container.get("relativeHeight")),
        dist_top=to_int(container.get("distT")),
        dist_bottom=to_int(container.get("distB")),
        dist_left=to_int(container.get("distL")),
        dist_right=to_int(container.get("distR")),
    )


def _wrap_type(container: Any) -> Optional[str]:
    for child in container:
        if child.tag == WP_WRAP_SQUARE:
            return "square"
        if child.tag == WP_WRAP_TIGHT:
            return "tight"
        if child.tag == WP_WRAP_THROUGH:
            return "through"
        if child.tag == WP_WRAP_TOP_AND_BOTTOM:
            return "topAndBottom"
        if child.tag == WP_WRAP_NONE:
            return "behind" if _flag(container.get("behindDoc")) else "inFront"
    return None


def _color_in(container: Any) -> tuple[Optional[str], Optional[str]]:
    """取一个颜色容器（solidFill 等）里的颜色：``(具体 RGB, 主题色名)``。"""
    for child in container:
        name = local_name(child.tag)
        if name == "srgbClr":
            return hex_color(child.get("val")), None
        if name == "schemeClr":
            return None, (child.get("val") or "").strip() or None
        if name == "sysClr":
            return hex_color(child.get("lastClr")), None
        if name == "scrgbClr":
            try:
                channels = [max(0, min(255, round(float(child.get(k, "0")) * 255))) for k in ("r", "g", "b")]
            except ValueError:
                return None, None
            return "".join("%02X" % c for c in channels), None
        if name == "prstClr":
            return None, "prst:" + (child.get("val") or "")
        return None, None
    return None, None


def _fill_from(container: Any) -> Optional[ShapeFill]:
    """形状（或轮廓 a:ln）的填充。"""
    if container is None:
        return None
    for child in container:
        name = local_name(child.tag)
        if name == "noFill":
            return ShapeFill(none=True, kind="none")
        if name == "solidFill":
            rgb, theme = _color_in(child)
            return ShapeFill(color=rgb, theme_color=theme, kind="solid")
        if name == "gradFill":
            return ShapeFill(kind="grad")
        if name == "blipFill":
            return ShapeFill(kind="blip")
        if name == "pattFill":
            rgb, theme = _color_in(child)
            return ShapeFill(color=rgb, theme_color=theme, kind="pattern")
        if name == "grpFill":
            return ShapeFill(kind="group")
    return None


def _line_from(sp_pr: Any) -> Optional[ShapeLine]:
    """形状轮廓 a:ln（直接写在图形上的；经 a:lnRef 引用主题线型的不展开，宽度为 None）。"""
    ln = first_child(sp_pr, A_LN) if sp_pr is not None else None
    if ln is None:
        return None
    fill = _fill_from(ln)
    dash = first_child(ln, A_PRST_DASH)
    head = first_child(ln, A_HEAD_END)
    tail = first_child(ln, A_TAIL_END)
    return ShapeLine(
        width_emu=to_int(ln.get("w")),
        color=fill.color if fill is not None else None,
        theme_color=fill.theme_color if fill is not None else None,
        none=fill is not None and fill.none,
        dash=dash.get("val") if dash is not None else None,
        start_arrow=head.get("type") if head is not None else None,
        end_arrow=tail.get("type") if tail is not None else None,
    )


def _text_of(content: Any) -> str:
    return "" if content is None else "".join(node.text or "" for node in content.iter(W_T))


def _picture_details(pic: Any, ctx: ObjectContext) -> dict[str, Any]:
    """图片的名称、替代文字、媒体部件、裁切。"""
    blip = first_child(first_child(pic, PIC_BLIP_FILL), A_BLIP)
    rel_id = (blip.get(R_EMBED) or blip.get(R_LINK) or blip.get(R_ID)) if blip is not None else None
    cnvpr = first_child(pic, PIC_CNVPR)
    crop = None
    src_rect = first_child(first_child(pic, PIC_BLIP_FILL), A_SRC_RECT)
    if src_rect is not None:
        crop = tuple(to_int(src_rect.get(side)) or 0 for side in ("l", "t", "r", "b"))
    return {
        "name": cnvpr.get("name") if cnvpr is not None else None,
        "descr": ((cnvpr.get("descr") or cnvpr.get("title")) or None) if cnvpr is not None else None,
        "image_part": ctx.image_part(rel_id) if ctx.image_part is not None and rel_id is not None else None,
        "image_rel_id": rel_id,
        "crop": crop,
    }


def _shape_from_wsp(wsp: Any, ctx: ObjectContext, *, inline: bool) -> DrawingObject:
    """一个 wps:wsp（形状或文本框）。"""
    cnvpr = first_child(wsp, WPS_CNVPR)
    sp_pr = first_child(wsp, WPS_SPPR)
    ext = first_child(first_child(sp_pr, A_XFRM), A_EXT) if sp_pr is not None else None
    if sp_pr is not None and first_child(sp_pr, A_PRST_GEOM) is not None:
        geometry = first_child(sp_pr, A_PRST_GEOM).get("prst")
    elif sp_pr is not None and first_child(sp_pr, A_CUST_GEOM) is not None:
        geometry = "custom"
    else:
        geometry = None
    content = first_child(first_child(wsp, WPS_TXBX), W_TXBXCONTENT)
    rotation = to_int(first_child(wsp, WPS_BODYPR).get("rot")) if first_child(wsp, WPS_BODYPR) is not None else None
    return DrawingObject(
        kind="text_box" if content is not None else "shape",
        inline=inline,
        story=ctx.story,
        part=ctx.part,
        paragraph_index=ctx.paragraph_index,
        name=cnvpr.get("name") if cnvpr is not None else None,
        descr=((cnvpr.get("descr") or cnvpr.get("title")) or None) if cnvpr is not None else None,
        width_emu=to_int(ext.get("cx")) if ext is not None else None,
        height_emu=to_int(ext.get("cy")) if ext is not None else None,
        rotation_deg=rotation / 60000.0 if rotation is not None else None,
        wrap_type="inline" if inline else None,
        char_start=ctx.offset if inline else None,
        char_end=ctx.offset + 1 if inline else None,
        textbox_text=_text_of(content),
        txbx_content=content,
        line=_line_from(sp_pr),
        fill=_fill_from(sp_pr),
        geometry=geometry,
        element=wsp,
    )


def _parse_drawingml(container: Any, ctx: ObjectContext) -> list[DrawingObject]:
    """一个 wp:inline 或 wp:anchor。返回的对象列表：组合对象在前、成员在后。"""
    inline = container.tag == WP_INLINE
    extent = first_child(container, WP_EXTENT)
    docpr = first_child(container, WP_DOCPR)
    data = first_child(first_child(container, A_GRAPHIC), A_GRAPHIC_DATA)
    uri = data.get("uri") if data is not None else None
    anchor = None if inline else _anchor(container)
    kind = _kind_for_uri(uri, inline)
    base: dict[str, Any] = dict(
        inline=inline,
        story=ctx.story,
        part=ctx.part,
        paragraph_index=ctx.paragraph_index,
        name=docpr.get("name") if docpr is not None else None,
        descr=((docpr.get("descr") or docpr.get("title")) or None) if docpr is not None else None,
        width_emu=to_int(extent.get("cx")) if extent is not None else None,
        height_emu=to_int(extent.get("cy")) if extent is not None else None,
        wrap_type="inline" if inline else _wrap_type(container),
        behind_text=anchor.behind_doc if anchor is not None else False,
        char_start=ctx.offset if inline else None,
        char_end=ctx.offset + 1 if inline else None,
        anchor=anchor,
        element=container,
    )
    if kind in ("inline_picture", "anchored_picture"):
        pic = first_child(data, PIC_PIC) if data is not None else None
        details = _picture_details(pic, ctx) if pic is not None else {}
        # 名称 / 替代文字以 wp:docPr 为准，没有才用 pic:cNvPr 的
        for key in ("name", "descr"):
            details[key] = base.get(key) or details.get(key)
        return [DrawingObject(kind=kind, **dict(base, **details))]
    if kind == "group":
        group = first_child(data, WPG_WGP) if data is not None else None
        if group is None:
            return [DrawingObject(kind="other", **base)]
        return _parse_group(group, ctx, base)
    if kind == "shape":
        wsp = first_child(data, WPS_WSP) if data is not None else None
        if wsp is None:
            return [DrawingObject(kind="other", **base)]
        shape = _shape_from_wsp(wsp, ctx, inline=inline)
        base.update(
            kind=shape.kind,
            name=base["name"] or shape.name,
            descr=base["descr"] or shape.descr,
            width_emu=base["width_emu"] if base["width_emu"] is not None else shape.width_emu,
            height_emu=base["height_emu"] if base["height_emu"] is not None else shape.height_emu,
            wrap_type=base["wrap_type"] if not inline else "inline",
            rotation_deg=shape.rotation_deg,
            line=shape.line,
            fill=shape.fill,
            geometry=shape.geometry,
            textbox_text=shape.textbox_text,
            txbx_content=shape.txbx_content,
            element=shape.element,
        )
        return [DrawingObject(**base)]
    return [DrawingObject(kind=kind, **base)]


def _parse_group(group: Any, ctx: ObjectContext, base: dict[str, Any]) -> list[DrawingObject]:
    """组合（wpg:wgp，或组合里的嵌套组合 wpg:grpSp）→ [组合对象, 成员对象…]。

    成员的 ``parent_group`` 记负的深度：组合的直接成员 -1、再往里一层 -2……loader 按这个把它换算成
    各自所属组合对象的下标。
    """
    cnvpr = first_child(group, WPG_CNVPR)
    if cnvpr is not None:
        base["name"] = base.get("name") or cnvpr.get("name")
        base["descr"] = base.get("descr") or cnvpr.get("descr") or None
    member_base = dict(story=ctx.story, part=ctx.part, paragraph_index=ctx.paragraph_index, inline=True)
    result = [DrawingObject(kind="group", **base)]
    for member in group:
        if member.tag == WPS_WSP:
            result.append(replace(_shape_from_wsp(member, ctx, inline=True), parent_group=-1))
        elif member.tag == PIC_PIC:
            result.append(DrawingObject(
                kind="inline_picture", wrap_type="inline", element=member, parent_group=-1,
                **member_base, **_picture_details(member, ctx)))
        elif member.tag == WPG_GRPSP:
            # 嵌套组合：尺寸取它自己的 wpg:grpSpPr/a:xfrm/a:ext
            extent = first_child(first_child(first_child(member, WPG_GRPSPR), A_XFRM), A_EXT)
            nested_base = dict(
                member_base, element=member, wrap_type="inline",
                width_emu=to_int(extent.get("cx")) if extent is not None else None,
                height_emu=to_int(extent.get("cy")) if extent is not None else None,
            )
            nested = _parse_group(member, ctx, nested_base)
            result.append(replace(nested[0], parent_group=-1))
            result.extend(replace(obj, parent_group=obj.parent_group - 1) for obj in nested[1:])
    return result


# ---------------------------------------------------------------------------
# VML
# ---------------------------------------------------------------------------

_LENGTH_RE = re.compile(r"^\s*(-?\d*\.?\d+)\s*(pt|in|cm|mm|px|pc|emu)?\s*$", re.IGNORECASE)
_LENGTH_FACTORS = {"pt": 12700, "in": 914400, "cm": 360000, "mm": 36000, "px": 9525, "pc": 152400, "emu": 1}

#: VML 颜色里的命名色（够用即可；带主题索引后缀的如 ``windowText [51]`` 去掉后缀再查）
_NAMED_COLORS = {
    "black": "000000", "white": "FFFFFF", "red": "FF0000", "green": "008000", "blue": "0000FF",
    "yellow": "FFFF00", "fuchsia": "FF00FF", "cyan": "00FFFF", "gray": "808080", "grey": "808080",
    "lime": "00FF00", "maroon": "800000", "navy": "000080", "olive": "808000", "purple": "800080",
    "silver": "C0C0C0", "teal": "008080", "orange": "FFA500", "windowtext": "000000", "window": "FFFFFF",
    "menu": "C0C0C0",
}

_VML_WRAP = {
    "square": "square", "tight": "tight", "through": "through", "top-and-bottom": "topAndBottom",
    "none": "inFront", "behind": "behind",
}


def _parse_vml_group(group: Any, ctx: ObjectContext) -> list[DrawingObject]:
    """VML 组合（v:group）→ [组合对象, 成员对象…]，深度约定同 _parse_group。"""
    result = [_parse_vml(group, ctx)]
    for member in group:
        if member.tag == V_GROUP:
            nested = _parse_vml_group(member, ctx)
            result.append(replace(nested[0], parent_group=-1))
            result.extend(replace(obj, parent_group=obj.parent_group - 1) for obj in nested[1:])
        elif member.tag in V_SHAPE_TAGS:
            result.append(replace(_parse_vml(member, ctx), parent_group=-1))
    return result


def _style_dict(style: Optional[str]) -> dict[str, str]:
    """VML 的 style 属性（``width:189pt;height:28.35pt;mso-wrap-style:square``）→ 字典（键小写）。"""
    result: dict[str, str] = {}
    for item in (style or "").split(";"):
        key, sep, value = item.partition(":")
        if sep:
            result[key.strip().lower()] = value.strip()
    return result


def _length_emu(value: Optional[str]) -> Optional[int]:
    """带单位的长度（pt / in / cm / mm / px）→ EMU。"""
    match = _LENGTH_RE.match(value or "")
    if not match:
        return None
    unit = (match.group(2) or "pt").lower()
    return int(round(float(match.group(1)) * _LENGTH_FACTORS.get(unit, 12700)))


def _vml_color(value: Optional[str]) -> Optional[str]:
    if not value:
        return None
    text = value.split("[", 1)[0].strip()
    if not text:
        return None
    if text.startswith("#"):
        digits = text[1:]
        if len(digits) == 3:
            digits = "".join(ch * 2 for ch in digits)
        return hex_color(digits)
    return _NAMED_COLORS.get(text.lower())


def _parse_vml(shape: Any, ctx: ObjectContext) -> DrawingObject:
    """一个 VML 形状（v:shape / v:rect / v:line / v:group …）。"""
    style = _style_dict(shape.get("style"))
    positioned = style.get("position", "").lower() == "absolute" or any(
        key.startswith("mso-position") for key in style)
    inline = not positioned and shape.tag != V_BACKGROUND
    z_digits = re.sub(r"[^\-\d]", "", style.get("z-index", ""))
    z_index = to_int(z_digits) if z_digits else None
    # 组合对象自己不带文本框 / 图片 / 线型：成员的东西记在成员上，否则同一个文本框会被建两遍
    is_group = shape.tag == V_GROUP
    text_path = None if is_group else _find_descendant(shape, V_TEXTPATH, skip_groups=True)
    content = None if is_group else _find_descendant(shape, W_TXBXCONTENT, skip_groups=True)
    image_data = None if is_group else _find_descendant(shape, V_IMAGEDATA, skip_groups=True)
    shape_type = (shape.get("type") or "").lower()
    if shape.tag == V_GROUP:
        kind = "group"
    elif content is not None or _find_descendant(shape, V_TEXTBOX) is not None:
        kind = "text_box"
    elif text_path is not None or "t136" in shape_type:
        kind = "word_art"
    elif image_data is not None or shape.tag == V_IMAGE:
        kind = "inline_picture" if inline else "anchored_picture"
    else:
        kind = "shape"
    width = _length_emu(style.get("width"))
    height = _length_emu(style.get("height"))
    line = None
    stroke = None if is_group else _find_descendant(shape, V_STROKE, skip_groups=True)
    if shape.get("strokeweight") or shape.get("strokecolor") or shape.get("stroked") is not None or stroke is not None:
        line = ShapeLine(
            width_emu=_length_emu(shape.get("strokeweight")),
            color=_vml_color(shape.get("strokecolor")),
            none=(shape.get("stroked") or "").lower() in ("f", "false"),
            dash=stroke.get("dashstyle") if stroke is not None else None,
            start_arrow=stroke.get("startarrow") if stroke is not None else None,
            end_arrow=stroke.get("endarrow") if stroke is not None else None,
        )
    fill = None
    fill_node = None if is_group else _find_descendant(shape, V_FILL, skip_groups=True)
    if shape.get("fillcolor") or shape.get("filled") is not None or fill_node is not None:
        fill = ShapeFill(
            color=_vml_color(shape.get("fillcolor")),
            none=(shape.get("filled") or "").lower() in ("f", "false"),
            kind=(fill_node.get("type") or "solid") if fill_node is not None else "solid",
        )
    behind = z_index is not None and z_index < 0
    wrap = "inline" if inline else _VML_WRAP.get(style.get("mso-wrap-style", "").lower())
    if not inline and wrap is None:
        wrap = "behind" if behind else "inFront"
    image_rel = None
    if image_data is not None:
        image_rel = image_data.get(R_ID) or image_data.get(O_RELID)
    descr = shape.get(O_TITLE) or shape.get("alt")  # VML 形状的替代文字是 o:title
    if descr is None and image_data is not None:
        descr = image_data.get(O_TITLE)
    return DrawingObject(
        kind=kind,
        inline=inline,
        story=ctx.story,
        part=ctx.part,
        paragraph_index=ctx.paragraph_index,
        name=shape.get("id") or None,
        descr=descr or None,
        width_emu=width,
        height_emu=height,
        rotation_deg=to_float(style.get("rotation")),
        wrap_type=wrap,
        behind_text=behind if not inline else False,
        char_start=ctx.offset if inline else None,
        char_end=ctx.offset + 1 if inline else None,
        textbox_text=_text_of(content) if content is not None else (
            text_path.get("string") if text_path is not None else None),
        txbx_content=content,
        line=line,
        fill=fill,
        geometry=shape.get("type") or local_name(shape.tag),
        image_part=ctx.image_part(image_rel) if ctx.image_part is not None and image_rel is not None else None,
        image_rel_id=image_rel,
        anchor=None if inline else AnchorPosition(
            horizontal_relative=style.get("mso-position-horizontal-relative") or None,
            vertical_relative=style.get("mso-position-vertical-relative") or None,
            horizontal_offset=_length_emu(style.get("margin-left")),
            vertical_offset=_length_emu(style.get("margin-top")),
            horizontal_align=style.get("mso-position-horizontal") or None,
            vertical_align=style.get("mso-position-vertical") or None,
            behind_doc=behind,
        ),
        element=shape,
    )


__all__ = ["ObjectContext", "choose_alternate_content", "parse_objects"]
