"""实际值的测量与展示（纯函数）：字符数权重、东亚字体归属、占比概况、字号 / 颜色 / 行距的展示串。

口径（检查函数共用）：

- **字数**：段落文字里去掉记号字符（制表符、换行、分页符、行内对象占位……文档模型的 ``MARKER_CHARS``）后的
  字符数，按码点计；空格算 1 个字。
- **东亚字体**：一个字符用哪个字体槽位由 Word 按字符区段决定（``Fonts.for_char``）。字体类检查只看
  **东亚槽位**（中日韩文字、全角符号，以及 ``w:hint="eastAsia"`` 的两可符号）；西文与数字用西文字体，不参与。
- **字体名比较**：去空白、NFKC 归一、不分大小写；常见中文字体的中文名与英文名（宋体 / SimSun……）算同一种。
- **占比概况**：按字数（字号、颜色按全部可见字符；字体按东亚字符）或按对象数（段落、节）计，取整到百分点，
  最多列前几种，其余并成「其他」。按文档里实际写的值分列（显式黑色与自动色各算一栏，虽然判定时都按黑）；
  数量降序，并列按文档里首次出现的先后。
"""

from __future__ import annotations

import functools
import unicodedata
from typing import Any, Mapping, Optional

from backend.services.blind_check_docx.model import Color, Fonts, MARKER_CHARS, ParaProps
from backend.services.blind_check_values import CHINESE_SIZES

_SIZE_NAMES: dict[float, str] = {pt: name for name, pt in CHINESE_SIZES}

# 常见中文字体：英文名（去空白、小写）→ 中文名。文档里写英文名、要求里写中文名（或反过来）时算同一种字体。
# 「仿宋 / 仿宋_GB2312」「楷体 / 楷体_GB2312」是同一字族的新旧两套字体名，算同一种。
FONT_ALIASES: Mapping[str, str] = {
    "simsun": "宋体", "宋体": "宋体",
    "nsimsun": "新宋体", "新宋体": "新宋体",
    "simhei": "黑体", "黑体": "黑体",
    "fangsong": "仿宋", "仿宋": "仿宋", "fangsong_gb2312": "仿宋", "仿宋_gb2312": "仿宋", "仿宋gb2312": "仿宋",
    "kaiti": "楷体", "楷体": "楷体", "kaiti_gb2312": "楷体", "楷体_gb2312": "楷体", "楷体gb2312": "楷体",
    "microsoftyahei": "微软雅黑", "微软雅黑": "微软雅黑",
    "dengxian": "等线", "等线": "等线",
    "stkaiti": "华文楷体", "华文楷体": "华文楷体",
    "stfangsong": "华文仿宋", "华文仿宋": "华文仿宋",
    "stsong": "华文宋体", "华文宋体": "华文宋体",
    "stzhongsong": "华文中宋", "华文中宋": "华文中宋",
    "stxihei": "华文细黑", "华文细黑": "华文细黑",
    "lisu": "隶书", "隶书": "隶书",
    "youyuan": "幼圆", "幼圆": "幼圆",
    "sourcehanserifsc": "思源宋体", "sourcehanserif": "思源宋体", "思源宋体": "思源宋体",
    "sourcehansanssc": "思源黑体", "sourcehansans": "思源黑体", "思源黑体": "思源黑体",
    "fzshusong": "方正书宋", "方正书宋": "方正书宋",
    "fzfangsong": "方正仿宋", "方正仿宋": "方正仿宋",
    "fzkai": "方正楷体", "方正楷体": "方正楷体",
    "fzhei": "方正黑体", "方正黑体": "方正黑体",
}


def font_key(name: Optional[str]) -> Optional[str]:
    """字体名的比较键：去空白、NFKC 归一、小写，再按别名表并到中文名；None 原样返回（解析不出）。"""
    if not name:
        return None
    folded = "".join(unicodedata.normalize("NFKC", name).split()).casefold()
    return FONT_ALIASES.get(folded, folded)


def has_cjk_font(fonts: list[str]) -> bool:
    """一组要求字体里有没有中文字体名（含别名表里的英文名）：只有西文字体名时字体检查没法按东亚槽位比。"""
    for name in fonts:
        key = font_key(name) or ""
        if key in FONT_ALIASES or any("\u4e00" <= ch <= "\u9fff" for ch in key):
            return True
    return False


def visible_length(text: str) -> int:
    """去掉记号字符后的字数。"""
    return sum(1 for ch in text if ch not in MARKER_CHARS)


def _probe(hint: Optional[str]) -> Fonts:
    return Fonts(ascii="a", hAnsi="h", eastAsia="e", cs="c", hint=hint)


@functools.lru_cache(maxsize=8192)
def _uses_east_asia(ch: str, hint: Optional[str]) -> bool:
    return _probe(hint).for_char(ch) == "e"


def east_asia_length(text: str, hint: Optional[str]) -> int:
    """这段文字里用东亚字体槽位显示的字符数。"""
    return sum(1 for ch in text if ch not in MARKER_CHARS and _uses_east_asia(ch, hint))


def size_label(half_points: Optional[int]) -> str:
    """字号展示：有中文字号名写「四号（14磅）」，否则写「12.5磅」。"""
    if half_points is None:
        return "未设置"
    pt = half_points / 2
    name = _SIZE_NAMES.get(pt)
    return "%s（%s磅）" % (name, fmt_number(pt)) if name else "%s磅" % fmt_number(pt)


def fmt_number(value: float) -> str:
    """25.0 → "25"，28.5 → "28.5"。"""
    return str(int(value)) if float(value).is_integer() else ("%.2f" % value).rstrip("0").rstrip(".")


def color_facts(color: Optional[Color]) -> tuple[str, Optional[str]]:
    """文字颜色的判定：("black" | "auto" | "rgb" | "unknown", RGB 或 None)。

    没设颜色与「自动」在白底页面上都显示成黑——按黑计；算不出 RGB 的主题色是 unknown。
    """
    if color is None or color.auto:
        return "auto", None
    if color.rgb:
        return ("black", color.rgb) if color.rgb.upper() == "000000" else ("rgb", color.rgb.upper())
    return "unknown", None


_COMMON_COLORS: tuple[tuple[str, str], ...] = (
    ("FF0000", "红色"), ("C00000", "深红"), ("FFC000", "橙色"), ("FFFF00", "黄色"), ("00B050", "绿色"),
    ("0070C0", "蓝色"), ("7030A0", "紫色"), ("808080", "灰色"), ("595959", "深灰"), ("FFFFFF", "白色"),
)


def color_label(kind: str, rgb: Optional[str]) -> str:
    """颜色展示：黑色 / 自动（按黑）/ 红色（FF0000）/ #1F2E3E / 未识别。"""
    if kind == "black":
        return "黑色（000000）" if rgb else "黑色"
    if kind == "auto":
        return "自动色（按黑）"
    if kind == "rgb":
        name = next((label for code, label in _COMMON_COLORS if code == rgb), None)
        return "%s（%s）" % (name, rgb) if name else "#%s" % rgb
    return "未识别"


def line_spacing_actual(props: ParaProps) -> tuple[Optional[dict[str, Any]], str, Optional[str]]:
    """段落的有效行距 → (机器值, 展示串, 方式 single / multiple / exact / atLeast)。

    没写行距（哪一层都没写）按 Word 的缺省显示——单倍；机器值里带 ``implicit=True`` 以便区分。
    """
    rule = props.line_rule or "auto"
    if rule == "auto":
        if props.line is None:
            return {"rule": "single", "implicit": True}, "单倍行距（未显式设置）", "single"
        multiple = props.line / 240
        if abs(multiple - 1.0) < 1e-9:
            return {"rule": "single"}, "单倍行距", "single"
        return {"rule": "multiple", "multiple": round(multiple, 4)}, "%s倍行距" % fmt_number(multiple), "multiple"
    pt = props.line / 20
    if rule == "exact":
        return {"rule": "exact", "pt": pt}, "固定值%s磅" % fmt_number(pt), "exact"
    return {"rule": "atLeast", "pt": pt}, "最小值%s磅" % fmt_number(pt), "atLeast"


def share_summary(counts: Mapping[Optional[Any], int], *, label_of, top: int = 4, unit: str = "") -> str:
    """占比概况：「宋体 95% / 黑体 5%」。``counts`` 是 {键: 数量}；``label_of`` 把键变成展示名（None = 判不准）。

    按数量降序；数量相同的按**首次出现**的次序（``counts`` 的插入顺序 = 文档里的先后），不按键的名字排——
    字号并列 50% 时文档里先出现的那个排前面，读起来与原文一致。
    """
    total = sum(counts.values())
    if not total:
        return ""
    ranked = sorted(counts.items(), key=lambda pair: -pair[1])
    parts = []
    for key, count in ranked[:top]:
        parts.append("%s %d%%%s" % (label_of(key), round(count * 100 / total), "（%d%s）" % (count, unit) if unit else ""))
    rest = ranked[top:]
    if rest:
        parts.append("其他 %d 种 %d%%" % (len(rest), round(sum(c for _k, c in rest) * 100 / total)))
    return " / ".join(parts)


__all__ = [
    "FONT_ALIASES", "color_facts", "color_label", "east_asia_length", "font_key", "fmt_number", "has_cjk_font",
    "line_spacing_actual", "share_summary", "size_label", "visible_length",
]
