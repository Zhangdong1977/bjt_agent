"""暗标检查项「要求」取值的规范化（doc/workspace/49-blind-check-web-scheme.md §4.1，任务 02）。

方案里的「要求」是给人看的文字——模板库规则表的「要求」列、粘贴要求由 LLM 解析出的
检查项、用户在检查项编辑框里填的值：``"四号（14磅）"``、``"固定值25磅"``、``"同正文"``。
检查引擎要比对的是机器值：半磅值 28、``{"rule": "exact", "pt": 25.0}``、「继承正文字号」。
本模块只放**常量与纯函数**（不 import 模型 / DB / Redis）：输入一个检测项的取值定义
（:class:`FieldSpec`，来自检测项目录）和原文，输出 :class:`NormalizedValue`。

口径：

* 解析得出来 → ``ok=True``：``value`` 是带类型的机器值，``display`` 是给界面 / 报告看的规范写法。
* 空值（空串、「（空）」）→ 按目录的空值口径处理：开关项为 ``False``；目录标了「同正文」
  语义的项（模板库 ``empty_value="inherit"``）变成继承；其余为 ``value=None``（未设置）并给提示。
* 解析不出来 → ``ok=False`` 且 ``error`` 写明原因，**不猜**——宁可让用户改，也不悄悄按某个
  理解去比对。
* ``warnings`` 是不阻塞的说明（单位换算过、裸数字按什么理解……）。

同一语义的检测项归成一类解析，按 item_key 判定而不单看模板库声明的类型——模板库里
「正文首行缩进」声明成 select，实际取值却是 ``"2.0"`` 这类自由数字。

语料回归：模板库 4,387 个实例全部解析得通，见 tests/test_blind_check_value_normalizers.py。
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from typing import Any

# ---------------------------------------------------------------------------
# 等级：模板库规则表「等级」列 → 等级代码
# ---------------------------------------------------------------------------

FATAL = "fatal"
NORMAL = "normal"
INFO = "info"
OFF = "off"
LEVEL_CODES: tuple[str, ...] = (FATAL, NORMAL, INFO, OFF)
LEVEL_LABELS: dict[str, str] = {"废标项": FATAL, "一般项": NORMAL, "信息": INFO, "关闭": OFF}


def normalize_level(raw: Any) -> str | None:
    """「废标项 / 一般项 / 信息 / 关闭」→ fatal / normal / info / off；认不出返回 None。"""
    text = _strip_punct(_tight(raw))
    if text in LEVEL_LABELS:
        return LEVEL_LABELS[text]
    return text if text in LEVEL_CODES else None


# ---------------------------------------------------------------------------
# 结果与输入定义
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class NormalizedValue:
    """一条「要求」的规范化结果。"""

    ok: bool
    # 机器值：开关项 bool；字号 int（半磅）；数值项 int / float，区间为 {"min", "max"}；
    # 行距 {"rule": "exact", "pt"} / {"rule": "multiple", "multiple"} / {"rule": "single"}；
    # 枚举项是目录里的选项值；字体 / 关键词 list[str]；未设置为 None。
    value: bool | float | int | str | list | dict | None
    # 给界面 / 报告看的规范写法；解析失败时是原文
    display: str
    # 「同正文」/「继承通用设置」的继承目标 (group_key, item_key)；此时 value 为 None
    inherit_from: tuple[str, str] | None = None
    # 解析失败的原因（中文）；ok=True 时为 None
    error: str | None = None
    warnings: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class FieldSpec:
    """目录里一个检测项的取值定义（纯数据）：规范化只看这些。"""

    group_key: str
    item_key: str
    # select / num / check / font / textarea（模板库字段类型）
    field_type: str
    unit: str | None = None
    # [(value, label), ...]
    options: tuple[tuple[Any, str], ...] = ()
    # 模板库的空值口径：empty_value="inherit" 或 empty_label 以「同正文」开头的项，空值即继承
    empty_value: Any = None
    empty_label: str | None = None


@dataclass(frozen=True)
class InheritTargets:
    """一个检测项的两种继承：各自继承到哪个检测项，None 表示没有这种继承。"""

    body: tuple[str, str] | None = None  # 「同正文」
    generic: tuple[str, str] | None = None  # 「继承通用设置」（只有分级覆盖项有）


# 「同正文」关系。前六项是任务卡列明的；其余来自模板库自己的口径——
# figure_unit_indent_chars 的 empty_label 是「同正文（按正文缩进要求判）」，
# lvN_size / lvN_align 的选项里有「（同正文）」，lvN_* 留空即「继承通用」。
INHERIT_TARGETS: dict[tuple[str, str], InheritTargets] = {
    ("figure", "caption_font_names"): InheritTargets(body=("body", "font_names")),
    ("figure", "caption_size_half_points"): InheritTargets(body=("body", "size_half_points")),
    ("figure", "caption_align"): InheritTargets(body=("body", "align")),
    ("figure", "caption_indent_chars"): InheritTargets(body=("body", "first_line_indent_chars")),
    ("figure", "caption_line_spacing"): InheritTargets(body=("paragraph", "line_spacing")),
    ("figure", "figure_unit_align"): InheritTargets(body=("body", "align")),
    ("figure", "figure_unit_indent_chars"): InheritTargets(body=("body", "first_line_indent_chars")),
}
for _level in range(1, 8):
    INHERIT_TARGETS[("heading", f"lv{_level}_size")] = InheritTargets(
        body=("body", "size_half_points"), generic=("heading", "size_half_points")
    )
    INHERIT_TARGETS[("heading", f"lv{_level}_align")] = InheritTargets(
        body=("body", "align"), generic=("heading", "align")
    )
    INHERIT_TARGETS[("heading", f"lv{_level}_font")] = InheritTargets(generic=("heading", "font_names"))
    INHERIT_TARGETS[("heading", f"lv{_level}_indent_chars")] = InheritTargets(
        generic=("heading", "indent_chars")
    )

_BODY_INHERIT_DISPLAY = "同正文"
_GENERIC_INHERIT_DISPLAY = "继承通用设置"
_UNSET_DISPLAY = "未设置"

# 中文字号名 → 磅值（与模板库字号选项逐一对应；半磅值 = 磅值 × 2）
CHINESE_SIZES: tuple[tuple[str, float], ...] = (
    ("初号", 42.0), ("小初", 36.0), ("一号", 26.0), ("小一", 24.0),
    ("二号", 22.0), ("小二", 18.0), ("三号", 16.0), ("小三", 15.0),
    ("四号", 14.0), ("小四", 12.0), ("五号", 10.5), ("小五", 9.0),
    ("六号", 7.5), ("小六", 6.5), ("七号", 5.5), ("八号", 5.0),
)
_SIZE_PT_BY_NAME = dict(CHINESE_SIZES)
_SIZE_NAME_BY_PT = {pt: name for name, pt in CHINESE_SIZES}
_SIZE_HALF_POINTS = {int(pt * 2) for _, pt in CHINESE_SIZES}


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------


def normalize_requirement(spec: FieldSpec, raw: Any) -> NormalizedValue:
    """把一条「要求」原文规范化成机器值（口径见模块说明）。"""
    if isinstance(raw, (list, dict, tuple, set)):
        return _fail(raw, f"要求取值应为文字，收到 {type(raw).__name__}")
    body = _strip_punct(_tight(raw))
    if not body or body in _EMPTY_MARKERS:
        return _normalize_empty(spec, body)

    inherit_kind = _inherit_kind(spec, body)
    if inherit_kind is not None:
        targets = INHERIT_TARGETS.get((spec.group_key, spec.item_key))
        target = getattr(targets, inherit_kind) if targets else None
        if target is None:
            name = _BODY_INHERIT_DISPLAY if inherit_kind == "body" else _GENERIC_INHERIT_DISPLAY
            return _fail(raw, f"本项不支持「{name}」")
        display = _BODY_INHERIT_DISPLAY if inherit_kind == "body" else _GENERIC_INHERIT_DISPLAY
        return _ok(None, display, inherit_from=target)

    handler = {
        "check": _normalize_check,
        "must_bold": _normalize_must_bold,
        "font": _normalize_font,
        "textarea": _normalize_textarea,
        "line_spacing": _normalize_line_spacing,
        "size": _normalize_size,
        "select": _normalize_select,
        "number": _normalize_number,
    }[_family(spec)]
    return handler(spec, raw, body)


def _family(spec: FieldSpec) -> str:
    """检测项按哪一类解析；同类的取值写法相同，与模板库声明的类型不必一致。"""
    key = spec.item_key
    if key.endswith("_must_bold"):
        return "must_bold"
    if spec.field_type in ("check", "font", "textarea"):
        return spec.field_type
    if key.endswith(("line_spacing", "line_spacing_pt")):  # 行距：段落 / 题注 / 图表内 / 标题 / 目录
        return "line_spacing"
    if key == "size_half_points" or key.endswith("_size"):
        return "size"
    if key.endswith("indent_chars") or spec.field_type == "num":
        return "number"
    if spec.field_type == "select":
        return "select"
    raise ValueError(f"未知的字段类型「{spec.field_type}」（{spec.group_key}.{key}）")


# ---------------------------------------------------------------------------
# 空值与继承
# ---------------------------------------------------------------------------

# 模板库规则表里表示「没填」的写法
_EMPTY_MARKERS = frozenset({"(空)", "空", "-", "—"})
_GENERIC_INHERIT_MARKERS = frozenset({"继承通用设置", "继承通用"})


def _normalize_empty(spec: FieldSpec, body: str) -> NormalizedValue:
    """空串 / 「（空）」：开关项为否；目录把空值定义成继承的项变成继承；其余未设置。"""
    # 「（空）」是显式写出来的，处理方式要说清楚；真留空只提示结果
    note = f"要求为「{body}」，" if body else ""
    if spec.field_type == "check":
        return _ok(False, "否", warnings=[f"{note}开关项按「否」处理"] if note else [])

    # 模板库说空值即「同正文」的写法：empty_value="inherit"、empty_label 以「同正文」开头，
    # 或选项里只有「同正文」这一种继承（有「继承通用设置」选项的，空值对应的是后者）
    label = spec.empty_label or ""
    has_body_option = any("同正文" in text for _, text in spec.options)
    has_generic_option = any(text in _GENERIC_INHERIT_MARKERS for _, text in spec.options)
    follows_body = spec.empty_value == "inherit" or label.startswith("同正文") or (has_body_option and not has_generic_option)
    # 分级覆盖项（lvN_*）留空即「继承通用设置」；没有对应继承目标的按未设置
    targets = INHERIT_TARGETS.get((spec.group_key, spec.item_key))
    target = (targets.body if follows_body else targets.generic) if targets else None
    if target is None:
        return _ok(None, _UNSET_DISPLAY, warnings=[f"{note or '要求为空，'}按未设置处理"])
    if follows_body:
        return _ok(None, _BODY_INHERIT_DISPLAY, inherit_from=target, warnings=[f"{note}按空值口径「同正文」处理"] if note else [])
    return _ok(None, _GENERIC_INHERIT_DISPLAY, inherit_from=target, warnings=[f"{note}按空值口径「继承通用设置」处理"] if note else [])


def _inherit_kind(spec: FieldSpec, body: str) -> str | None:
    """原文是不是继承标记：「同正文」/「继承通用设置」，或目录里对应的选项值（body / 0 / inherit）。"""
    core = body.strip("()")
    if core == "inherit" or core.startswith("同正文"):
        return "body"
    if body in _GENERIC_INHERIT_MARKERS:
        return "generic"
    for value, label in spec.options:
        if str(value).casefold() == body:
            if "同正文" in label:
                return "body"
            if label in _GENERIC_INHERIT_MARKERS:
                return "generic"
    return None


# ---------------------------------------------------------------------------
# 开关项
# ---------------------------------------------------------------------------

_CHECK_TRUE = frozenset({"是", "开启", "启用", "开", "打开", "勾选", "true", "yes", "on", "1", "需要", "必须", "要求", "禁"})
_CHECK_FALSE = frozenset({"否", "关闭", "关", "不检", "不检测", "不检查", "不启用", "禁用", "停用", "false", "no", "off", "0", "无"})
# 出现在任意位置就认：「不得 / 不允许 / 禁止 / 必须…」是把禁令或要求打开，「不检（测）…」是不查。
_CHECK_FALSE_WORDS = re.compile(r"不检(?:测|查)?|不启用|禁用|停用")
_CHECK_TRUE_WORDS = re.compile(r"必须|禁止|严禁|不得|不允许|不能|不可|应当|应该")
# 只看开头的：「须设置…」「需要…」「要求…」。放开到任意位置会误伤「无须」「不需要」。
# 「不需要 / 不要求…」两种都不判——既可能是不查，也可能是「不需要设置页码」这类禁令，认不出。
_CHECK_TRUE_PREFIXES = ("须", "需要", "要求", "应")


def _normalize_check(spec: FieldSpec, raw: Any, body: str) -> NormalizedValue:
    if body in _CHECK_FALSE or _CHECK_FALSE_WORDS.search(body):
        return _ok(False, "否")
    if body in _CHECK_TRUE or _CHECK_TRUE_WORDS.search(body) or body.startswith(_CHECK_TRUE_PREFIXES):
        return _ok(True, "是")
    return _fail(raw, f"无法判断开关取值「{body}」：请填「是」或「否」")


def _normalize_must_bold(spec: FieldSpec, raw: Any, body: str) -> NormalizedValue:
    """lvN_must_bold：该级标题加不加粗——「该级必须加粗」为是，「该级不得加粗」为否。"""
    if re.search(r"不得|不允许|禁止|不能|不可|不加粗|不需|不要求|不要", body):
        return _ok(False, "该级不得加粗")
    if "加粗" in body or body in _CHECK_TRUE:
        return _ok(True, "该级必须加粗")
    if body in _CHECK_FALSE:
        return _ok(False, "该级不得加粗")
    return _fail(raw, f"无法判断该级是否加粗「{body}」：请填「该级必须加粗」或「该级不得加粗」")


# ---------------------------------------------------------------------------
# 字体与关键词（都是列表）
# ---------------------------------------------------------------------------

# 拉丁字体名的规范大小写（键：去空白、小写）；中文字体名没有大小写问题，其余字体名按原文保留
_CANONICAL_LATIN_FONTS = {"timesnewroman": "Times New Roman", "arial": "Arial"}
_FONT_SEPARATORS = re.compile(r"[、,，/;；|]+")
# 招标文件常把 Word 字体名「仿宋_GB2312」写成「仿宋-GB2312」，按连字符归一
_FONT_HYPHEN_RE = re.compile(r"(?<=[\u4e00-\u9fff])-(?=gb)", re.IGNORECASE)


def _normalize_font(spec: FieldSpec, raw: Any, body: str) -> NormalizedValue:
    fonts: list[str] = []
    for token in _FONT_SEPARATORS.split(_squash(raw)):
        name = _FONT_HYPHEN_RE.sub("_", " ".join(token.split()))
        if not name:
            continue
        canonical = _CANONICAL_LATIN_FONTS.get(re.sub(r"\s+", "", name).casefold(), name)
        if canonical not in fonts:
            fonts.append(canonical)
    return _ok(fonts, "、".join(fonts))


def _normalize_textarea(spec: FieldSpec, raw: Any, body: str) -> NormalizedValue:
    """关键词 / 特殊标点集合：按顿号、逗号、分号、换行拆成列表，去空去重。

    不做全角转半角：「￥」「＠」这类全角符号与半角是两个字符，改了就匹配不上文档里的原字符。
    """
    # 特殊标点集合每项是一个符号，空白也当分隔符；关键词里可能有空格（Times New Roman），不拆
    separators = r"[\s、,，;；]+" if spec.item_key == "special_puncts" else r"[、,，;；\n]+"
    items: list[str] = []
    for item in re.split(separators, _text(raw)):
        item = item.strip()
        if item and item not in items:
            items.append(item)
    return _ok(items, "、".join(items))


# ---------------------------------------------------------------------------
# 行距
# ---------------------------------------------------------------------------

_SPACING_OPTION_RE = re.compile(r"^exact(?P<pt>\d+(?:\.\d+)?)$|^auto(?P<code>115|15|2)?$")
_SPACING_MULTIPLE_RE = re.compile(r"^(?P<multiple>\d+(?:\.\d+)?)倍(?:行距)?$")
_SPACING_EXACT_RE = re.compile(r"^(?:固定值)?(?P<pt>\d+(?:\.\d+)?)(?P<unit>磅|pt)?$")
# 「单倍行距」记成 {"rule": "single"}（1 倍行距同理）；其余文字倍数统一成 multiple
_SPACING_SINGLE_WORDS = frozenset({"单倍行距", "单倍"})
_SPACING_MULTIPLE_WORDS = {"双倍行距": 2.0, "双倍": 2.0, "两倍行距": 2.0, "二倍行距": 2.0, "三倍行距": 3.0}
_SPACING_HELP = "可写「固定值25磅」「1.5倍行距」「单倍行距」"


def _normalize_line_spacing(spec: FieldSpec, raw: Any, body: str) -> NormalizedValue:
    if body in _SPACING_SINGLE_WORDS:
        return _single_spacing()
    if body in _SPACING_MULTIPLE_WORDS:
        return _multiple_spacing(_SPACING_MULTIPLE_WORDS[body])

    option = _SPACING_OPTION_RE.match(body)  # 模板库选项值：exact25 / auto15 / auto2 / auto
    if option:
        if option.group("pt"):
            return _exact_spacing(float(option.group("pt")))
        code = option.group("code")
        return _single_spacing() if code is None else _multiple_spacing({"115": 1.15, "15": 1.5, "2": 2.0}[code])

    multiple = _SPACING_MULTIPLE_RE.match(body)
    if multiple:
        value = float(multiple.group("multiple"))
        if value <= 0:
            return _fail(raw, f"行距倍数须大于 0，收到「{body}」")
        return _multiple_spacing(value)

    exact = _SPACING_EXACT_RE.match(body)
    if exact:
        value = float(exact.group("pt"))
        if value <= 0:
            return _fail(raw, f"行距磅值须大于 0，收到「{body}」")
        warnings = []
        if not exact.group("unit") and value < 5:
            # 「25」只能是磅数；「1.5」却多半是想写倍数——按磅数理解，但把理解方式说清楚
            warnings.append(f"裸数字「{body}」按固定值 {_fmt(value)} 磅理解；若指倍数请写「{body}倍行距」")
        return _exact_spacing(value, warnings)
    return _fail(raw, f"无法识别的行距写法「{body}」：{_SPACING_HELP}")


def _single_spacing() -> NormalizedValue:
    return _ok({"rule": "single"}, "单倍行距")


def _exact_spacing(pt: float, warnings: list[str] | None = None) -> NormalizedValue:
    return _ok({"rule": "exact", "pt": pt}, f"固定值{_fmt(pt)}磅", warnings=warnings)


def _multiple_spacing(multiple: float) -> NormalizedValue:
    return _single_spacing() if multiple == 1.0 else _ok({"rule": "multiple", "multiple": multiple}, f"{_fmt(multiple)}倍行距")


# ---------------------------------------------------------------------------
# 字号（机器值是半磅值）
# ---------------------------------------------------------------------------

# 字号名的两种写法：「初号」「四号」带号，「小初」「小四」不带号（写成「小四号」也认）
_SIZE_NAME_RE = re.compile(r"(?P<name>小初号?|初号|小[一二三四五六七八1-8]号?|[一二三四五六七八1-8]号)字?(?:\((?P<in_paren>\d+(?:\.\d+)?)磅\))?")
_SIZE_NAME_DIGITS = str.maketrans("12345678", "一二三四五六七八")
_SIZE_PT_RE = re.compile(r"(\d+(?:\.\d+)?)(磅|pt)")


def _normalize_size(spec: FieldSpec, raw: Any, body: str) -> NormalizedValue:
    """中文字号名 / 磅值 / 裸数字（半磅值）→ 半磅值；显示用「字号名（N磅）」。"""
    if body == "0":
        # 走到这里说明目录没有把 0 定义成继承（lv*_size 的 0 在前面已转成继承）：
        # 模板库用 0 表示「留空则不检查」，不是字号
        return _ok(None, _UNSET_DISPLAY, warnings=["字号要求为「0」，按未设置处理"])

    named = _SIZE_NAME_RE.fullmatch(body)
    if named:
        name = named.group("name").translate(_SIZE_NAME_DIGITS)  # 「3号」「小4」也按中文字号名认
        if name.startswith("小"):
            name = name.rstrip("号")
        pt = _SIZE_PT_BY_NAME[name]
        if named.group("in_paren") and float(named.group("in_paren")) != pt:
            in_paren = named.group("in_paren")
            return _fail(raw, f"字号名「{name}」是 {_fmt(pt)} 磅，与括号里的{in_paren}磅不一致")
        return _ok(int(pt * 2), f"{name}（{_fmt(pt)}磅）")

    with_unit = _SIZE_PT_RE.fullmatch(body)
    if with_unit:
        return _half_points_size(float(with_unit.group(1)) * 2, raw, body, unit=with_unit.group(2))

    if re.fullmatch(r"\d+", body):
        half_points = int(body)
        if half_points in _SIZE_HALF_POINTS:
            return _ok(half_points, _size_display(half_points))
        warnings = []
        if half_points in _SIZE_NAME_BY_PT:
            # 「14」多半是想写 14 磅（四号），按半磅值却是 7 磅——把理解方式说清楚
            named = _SIZE_NAME_BY_PT[half_points]
            warnings.append(f"裸数字「{body}」按半磅值理解（= {_fmt(half_points / 2)} 磅）；若指 {body} 磅（{named}）请写「{body}磅」")
        return _ok(half_points, f"{_fmt(half_points / 2)}磅", warnings=warnings)

    if re.fullmatch(r"\d+(?:\.\d+)?", body):
        return _fail(raw, f"裸数字按半磅值理解，{body} 不是整数；若指 {body} 磅请写「{body}磅」")
    return _fail(raw, f"无法识别的字号「{body}」：可写中文字号名（四号 / 小四…）或磅值（14磅）")


def _half_points_size(half_points: float, raw: Any, body: str, unit: str) -> NormalizedValue:
    if half_points == 0:
        return _ok(None, _UNSET_DISPLAY, warnings=[f"字号要求为「0{unit}」，按未设置处理"])
    if not half_points.is_integer():
        return _fail(raw, f"字号须为半磅的整数倍，收到「{body}」")
    return _ok(int(half_points), _size_display(int(half_points)))


def _size_display(half_points: int) -> str:
    pt = half_points / 2
    name = _SIZE_NAME_BY_PT.get(pt)
    return f"{name}（{_fmt(pt)}磅）" if name else f"{_fmt(pt)}磅"


# ---------------------------------------------------------------------------
# 枚举
# ---------------------------------------------------------------------------

# 选项名里可有可无的尾巴：比较时两边都去掉，「居中对齐」对上「居中」、「上下型」对上「上下型环绕」
_OPTION_SUFFIXES = ("对齐", "方式", "环绕", "型", "纸")


def _normalize_select(spec: FieldSpec, raw: Any, body: str) -> NormalizedValue:
    """按选项值或选项名比对（不分大小写、不计空白），返回目录里的选项值。"""
    folded = body.casefold()
    keys = [(str(value).casefold(), _tight(label)) for value, label in spec.options]
    hits = [option for option, (value_key, label_key) in zip(spec.options, keys) if folded in (value_key, label_key)]
    if not hits:
        cores = [_option_core(label_key) for _, label_key in keys]
        hits = [option for option, core in zip(spec.options, cores) if core and core == _option_core(folded)]
    labels = " / ".join(label for _, label in spec.options)
    reason = "对应多个选项，无法确定" if hits else f"不在可选项里（{labels}）"
    if len(hits) != 1:
        return _fail(raw, f"无法识别的选项「{body}」：{reason}")
    value, label = hits[0]
    return _ok(value, label)


def _option_core(text: str) -> str:
    core = re.sub(r"\([^()]*\)", "", text)
    while any(core.endswith(suffix) for suffix in _OPTION_SUFFIXES):
        core = next(core[: -len(suffix)] for suffix in _OPTION_SUFFIXES if core.endswith(suffix))
    return core


# ---------------------------------------------------------------------------
# 数值（边距 / 缩进 / 磅值 / 级数 / 页数 / 百分比……）
# ---------------------------------------------------------------------------

# 原文单位 → 规范单位名；本项口径（unit）与原文单位都先归到规范名再比
_UNIT_ALIASES = {
    "厘米": "厘米", "cm": "厘米", "公分": "厘米",
    "毫米": "毫米", "mm": "毫米",
    "磅": "磅", "pt": "磅",
    "字符": "字符", "字": "字符",
    "级": "级", "页": "页", "行": "行", "%": "%",
}
# 口径不同的计量单位之间只有毫米 ↔ 厘米能精确换算；「字符」与长度单位没有固定换算，不猜
_UNIT_CONVERSIONS = {("毫米", "厘米"): lambda value: value / 10}
_NUMBER_RE = re.compile(r"^(?P<low>\d+(?:\.\d+)?)(?:(?P<sep>[-~–—]|至)(?P<high>\d+(?:\.\d+)?))?(?P<unit>[^\d.\-~–—]*)$")


def _normalize_number(spec: FieldSpec, raw: Any, body: str) -> NormalizedValue:
    """数值或区间；没写单位按本项口径（unit）计，写了别的单位要能换算才收。"""
    match = _NUMBER_RE.match(body)
    if not match:
        return _fail(raw, f"无法识别的数值「{body}」")
    try:
        convert, warnings = _unit_conversion(match.group("unit"), spec.unit)
    except _UnitMismatch as error:
        return _fail(raw, str(error))
    low = convert(float(match.group("low")))
    unit = spec.unit or ""
    if not match.group("sep"):
        return _ok(_plain_number(low), f"{_fmt(low)}{unit}", warnings=warnings)
    high = convert(float(match.group("high")))
    if low > high:
        return _fail(raw, f"区间下限 {_fmt(low)} 大于上限 {_fmt(high)}")
    return _ok({"min": _plain_number(low), "max": _plain_number(high)}, f"{_fmt(low)}-{_fmt(high)}{unit}", warnings=warnings)


class _UnitMismatch(Exception):
    pass


def _unit_conversion(raw_unit: str, nominal: str | None) -> tuple[Any, list[str]]:
    """返回（换算函数, 提示）；单位与本项口径一致（或能精确换算）才通过。"""
    if not raw_unit or not nominal:
        return lambda value: value, []
    unit = _UNIT_ALIASES.get(raw_unit, raw_unit)
    target = _UNIT_ALIASES.get(nominal.casefold(), nominal.casefold())
    if unit == target:
        return lambda value: value, []
    if (unit, target) in _UNIT_CONVERSIONS:
        return _UNIT_CONVERSIONS[(unit, target)], [f"单位「{unit}」已换算成{target}"]
    if raw_unit in _UNIT_ALIASES:
        raise _UnitMismatch(f"单位「{raw_unit}」与本项口径（{nominal}）不一致，无法换算")
    raise _UnitMismatch(f"无法识别的单位「{raw_unit}」（本项按{nominal}计）")


# ---------------------------------------------------------------------------
# 文字与数字的小工具
# ---------------------------------------------------------------------------

_EDGE_PUNCTUATION = "。；;，,、：:！!？? "


def _text(raw: Any) -> str:
    """原文 → 文字（不做任何字符改写）：None 为空串，布尔为 true / false，数字照 str。"""
    if raw is None:
        return ""
    if isinstance(raw, bool):
        return "true" if raw else "false"
    return raw.strip() if isinstance(raw, str) else str(raw)


def _squash(raw: Any) -> str:
    """全角转半角（顺带把 ㎝ → cm、～ → ~、全角括号 → 半角），去首尾空白。"""
    return unicodedata.normalize("NFKC", _text(raw))


def _tight(raw: Any) -> str:
    """再去掉全部空白与千分位逗号并转小写：「2.5 厘米」「1,000页」「PT」→「2.5厘米」「1000页」「pt」。"""
    return re.sub(r"(?<=\d),(?=\d)", "", re.sub(r"\s+", "", _squash(raw))).casefold()


def _strip_punct(text: str) -> str:
    """去掉首尾的句读（「固定值25磅。」→「固定值25磅」）。"""
    return text.strip(_EDGE_PUNCTUATION)


def _fmt(value: float) -> str:
    """25.0 → "25"，28.5 → "28.5"（不用 :g，它会把大数写成 2e+06）。"""
    return str(int(value)) if value.is_integer() else repr(float(value))


def _plain_number(value: float) -> int | float:
    return int(value) if value.is_integer() else value


def _ok(value: Any, display: str, *, inherit_from: tuple[str, str] | None = None, warnings: list[str] | None = None) -> NormalizedValue:
    return NormalizedValue(ok=True, value=value, display=display, inherit_from=inherit_from, warnings=list(warnings or []))


def _fail(raw: Any, error: str) -> NormalizedValue:
    return NormalizedValue(ok=False, value=None, display=_squash(raw), error=error)
