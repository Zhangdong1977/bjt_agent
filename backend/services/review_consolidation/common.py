"""汇总层公共部分：检查项包索引、清单行结构、行键、排序与统计（纯函数）.

一个"检查项包"= 同一大类 × 同一检查项名下的全部不合规明细。清单行、原子化、
归组、评分对账都以它为单位；行键 ``{规则}-{检查项序号两位}-{行序两位}`` 在
包内生成，同一任务内稳定。

纯函数，不依赖数据库与 LLM，便于单测。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Optional

from backend.utils.review_report_md import OBSERVATION_CHECK_ITEM, inline_severity

# 与 report_agent 同口径：规则直接判定"涉及废标条款"的大类 / 评分类大类
REJECTION_RULE_DOC_CODES = ("A009", "B001", "C001")
SCORE_RULE_DOC_CODES = ("D001", "D002", "D003")

SEVERITY_ORDER = ("critical", "major", "minor")
SEVERITY_LABELS = {"critical": "严重", "major": "重要", "minor": "一般"}
SEVERITY_RANK = {"critical": 3, "major": 2, "minor": 1}

# 行的来源：模型拆分 / 规则切分 / 检查项一行（P0 粒度）
ROW_ORIGINS = ("atomic", "rule_split", "check_item")
CHECKLIST_MODES = ("atomic", "mixed", "check_item")

# 提示性明细（2026-12-05）：不是本规则的不符合项，在清单里照常列出，但不进风险条目、不计涉废标、
# 不参与原子化与判定表（pipeline.hint_row）。两种：
# - observation：子代理「其他观察（非本规则范围）」小节里的条目（bid_review_agent._parse_md_findings）；
# - precheck：代码预检的兜底提示（tasks.review_tasks._emit_precheck_fallbacks——子代理报告没覆盖到的线索）。
#   检查项名是约定值，落在 ReviewResult.check_item_name 上（不加新列：ReviewResult(**finding_data)）。
PRECHECK_CHECK_ITEM = "预检提示（未经 AI 确认）"
HINT_CHECK_ITEMS = (OBSERVATION_CHECK_ITEM, PRECHECK_CHECK_ITEM)


def hint_kind(check_item: Any) -> Optional[str]:
    """检查项名是提示性明细的约定名 → "observation" / "precheck"；普通检查项 → None."""
    name = str(check_item or "").strip()
    if name == OBSERVATION_CHECK_ITEM:
        return "observation"
    if name == PRECHECK_CHECK_ITEM:
        return "precheck"
    return None


def is_hint_finding(finding: Any) -> bool:
    """一条明细是不是提示性明细（其他观察 / 预检提示）."""
    return hint_kind(get(finding, "check_item_name")) is not None

# 报告未逐条标注"待确认"时按关键词判定
NEEDS_CONFIRMATION_RE = re.compile(r"无法确认|待确认|未能确认|无法核实|未能核实|待核实")

# "汇总输出"类检查项（规则文档的最后一项）：常把前面检查项的问题复述一遍
SUMMARY_CHECK_ITEM_RE = re.compile(r"汇总输出|结果汇总")

UNCATEGORIZED = "未分类"
UNNAMED_CHECK_ITEM = "未命名检查项"

# 字段长度上限
TITLE_MAX = 60            # 行标题最终上限（模型规则 40 字，校验截断 60）
P0_TITLE_MAX = 60
P0_BASIS_MAX = 200
PARENT_SUGGESTION_MAX = 400

# 未对上 todo.check_items 的检查项在行键里使用的序号区间起点
_UNMATCHED_CHECK_NO_BASE = 90


# ---------------------------------------------------------------------------
# 基础工具
# ---------------------------------------------------------------------------

def get(obj: Any, name: str, default: Any = None) -> Any:
    """Attribute-or-item accessor: works for ORM models and plain dicts."""
    if obj is None:
        return default
    if isinstance(obj, dict):
        return obj.get(name, default)
    return getattr(obj, name, default)


def text(value: Any) -> str:
    return str(value).strip() if value is not None else ""


def truncate(value: Any, limit: int, *, ellipsis: bool = True) -> str:
    s = text(value)
    if not s:
        return ""
    if len(s) <= limit:
        return s
    return s[:limit] + "…" if ellipsis else s[:limit]


def rule_doc_code(name: Any) -> str:
    """规则文档编号：文件名第一个空格前的部分，如 'A009 明确否决条款检查.md' → 'A009'."""
    return (name or "").split(" ", 1)[0].replace(".md", "")


def rule_doc_label(name: Any) -> str:
    return (name or "").replace(".md", "").strip() or UNCATEGORIZED


def normalize_severity(severity: Any) -> str:
    s = str(severity or "").lower()
    return s if s in SEVERITY_LABELS else "major"


def normalize_for_match(text_value: Any) -> str:
    """引用比对用的归一化：去掉全部空白与 markdown 强调标记。"""
    s = str(text_value or "")
    return re.sub(r"[\s\*\`~_]+", "", s)


def norm_name(name: Any) -> str:
    """检查项名比对用的归一化：去掉空白与中英文标点。"""
    s = str(name or "")
    return re.sub(r"[\s\W_]+", "", s, flags=re.UNICODE)


_MD_LINK_RE = re.compile(r"!?\[([^\]]*)\]\([^)]*\)")
_SENTENCE_END_RE = re.compile(r"[。！？!?；;]\s*|\n+")


def strip_md(text_value: Any) -> str:
    """去掉行内 markdown 标记，保留可读文字（标题、列表符、强调、链接、代码）。"""
    t = str(text_value or "")
    t = _MD_LINK_RE.sub(r"\1", t)
    t = re.sub(r"</?br\s*/?>", " ", t, flags=re.IGNORECASE)
    t = re.sub(r"<[^>]+>", "", t)
    t = re.sub(r"^#{1,6}\s*", "", t, flags=re.MULTILINE)
    t = re.sub(r"^\s{0,3}>\s?", "", t, flags=re.MULTILINE)
    t = re.sub(r"^\s*[-*+•]\s+", "", t, flags=re.MULTILINE)
    t = re.sub(r"(\*\*\*|___)(.+?)\1", r"\2", t)
    t = re.sub(r"(\*\*|__)(.+?)\1", r"\2", t)
    t = re.sub(r"(?<![\w])[*_](\S(?:.*?\S)?)\1(?![\w*])", r"\1", t)
    # 落单的加粗标记（标号只包住了行首，如 `**不符合项1：问题**` 的另一种写法）
    t = t.replace("**", "")
    t = re.sub(r"~~(.+?)~~", r"\1", t)
    t = t.replace("`", "")
    t = re.sub(r"[ \t\u3000]+", " ", t)
    return t.strip()


def first_sentence(text_value: Any, limit: int) -> str:
    """取第一句（到第一个句末标点或换行为止），去 markdown 标记并截断。"""
    s = strip_md(text_value)
    if not s:
        return ""
    m = _SENTENCE_END_RE.search(s)
    head = (s[:m.start()] if m else s).strip(" ：:，,、-—")
    return truncate(head, limit)


def continued_sentence(head: Any, text_value: Any) -> str:
    """`head` 是 `text_value` 里第一句的前半截（结尾带省略号）时，返回那一句的完整形式；对不上返回空串.

    拆分出来的清单行：标题 = 那一条说明的前 40 字（first_sentence(…, 40)），后半句落在问题描述里。
    只认以这段标题开头的那一句（标题前最多 12 个字的编号 / 标记），不拿别的句子来补。
    """
    visible = str(head or "").rstrip("…").rstrip()
    if len(visible) < 8:
        return ""
    s = strip_md(text_value)
    m = _SENTENCE_END_RE.search(s)
    sentence = (s[:m.start()] if m else s).strip()
    idx = sentence.find(visible)
    return sentence[idx:] if 0 <= idx <= 12 else ""


def row_inline_severity(title: Any, problem: Any) -> Optional[str]:
    """清单行自带的等级标签（「…（轻微）」「2（minor）：…」「（严重程度：minor）」）→ critical / major / minor.

    只看这一条的标题句：标题里的标签；标题被截断时再看问题原文里以它开头的那一句的完整形式
    （标签常写在这一句的末尾）。不看问题描述的其余部分——整个检查项合成的一行里有好几条，
    其中一条的「（轻微）」代表不了整行。
    """
    label = inline_severity(title)
    if label is not None or not str(title or "").rstrip().endswith("…"):
        return label
    return inline_severity(continued_sentence(title, problem))


# ---------------------------------------------------------------------------
# 检查项包索引
# ---------------------------------------------------------------------------

@dataclass
class CheckItemPack:
    """同一大类 × 同一检查项名下的全部不合规明细（+ 报告小节）。"""

    rule_name: str
    # 单位身份：check_item_name；明细没有检查项名时退回 requirement_key
    check_item: str
    todo: Any = None
    # check_item 是真实的检查项名还是 requirement_key 退回值
    named: bool = True
    findings: list = field(default_factory=list)
    check_no: int = 0
    # 分报告 md 里对应的小节文本列表（文件不存在或对不上时为空）
    sections: list[str] = field(default_factory=list)

    @property
    def rule_code(self) -> str:
        return rule_doc_code(self.rule_name)

    @property
    def rule_label(self) -> str:
        return rule_doc_label(self.rule_name)

    @property
    def display_name(self) -> str:
        return self.check_item if self.named else UNNAMED_CHECK_ITEM

    def top_finding(self) -> Any:
        """包里等级最重的那条明细（多个名称并入一个包时，行归属到它）。"""
        if not self.findings:
            return None
        return max(
            self.findings,
            key=lambda f: SEVERITY_RANK.get(normalize_severity(get(f, "severity")), 0),
        )


def _check_item_no(check_item: str, check_items: Any) -> int:
    """检查项在 todo.check_items 里的序号；对不上返回 0。"""
    if not check_item or not isinstance(check_items, list):
        return 0
    target = norm_name(check_item)
    if not target:
        return 0
    fallback = 0
    for pos, ci in enumerate(check_items, start=1):
        if not isinstance(ci, dict):
            continue
        name = norm_name(ci.get("name") or ci.get("title"))
        if not name:
            continue
        if name == target:
            idx = ci.get("index")
            return idx if isinstance(idx, int) and 1 <= idx <= 99 else pos
        # 子 agent 偶尔改写标题的首尾（补"检查"二字等）：短的一方≥6 字且互为子串才认
        shorter = min(len(name), len(target))
        if fallback == 0 and shorter >= 6 and (name in target or target in name):
            fallback = pos
    return fallback


def index_check_item_packs(findings: Any, todos: Any) -> list[CheckItemPack]:
    """把不合规明细按（大类 × 检查项）归包，保持首次出现的顺序.

    检查项名先在 todo.check_items 里解析成序号；同一大类里解析到同一个真实
    检查项的多个名称写法并入同一个包。对不上序号的包在行键里用 90 起的编号，
    保证包之间行键不冲突。
    """
    todo_by_name: dict[str, Any] = {}
    for todo in todos or []:
        todo_by_name.setdefault(text(get(todo, "rule_doc_name")) or UNCATEGORIZED, todo)

    findings_by_unit: dict[tuple[str, str], list] = {}
    named_by_unit: dict[tuple[str, str], bool] = {}
    ordered: list[tuple[str, str]] = []
    for f in findings or []:
        if bool(get(f, "is_compliant")):
            continue  # review_results 只存非合规，防御性过滤
        rule_name = text(get(f, "rule_doc_name")) or UNCATEGORIZED
        name = text(get(f, "check_item_name"))
        unit = (rule_name, name or text(get(f, "requirement_key")))
        if unit not in findings_by_unit:
            findings_by_unit[unit] = []
            named_by_unit[unit] = bool(name)
            ordered.append(unit)
        findings_by_unit[unit].append(f)

    packs_by_no: dict[tuple[str, int], CheckItemPack] = {}
    unmatched_seq: dict[str, int] = {}
    packs: list[CheckItemPack] = []
    for unit in ordered:
        rule_name, ident = unit
        todo = todo_by_name.get(rule_name)
        check_items = get(todo, "check_items") if todo is not None else None
        check_no = _check_item_no(ident, check_items)
        pack = packs_by_no.get((rule_name, check_no)) if check_no >= 1 else None
        if pack is None:
            pack = CheckItemPack(rule_name, ident, todo, named=named_by_unit[unit])
            if check_no >= 1:
                packs_by_no[(rule_name, check_no)] = pack
            else:
                n = unmatched_seq.get(rule_name, 0)
                unmatched_seq[rule_name] = n + 1
                check_no = _UNMATCHED_CHECK_NO_BASE + n
            pack.check_no = check_no
            packs.append(pack)
        pack.findings.extend(findings_by_unit[unit])
    return packs


# ---------------------------------------------------------------------------
# 行结构
# ---------------------------------------------------------------------------

def base_row(pack: CheckItemPack, finding: Any) -> dict:
    """清单行的公共字段；标题/问题/建议/位置由各来源（P0 / 规则切分 / 模型拆分）填。"""
    severity = normalize_severity(get(finding, "severity"))
    return {
        "key": "",
        "seq": None,
        "origin": "check_item",
        "severity": severity,
        "severity_inherited": False,
        "rejection_related": pack.rule_code in REJECTION_RULE_DOC_CODES,
        "needs_confirmation": False,
        "confirm_reason": None,
        "title": "",
        "problem": "",
        "fix": "",
        "fix_derived": False,
        "basis": "",
        "location": {"doc": "", "pages": [], "location_text": ""},
        "rule_code": pack.rule_code,
        "rule_name": pack.rule_label,
        "check_item": pack.display_name,
        "check_no": pack.check_no,
        "source_finding_id": get(finding, "id"),
        "source_quote": "",
        "score_refs": [],
        "group_id": None,
        "group_primary": True,
        "group_size": 1,
        # 内部字段（输出前删除）：包身份（行键分配用）；是否来自"汇总输出"类检查项（归组用）
        "_unit": (pack.rule_name, pack.check_item),
        "_summary": bool(SUMMARY_CHECK_ITEM_RE.search(pack.check_item)),
    }


def pages_from_location_page(value: Any) -> list[int]:
    """review_results.location_page（单个整数）→ pages 列表。"""
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        return []
    return [value]


# ---------------------------------------------------------------------------
# 越界页码（多分册 PDF 的"自造累计页码"，doc 33 的 3.5）
# ---------------------------------------------------------------------------

# page_count 小于这个值的文档不参与定上限：图片 / Markdown 素材的 page_count 是占位的 1，
# docx / xlsx 为空；真实投标文件不会只有一两页，排除它们不会误清任何页码
PAGE_LIMIT_MIN_DOC_PAGES = 3


def _is_page_int(value: Any) -> bool:
    """是一个真正的页数（排除 bool：True 会被当成 1）。"""
    return isinstance(value, int) and not isinstance(value, bool)


def page_limit_from_counts(page_counts: Any) -> Optional[int]:
    """由该任务全部投标文档的 page_count 得出页码上限；拿不到可靠页数时返回 None（不做越界判断）.

    分报告的页码不标属于哪份文档（每个子代理读的是全部投标文档），所以多文档时取
    最大值：只清掉超过最大那份的页码，单文档任务则精确。不做宽容偏移——方案给的
    例子是 409 页文档页码写到 1058，加偏移会把它放过来。
    """
    counts = [
        c for c in (page_counts or [])
        if _is_page_int(c) and c >= PAGE_LIMIT_MIN_DOC_PAGES
    ]
    return max(counts) if counts else None


def clamp_out_of_range_pages(rows: list, page_limit: Optional[int]) -> int:
    """清单行里超过文档页数的页码置空，原文留在 location.text；返回被置空的页码个数.

    page_limit 为 None（文档没有可靠的 page_count，如 docx）时不做任何事。
    被置空的行记 location.out_of_range = [越界的页码]，便于前端提示与线上统计。
    """
    if not page_limit or page_limit <= 0:
        return 0
    removed = 0
    for row in rows or []:
        loc = row.get("location")
        if not isinstance(loc, dict):
            continue
        pages = loc.get("pages") or []
        over = [p for p in pages if _is_page_int(p) and p > page_limit]
        if not over:
            continue
        loc["pages"] = [p for p in pages if p not in over]
        loc["out_of_range"] = over
        # 保留原文：没有 location_text 的行（页码来自库里的 location_page）补上原始写法
        if not str(loc.get("location_text") or "").strip():
            loc["location_text"] = " / ".join(f"第 {p} 页" for p in over)
        removed += len(over)
    return removed
    return [value]


def check_item_row(pack: CheckItemPack, finding: Any) -> dict:
    """检查项粒度的行（= P0 粒度）：一个不合规明细一行。"""
    explanation = text(get(finding, "explanation"))
    pages = pages_from_location_page(get(finding, "location_page"))
    row = base_row(pack, finding)
    row.update(
        origin="check_item",
        title=first_sentence(explanation, P0_TITLE_MAX) or pack.display_name,
        problem=explanation,
        fix=text(get(finding, "suggestion")),
        fix_derived=False,
        basis=truncate(get(finding, "requirement_content"), P0_BASIS_MAX),
        source_quote="",
        location={
            "doc": "",
            "pages": pages,
            "location_text": f"第 {pages[0]} 页" if pages else "",
        },
    )
    row["needs_confirmation"] = bool(NEEDS_CONFIRMATION_RE.search(explanation))
    return row


# 提示性行的定级说明（待确认理由）
HINT_CONFIRM_REASON = "程序预检发现的线索，未经 AI 核实，请人工确认"


def hint_row(pack: CheckItemPack, finding: Any) -> dict:
    """提示性行（其他观察 / 预检提示）：一个明细一行，不拆分.

    - 其他观察（observation）：子代理顺带注意到的、非本规则范围的事——一律 minor、不待确认；
    - 预检提示（precheck）：程序扫描出来、子代理报告没覆盖到的线索——等级不超过 major（代码只做定位，
      不下 critical 的结论）、一律待确认。
    两种都不计涉废标（一条带否决字样的提示不该把废标风险等级抬成「中」）、severity_source="hint"
    （判定表不重写它的等级）、hint=<种类>。
    """
    kind = hint_kind(pack.check_item)
    row = check_item_row(pack, finding)
    severity = normalize_severity(get(finding, "severity"))
    if kind == "observation" or SEVERITY_RANK[severity] > SEVERITY_RANK["major"]:
        severity = "minor" if kind == "observation" else "major"
    row.update(
        severity=severity,
        severity_inherited=False,
        severity_source="hint",
        rejection_related=False,
        needs_confirmation=kind == "precheck",
        confirm_reason=HINT_CONFIRM_REASON if kind == "precheck" else None,
        hint=kind,
    )
    return row


def split_hint_packs(packs: list) -> tuple[list, list]:
    """把检查项包分成 (普通包, 提示性包)."""
    normal: list = []
    hints: list = []
    for p in packs:
        is_hint = p.named and hint_kind(p.check_item) is not None
        (hints if is_hint else normal).append(p)
    return normal, hints


def build_check_item_rows(findings: Any, todos: Any, *, page_limit: Optional[int] = None) -> dict:
    """P0：不依赖 LLM 的整体修改清单，一个不合规明细一行。

    同时是 P1 的最终兜底和旧任务（schema_version=1）的展示口径。
    page_limit：给了就把超过文档页数的页码置空（见 clamp_out_of_range_pages）。
    提示性明细（其他观察 / 预检提示）走 hint_row：兜底路径与汇总层主路径的口径一致。
    """
    items: list[dict] = []
    packs, hint_packs = split_hint_packs(index_check_item_packs(findings, todos))
    for pack in packs:
        for f in pack.findings:
            items.append(check_item_row(pack, f))
    for pack in hint_packs:
        for f in pack.findings:
            items.append(hint_row(pack, f))
    return finalize_checklist(items, degraded=[], page_limit=page_limit)


# ---------------------------------------------------------------------------
# 行键、排序、统计
# ---------------------------------------------------------------------------

def assign_keys(items: list[dict]) -> None:
    """行键 = 规则-检查项序号两位-行序两位，按包内行序生成。"""
    counters: dict[tuple, int] = {}
    for row in items:
        unit = row["_unit"]
        n = counters.get(unit, 0) + 1
        counters[unit] = n
        row["key"] = f"{row['rule_code']}-{row['check_no']:02d}-{n:02d}"


def sort_key(row: dict) -> tuple:
    """等级降序 → 涉废标优先 → 待确认靠后 → 规则编码 → 检查项序号 → 首个页码 → 行键。"""
    pages = (row.get("location") or {}).get("pages") or []
    return (
        -SEVERITY_RANK.get(row.get("severity"), 0),
        0 if row.get("rejection_related") else 1,
        1 if row.get("needs_confirmation") else 0,
        row.get("rule_code") or "",
        row.get("check_no") or 0,
        pages[0] if pages else float("inf"),
        row.get("key") or "",
    )


def _layout_with_groups(items: list[dict]) -> list[dict]:
    """主行按排序键排列，同组其余行紧跟各自的主行。"""
    items.sort(key=sort_key)
    members_by_group: dict[str, list[dict]] = {}
    for row in items:
        if not row.get("group_primary", True) and row.get("group_id"):
            members_by_group.setdefault(row["group_id"], []).append(row)
    out: list[dict] = []
    for row in items:
        if not row.get("group_primary", True):
            continue
        out.append(row)
        if row.get("group_id"):
            out.extend(members_by_group.get(row["group_id"], []))
    return out


def compute_stats(items: list[dict]) -> dict:
    """统计只数组的主行；同组的其余行计入 grouped_duplicates。"""
    primary = [r for r in items if r.get("group_primary", True)]
    dist = {sev: 0 for sev in SEVERITY_ORDER}
    for r in primary:
        dist[r["severity"]] += 1
    return {
        "total": len(primary),
        "critical": dist["critical"],
        "major": dist["major"],
        "minor": dist["minor"],
        "rejection_related": sum(1 for r in primary if r.get("rejection_related")),
        "needs_confirmation": sum(1 for r in primary if r.get("needs_confirmation")),
        "grouped_duplicates": len(items) - len(primary),
        # 提示性行（其他观察 / 预检提示）：已计入相应的等级，这里单列出来便于巡检
        "hints": sum(1 for r in primary if r.get("hint")),
    }


def _derive_modes(items: list[dict]) -> tuple[str, dict[str, str]]:
    """mode：全部行来自模型拆分=atomic，没有任何模型拆分行=check_item，其余=mixed.

    提示性行（其他观察 / 预检提示，hint=True）不参与：它们本来就不做拆分，计进去会把一个
    全部拆分成功的任务记成 mixed。
    """
    all_rows = items
    items = [r for r in items if not r.get("hint")]
    rule_rank = {"atomic": 0, "rule_split": 1, "check_item": 2}
    rule_modes: dict[str, str] = {}
    for row in items:
        code = row["rule_code"]
        origin = row.get("origin", "check_item")
        if code not in rule_modes or rule_rank[origin] < rule_rank[rule_modes[code]]:
            rule_modes[code] = origin
    if not items and all_rows:
        # 只有提示性行：记成 check_item，规则口径按提示行所属的规则列出来（照常有一列）
        for row in all_rows:
            rule_modes[row["rule_code"]] = "check_item"
    origins = {r.get("origin", "check_item") for r in items}
    if not items:
        mode = "check_item"
    elif origins == {"atomic"}:
        mode = "atomic"
    elif "atomic" in origins:
        mode = "mixed"
    else:
        mode = "check_item"
    return mode, rule_modes


def finalize_checklist(items: list[dict], *, degraded: list[str], page_limit: Optional[int] = None) -> dict:
    """越界页码置空 → 分配行键 → 排序 → 写 seq（只有主行有）→ 统计，输出 action_checklist.

    page_limit：该任务投标文档的页数上限（见 page_limit_from_counts）；None 不做越界判断。
    """
    removed = clamp_out_of_range_pages(items, page_limit)
    if removed:
        degraded = [*degraded, f"{removed} 处页码超出文档页数，已置空（原文见位置栏）"]
    assign_keys(items)
    ordered = _layout_with_groups(items)
    seq = 0
    for row in ordered:
        if row.get("group_primary", True):
            seq += 1
            row["seq"] = seq
        else:
            row["seq"] = None
        row.pop("_unit", None)
        row.pop("_summary", None)
    mode, rule_modes = _derive_modes(ordered)
    return {
        "mode": mode,
        "rule_modes": rule_modes,
        "degraded": list(degraded),
        "stats": compute_stats(ordered),
        "items": ordered,
    }


def row_key_index(checklist: dict) -> dict[str, dict]:
    return {r["key"]: r for r in (checklist or {}).get("items") or []}
