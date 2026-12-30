"""包级部件的读取：关系、内容类型、文档属性、设置、主题、媒体清单。

每个函数都是「一个部件的根元素 → 一个数据类」，不碰 zip（zip 由 loader 打开、部件字节由 loader 读出）。
"""

from __future__ import annotations

from typing import Any, Callable, Iterable, Optional

from backend.services.blind_check_docx.model import (
    AppProperties,
    CoreProperties,
    CustomProperty,
    DocumentProtection,
    MediaPart,
    Settings,
    Theme,
    ThemeFontLang,
    ThemeFonts,
)
from backend.services.blind_check_docx.xmlutil import (
    NS_A,
    NS_CP,
    NS_DC,
    NS_DCTERMS,
    NS_PACKAGE_REL,
    W_COMPATSETTING,
    first_child,
    hex_color,
    is_type,
    local_name,
    normalize_part_name,
    on_off,
    resolve_target,
    to_int,
    w,
)


def _text(element: Any) -> Optional[str]:
    if element is None or element.text is None:
        return None
    value = element.text.strip()
    return value or None


# ---------------------------------------------------------------------------
# 关系
# ---------------------------------------------------------------------------


class RelationshipSet:
    """一个部件的关系（``_rels/*.rels``）。按 r:id 取，或按类型后缀取（如 "/header"）。"""

    def __init__(self, source_part: str, root: Any) -> None:
        self.source_part = source_part
        self._by_id: dict[str, "Relation"] = {}
        self._items: list["Relation"] = []
        for rel in root if root is not None else ():
            if rel.tag != "{%s}Relationship" % NS_PACKAGE_REL:
                continue
            rel_id = rel.get("Id")
            if not rel_id:
                continue
            external = (rel.get("TargetMode") or "").strip().lower() == "external"
            target = rel.get("Target") or ""
            relation = Relation(
                id=rel_id,
                type=rel.get("Type") or "",
                target=target,
                external=external,
                resolved=None if external else resolve_target(source_part, target),
            )
            self._by_id[rel_id] = relation
            self._items.append(relation)

    def get(self, rel_id: Optional[str]) -> Optional["Relation"]:
        return self._by_id.get(rel_id) if rel_id is not None else None

    def by_type(self, suffix: str) -> tuple["Relation", ...]:
        return tuple(rel for rel in self._items if is_type(rel.type, suffix))

    def first_by_type(self, suffix: str) -> Optional["Relation"]:
        for rel in self._items:
            if is_type(rel.type, suffix):
                return rel
        return None

    def __len__(self) -> int:
        return len(self._items)


class Relation:
    """一条关系。``resolved`` 是内部目标的包内部件名（外部链接为 None）。"""

    __slots__ = ("id", "type", "target", "external", "resolved")

    def __init__(self, id: str, type: str, target: str, external: bool, resolved: Optional[str]) -> None:
        self.id = id
        self.type = type
        self.target = target
        self.external = external
        self.resolved = resolved

    def __repr__(self) -> str:
        return "Relation(%s %s %s)" % (self.id, self.type.rsplit("/", 1)[-1], self.resolved or self.target)


# ---------------------------------------------------------------------------
# 内容类型
# ---------------------------------------------------------------------------


class ContentTypes:
    """``[Content_Types].xml``：按扩展名 / 按部件名查内容类型。"""

    def __init__(self, root: Any) -> None:
        self.defaults: dict[str, str] = {}
        self.overrides: dict[str, str] = {}
        for child in root if root is not None else ():
            tag = local_name(child.tag)
            if tag == "Default":
                ext = (child.get("Extension") or "").lower()
                if ext:
                    self.defaults[ext] = child.get("ContentType") or ""
            elif tag == "Override":
                part = child.get("PartName") or ""
                if part:
                    self.overrides[normalize_part_name(part)] = child.get("ContentType") or ""

    def of(self, part: str) -> Optional[str]:
        name = normalize_part_name(part)
        if name in self.overrides:
            return self.overrides[name] or None
        ext = name.rsplit(".", 1)[-1].lower() if "." in name.rsplit("/", 1)[-1] else ""
        return self.defaults.get(ext)


# ---------------------------------------------------------------------------
# 文档属性
# ---------------------------------------------------------------------------


def parse_core_properties(root: Any) -> CoreProperties:
    """docProps/core.xml。"""
    if root is None:
        return CoreProperties()
    values: dict[str, Optional[str]] = {}

    def grab(namespace: str, *names: str) -> Optional[str]:
        for name in names:
            value = _text(root.find("{%s}%s" % (namespace, name)))
            if value is not None:
                return value
        return None

    return CoreProperties(
        creator=grab(NS_DC, "creator"),
        last_modified_by=grab(NS_CP, "lastModifiedBy"),
        title=grab(NS_DC, "title"),
        subject=grab(NS_DC, "subject"),
        keywords=grab(NS_CP, "keywords"),
        description=grab(NS_DC, "description"),
        category=grab(NS_CP, "category"),
        content_status=grab(NS_CP, "contentStatus"),
        identifier=grab(NS_DC, "identifier"),
        language=grab(NS_DC, "language"),
        version=grab(NS_CP, "version"),
        revision=grab(NS_CP, "revision"),
        created=grab(NS_DCTERMS, "created"),
        modified=grab(NS_DCTERMS, "modified"),
    )


_APP_TEXT_FIELDS = {
    "Template": "template", "Manager": "manager", "Company": "company", "Pages": "pages", "Words": "words",
    "Characters": "characters", "CharactersWithSpaces": "characters_with_spaces", "Lines": "lines",
    "Paragraphs": "paragraphs", "TotalTime": "total_time", "Application": "application",
    "AppVersion": "app_version", "DocSecurity": "doc_security", "PresentationFormat": "presentation_format",
}  # HyperlinkBase 等没建字段的元素进 AppProperties.other


def parse_app_properties(root: Any) -> AppProperties:
    """docProps/app.xml。没建字段的子元素进 ``other``（HeadingPairs / TitlesOfParts 是嵌套结构，不取）。"""
    fields: dict[str, Any] = {}
    other: dict[str, str] = {}
    for child in root if root is not None else ():
        name = local_name(child.tag)
        if name in ("HeadingPairs", "TitlesOfParts"):
            continue
        text = _text(child)
        if text is None:
            continue
        if name == "HyperlinksChanged":
            fields["hyperlinks_changed"] = text.strip().lower() in ("true", "1", "on")
            continue
        key = _APP_TEXT_FIELDS.get(name)
        if key is not None:
            fields[key] = text
        else:
            other[name] = text
    return AppProperties(**fields, other=other)


def parse_custom_properties(root: Any) -> tuple[CustomProperty, ...]:
    """docProps/custom.xml。值统一按字符串给（布尔为 "true" / "false"）。"""
    items: list[CustomProperty] = []
    for prop in root if root is not None else ():
        if local_name(prop.tag) != "property":
            continue
        name = prop.get("name") or ""
        value_element = prop[0] if len(prop) else None
        value = None
        value_type = None
        if value_element is not None:
            value = value_element.text if value_element.text is not None else ""
            value_type = local_name(value_element.tag).lower()
        items.append(
            CustomProperty(
                name=name,
                value=value,
                value_type=value_type,
                fmt_id=prop.get("fmtid"),
                pid=prop.get("pid"),
            )
        )
    return tuple(items)


# ---------------------------------------------------------------------------
# 设置
# ---------------------------------------------------------------------------


def parse_settings(root: Any) -> Settings:
    """word/settings.xml：与检查有关的几项 + 完整的顶层元素清单。"""
    if root is None:
        return Settings()
    values: dict[str, Any] = {}
    raw: dict[str, list[dict[str, str]]] = {}
    compat: list[str] = []
    compat_settings: list[tuple[str, str, str]] = []
    for child in root:
        name = local_name(child.tag)
        if not name:
            continue
        attrs = {local_name(key): value for key, value in child.attrib.items()}
        raw.setdefault(name, []).append(attrs)
        if name == "trackRevisions":
            values["track_revisions"] = on_off(child)
        elif name == "documentProtection":
            values["document_protection"] = DocumentProtection(
                edit=attrs.get("edit"),
                enforcement=(attrs.get("enforcement", "") or "").strip().lower() in ("true", "1", "on"),
                cryptography_provider_type=attrs.get("cryptProviderType"),
                hash=attrs.get("hash"),
            )
        elif name in ("evenAndOddHeaders", "mirrorMargins", "displayBackgroundShape", "doNotTrackMoves", "doNotTrackFormatting"):
            values[_SNAKE[name]] = on_off(child)
        elif name == "themeFontLang":
            values["theme_font_lang"] = ThemeFontLang(
                value=attrs.get("val"), east_asia=attrs.get("eastAsia"), bidi=attrs.get("bidi"))
        elif name == "defaultTabStop":
            values["default_tab_stop"] = to_int(attrs.get("val"))
        elif name == "characterSpacingControl":
            values["character_spacing_control"] = attrs.get("val")
        elif name == "attachedTemplate":
            values["attached_template"] = attrs.get("val")
        elif name == "removePersonalInformation":
            values["remove_personal_information"] = on_off(child)
        elif name == "defaultTableStyle":
            values["default_table_style"] = attrs.get("val")
        elif name == "compat":
            for item in child:
                item_name = local_name(item.tag)
                if not item_name:
                    continue
                if item.tag == W_COMPATSETTING:  # <w:compatSetting w:name="compatibilityMode" …/>：记它的名字
                    setting_name = item.get(w("name")) or item_name
                    compat.append(setting_name)
                    compat_settings.append(
                        (setting_name, item.get(w("uri")) or "", item.get(w("val")) or ""))
                else:
                    compat.append(item_name)
    values["compat"] = tuple(compat)
    values["compat_settings"] = tuple(compat_settings)
    values["raw"] = {name: tuple(occurrences) for name, occurrences in raw.items()}
    return Settings(**values)


_SNAKE = {
    "evenAndOddHeaders": "even_and_odd_headers",
    "mirrorMargins": "mirror_margins",
    "displayBackgroundShape": "display_background_shape",
    "doNotTrackMoves": "do_not_track_moves",
    "doNotTrackFormatting": "do_not_track_formatting",
}


# ---------------------------------------------------------------------------
# 主题
# ---------------------------------------------------------------------------

# a:sysClr 没写 lastClr 时按 Windows 默认系统色
_SYSTEM_COLORS: dict[str, str] = {
    "windowtext": "000000", "window": "FFFFFF", "menutext": "000000", "menu": "C0C0C0",
    "highlight": "0A246A", "highlighttext": "FFFFFF", "buttontext": "000000", "buttonface": "C0C0C0",
    "buttonshadow": "808080", "inactivecaptiontext": "000000", "activeborder": "C0C0C0",
    "inactiveborder": "C0C0C0", "appworkspace": "808080", "captiontext": "FFFFFF", "activecaption": "000080",
    "inactivecaption": "808080", "background": "000000", "scrollbar": "C0C0C0", "graytext": "808080",
    "3ddkshadow": "000000", "3dlight": "C0C0C0", "infobackground": "FFFFE1", "infotext": "000000",
    "hotlight": "000080", "gradientactivecaption": "000080", "gradientinactivecaption": "C0C0C0",
}


def _theme_fonts(group: Any) -> ThemeFonts:
    latin = first_child(group, "{%s}latin" % NS_A)
    ea = first_child(group, "{%s}ea" % NS_A)
    cs = first_child(group, "{%s}cs" % NS_A)
    scripts: dict[str, str] = {}
    for font in group:
        if font.tag == "{%s}font" % NS_A and font.get("script"):
            typeface = (font.get("typeface") or "").strip()
            if typeface:
                scripts[font.get("script")] = typeface
    return ThemeFonts(
        latin=(latin.get("typeface") or "").strip() or None if latin is not None else None,
        ea=(ea.get("typeface") or "").strip() or None if ea is not None else None,
        cs=(cs.get("typeface") or "").strip() or None if cs is not None else None,
        scripts=scripts,
    )


def _color_of(container: Any, warn: Optional[Callable[[str], None]], part: str, label: str) -> Optional[str]:
    for child in container:
        name = local_name(child.tag)
        if name == "srgbClr":
            return hex_color(child.get("val"))
        if name == "sysClr":
            return hex_color(child.get("lastClr")) or _SYSTEM_COLORS.get((child.get("val") or "").strip().lower())
        if name == "scrgbClr":
            try:
                channels = [max(0, min(255, round(float(child.get(k, "0")) * 255))) for k in ("r", "g", "b")]
            except ValueError:
                return None
            return "".join("%02X" % c for c in channels)
        if warn is not None:
            warn("主题部件 %s 的 %s 用了暂不支持的取色方式（%s），该主题色按缺失处理" % (part, label, name))
        return None
    return None


def parse_theme(root: Any, part: str, warn: Optional[Callable[[str], None]] = None) -> Theme:
    """word/theme/theme1.xml → Theme（字体方案 + 配色方案）。"""
    if root is None:
        return Theme(part=part)
    elements = first_child(root, "{%s}themeElements" % NS_A)
    font_scheme = first_child(elements, "{%s}fontScheme" % NS_A) if elements is not None else None
    color_scheme = first_child(elements, "{%s}clrScheme" % NS_A) if elements is not None else None
    colors: dict[str, str] = {}
    if color_scheme is not None:
        for slot in color_scheme:
            name = local_name(slot.tag).lower()
            if not name:
                continue
            rgb = _color_of(slot, warn, part, name)
            if rgb is not None:
                colors[name] = rgb
    return Theme(
        part=part,
        name=root.get("name"),
        major=_theme_fonts(first_child(font_scheme, "{%s}majorFont" % NS_A)) if font_scheme is not None else None,
        minor=_theme_fonts(first_child(font_scheme, "{%s}minorFont" % NS_A)) if font_scheme is not None else None,
        colors=colors,
    )


# ---------------------------------------------------------------------------
# 媒体
# ---------------------------------------------------------------------------


def list_media(entries: Iterable[tuple[str, int]], content_types: ContentTypes) -> tuple[MediaPart, ...]:
    """zip 里的 ``word/media/*`` 条目 → MediaPart 列表。``entries`` 是 ``(部件名, 字节数)``。

    个别生成器把条目名里的分隔符写成反斜杠，这里统一成 ``/`` 再判断。
    """
    items: list[MediaPart] = []
    for name, size in entries:
        normalized = normalize_part_name(name)
        if normalized.startswith("word/media/") and not normalized.endswith("/"):
            items.append(MediaPart(part=normalized, content_type=content_types.of(normalized), size=size))
    return tuple(sorted(items, key=lambda item: item.part))


__all__ = [
    "ContentTypes",
    "Relation",
    "RelationshipSet",
    "parse_app_properties",
    "parse_core_properties",
    "parse_custom_properties",
    "parse_settings",
    "parse_theme",
    "list_media",
]
