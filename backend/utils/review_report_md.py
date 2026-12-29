"""分报告 md（子 agent 输出）的小节解析：检查项小节、字段、页码段、顶层问题行.

BidReviewAgent._parse_md_findings 与汇总层（services/review_consolidation）共用，
页码解析只在这一处实现。旧实现取"页码段第一个数字"，而报告常写
``- 不符合项1：12``，取到的是条目序号 1（2026-11 生产抽查约 14% 的页码因此存错）。

全部是纯函数，不依赖数据库与 LLM。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Optional

# `## 检查项N: 名称`（任务提示词规定 ASCII 冒号；解析口径与原实现一致）
_CHECK_ITEM_SPLIT_RE = re.compile(r"(?=##\s*检查项)")
_CHECK_ITEM_HEADER_RE = re.compile(r"##\s*检查项(\d+):\s*(.+)")

# 页码段里明确写出页码的写法：第 N 页（含 第 N-M 页）/ P N / 页码：N
_PAGE_RANGE_RE = re.compile(r"第\s*(\d{1,4})\s*[-–~～至到]\s*(\d{1,4})\s*页")
_PAGE_DI_RE = re.compile(r"第\s*(\d{1,4})\s*页")
_PAGE_P_RE = re.compile(r"[Pp]\.?\s*(\d{1,4})(?!\d)")
_PAGE_LABEL_RE = re.compile(r"页码\s*[：:]\s*(\d{1,4})")
# 条目标号：`不符合项1：`、`问题 2、`、`3.`（标号后的数字是序号，不是页码）。
# 以 `.` 作分隔时后面不能紧跟数字——"1.5 倍"是小数，不是"第 1 条 + 5"。
_LABEL_RE = re.compile(
    r"^(?P<label>[^\d\s：:、．.]*?)\s*(?P<index>\d{1,3})\s*(?:[：:、]|[.．](?!\d))\s*(?P<rest>.*)$"
)
_PURE_PAGE_SPLIT_RE = re.compile(r"[\s/、,，;；\-–~～]+")
_PURE_PAGE_PART_RE = re.compile(r"^\d{1,4}页?$")
_BULLET_PREFIX_RE = re.compile(r"^[-*+•]\s+")

# 顶层问题行的三种形态（缩进均不超过 1 格）。编号后紧跟数字的不算（"1.5 倍"是小数）
_ISSUE_LABEL_RE = re.compile(r"^\s?(?:[-*•]\s*)?(?:\*\*)?\s*不符合项\s*\d+")
_ISSUE_NUMBERED_RE = re.compile(r"^\s?(?:\d{1,2}[.、)）](?!\d)|[（(]\d{1,2}[)）](?!\d))\s*\S")
_ISSUE_BULLET_RE = re.compile(r"^\s?[-*•]\s+\S")
_PAGE_MAX = 9999

# 明显不是问题的行（措辞须出现在行首 _NON_ISSUE_LEAD_MAX 个字内，见 is_non_issue_line）
_NON_ISSUE_LEAD_MAX = 10
_NON_ISSUE_LEAD_RE = re.compile(
    r"(?:\*\*)?\s*(?:"
    r"不符合项\s*[：:]?\s*(?:无|0(?!\d)|未发现|不存在|没有)"
    r"|不构成不符合"
    r"|(?:未发现|不存在|没有|并未|未出现)[^。；;，,]{0,24}(?:不符合|不符|问题|缺陷|偏离|情形|遗漏|冲突)"
    r"|(?:响应|回复|答复)[^。；;，,]{0,8}(?:完整|无遗漏|无偏离)"
    r"|已满足项?[:：]"
    r")"
)
# 引号里的片段先摘掉再判断："未作出“不存在上述情形”的承诺"里的"不存在"是引用，不是本行的判断
_QUOTED_RE = re.compile(r"[“\"「『‘'][^”\"」』’'\n]{0,40}[”\"」』’']")

# 小节到下一个一级 / 二级标题为止：文末的「## 汇总」「## 审查结果汇总」「## 附：…」不属于最后一个检查项
# （此前末节的最后一个字段把汇总表整段吞进来，表里的 critical / major 被当成了该检查项的定级）。
# 分隔线（--- / ***）同样结束一个字段：汇总表常跟在分隔线后面。下划线不算——投标文件表单里
# 常有整行的「____」填写线，会被原样引用进字段正文。
_NEXT_H2_RE = re.compile(r"\n[ \t]*#{1,2}(?!#)")
_FIELD_END_RE = r"(?=\n###|\n##?[^#]|\n[ \t]*(?:-{3,}|\*{3,})[ \t]*(?:\n|\Z)|\Z)"

# ---------------------------------------------------------------------------
# 严重程度字段
# ---------------------------------------------------------------------------
# 等级词只认 ASCII 整词（不能从别的英文单词里截出来）
_SEVERITY_TOKEN_RE = re.compile(r"(?<![A-Za-z_])(critical|major|minor)(?![A-Za-z_])", re.IGNORECASE)
# 把三个等级整个列出来的说法（"critical/major/minor""critical、major 或 minor"）是在说明分级方式，
# 不是定级。只列两个的（"major/minor"）可能是在说两个不符合项各自的等级，照旧当定级。
_SEVERITY_ENUM_RE = re.compile(
    r"(?<![A-Za-z_])(?:critical|major|minor)(?![A-Za-z_])"
    r"(?:\s*[/／、,，和及与或]\s*(?<![A-Za-z_])(?:critical|major|minor)(?![A-Za-z_]))+",
    re.IGNORECASE,
)
_SEVERITY_BLOCK_RE = re.compile(r"###\s*严重程度\s*\n(.+?)" + _FIELD_END_RE, re.DOTALL)
_BRACKET_SPAN_RE = re.compile(r"[（(][^（）()\n]*[）)]")
_LINE_PREFIX_RE = re.compile(r"^(?:[-*+•·]|\d{1,2}\s*[.、)）]|[（(]\d{1,2}[)）])\s*")
# 「无 / 不适用」起头的行是在说没有不符合项。"无"后面直接跟名词（"无公章"）是缺东西的说法，不算。
_NONE_LEAD_RE = re.compile(
    r"^(?:"
    r"无(?=$|[，。、；：:）)\s（(]|不符合|不符|问题|异常|扣分|失分|偏离|偏差|遗漏|缺|错误|风险|重大|实质|任何)"
    r"|没有|不存在|未发现|未见|未检出|并无|暂无|不适用|无需|不涉及|不构成"
    r"|检查通过|通过|合规|符合"
    r"|none\b|n\s*/\s*a\b|not\s+applicable"
    r")",
    re.IGNORECASE,
)
# 中文定级只认明确的标签写法（"严重""轻微""严重程度：严重"），句子里的"严重""一般"（"可能严重影响"）不算。
# 中文叫法与前端清单的等级名一致：严重 = critical、重要 = major、一般 = minor。
_ZH_LABEL_RE = re.compile(
    r"^(?:(?:严重程度|严重性|级别|等级|定级)(?:\s*[:：]\s*|\s*(?:为|是)\s*)?)?"
    r"(严重|重大|较重|较大|重要|一般|轻微|次要)(?:$|[，。；;、（(：:]|问题|不符|缺陷|偏离)"
)
_SEVERITY_RANK = {"critical": 3, "major": 2, "minor": 1}
_ZH_SEVERITY_LEVEL = {
    "严重": "critical", "重大": "critical",
    "较重": "major", "较大": "major", "重要": "major",
    "一般": "minor", "轻微": "minor", "次要": "minor",
}
# 括号外的文字里说到等级（"该问题严重（critical）"）：括号里的等级词才拿来当定级
_SEVERITYISH_RE = re.compile(
    r"critical|major|minor|严重|重大|较重|较大|重要|一般|轻微|次要", re.IGNORECASE
)


@dataclass
class CheckItemSection:
    """报告里一个检查项小节。"""

    no: int          # 标题里的检查项序号
    name: str        # 标题里的检查项名
    text: str        # 整个小节文本（含标题行）


@dataclass
class PageLine:
    """页码段里的一行。"""

    label: str                  # 条目标号文字（如"不符合项"），没有为空串
    index: Optional[int]        # 条目序号，没有为 None
    pages: list[int]            # 该行解析出的页码；"未知"或无法定位为空列表
    text: str                   # 原行文本


@dataclass
class IssueLine:
    """说明里的一个顶层问题行."""

    line_no: int     # 在说明非空行里的序号（与 [Ln] 行号一致）
    kind: str        # label（不符合项N）| numbered（1. / 1、 / （1））| bullet（- / * / •）
    index: Optional[int]   # 标号/编号，没有为 None
    text: str        # 原行文本
    # 跟着它走的子要点（要求 / 响应情况 / 原因）：(行号, 原行文本)
    sub_lines: list = field(default_factory=list)


# ---------------------------------------------------------------------------
# 检查项小节与字段
# ---------------------------------------------------------------------------

def split_check_item_sections(md_content: str) -> list[CheckItemSection]:
    """按 `## 检查项N: 名称` 切分报告，保持出现顺序。

    每节到下一个一级 / 二级标题为止：文末的「## 汇总」「## 附：…」不属于最后一个检查项。
    """
    out: list[CheckItemSection] = []
    for section in _CHECK_ITEM_SPLIT_RE.split(md_content or ""):
        if not section.strip():
            continue
        m = _CHECK_ITEM_HEADER_RE.match(section)
        if not m:
            continue
        cut = _NEXT_H2_RE.search(section)
        # 文末的「其他观察」小节（任何级别的标题）不属于最后一个检查项
        cut_obs = _OBSERVATION_HEADING_RE.search(section)
        for earlier in (cut_obs,):
            if earlier and (not cut or earlier.start() < cut.start()):
                cut = earlier
        text = section[:cut.start()] if cut else section
        out.append(CheckItemSection(no=int(m.group(1)), name=m.group(2).strip(), text=text))
    return out


def extract_field(section: str, field_name: str) -> Optional[str]:
    """取小节里 `### 字段名` 的正文（到下一个 `###`、下一个一级 / 二级标题、分隔线或小节末尾）."""
    pattern = rf'###\s*{re.escape(field_name)}\s*\n(.+?)' + _FIELD_END_RE
    match = re.search(pattern, section, re.DOTALL)
    if match:
        return match.group(1).strip()
    return None


def parse_severity_text(text: Optional[str]) -> Optional[str]:
    """`### 严重程度` 的正文 → critical / major / minor；没有不符合项时为 None.

    子代理在没有不符合项时常写「无（不适用 critical/major/minor）」「无（检查通过）」——
    旧实现按子串找等级词，把这些都定成了 critical（2026-12-03 生产 16 个检查项因此
    被当成严重问题）。规则：

    - 把三个等级整个列出来的说法先摘掉；
    - 去掉括号里的说明后，剩下的文字里有等级词才是定级（一行里几个等级取最高的）；
    - 「无 / 不适用 / 检查通过」起头且括号外没有等级词的行，不定级；
    - 中文只认明确的标签写法（「严重」「轻微」「严重程度：严重」），句子里的"严重"不算。
    """
    levels: list[str] = []
    for raw in (text or "").splitlines():
        line = _LINE_PREFIX_RE.sub("", raw.strip()).replace("**", "").replace("__", "")
        if not line or re.fullmatch(r"[-–—_=*·\s]+", line):
            continue
        # 三个等级都列出来的才是量表说明
        line = _SEVERITY_ENUM_RE.sub(
            lambda m: "" if len({t.lower() for t in _SEVERITY_TOKEN_RE.findall(m.group(0))}) >= 3 else m.group(0),
            line,
        )
        bare = _BRACKET_SPAN_RE.sub("", line).strip().rstrip("。．.！!；;，, ").strip()
        tokens = [t.lower() for t in _SEVERITY_TOKEN_RE.findall(bare)]
        if tokens:
            levels.extend(tokens)
            continue
        if _NONE_LEAD_RE.match(bare):
            continue
        m = _ZH_LABEL_RE.match(bare)
        if m:
            levels.append(_ZH_SEVERITY_LEVEL[m.group(1)])
            continue
        # 括号外说了等级、等级词却写在括号里（"该问题严重（critical）"）：括号里的才算；
        # 括号外没说到等级的（"本项检查未发现异常（不适用 critical/major/minor）"）仍是不定级
        if _SEVERITYISH_RE.search(bare):
            levels.extend(t.lower() for t in _SEVERITY_TOKEN_RE.findall(line))
    if not levels:
        return None
    return max(levels, key=lambda lv: _SEVERITY_RANK[lv])


def parse_section_severity(section: str) -> Optional[str]:
    """检查项小节的严重程度：小节里所有 `### 严重程度` 块里最高的等级；都没有定级为 None.

    报告可能给每个不符合项各写一个严重程度块；只看第一块会把"minor 在前、major 在后"
    的小节定成 minor。
    """
    levels = [
        lv
        for m in _SEVERITY_BLOCK_RE.finditer(section or "")
        if (lv := parse_severity_text(m.group(1)))
    ]
    if not levels:
        return None
    return max(levels, key=lambda lv: _SEVERITY_RANK[lv])


# 行文里自带的等级标签：「…表述不一致（轻微）」「2（轻微）：…」「（minor）资质证书扫描件…」「严重程度：轻微」。
# 括号里只认一个等级词（可带「/形式缺项」这类补充）；句子里的"轻微"（"轻微差异"）不算。
_INLINE_LABEL_RE = re.compile(
    r"[（(]\s*(?P<bracket>严重|重大|较重|较大|重要|一般|轻微|次要|critical|major|minor)"
    r"(?:\s*[/／、,，]\s*(?:形式缺项|形式瑕疵|形式问题|形式|缺项|瑕疵|问题|不符))?\s*[）)]"
    r"|(?:严重程度|级别|等级|定级)\s*[:：]\s*(?P<label>严重|重大|较重|较大|重要|一般|轻微|次要|critical|major|minor)",
    re.IGNORECASE,
)


def _label_level(word: str) -> Optional[str]:
    w = (word or "").lower()
    if w in _SEVERITY_RANK:
        return w
    return _ZH_SEVERITY_LEVEL.get(w)


def inline_severity(text_value: Optional[str]) -> Optional[str]:
    """一段文字里自带的等级标签 → critical / major / minor；没有标签为 None.

    拆分出来的行没写等级时原本继承整个检查项的等级——检查项是 critical，行里明明写着
    「（轻微）」也成了 critical（38 号复盘）。多个标签取最高的。
    清单行用哪个文字来认标签见 review_consolidation.common.row_inline_severity（只认这一条的标题句）。
    """
    blob = re.sub(r"[\*`_]+", "", str(text_value or ""))
    levels = [
        lv
        for m in _INLINE_LABEL_RE.finditer(blob)
        if (lv := _label_level(m.group("bracket") or m.group("label")))
    ]
    if not levels:
        return None
    return max(levels, key=lambda lv: _SEVERITY_RANK[lv])


# ---------------------------------------------------------------------------
# 页码段
# ---------------------------------------------------------------------------

def _dedupe_keep_order(values: list[int]) -> list[int]:
    seen: set[int] = set()
    out: list[int] = []
    for v in values:
        if v not in seen:
            seen.add(v)
            out.append(v)
    return out


def _valid_pages(values: list[int]) -> list[int]:
    return [v for v in values if 0 < v <= _PAGE_MAX]


def _explicit_pages(text: str) -> list[int]:
    """明确写出的页码，按在文本里出现的先后。范围写法（第 12-15 页）取两端页码。"""
    found: list[tuple[int, int]] = []
    consumed: list[tuple[int, int]] = []   # 已被范围写法覆盖的区间，避免重复取
    for m in _PAGE_RANGE_RE.finditer(text):
        found.append((m.start(), int(m.group(1))))
        found.append((m.start(), int(m.group(2))))
        consumed.append(m.span())
    for pattern in (_PAGE_DI_RE, _PAGE_P_RE, _PAGE_LABEL_RE):
        for m in pattern.finditer(text):
            if any(s <= m.start() < e for s, e in consumed):
                continue
            found.append((m.start(), int(m.group(1))))
    found.sort(key=lambda t: t[0])
    return _dedupe_keep_order(_valid_pages(v for _, v in found))


def split_label(body: str) -> tuple[str, Optional[int], str]:
    """拆出条目标号：``不符合项1：12`` → ("不符合项", 1, "12")；没有标号返回 ("", None, 原文)."""
    m = _LABEL_RE.match(body)
    if m:
        return m.group("label"), int(m.group("index")), m.group("rest")
    return "", None, body


def parse_page_line(line: str) -> PageLine:
    """解析页码段的一行.

    先找明确写出的页码（第 N 页 / P N / 页码：N）。没有时摘掉条目标号
    （如"不符合项1："），余下部分若是纯数字（`12`、`6 / 6 / 6`、`12-15`）
    才当作页码——标号里的数字是序号，永远不当页码。
    """
    raw = (line or "").strip()
    body = _BULLET_PREFIX_RE.sub("", raw, count=1)
    explicit = _explicit_pages(body)
    label, index, rest = split_label(body)
    if explicit:
        return PageLine(label=label, index=index, pages=explicit, text=raw)
    pages: list[int] = []
    if rest:
        parts = [p for p in _PURE_PAGE_SPLIT_RE.split(rest.strip()) if p]
        if parts and all(_PURE_PAGE_PART_RE.match(p) for p in parts):
            pages = _valid_pages(int(p.rstrip("页")) for p in parts)
    return PageLine(label=label, index=index, pages=_dedupe_keep_order(pages), text=raw)


def parse_page_section(text: Optional[str]) -> list[PageLine]:
    """按行解析页码段；空行跳过。没有页码段时返回空列表。"""
    out: list[PageLine] = []
    for line in (text or "").splitlines():
        if not line.strip():
            continue
        out.append(parse_page_line(line))
    return out


def parse_page_number(text: Optional[str]) -> Optional[int]:
    """ReviewResult.location_page 的取值：第一个有页码的行的首个页码；都没有为 None."""
    for page_line in parse_page_section(text):
        if page_line.pages:
            return page_line.pages[0]
    return None


# ---------------------------------------------------------------------------
# 说明文本：行号与顶层问题行
# ---------------------------------------------------------------------------

def numbered_lines(text: Optional[str]) -> list[tuple[int, str]]:
    """说明文本的非空行及其行号（1 起，与 [Ln] 标记一致；空行不占号）。"""
    out: list[tuple[int, str]] = []
    n = 0
    for line in (text or "").splitlines():
        if not line.strip():
            continue
        n += 1
        out.append((n, line))
    return out


def tag_lines(text: Optional[str]) -> str:
    """说明文本逐行加行号：`[L1] 第一行`、`[L2] 第二行`……（送入模型用）。"""
    return "\n".join(f"[L{n}] {line.strip()}" for n, line in numbered_lines(text))


def _issue_kind(line: str) -> tuple[Optional[str], Optional[int]]:
    s = line.rstrip()
    if not s.strip() or s.lstrip().startswith(("|", "#", "```")):
        return None, None
    if re.fullmatch(r"\s*[-=*_]{3,}\s*", s) or re.fullmatch(r"\s*([-=*_]\s*){3,}", s):
        return None, None
    if _ISSUE_LABEL_RE.match(s):
        m = re.search(r"不符合项\s*(\d+)", s)
        return "label", int(m.group(1)) if m else None
    if _ISSUE_NUMBERED_RE.match(s):
        m = re.match(r"^\s?(?:[（(])?(\d{1,2})", s)
        return "numbered", int(m.group(1)) if m else None
    if _ISSUE_BULLET_RE.match(s):
        return "bullet", None
    return None, None


def is_non_issue_line(text: str) -> bool:
    """明显不是问题的行："不符合项：无""未发现……情形""响应完整、无遗漏".

    这些措辞必须出现在行首（去标号后前 10 个字内）才算，且引号里的引用不算——
    "存在不符合情形……未发现实质性偏离""未作出'不存在上述情形'的承诺"是先说问题
    再转折或引用，仍是问题行。
    """
    body = strip_issue_marker(text)
    body = _QUOTED_RE.sub("", body)
    m = _NON_ISSUE_LEAD_RE.search(body)
    return m is not None and m.start() <= _NON_ISSUE_LEAD_MAX


def detect_issue_lines(text: Optional[str]) -> list[IssueLine]:
    """找出说明里的顶层问题行.

    三种形态：以"不符合项 N"起头的行；以 `1.`、`1、`、`1)`、`（1）` 起头的行；
    缩进不超过 1 格的 `-` / `*` / `•` 行。表格行、标题行、分隔线、代码块不算；
    缩进 2 格以上的子要点不算（它们属于所在的那个问题）。

    说明里已经有标号式或编号式的问题行时，要点式行是它们的子要点（"要求 / 响应
    情况 / 原因"跟着所属问题走），并入前一个问题行的 sub_lines。明显不是问题的
    行（"不符合项：无"）不算问题行。
    """
    candidates: list[tuple[int, str, str, Optional[int]]] = []
    in_code = False
    for n, line in numbered_lines(text):
        if line.strip().startswith("```"):
            in_code = not in_code
            continue
        if in_code:
            continue
        kind, index = _issue_kind(line)
        if kind:
            candidates.append((n, line, kind, index))

    # 有标号式 / 编号式时，要点式行降为子要点
    structured = any(kind in ("label", "numbered") for _, _, kind, _ in candidates)
    out: list[IssueLine] = []
    sub_points: list[tuple[int, str]] = []
    for n, line, kind, index in candidates:
        if kind == "bullet" and structured:
            sub_points.append((n, line.strip()))
            continue
        if is_non_issue_line(line):
            continue
        out.append(IssueLine(line_no=n, kind=kind, index=index, text=line.strip()))
    # 子要点并入它前面最近的问题行；前面没有问题行的（引言）丢弃
    for n, sub in sub_points:
        owner = next((i for i in reversed(out) if i.line_no < n), None)
        if owner is not None:
            owner.sub_lines.append((n, sub))
    return out


def strip_issue_marker(text: str) -> str:
    """去掉问题行起头的列表符、标号/编号，保留正文（取标题用）."""
    s = re.sub(r"^[-*+•]\s+", "", (text or "").strip(), count=1)
    s = re.sub(r"^(?:\*\*)?(?:不符合项|问题|事项|项)\s*\d+\s*(?:\*\*)?\s*[：:、．.]?\s*", "", s, count=1)
    s = re.sub(r"^[（(]\d{1,2}[)）]\s*", "", s, count=1)
    s = re.sub(r"^\d{1,2}\s*[.、)）]\s*", "", s, count=1)
    return s.strip()


# ---------------------------------------------------------------------------
# 其他观察（非本规则范围）
# ---------------------------------------------------------------------------
# 子代理在审查中顺带注意到、但不属于本规则检查范围的问题（错别字、疑似重复内容、别的规则管的
# 数值不一致……）。以前没有出口：规则文档写着「合规项不输出」，模型又怕多报，注意到的事就咽回去了
# （2026-12-05 用户反馈：投标函附录「履约担保 8」被看出缺单位，以「可能是格式问题」放过）。现在报告末尾
# 可以有一个 `## 其他观察（非本规则范围）` 小节；它不属于任何检查项，解析成检查项名为
# OBSERVATION_CHECK_ITEM 的明细——汇总层按「一般」列出、不进风险条目（见 review_consolidation.common）。
OBSERVATION_SECTION_TITLE = "其他观察（非本规则范围）"
# 这类明细 / 清单行上的检查项名（汇总层据此识别，见 review_consolidation.common）
OBSERVATION_CHECK_ITEM = OBSERVATION_SECTION_TITLE
# 每份报告最多收几条观察（防跑题；多出来的不进清单，原文仍在分报告里）
OBSERVATION_MAX_ITEMS = 5

_OBSERVATION_H2_RE = re.compile(r"^[ \t]*##+[ \t]*其他观察[^ \t\n]*[^\n]*\n?", re.MULTILINE)
# 任何级别标题的「其他观察」：检查项小节到它为止（模型把它写成三级标题时不能并进最后一个检查项）
_OBSERVATION_HEADING_RE = re.compile(r"\n[ \t]*#+[ \t]*其他观察")
_OBSERVATION_SUB_RE = re.compile(r"^[ \t]*###+[ \t]*观察[ \t]*\d*[ \t]*[：:、.)）]?[ \t]*(.*)$", re.MULTILINE)
# 顶层条目：`1.` `1、` `（1）` `-`；缩进 2 格以上的是上一条的子要点（位置 / 现象 / 建议）
_OBSERVATION_ITEM_RE = re.compile(r"^[ \t]{0,1}(?:(?:\d{1,2}[.、)）]|[（(]\d{1,2}[)）])\s*(?:\*\*)?(?:观察|事项)?[ \t]*\d*[ \t]*[：:、.)）]?[ \t]*\S|[-*+•]\s+\S)")
_OBSERVATION_LABEL_RE = re.compile(r"^[ \t]{0,3}(?:[-*+•]\s+)?(?:\*\*)?(位置|所在位置|出处|页码|现象|问题|说明|情况|建议|整改建议|处理建议)(?:\*\*)?\s*[：:]")
# 字段行：标签在行首，后面只有这个字段的值
_OBSERVATION_FIELD_RES = {
    "location": re.compile(r"^(?:[-*+•]\s+)?(?:\*\*)?(?:所在)?(?:位置|出处|页码)\s*(?:\*\*)?\s*[：:]\s*(?:\*\*)?\s*([^\n]+)"),
    "suggestion": re.compile(r"^(?:[-*+•]\s+)?(?:\*\*)?(?:整改建议|处理建议|修改建议|建议)\s*(?:\*\*)?\s*[：:]\s*(?:\*\*)?\s*([^\n]+)"),
}
# 一行里「位置：…；现象：…；建议：…」连着写（任务提示词给的示例写法）
_OBSERVATION_INLINE_RE = re.compile(
    r"(?:所在位置|位置|出处|页码|现象|问题|说明|情况|整改建议|处理建议|修改建议|建议)\s*[：:]"
)


def extract_observation_section(md_content: str) -> str:
    """报告里「其他观察」小节的全文（含标题行，到下一个一级 / 二级标题为止）；没有返回空串."""
    m = _OBSERVATION_H2_RE.search(md_content or "")
    if not m:
        return ""
    cut = _NEXT_H2_RE.search(md_content, m.end())
    return md_content[m.start():cut.start() if cut else len(md_content)]


def strip_observation_section(md_content: str) -> str:
    """去掉其他观察小节（交给 LLM 抽取 / 关键词兜底之前用：观察不是不符合项，不能被它们捞成问题）."""
    section = extract_observation_section(md_content)
    return md_content.replace(section, "", 1) if section else (md_content or "")


def _clean_observation_line(line: str) -> str:
    s = line.strip()
    s = re.sub(r"^(?:\*\*)?(?:观察|事项)\s*[一二三四五六七八九十\d]+\s*[：:、.)）]?\s*(?:\*\*)?\s*", "", s, count=1)
    s = re.sub(r"^(?:[-*+•]\s+)?(?:\d{1,2}[.、)）]|[（(]\d{1,2}[)）])\s*(?:\*\*)?\s*", "", s, count=1)
    s = re.sub(r"^[-*+•]\s+", "", s, count=1)          # 纯项目符号（后面直接是「位置：」）
    s = re.sub(r"^#{2,}\s*", "", s)
    return s.replace("**", "").strip()


def _parse_inline_observation(text_value: str) -> Optional[dict]:
    """「位置：…；现象：…；建议：…」连着写的一行 → 条目；标签不足两个返回 None（按普通条目处理）."""
    text = str(text_value or "").strip()
    labels = list(_OBSERVATION_INLINE_RE.finditer(text))
    if len(labels) < 2:
        return None
    fields: dict[str, str] = {}
    lead = text[:labels[0].start()].strip(" ；;，,")
    for i, m in enumerate(labels):
        name = re.sub(r"\s+", "", m.group(0)).rstrip("：:")
        value = text[m.end():labels[i + 1].start() if i + 1 < len(labels) else len(text)].strip(" ；;，,")
        if value:
            fields.setdefault(name, value)
    location = fields.get("位置") or fields.get("所在位置") or fields.get("出处") or fields.get("页码") or ""
    suggestion = (fields.get("建议") or fields.get("整改建议") or fields.get("处理建议")
                  or fields.get("修改建议") or "")
    detail = (fields.get("现象") or fields.get("问题") or fields.get("说明") or fields.get("情况") or lead)
    if not detail:
        return None
    return {
        "title": first_sentence_like(detail, 60) or "其他观察",
        "detail": detail,
        "location": location,
        "suggestion": suggestion,
    }


def _split_observation_blocks(body: str) -> list[str]:
    """小节正文切成条目（每条一段文本）.

    有顶层列表标记时：每个标记起一条，缩进的「位置：」「建议：」跟着所属条目走；第一个标记之前的
    段落是引言，丢掉。没有标记时按空行分段，开头像引言的一段丢掉。
    """
    lines = body.splitlines()
    has_marker = any(_OBSERVATION_ITEM_RE.match(ln) and not _OBSERVATION_LABEL_RE.match(ln) for ln in lines)
    blocks: list[str] = []
    if has_marker:
        cur: list[str] = []
        for raw in lines:
            if not raw.strip():
                continue
            if _OBSERVATION_ITEM_RE.match(raw) and not _OBSERVATION_LABEL_RE.match(raw):
                if cur:
                    blocks.append("\n".join(cur))
                cur = [raw]
            elif cur:
                cur.append(raw)
            else:
                cur = [raw]                      # 第一个列表项之前的段落
        if cur:
            blocks.append("\n".join(cur))
        if len(blocks) > 1 and not _OBSERVATION_ITEM_RE.match(blocks[0].splitlines()[0]):
            blocks = blocks[1:]
        return blocks
    for para in re.split(r"\n[ \t]*\n", body):
        if para.strip():
            blocks.append(para)
    if len(blocks) > 1 and _looks_like_intro(blocks[0]):
        blocks = blocks[1:]
    return blocks


def parse_observation_items(section: str) -> list[dict]:
    """其他观察小节 → [{title, detail, location, suggestion}]；说明「没有」的小节返回空列表.

    三种写法都认：`### 观察N：标题` 子标题；顶层编号 / 项目符号列表（缩进的「位置：」「建议：」
    跟着所属条目走）；什么标记都没有时按空行分段。开头的引言（「以下是审查中注意到的问题」）和
    「无」「未发现其他问题」这类陈述不算条目。
    """
    body = _OBSERVATION_H2_RE.sub("", section or "", count=1).strip()
    if not body:
        return []
    if _OBSERVATION_SUB_RE.search(body):
        raw_blocks = ["观察" + p for p in re.split(r"^[ \t]*###+[ \t]*观察", body, flags=re.MULTILINE)]
        raw_blocks[0] = raw_blocks[0][2:]          # 第一个子标题之前的文字不在任何条目里
    else:
        raw_blocks = _split_observation_blocks(body)
    out: list[dict] = []
    for block in raw_blocks:
        lines = [ln for ln in (_clean_observation_line(x) for x in block.splitlines()) if ln]
        if not lines:
            continue
        if len(lines) == 1 and _is_empty_observation(lines[0]):
            continue
        location = suggestion = ""
        kept: list[str] = []
        for ln in lines:
            # 一行里连着写「位置：…；现象：…；建议：…」：按字段拆开
            inline_part = _parse_inline_observation(ln)
            if inline_part is not None:
                location = location or inline_part["location"]
                suggestion = suggestion or inline_part["suggestion"]
                kept.append(inline_part["detail"])
                continue
            hit_loc = _OBSERVATION_FIELD_RES["location"].match(ln)
            hit_sug = _OBSERVATION_FIELD_RES["suggestion"].match(ln)
            if hit_loc:
                location = location or hit_loc.group(1).strip()
            elif hit_sug:
                suggestion = suggestion or hit_sug.group(1).strip()
            else:
                kept.append(ln)
        if not kept or (len(kept) == 1 and _is_empty_observation(kept[0])):
            continue
        out.append({
            "title": first_sentence_like(kept[0], 60) or "其他观察",
            "detail": "\n".join(kept),
            "location": location,
            "suggestion": suggestion,
        })
    return out


def first_sentence_like(text_value: str, limit: int) -> str:
    """取第一句（到第一个句末标点或换行为止）并截断。"""
    s = str(text_value or "").strip()
    if not s:
        return ""
    m = re.search(r"[。！？!?；;\n]", s)
    head = (s[:m.start()] if m else s).strip(" ：:，,、-—")
    return head[:limit]


def _looks_like_intro(text_value: str) -> bool:
    """「以下是审查过程中注意到的问题…」这类引言."""
    return bool(re.match(
        r"^(?:[-*•]\s+)?(?:以下|如下|下面|本节|此处|审查(?:过程)?中|本次|注[:：]|说明[:：])",
        str(text_value or "").strip(),
    ))


def _is_empty_observation(text_value: str) -> bool:
    """「无」「未发现其他问题」「没有需要提示的事项」：小节是空的."""
    s = str(text_value or "").strip()
    if len(s) > 40:
        return False
    return bool(_NONE_LEAD_RE.match(s)) or is_non_issue_line(s) or s in ("无。", "无", "暂无", "N/A", "-")
