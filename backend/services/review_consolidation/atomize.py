"""A 原子化：把每个不合规检查项的说明拆成"一条修改事项一行".

每个大类一次并行 LLM 调用 → 代码校验 → 逐级兜底（模型拆分 → 规则切分 →
检查项一行）。校验与兜底全部是纯函数，异步编排见 atomize_all。

事实约束：模型输出里只有 source_quote 是说明原文逐字片段的行才保留；说明里
每个顶层问题行至少被一行覆盖，漏掉的行由代码按条目补行。
"""

from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from backend.services.review_consolidation.common import (
    P0_BASIS_MAX,
    PARENT_SUGGESTION_MAX,
    SEVERITY_LABELS,
    NEEDS_CONFIRMATION_RE,
    CheckItemPack,
    base_row,
    first_sentence,
    get,
    norm_name,
    normalize_for_match,
    pages_from_location_page,
    row_inline_severity,
    strip_md,
    text,
    truncate,
)
from backend.services.review_consolidation.llm import CallBudget, ConsolidationLlm
from backend.utils.review_report_md import (
    CheckItemSection,
    detect_issue_lines,
    extract_field,
    numbered_lines,
    parse_page_section,
    split_label,
    split_check_item_sections,
    strip_issue_marker,
    tag_lines,
)

logger = logging.getLogger(__name__)

# 单次调用输入上限（字），超出按检查项分批
MAX_INPUT_CHARS = 9000
BID_CONTENT_MAX = 800
REQUIREMENT_MAX = 500
MAX_ROWS_PER_CHECK_ITEM = 40
MAX_ROWS_PER_RULE = 150
# source_quote 归一化后的最短长度
MIN_QUOTE_LEN = 8
# 字段长度上限（校验时截断）
MAX_TITLE = 60
MAX_PROBLEM = 600
MAX_FIX = 400
MAX_BASIS = 120
MAX_QUOTE = 120
MAX_LOC_DOC = 80
MAX_LOC_TEXT = 120
MAX_PAGES = 20
_NO_LINE = 10 ** 6

ATOMIZE_SYSTEM_PROMPT = (
    "你是投标文件审查结果的整理员。输入是某个检查大类里各不合规检查项的原始记录，"
    "你要把每个检查项的说明拆成一条条可独立执行的“修改事项”。"
    "只依据输入文本，不补充、不推断输入里没有的事实。"
    "只输出一个合法 JSON 对象，不要输出任何其他文字或代码块标记。"
)

ATOMIZE_USER_PROMPT = """拆分规则：
1. 一条修改事项 = 同一份材料、同一位置上的同一个问题。不同材料、不同页码、不同承诺函 / 合同 / 人员各算一条。
2. “要求 / 响应情况 / 原因”这类子要点属于它所在的那个问题，跟着它走，不要单独成条。
3. 事实只来自输入。source_quote 必须是该检查项【不符合项说明】里逐字复制的连续片段（10–60 字）。
4. covers 列出该事项覆盖的说明行号（形如 "L3"、"L5"）；每个顶层问题行至少被一条事项覆盖。
5. severity：说明里该事项自带等级就照抄（critical / major / minor），否则填 null。
6. fix：【整改建议】里有对应建议就照抄（可精炼成一句）；没有就按问题写一句可执行建议，并标 fix_derived=true。
7. 属于“无法确认 / 待确认”性质的事项标 needs_confirmation=true，并在 confirm_reason 里写明要人工确认什么。
8. location：doc 取材料或章节名；pages 取【页码】里该事项对应的页码（数组），写“未知”给空数组；location_text 抄【页码】里对应那一行。
9. title 不超过 40 字，说清“哪里、什么问题”；problem 用一两句话说清问题本身；basis 取【招标书要求】里对应的依据，没有就给空字符串。
10. 说明里只有一种情况时只出一条事项；说明里没有列多个问题时不要硬拆。

输出（只输出这个 JSON 对象）：
{"items":[{"check_no":2,"covers":["L1","L2"],"title":"…","problem":"…","fix":"…","fix_derived":false,"severity":null,"needs_confirmation":false,"confirm_reason":null,"basis":"…","location":{"doc":"…","pages":[57],"location_text":"…"},"source_quote":"…"}]}

以下是检查项原文：

__INPUT__
"""


# ---------------------------------------------------------------------------
# 输入组装（纯函数）
# ---------------------------------------------------------------------------

@dataclass
class PackSource:
    """一个检查项包的原文：分报告 md 小节优先，缺失时用库字段."""

    pack: CheckItemPack
    explanation: str
    requirement: str = ""
    bid_content: str = ""
    page_text: str = ""
    suggestion: str = ""
    # 说明超长被截断（模型只看到截断后的文本）
    truncated: bool = False
    # 【页码】不是分报告里的逐条页码，而是子代理给整个检查项的 location_page 拼出来的一行：
    # 它只说明「这个检查项在第 N 页」，说明不了拆出来的某一件事在哪一页（见 drop_parent_page）
    page_from_parent: bool = False

    @property
    def check_no(self) -> int:
        return self.pack.check_no


@dataclass
class AtomizeResult:
    rows: list[dict] = field(default_factory=list)     # 清单行（未分配行键、未排序）
    degraded: list[str] = field(default_factory=list)
    dropped: int = 0                                    # 因引用对不上被丢弃的模型行
    parent_page_dropped: int = 0                         # 因只有整个检查项的页码而页码未知的行（drop_parent_page）
    inline_severity: int = 0                             # 等级取自行文自带标签（「（轻微）」）、没有继承检查项等级的行


def load_report_sections(report_path: Any) -> list[CheckItemSection]:
    """读分报告 md 的检查项小节；文件不存在或读不了返回空列表（汇总层不依赖它）."""
    if not report_path:
        return []
    try:
        path = Path(str(report_path))
        if not path.is_file():
            return []
        return split_check_item_sections(path.read_text(encoding="utf-8", errors="replace"))
    except OSError as e:
        logger.warning("[Consolidation] read report failed (%s): %s", report_path, e)
        return []


def match_sections(sections: list[CheckItemSection], pack: CheckItemPack) -> list[CheckItemSection]:
    """在分报告里找该检查项包对应的小节：按名称（完全 → 归一化 → 互为子串），再按序号."""
    target = norm_name(pack.check_item) if pack.named else ""
    if target:
        exact = [s for s in sections if norm_name(s.name) == target]
        if exact:
            return exact
        loose = [
            s for s in sections
            if (n := norm_name(s.name)) and min(len(n), len(target)) >= 6
            and (n in target or target in n)
        ]
        if loose:
            return loose
    # 名称对不上时按标题序号认，且只认确有不符合项说明的小节
    if 1 <= pack.check_no < 90:
        by_no = [
            s for s in sections
            if s.no == pack.check_no and extract_field(s.text, "不符合项说明")
        ]
        if by_no:
            return by_no
    return []


def _join_fields(sections: list[str], name: str, alt: str = "") -> str:
    values = []
    for s in sections:
        value = extract_field(s, name) or (extract_field(s, alt) if alt else None)
        if value:
            values.append(value)
    return "\n".join(values)


def build_pack_source(pack: CheckItemPack, max_chars: int = MAX_INPUT_CHARS) -> PackSource:
    """组装一个包的原文；投标文件内容截 800 字、招标书要求截 500 字，说明超长时截断."""
    if pack.sections:
        secs = pack.sections
        explanation = _join_fields(secs, "不符合项说明")
        requirement = _join_fields(secs, "招标书要求")
        bid_content = _join_fields(secs, "投标文件内容")
        page_text = _join_fields(secs, "页码")
        suggestion = _join_fields(secs, "整改建议", "建议")
    else:
        findings = pack.findings

        def _first(name: str) -> str:
            for f in findings:
                value = text(get(f, name))
                if value:
                    return value
            return ""

        explanation = "\n".join(filter(None, (text(get(f, "explanation")) for f in findings)))
        requirement = _first("requirement_content")
        bid_content = _first("bid_content")
        pages = pages_from_location_page(get(pack.top_finding(), "location_page"))
        page_text = f"第 {pages[0]} 页" if pages else ""
        suggestion = _first("suggestion")
    source = PackSource(
        pack=pack,
        explanation=explanation,
        requirement=truncate(requirement, REQUIREMENT_MAX),
        bid_content=truncate(bid_content, BID_CONTENT_MAX),
        page_text=page_text,
        suggestion=suggestion,
        page_from_parent=not pack.sections and bool(page_text.strip()),
    )
    # 单个包就超过输入上限：截说明，保证一次调用放得下
    budget = max_chars - len(source.requirement) - len(source.bid_content) - 600
    if 0 < budget < len(source.explanation):
        source.explanation = source.explanation[:budget]
        source.truncated = True
    return source


def build_pack_block(source: PackSource) -> str:
    lines = [f"### 检查项 {source.pack.check_no}：{source.pack.display_name}"]
    if source.requirement:
        lines += ["【招标书要求】", source.requirement]
    if source.bid_content:
        lines += ["【投标文件内容】", source.bid_content]
    lines += ["【不符合项说明】", tag_lines(source.explanation)]
    if source.page_text.strip():
        lines += ["【页码】", source.page_text.strip()]
    if source.suggestion.strip():
        lines += ["【整改建议】", source.suggestion.strip()]
    return "\n".join(lines)


def build_atomize_prompt(sources: list[PackSource], hint: str = "") -> str:
    body = "\n\n".join(build_pack_block(s) for s in sources)
    return ATOMIZE_USER_PROMPT.replace("__INPUT__", body) + hint


def chunk_sources(sources: list[PackSource], max_chars: int = MAX_INPUT_CHARS) -> list[list[PackSource]]:
    """按检查项把一个大类的原文分批，每批不超过 max_chars."""
    chunks: list[list[PackSource]] = []
    current: list[PackSource] = []
    size = 0
    for s in sources:
        n = len(build_pack_block(s))
        if current and size + n > max_chars:
            chunks.append(current)
            current, size = [], 0
        current.append(s)
        size += n
    if current:
        chunks.append(current)
    return chunks


# ---------------------------------------------------------------------------
# 校验（纯函数）
# ---------------------------------------------------------------------------

@dataclass
class AtomizeValidation:
    rows: list[dict] = field(default_factory=list)        # 通过校验的模型行（不含包公共字段）
    dropped: int = 0                                      # 因引用对不上 / 检查项不存在被丢弃的行
    missing_lines: dict[int, list[int]] = field(default_factory=dict)   # check_no → 未被覆盖的说明行
    empty_packs: list[int] = field(default_factory=list)  # 一行都没剩的检查项序号
    error: Optional[str] = None                           # 结构性错误（非 JSON / items 不是数组）


def _str(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _clean_location(value: Any) -> dict:
    loc = value if isinstance(value, dict) else {}
    pages = loc.get("pages")
    if isinstance(pages, (int, float)) and not isinstance(pages, bool):
        pages = [pages]
    nums: list[int] = []
    if isinstance(pages, list):
        for p in pages:
            n: Optional[int] = None
            if isinstance(p, bool):
                continue
            if isinstance(p, int):
                n = p
            elif isinstance(p, float) and p.is_integer():
                n = int(p)
            elif isinstance(p, str) and p.strip().isdigit():
                n = int(p.strip())
            if n is not None and n > 0 and n not in nums:
                nums.append(n)
    return {
        "doc": truncate(_str(loc.get("doc")), MAX_LOC_DOC),
        "pages": nums[:MAX_PAGES],
        "location_text": truncate(_str(loc.get("location_text")), MAX_LOC_TEXT),
    }


def _parse_covers(value: Any, valid: set[int]) -> list[int]:
    if not isinstance(value, list):
        return []
    out: list[int] = []
    for v in value:
        n: Optional[int] = None
        if isinstance(v, int) and not isinstance(v, bool):
            n = v
        elif isinstance(v, str):
            m = re.fullmatch(r"[Ll]\s*(\d{1,4})", v.strip())
            if m:
                n = int(m.group(1))
            elif v.strip().isdigit():
                n = int(v.strip())
        if n is not None and n in valid and n not in out:
            out.append(n)
    return sorted(out)


def validate_atomize_output(parsed: Any, sources: list[PackSource]) -> AtomizeValidation:
    """校验模型拆分输出：结构、检查项归属、引用、覆盖；不通过的行丢弃并记录."""
    if not isinstance(parsed, dict) or not isinstance(parsed.get("items"), list):
        return AtomizeValidation(error="输出不是含 items 数组的 JSON 对象")
    by_no = {s.pack.check_no: s for s in sources}
    valid_lines = {no: {n for n, _ in numbered_lines(s.explanation)} for no, s in by_no.items()}
    norm_expl = {no: normalize_for_match(s.explanation) for no, s in by_no.items()}
    norm_sugg = {no: normalize_for_match(s.suggestion) for no, s in by_no.items()}

    validation = AtomizeValidation()
    seen: set[tuple] = set()
    for item in parsed["items"]:
        if not isinstance(item, dict):
            validation.dropped += 1
            continue
        check_no = item.get("check_no")
        if isinstance(check_no, str) and check_no.strip().isdigit():
            check_no = int(check_no.strip())
        if isinstance(check_no, bool) or not isinstance(check_no, int) or check_no not in by_no:
            validation.dropped += 1
            continue
        quote = _str(item.get("source_quote"))
        norm_quote = normalize_for_match(quote)
        if len(norm_quote) < MIN_QUOTE_LEN or norm_quote not in norm_expl[check_no]:
            validation.dropped += 1
            continue
        title = truncate(_str(item.get("title")), MAX_TITLE)
        problem = truncate(_str(item.get("problem")), MAX_PROBLEM)
        if not title and not problem:
            validation.dropped += 1
            continue
        if not title:
            title = first_sentence(problem, 40) or truncate(problem, 40)
        fix = truncate(_str(item.get("fix")), MAX_FIX)
        raw_derived = item.get("fix_derived")
        if isinstance(raw_derived, bool):
            fix_derived = raw_derived and bool(fix)
        else:
            # 模型没标：建议不是报告原文的片段 → 视为补写
            fix_derived = bool(fix) and normalize_for_match(fix) not in norm_sugg[check_no]
        raw_sev = str(item.get("severity") or "").strip().lower()
        needs = bool(item.get("needs_confirmation")) or bool(
            NEEDS_CONFIRMATION_RE.search(problem) or NEEDS_CONFIRMATION_RE.search(title)
        )
        dedupe_key = (check_no, normalize_for_match(title), normalize_for_match(problem))
        if dedupe_key in seen:
            validation.dropped += 1
            continue
        seen.add(dedupe_key)
        validation.rows.append({
            "origin": "atomic",
            "check_no": check_no,
            "covers": _parse_covers(item.get("covers"), valid_lines[check_no]),
            "title": title,
            "problem": problem,
            "fix": fix,
            "fix_derived": fix_derived,
            "severity": raw_sev if raw_sev in SEVERITY_LABELS else None,
            "needs_confirmation": needs,
            "confirm_reason": truncate(_str(item.get("confirm_reason")), MAX_LOC_TEXT) if needs else None,
            "basis": truncate(_str(item.get("basis")), MAX_BASIS),
            "location": _clean_location(item.get("location")),
            "source_quote": truncate(quote, MAX_QUOTE),
        })

    for no, s in by_no.items():
        covers = {n for r in validation.rows if r["check_no"] == no for n in r["covers"]}
        missing = [i.line_no for i in detect_issue_lines(s.explanation) if i.line_no not in covers]
        if missing:
            validation.missing_lines[no] = missing
        if not any(r["check_no"] == no for r in validation.rows):
            validation.empty_packs.append(no)
    return validation


def build_retry_hint(validation: AtomizeValidation, sources: list[PackSource]) -> str:
    """校验不过时附在提示词后面的纠正说明；没有需要纠正的返回空串."""
    by_no = {s.pack.check_no: s for s in sources}
    parts: list[str] = []
    if validation.error:
        parts.append(f"上一次输出无法解析（{validation.error}）。")
    for no, lines in validation.missing_lines.items():
        name = by_no[no].pack.display_name if no in by_no else ""
        refs = "、".join(f"L{n}" for n in lines)
        parts.append(
            f"检查项 {no}（{name}）的说明行 {refs} 没有被任何事项的 covers 覆盖："
            f"如果某一行本身是一个独立的问题，请为它补一条事项；"
            f"如果它只是另一个问题的要求 / 响应情况 / 原因或结论性说明，请把它加进所属事项的 covers。"
        )
    for no in validation.empty_packs:
        name = by_no[no].pack.display_name if no in by_no else ""
        parts.append(f"检查项 {no}（{name}）没有输出任何事项，请至少输出一条。")
    if not parts:
        return ""
    return "\n\n【重新输出】" + "".join(parts) + "请严格按规则重新输出完整的 JSON 对象。"


# ---------------------------------------------------------------------------
# 兜底：规则切分 / 检查项一行（纯函数）
# ---------------------------------------------------------------------------

def _align_aux(issue_keys: list[Optional[int]], aux_keys: list[Optional[int]]) -> dict[int, int]:
    """把页码行 / 建议行对到问题行上.

    都带标号且序号一致 → 按序号对齐；都无标号且数量一致 → 按位置对齐；否则不对齐。
    返回 {问题行序 → 辅助行序}。
    """
    if not issue_keys or len(issue_keys) != len(aux_keys):
        return {}
    if all(k is not None for k in issue_keys) and all(k is not None for k in aux_keys):
        if sorted(issue_keys) != sorted(aux_keys):
            return {}
        pos: dict[int, int] = {}
        for j, k in enumerate(aux_keys):
            pos.setdefault(k, j)
        return {i: pos[k] for i, k in enumerate(issue_keys)}
    if all(k is None for k in aux_keys):
        return {i: i for i in range(len(issue_keys))}
    return {}


def _suggestion_entries(suggestion: str) -> list[tuple[Optional[int], str]]:
    """整改建议小节里逐行的 (序号, 正文)。"""
    out: list[tuple[Optional[int], str]] = []
    for raw in (suggestion or "").splitlines():
        s = raw.strip()
        if not s:
            continue
        body = re.sub(r"^[-*+•]\s+", "", s, count=1)
        _, index, rest = split_label(body)
        out.append((index, rest.strip() or body))
    return out


def _page_entries(page_text: str, issue_count: int) -> list[tuple[Optional[int], list[int], str]]:
    """页码段里逐行的 (序号, 页码, 原文)；单行写了 N 个页码且正好 N 个问题时拆成 N 行."""
    entries = [(p.index, p.pages, p.text) for p in parse_page_section(page_text)]
    if (
        len(entries) == 1 and entries[0][0] is None and issue_count >= 2
        and len(entries[0][1]) == issue_count
    ):
        entries = [(None, [pg], entries[0][2]) for pg in entries[0][1]]
    return entries


def rule_split_rows(source: PackSource) -> list[dict]:
    """规则切分：说明里每个顶层问题行一行；建议与页码按标号对齐，对不上留空."""
    issues = detect_issue_lines(source.explanation)
    if not issues:
        return []
    pages = _page_entries(source.page_text, len(issues))
    sugg = _suggestion_entries(source.suggestion)
    issue_keys = [i.index for i in issues]
    page_map = _align_aux(issue_keys, [p[0] for p in pages])
    fix_map = _align_aux(issue_keys, [s[0] for s in sugg])
    parent = truncate(strip_md(source.suggestion), PARENT_SUGGESTION_MAX)
    rows: list[dict] = []
    for i, issue in enumerate(issues):
        body = strip_issue_marker(issue.text)
        fix = ""
        page_list: list[int] = []
        location_text = ""
        if i in fix_map:
            fix = truncate(sugg[fix_map[i]][1], MAX_FIX)
        if i in page_map:
            page_list = pages[page_map[i]][1][:MAX_PAGES]
            location_text = pages[page_map[i]][2][:MAX_LOC_TEXT]
        # 子要点（要求 / 响应情况 / 原因）跟着所属问题走：问题全文带缩进附在后面
        detail = "\n".join(
            [issue.text] + [f"　　{sub}" for _, sub in issue.sub_lines]
        )
        rows.append({
            "origin": "rule_split",
            "check_no": source.check_no,
            "covers": [issue.line_no] + [n for n, _ in issue.sub_lines],
            "title": first_sentence(body, 40) or truncate(body, 40) or "（未命名问题）",
            "problem": detail[:MAX_PROBLEM],
            "fix": fix,
            "fix_derived": False,
            "severity": None,      # 报告未逐条标等级 → 取所属检查项的等级
            "needs_confirmation": bool(NEEDS_CONFIRMATION_RE.search(issue.text)),
            "confirm_reason": None,
            "basis": truncate(source.requirement, MAX_BASIS),
            "location": {"doc": "", "pages": page_list, "location_text": location_text},
            "source_quote": truncate(issue.text, MAX_QUOTE),
            "parent_suggestion": parent if not fix and parent else None,
        })
    return rows


def check_item_rows_for(source: PackSource) -> list[dict]:
    """检查项一行（= P0 粒度）：说明里没有可切的条目时使用."""
    page_lines = [p for p in parse_page_section(source.page_text) if p.pages]
    pages = page_lines[0].pages[:MAX_PAGES] if len(page_lines) == 1 else []
    location_text = page_lines[0].text[:MAX_LOC_TEXT] if len(page_lines) == 1 else ""
    first_line = next((line.strip() for _, line in numbered_lines(source.explanation)), "")
    return [{
        "origin": "check_item",
        "check_no": source.check_no,
        "covers": [],
        "title": first_sentence(source.explanation, MAX_TITLE) or source.pack.display_name,
        "problem": source.explanation[:MAX_PROBLEM],
        "fix": truncate(strip_md(source.suggestion), MAX_FIX),
        "fix_derived": False,
        "severity": None,
        "needs_confirmation": bool(NEEDS_CONFIRMATION_RE.search(source.explanation)),
        "confirm_reason": None,
        "basis": truncate(source.requirement, P0_BASIS_MAX),
        "location": {"doc": "", "pages": pages, "location_text": location_text},
        "source_quote": truncate(first_line, MAX_QUOTE),
    }]


def _fallback_rows(source: PackSource) -> list[dict]:
    """兜底链的下两级：规则切分 → 检查项一行."""
    return rule_split_rows(source) or check_item_rows_for(source)


def resolve_pack_rows(
    source: PackSource,
    validation: Optional[AtomizeValidation],
) -> tuple[list[dict], list[str]]:
    """一个检查项包的最终行：模型行 + 漏行补行，或整包走兜底。返回 (行, 降级说明)."""
    notes: list[str] = []
    no = source.check_no
    if source.truncated:
        notes.append(f"检查项 {no} 的说明超长已截断，截断部分未拆分")
    model_rows: list[dict] = []
    if validation is not None and validation.error is None:
        model_rows = [r for r in validation.rows if r["check_no"] == no]
    rows: list[dict]
    if not model_rows:
        rows = _fallback_rows(source)
    elif len(model_rows) > MAX_ROWS_PER_CHECK_ITEM:
        notes.append(f"检查项 {no} 拆出 {len(model_rows)} 行超过上限，已按条目切分")
        rows = _fallback_rows(source)
    else:
        rows = list(model_rows)
        missing = validation.missing_lines.get(no, []) if validation else []
        if missing:
            wanted = set(missing)
            patched = [r for r in rule_split_rows(source) if wanted & set(r["covers"])]
            if patched:
                rows.extend(patched)
                notes.append(
                    f"检查项 {no} 有 {len(patched)} 个问题未被拆分覆盖，已按条目补行"
                )
    # 单检查项行数硬上限（规则切分本身也可能超出，如一个检查项列了几十个问题）
    if len(rows) > MAX_ROWS_PER_CHECK_ITEM:
        notes.append(
            f"检查项 {no} 的问题超过 {MAX_ROWS_PER_CHECK_ITEM} 条，"
            f"其余 {len(rows) - MAX_ROWS_PER_CHECK_ITEM} 条见分大类明细"
        )
        rows = rows[:MAX_ROWS_PER_CHECK_ITEM]
    drop_parent_page(source, rows)
    return rows, notes


_PAGE_ONLY_RE = re.compile(r"(?:第\s*)?\d+(?:\s*页)?")      # 只有页码的位置文本：「1」「第 1 页」


def drop_parent_page(source: PackSource, rows: list[dict]) -> int:
    """子代理只给了整个检查项一个页码、而这个检查项拆成了多行：各行的页码按未知处理.

    【页码】里只有「第 N 页」一行时，模型会给拆出来的每一行都填 N——2026-11-29 预发布任务 A：
    A001 检查项 1 的 location_page=1，拆出的 13 行从「s1 评分索引表」到「s343 其他文件和资料」
    全部显示在第 1 页。页码说明不了某一行时宁可留空；章节名（location.doc）照旧保留。
    返回因此页码未知的行数（不适用时为 0）。
    """
    if not source.page_from_parent or len(rows) < 2:
        return 0
    for row in rows:
        loc = row.get("location")
        if not isinstance(loc, dict):
            continue
        loc["pages"] = []
        if _PAGE_ONLY_RE.fullmatch(str(loc.get("location_text") or "").strip()):
            loc["location_text"] = ""
    return len(rows)


def apply_rule_cap(resolved: list[tuple[PackSource, list[dict]]]) -> tuple[list[tuple[PackSource, list[dict]]], list[str]]:
    """单大类 ≤150 行：超出时从最后一个检查项起逐级降级（规则切分 → 检查项一行）."""
    out = [(s, list(rows)) for s, rows in resolved]
    notes: list[str] = []
    total = sum(len(rows) for _, rows in out)
    if total <= MAX_ROWS_PER_RULE:
        return out, notes
    demoted = 0
    for i in range(len(out) - 1, -1, -1):
        if total <= MAX_ROWS_PER_RULE:
            break
        source, rows = out[i]
        if not rows:
            continue
        fewer = _fallback_rows(source) if any(r["origin"] == "atomic" for r in rows) else (
            check_item_rows_for(source) if len(rows) > 1 else rows
        )
        if len(fewer) < len(rows):
            demoted += 1
            total -= len(rows) - len(fewer)
            out[i] = (source, fewer)
    if demoted:
        notes.append(f"清单行数超过 {MAX_ROWS_PER_RULE} 行上限，{demoted} 个检查项已降级切分")
    return out, notes


def _materialize(source: PackSource, raw_rows: list[dict]) -> tuple[list[dict], int]:
    """把包内行补上公共字段（规则、检查项、来源明细）；按首个覆盖行号排包内行序.

    返回 (行, 其中等级取自行内标签的行数)。
    """
    finding = source.pack.top_finding()
    order = sorted(
        range(len(raw_rows)),
        key=lambda i: (min(raw_rows[i]["covers"]) if raw_rows[i]["covers"] else _NO_LINE, i),
    )
    out: list[dict] = []
    inline = 0
    for i in order:
        raw = raw_rows[i]
        row = base_row(source.pack, finding)
        row.update(
            origin=raw["origin"],
            title=raw["title"],
            problem=raw["problem"],
            fix=raw["fix"],
            fix_derived=raw["fix_derived"],
            basis=raw["basis"],
            location=dict(raw["location"]),
            source_quote=raw["source_quote"],
            needs_confirmation=raw["needs_confirmation"],
            confirm_reason=raw["confirm_reason"],
        )
        if raw.get("parent_suggestion"):
            row["parent_suggestion"] = raw["parent_suggestion"]
        if raw["severity"]:
            row["severity"] = raw["severity"]
            row["severity_inherited"] = False
        else:
            # 报告没给这一条单独定级：标题句里自带等级标签（「…（轻微）…」「2（minor）：…」）就以标签为准；
            # 都没有才继承整个检查项的等级（检查项是 critical、行里写着"轻微"的也成了 critical——38 号复盘）
            label = row_inline_severity(raw["title"], raw["problem"])
            if label:
                row["severity"] = label
                row["severity_inherited"] = False
                inline += 1
            else:
                row["severity_inherited"] = True
        out.append(row)
    return out, inline


# ---------------------------------------------------------------------------
# 异步编排
# ---------------------------------------------------------------------------

async def _atomize_chunk(
    sources: list[PackSource],
    *,
    llm: ConsolidationLlm,
    budget: Optional[CallBudget],
) -> Optional[AtomizeValidation]:
    """一个大类（的一批）的拆分调用 + 校验 + 纠正重试一次；彻底失败返回 None."""
    validation = validate_atomize_output(
        await llm.call_json(ATOMIZE_SYSTEM_PROMPT, build_atomize_prompt(sources), budget=budget),
        sources,
    )
    if validation.error or validation.missing_lines or validation.empty_packs:
        hint = build_retry_hint(validation, sources)
        if hint:
            again = validate_atomize_output(
                await llm.call_json(
                    ATOMIZE_SYSTEM_PROMPT, build_atomize_prompt(sources, hint), budget=budget,
                ),
                sources,
            )
            if again.error is None:       # 以重试结果为准；重试没解析出来则沿用首次
                validation = again
    return None if validation.error is not None else validation


async def atomize_all(
    packs: list[CheckItemPack],
    *,
    llm: ConsolidationLlm,
    budget: Optional[CallBudget],
    md_by_rule: Optional[dict[str, list[CheckItemSection]]] = None,
) -> AtomizeResult:
    """对全部不合规检查项包做原子化；任何失败都落到兜底链，不向上抛异常."""
    md_by_rule = md_by_rule or {}
    sources: list[PackSource] = []
    blank: list[PackSource] = []
    for pack in packs:
        pack.sections = [s.text for s in match_sections(md_by_rule.get(pack.rule_name) or [], pack)]
        try:
            source = build_pack_source(pack)
        except Exception:  # noqa: BLE001 — 单个包组装失败不拖累其它包
            logger.exception("[Consolidation] build_pack_source failed: %s", pack.rule_code)
            pack.sections = []
            source = PackSource(pack=pack, explanation="")
        (sources if source.explanation.strip() else blank).append(source)

    by_rule: dict[str, list[PackSource]] = {}
    for s in sources:
        by_rule.setdefault(s.pack.rule_name, []).append(s)

    jobs: list[list[PackSource]] = []
    for rule_sources in by_rule.values():
        jobs.extend(chunk_sources(rule_sources))

    async def _run(chunk: list[PackSource]) -> Optional[AtomizeValidation]:
        try:
            return await _atomize_chunk(chunk, llm=llm, budget=budget)
        except Exception:  # noqa: BLE001 — 编排层的意外异常同样只降级
            logger.exception("[Consolidation] atomize chunk crashed: %s", chunk[0].pack.rule_label)
            return None

    outcomes = await asyncio.gather(*(_run(chunk) for chunk in jobs))

    validations: dict[int, Optional[AtomizeValidation]] = {}
    call_notes: dict[str, set[str]] = {}
    result = AtomizeResult()
    for chunk, outcome in zip(jobs, outcomes):
        if outcome is None:
            reason = (
                "阶段预算耗尽，已按条目切分"
                if budget is not None and budget.exhausted()
                else "拆分调用失败、超时或输出非法，已按条目切分"
            )
            call_notes.setdefault(chunk[0].pack.rule_label, set()).add(reason)
        else:
            result.dropped += outcome.dropped
        for s in chunk:
            validations[id(s)] = outcome

    for rule_sources in by_rule.values():
        rule_label = rule_sources[0].pack.rule_label
        notes: set[str] = set(call_notes.get(rule_label, ()))
        resolved: list[tuple[PackSource, list[dict]]] = []
        for s in rule_sources:
            rows, pack_notes = resolve_pack_rows(s, validations.get(id(s)))
            notes.update(pack_notes)
            resolved.append((s, rows))
        resolved, cap_notes = apply_rule_cap(resolved)
        notes.update(cap_notes)
        result.degraded.extend(f"{rule_label}：{note}" for note in sorted(notes))
        for s, rows in resolved:
            # resolve_pack_rows 里已经清过；这里再过一遍是为了把 apply_rule_cap 降级后的行也算上，并计数
            result.parent_page_dropped += drop_parent_page(s, rows)
            new_rows, inline = _materialize(s, rows)
            result.rows.extend(new_rows)
            result.inline_severity += inline
    for s in blank:
        new_rows, inline = _materialize(s, check_item_rows_for(s))
        result.rows.extend(new_rows)
        result.inline_severity += inline
    return result
