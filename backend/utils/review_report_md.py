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
    """按 `## 检查项N: 名称` 切分报告，保持出现顺序。"""
    out: list[CheckItemSection] = []
    for section in _CHECK_ITEM_SPLIT_RE.split(md_content or ""):
        if not section.strip():
            continue
        m = _CHECK_ITEM_HEADER_RE.match(section)
        if not m:
            continue
        out.append(CheckItemSection(no=int(m.group(1)), name=m.group(2).strip(), text=section))
    return out


def extract_field(section: str, field_name: str) -> Optional[str]:
    """取小节里 `### 字段名` 的正文（到下一个 `###` 或小节末尾）。"""
    pattern = rf'###\s*{re.escape(field_name)}\s*\n(.+?)(?=\n###|\Z)'
    match = re.search(pattern, section, re.DOTALL)
    if match:
        return match.group(1).strip()
    return None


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
