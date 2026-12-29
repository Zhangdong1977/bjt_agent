"""C 评分表：招标文件评分办法台账（C1）+ 业绩 / 证书 / 团队逐项对账（C2）.

C1 定位招标文件里的评分办法 → 一次 LLM 调用整理成台账（条目键 S01… 由代码赋）
→ 代码校验合计（不平则重试一次，仍不平标 incomplete，台账保留使用）。
C2 用三个评分类大类的结论对台账逐项对账 → 代码校验分值与引用 → 代码算合计。
台账找不到、开关关闭或对账失败时退回 3 行大类级（mode=category）。

定位、校验、合计、兜底是纯函数；异步编排见 build_ledger / reconcile_scores。
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from typing import Any, Optional

from backend.services.review_consolidation.common import (
    SCORE_RULE_DOC_CODES,
    get,
    hint_kind,
    normalize_for_match,
    rule_doc_code,
    text,
    truncate,
)
from backend.services.review_consolidation.llm import CallBudget, ConsolidationLlm

logger = logging.getLogger(__name__)

# 定位
LEDGER_HEADING_RE = re.compile(r"评分(办法|标准|细则|因素|项)|评审标准|综合评分")
_LEDGER_SPECIFIC_RE = re.compile(r"评分(办法|标准|细则|因素)|评审标准|综合评分")
LEDGER_TEXT_MAX = 14000
LEDGER_WINDOW = 3000
_LEDGER_WINDOW_COUNT = 3
_LEDGER_KEYWORDS = ("评分办法", "评分标准", "评分因素")
_LEDGER_ANCHOR_RE = re.compile(r"评分(办法|标准|因素|细则)|分值|得分")
_IMAGE_REF_RE = re.compile(r"!\[[^\]]*\]\([^)]*\)")

# 校验
MIN_EVIDENCE_LEN = 8
CRITERIA_MAX = 120
REASON_MAX = 200
EVIDENCE_MAX = 160
_SUMMARY_TEXT_MAX = 1500
_FINDING_TEXT_MAX = 300
_ITEM_TITLES_MAX = 15
SCORE_ROW_STATUSES = ("estimated", "risk", "unquantified", "unassessed", "not_applicable")

LEDGER_SYSTEM_PROMPT = (
    "你是招标文件评审办法的整理员。你要从招标文件的评分办法里整理出“评分台账”，"
    "按招标文件原有的评分大类和条目逐项列出，不遗漏、不新增。"
    "只输出一个合法 JSON 对象，不要输出任何其他文字或代码块标记。"
)

LEDGER_USER_PROMPT = """整理规则：
1. 标题照抄原文；no 是原文的条目编号（没有就给空字符串）；group 是所属评分大类（如“商务分 / 技术分 / 价格分”），文件没有分大类就统一填“评分项”。
2. criteria 是该条评分标准的摘要（不超过 120 字）。
3. evidence 必须是评分办法原文里逐字复制的片段（10–60 字），用于核对。
4. full_score 是该条满分（数字）；各大类满分填进 groups 的 full_score，文件写明的总分填 total_score（没写为 null）。
5. 只列评分项，不列资格性 / 符合性 / 否决条款。各条目满分之和应等于所属大类满分，各大类满分之和应等于 total_score。
6. 确实没有评分办法时输出 {"found": false, "total_score": null, "groups": [], "items": []}。

输出：
{"found":true,"total_score":100,"groups":[{"name":"商务分","full_score":30}],"items":[{"no":"2","group":"商务分","title":"企业业绩","full_score":13,"criteria":"…","evidence":"…"}]}

以下是招标文件里定位到的内容：

__TEXT__
"""

RECONCILE_SYSTEM_PROMPT = (
    "你是投标文件评审结果的核对员。给你招标文件的评分台账和审查工具对投标文件的检查结论，"
    "你要逐项估计投标人当前能拿到的分数。只依据给出的证据，不补充、不推断证据里没有的事实。"
    "只输出一个合法 JSON 对象，不要输出任何其他文字或代码块标记。"
)

RECONCILE_USER_PROMPT = """对账规则（对台账里的每一项都输出一行，按条目键 key 引用）：
1. checked_by：覆盖它的检查大类，只能取 D001（业绩）/ D002（企业证书）/ D003（团队）；没有大类覆盖给空数组。
2. status：有明确证据 → "estimated" 并给 estimated；评委裁量或口径不确定 → "risk" 并给 low / high 区间（estimated 可给中值或 null）；有不符合但分值拆不下去 → "unquantified"（不给分值）；checked_by 为空 → "unassessed"；该条满分为 0 → "not_applicable"。
3. reason：一句话说明得分或失分要点。
4. recoverable：整改后可挽回的分值（数字），判断不了给 null。
5. evidence："estimated" / "risk" / "unquantified" 必须给证据包里逐字复制的片段（10–60 字）。
6. checklist_keys：导致失分的清单行键，只能取证据包里列出的行键。
7. 分值只能是 0 到该条满分之间的数字；不要给 "unassessed" 行打分。

输出：
{"rows":[{"key":"S02","checked_by":["D001"],"status":"risk","estimated":8,"low":8,"high":9,"reason":"…","recoverable":1,"evidence":"…","checklist_keys":["D001-02-01"]}]}

台账（逐项对账，一行都不能漏）：
__LEDGER__

证据包：
__EVIDENCE__
"""


# ---------------------------------------------------------------------------
# C1 定位（纯函数 + 读文件）
# ---------------------------------------------------------------------------

@dataclass
class LedgerLocation:
    text: str                                   # 送入模型的定位文本（已去图片引用、截断）
    sources: list[dict] = field(default_factory=list)   # [{doc, section}]
    tender_doc_ids: list[str] = field(default_factory=list)


def _clean_md(text_value: str) -> str:
    t = _IMAGE_REF_RE.sub("", text_value or "")
    return re.sub(r"\n{3,}", "\n\n", t).strip()


def _window(text_value: str, start: int, size: int) -> str:
    return text_value[max(0, start):max(0, start) + size]


def _keyword_windows(md_text: str) -> str:
    """没有可用标题时：对"评分办法 / 评分标准 / 评分因素"的出现位置取窗口（前 3 处，各 3000 字）."""
    hits: list[int] = []
    for kw in _LEDGER_KEYWORDS:
        hits.extend(m.start() for m in re.finditer(re.escape(kw), md_text))
    hits = sorted(set(hits))[:_LEDGER_WINDOW_COUNT]
    return "\n\n……\n\n".join(_window(md_text, h - 200, LEDGER_WINDOW) for h in hits)


def _fit_ledger_text(text_value: str) -> str:
    """超过上限时，从第一个评分关键词附近开始截取（评分表不一定在章节开头）."""
    if len(text_value) <= LEDGER_TEXT_MAX:
        return text_value
    m = _LEDGER_ANCHOR_RE.search(text_value, 1)
    start = max(0, m.start() - 200) if m else 0
    return _window(text_value, start, LEDGER_TEXT_MAX)


def _pick_heading(toc: list) -> Optional[Any]:
    """候选标题里取：标题更具体（办法 / 标准 / 细则 / 综合评分）→ 层级更浅 → 更靠前."""
    candidates = [s for s in toc if LEDGER_HEADING_RE.search(s.title or "")]
    if not candidates:
        return None
    return min(
        candidates,
        key=lambda s: (0 if _LEDGER_SPECIFIC_RE.search(s.title) else 1, s.level, s.start_line),
    )


def _heading_section(loader: Any, sec: Any) -> str:
    """标题起到下一个同级或更高级标题为止的正文（含下级小节）."""
    lines = loader.markdown_lines
    start = sec.start_line - 1
    end = len(lines)
    for nxt in loader.get_toc():
        if nxt.start_line > sec.start_line and nxt.level <= sec.level:
            end = nxt.start_line - 1
            break
    return "\n".join(lines[start:end]).strip()


def locate_ledger_in_doc(parsed_md_path: str) -> tuple[Optional[str], str]:
    """在一份招标文件 md 里定位评分办法，返回 (文本, 来源章节)；定位不到返回 (None, "")."""
    try:
        from backend.agent.tools.structure_tools import StructureDataLoader

        loader = StructureDataLoader(parsed_md_path)
        if not loader.parsed_md_path.is_file():
            return None, ""
        sec = _pick_heading(loader.get_toc())
        section = ""
        body = ""
        if sec is not None:
            body = _clean_md(_heading_section(loader, sec))
            section = sec.title
        if len(body) < 200:                       # 标题对上了但正文几乎为空 → 退回关键词窗口
            body = _clean_md(_keyword_windows(loader.markdown_content))
            section = "评分关键词附近内容"
        if not body:
            return None, ""
        return _fit_ledger_text(body), section
    except Exception as e:  # noqa: BLE001 — 定位失败只是拿不到台账
        logger.warning("[Consolidation] locate ledger failed (%s): %s", parsed_md_path, e)
        return None, ""


def locate_ledger(docs: list[tuple[Any, str, Optional[str]]]) -> LedgerLocation:
    """docs: [(document_id, 文件名, parsed_markdown_path)]，全部是已解析的招标文件."""
    location = LedgerLocation(text="")
    location.tender_doc_ids = [str(d[0]) for d in docs]
    parts: list[str] = []
    for _doc_id, name, path in docs:
        if not path:
            continue
        body, section = locate_ledger_in_doc(str(path))
        if body:
            parts.append(f"【{name}】\n{body}")
            location.sources.append({"doc": name, "section": section})
        if sum(len(p) for p in parts) >= LEDGER_TEXT_MAX:
            break
    if parts:
        location.text = _fit_ledger_text("\n\n".join(parts))
    return location


# ---------------------------------------------------------------------------
# C1 提取与校验（纯函数）
# ---------------------------------------------------------------------------

def _num(value: Any) -> Optional[float]:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        s = value.strip().rstrip("分").replace("，", "")
        try:
            return float(s)
        except ValueError:
            return None
    return None


def _fmt_num(value: Optional[float]) -> str:
    return "—" if value is None else f"{value:g}"


@dataclass
class LedgerValidation:
    ledger: Optional[dict] = None        # {found, total_score, stated_total, groups, items, balanced}
    dropped: int = 0                     # 引用对不上被丢弃的条目
    diffs: list[str] = field(default_factory=list)   # 合计不平的差额说明
    error: Optional[str] = None

    @property
    def balanced(self) -> bool:
        return not self.diffs


def validate_ledger(parsed: Any, located_text: str) -> LedgerValidation:
    """校验台账提取输出：结构、引用、合计；条目键由代码按台账顺序赋值（S01、S02…）."""
    if not isinstance(parsed, dict) or not isinstance(parsed.get("items"), list):
        return LedgerValidation(error="输出不是含 items 数组的 JSON 对象")
    if parsed.get("found") is False or not parsed["items"]:
        return LedgerValidation(error="未在招标文件中找到评分办法")
    norm_text = normalize_for_match(located_text)

    groups: list[dict] = []
    group_full: dict[str, Optional[float]] = {}
    for g in parsed.get("groups") or []:
        if not isinstance(g, dict) or not text(g.get("name")):
            continue
        name = text(g.get("name"))
        if name not in group_full:
            groups.append({"name": name, "full_score": _num(g.get("full_score"))})
            group_full[name] = groups[-1]["full_score"]

    items: list[dict] = []
    validation = LedgerValidation()
    for raw in parsed["items"]:
        if not isinstance(raw, dict) or not text(raw.get("title")):
            validation.dropped += 1
            continue
        evidence = text(raw.get("evidence"))
        norm_ev = normalize_for_match(evidence)
        if len(norm_ev) < MIN_EVIDENCE_LEN or norm_ev not in norm_text:
            validation.dropped += 1
            continue
        group = text(raw.get("group")) or "评分项"
        if group not in group_full:            # 模型没在 groups 里声明的大类：补一个满分未知的大类
            groups.append({"name": group, "full_score": None})
            group_full[group] = None
        full = _num(raw.get("full_score"))
        if full is not None and full < 0:
            full = None
        items.append({
            "key": f"S{len(items) + 1:02d}",
            "no": text(raw.get("no")),
            "group": group,
            "title": text(raw.get("title"))[:80],
            "full_score": full,
            "criteria": truncate(text(raw.get("criteria")), CRITERIA_MAX),
            "evidence": truncate(evidence, EVIDENCE_MAX),
        })

    if not items:
        validation.error = "台账里没有引用得上的评分条目"
        return validation

    # 合计：各大类条目满分之和 = 大类满分；各大类之和 = total_score（缺失的不校验）
    diffs: list[str] = []
    for g in groups:
        with_score = [i["full_score"] for i in items if i["group"] == g["name"] and i["full_score"] is not None]
        if g["full_score"] is None or len(with_score) != sum(1 for i in items if i["group"] == g["name"]):
            continue
        total = sum(with_score)
        if abs(total - g["full_score"]) > 0.01:
            diffs.append(
                f"大类「{g['name']}」条目满分合计 {total:g}，与大类满分 {g['full_score']:g} 不一致"
            )
    stated_total = _num(parsed.get("total_score"))
    if stated_total is not None:
        if all(v is not None for v in group_full.values()) and group_full:
            group_sum = sum(group_full.values())
            if abs(group_sum - stated_total) > 0.01:
                diffs.append(f"各大类满分合计 {group_sum:g}，与总分 {stated_total:g} 不一致")
        elif all(i["full_score"] is not None for i in items):
            item_sum = sum(i["full_score"] for i in items)
            if abs(item_sum - stated_total) > 0.01:
                diffs.append(f"条目满分合计 {item_sum:g}，与总分 {stated_total:g} 不一致")
    validation.diffs = diffs
    validation.ledger = {
        "found": True,
        "stated_total": stated_total,
        "groups": groups,
        "items": items,
        "balanced": not diffs,
    }
    return validation


def build_ledger_retry_hint(validation: LedgerValidation) -> str:
    parts = list(validation.diffs)
    if validation.dropped:
        parts.append(f"有 {validation.dropped} 条的 evidence 不是原文逐字片段被丢弃，evidence 必须从原文逐字复制。")
    if not parts:
        return ""
    return "\n\n【重新输出】上一版台账有以下问题，请修正后输出完整 JSON：" + "".join(parts)


async def build_ledger(
    location: LedgerLocation,
    *,
    llm: ConsolidationLlm,
    budget: Optional[CallBudget] = None,
) -> tuple[Optional[dict], str]:
    """提取评分台账；返回 (台账, 状态)。状态：ok | incomplete | not_found."""
    if not location.text:
        return None, "not_found"
    validation = validate_ledger(
        await llm.call_json(
            LEDGER_SYSTEM_PROMPT,
            LEDGER_USER_PROMPT.replace("__TEXT__", location.text),
            budget=budget,
        ),
        location.text,
    )
    # 输出不是 JSON、合计不平或有条目被丢弃 → 带着差额重试一次；仍不平标 incomplete，台账保留使用
    parsed_ok = validation.error is None
    if not parsed_ok or validation.diffs or validation.dropped:
        hint = build_ledger_retry_hint(validation) or (
            "\n\n【重新输出】上一次输出不是规定的 JSON 对象，请只输出规定的 JSON。"
        )
        again = validate_ledger(
            await llm.call_json(
                LEDGER_SYSTEM_PROMPT,
                LEDGER_USER_PROMPT.replace("__TEXT__", location.text) + hint,
                budget=budget,
            ),
            location.text,
        )
        if again.error is None and (
            not parsed_ok or not again.diffs or len(again.diffs) < len(validation.diffs)
        ):
            validation = again
    if validation.error is not None or validation.ledger is None:
        return None, "not_found"
    return validation.ledger, ("ok" if validation.balanced else "incomplete")


# ---------------------------------------------------------------------------
# C2 对账（纯函数）
# ---------------------------------------------------------------------------

_SUMMARY_RE = re.compile(r"满分|可得分|损失分值")


def build_score_evidence(todos: list, findings: list, rows: list[dict]) -> dict[str, dict]:
    """证据包：只收本次任务里跑成功的 D001 / D002 / D003 大类.

    每个大类 = 得分汇总检查项的说明与投标文件内容（≤1500 字）+ 全部不合规明细
    （说明各截 300 字）+ 该大类的清单行标题（≤15 条）。
    """
    pack: dict[str, dict] = {}
    for todo in todos or []:
        code = rule_doc_code(get(todo, "rule_doc_name"))
        if code not in SCORE_RULE_DOC_CODES or str(get(todo, "status") or "") != "completed":
            continue
        result = get(todo, "result") or {}
        # 其他观察 / 预检提示不是得分依据（它们挂在某个评分类大类下，但不是该大类的不符合项）
        all_findings = [
            f for f in (result.get("findings") or [])
            if isinstance(f, dict) and hint_kind(get(f, "check_item_name")) is None
        ]
        non_compliant = [f for f in all_findings if not bool(get(f, "is_compliant"))]

        def _body(f: dict) -> str:
            return f"{text(get(f, 'explanation'))}\n{text(get(f, 'bid_content'))}".strip()

        summary = [f for f in all_findings if _SUMMARY_RE.search(_body(f))]
        if not summary:
            summary = [f for f in all_findings if "汇总" in text(get(f, "check_item_name"))]
        summary_text = "\n".join(filter(None, (_body(f) for f in summary)))[:_SUMMARY_TEXT_MAX]
        item_titles = [
            f"{r['key']} {r['title']}" for r in rows
            if r.get("rule_code") == code and r.get("group_primary", True) and not r.get("hint")
        ][:_ITEM_TITLES_MAX]
        pack[code] = {
            "summary": summary_text,
            "findings": [truncate(_body(f), _FINDING_TEXT_MAX) for f in non_compliant],
            "item_titles": item_titles,
        }
    return pack


def build_evidence_text(pack: dict[str, dict]) -> str:
    blocks: list[str] = []
    for code in sorted(pack):
        entry = pack[code]
        lines = [f"【{code}】", "〈得分汇总〉", entry["summary"] or "（无得分汇总说明）", "〈不合规明细〉"]
        lines += [f"- {t}" for t in entry["findings"]] or ["（无不合规明细）"]
        lines.append("〈清单行〉")
        lines += [f"- {t}" for t in entry["item_titles"]] or ["（无）"]
        blocks.append("\n".join(lines))
    return "\n\n".join(blocks)


def build_reconcile_prompt(ledger_items: list[dict], pack: dict[str, dict]) -> str:
    table = "\n".join(
        f"{it['key']} | {it.get('group') or ''} | {it.get('no') or ''} {it['title']} | 满分 {_fmt_num(it.get('full_score'))}"
        + (f" | {it['criteria']}" if it.get("criteria") else "")
        for it in ledger_items
    )
    return (
        RECONCILE_USER_PROMPT
        .replace("__LEDGER__", table)
        .replace("__EVIDENCE__", build_evidence_text(pack))
    )


def _score_num(value: Any, full: Optional[float]) -> Optional[float]:
    n = _num(value)
    if n is None or n < 0:
        return None
    if full is not None and n > full + 1e-9:
        return None
    return n


def validate_score_rows(
    parsed: Any,
    ledger_items: list[dict],
    pack: dict[str, dict],
    key_index: dict[str, dict],
) -> list[dict]:
    """校验对账输出并补齐台账里没有输出的行；行顺序 = 台账顺序."""
    norm_evidence = normalize_for_match(build_evidence_text(pack))
    available = set(pack)
    by_key: dict[str, dict] = {}
    raw_rows = parsed.get("rows") if isinstance(parsed, dict) else None
    for raw in (raw_rows if isinstance(raw_rows, list) else []):
        if not isinstance(raw, dict):
            continue
        key = raw.get("key") if isinstance(raw.get("key"), str) else None
        if key in (None, "") or key not in {i["key"] for i in ledger_items}:
            continue
        by_key.setdefault(key, raw)          # 同一键多次出现以第一次为准

    out: list[dict] = []
    for item in ledger_items:
        full = item.get("full_score")
        raw = by_key.get(item["key"]) or {}
        status = str(raw.get("status") or "").strip().lower()
        checked = [
            c for c in (raw.get("checked_by") or [])
            if isinstance(c, str) and c.strip().upper() in available
        ]
        checked = list(dict.fromkeys(c.strip().upper() for c in checked))
        evidence = text(raw.get("evidence"))
        norm_ev = normalize_for_match(evidence)
        evidence_ok = len(norm_ev) >= MIN_EVIDENCE_LEN and norm_ev in norm_evidence
        keys = [
            k for k in (raw.get("checklist_keys") or [])
            if isinstance(k, str) and k in key_index
        ]
        estimated = _score_num(raw.get("estimated"), full)
        low = _score_num(raw.get("low"), full)
        high = _score_num(raw.get("high"), full)
        recoverable = _score_num(raw.get("recoverable"), full)

        if full is not None and full <= 0:
            status = "not_applicable"
        elif not checked:
            status = "unassessed"
        elif status not in SCORE_ROW_STATUSES or status == "not_applicable":
            status = "unquantified" if (evidence_ok or keys) else "unassessed"

        if status == "estimated":
            if estimated is None or not evidence_ok:
                status = "unquantified"
            else:
                low = high = estimated
        elif status == "risk":
            if low is None or high is None or low > high or not evidence_ok:
                status = "unquantified"
            elif estimated is not None and not (low <= estimated <= high):
                estimated = None
        if status == "unquantified" and not evidence_ok and not keys:
            status = "unassessed"
        if status == "unassessed":
            estimated = low = high = recoverable = None
            evidence, keys = "", []
        if status in ("unquantified", "not_applicable"):
            estimated = low = high = None
        if status == "unquantified" and not evidence_ok:
            evidence = ""
        if recoverable is None or status not in ("estimated", "risk", "unquantified"):
            recoverable = None
        if recoverable is not None and low is not None and full is not None:
            recoverable = min(recoverable, max(0.0, full - low))

        out.append({
            "key": item["key"],
            "group": item.get("group") or "",
            "no": item.get("no") or "",
            "title": item.get("title") or "",
            "full_score": full,
            "criteria": item.get("criteria") or "",
            "status": status,
            "estimated": estimated,
            "low": low,
            "high": high,
            "recoverable": recoverable,
            "reason": truncate(text(raw.get("reason")), REASON_MAX) if status != "unassessed" else "",
            "checked_by": checked if status != "not_applicable" else [],
            "evidence": truncate(evidence, EVIDENCE_MAX) if evidence_ok and status != "unassessed" else "",
            "checklist_keys": list(dict.fromkeys(keys)),
        })
    return out


def compute_totals(rows: list[dict]) -> dict:
    """合计由代码算，不让模型算数."""
    def _full(statuses: tuple) -> float:
        return sum(r["full_score"] for r in rows if r["status"] in statuses and r["full_score"] is not None)

    def _sum(field: str, statuses: tuple) -> float:
        return sum(r[field] for r in rows if r["status"] in statuses and r[field] is not None)

    scored = ("estimated", "risk")
    low = _sum("low", scored)
    high = _sum("high", scored) + _full(("unquantified",))
    return {
        "evaluated_full": _full(scored + ("unquantified",)),
        "estimated_low": round(low, 4),
        "estimated_high": round(high, 4),
        "unquantified_full": _full(("unquantified",)),
        "unassessed_full": _full(("unassessed",)),
        "total_full": sum(r["full_score"] for r in rows if r["full_score"] is not None),
    }


def _round_scores(rows: list[dict]) -> list[dict]:
    """整数值的分数去掉小数点（8.0 → 8），前端与 PDF 直接显示."""
    for r in rows:
        for f in ("full_score", "estimated", "low", "high", "recoverable"):
            if isinstance(r.get(f), float) and r[f].is_integer():
                r[f] = int(r[f])
    return rows


def make_score_table(rows: list[dict], **head) -> dict:
    table = {
        "mode": "ledger",
        "ledger_status": "ok",
        "stated_total": None,
        "tender_source": [],
        "groups": [],
        "ledger": {"tender_doc_ids": [], "groups": [], "items": [], "balanced": None},
        "rows": rows,
        "totals": compute_totals(rows),
    }
    table.update(head)
    return table


def category_table(score_items: list[dict], ledger_status: str = "not_found") -> dict:
    """兜底：退回 3 行大类级，行来自现有的 score_items（键为规则编码）."""
    rows: list[dict] = []
    for it in score_items or []:
        if not isinstance(it, dict):
            continue
        code = str(it.get("code") or "")
        full = _num(it.get("full_score"))
        estimated = _num(it.get("estimated_score"))
        if full is not None and estimated is not None:
            status = "estimated"
            low = high = estimated
        elif full is not None:
            status, low, high = "unquantified", None, None
        else:
            status, low, high = "unassessed", None, None
        rows.append({
            "key": code,
            "group": "按检查大类",
            "no": "",
            "title": str(it.get("name") or code),
            "full_score": full,
            "criteria": "",
            "status": status,
            "estimated": estimated if status == "estimated" else None,
            "low": low,
            "high": high,
            "recoverable": None,
            "reason": truncate(it.get("note"), REASON_MAX),
            "checked_by": [code] if code in SCORE_RULE_DOC_CODES and status != "unassessed" else [],
            "evidence": "",
            "checklist_keys": [],
        })
    rows = _round_scores(rows)
    table = make_score_table(
        rows, mode="category", ledger_status=ledger_status,
        groups=[{"name": "按检查大类", "full_score": compute_totals(rows)["total_full"]}] if rows else [],
        ledger={"tender_doc_ids": [], "groups": [], "items": [], "balanced": None},
    )
    table["totals"] = compute_totals(rows)
    return table


def write_back_score_refs(rows: list[dict], score_rows: list[dict]) -> None:
    """对账完成后把 score_refs 回写到对应清单行."""
    by_key = {r["key"]: r for r in rows}
    for r in rows:
        r["score_refs"] = []
    for sr in score_rows:
        for k in sr.get("checklist_keys") or []:
            target = by_key.get(k)
            if target is not None:
                target["score_refs"].append(sr["key"])


# ---------------------------------------------------------------------------
# C2 异步编排
# ---------------------------------------------------------------------------

async def reconcile_scores(
    ledger_items: list[dict],
    pack: dict[str, dict],
    key_index: dict[str, dict],
    *,
    llm: ConsolidationLlm,
) -> Optional[list[dict]]:
    """逐项对账；调用失败或输出不是 JSON 返回 None（由调用方退回大类级）."""
    if not ledger_items:
        return None
    if not pack:
        # 没有任何评分类大类跑成功：全部未评估，不需要调用
        return validate_score_rows({"rows": []}, ledger_items, pack, key_index)
    parsed = None
    for _ in range(2):                           # 输出不是 JSON 时重试一次
        parsed = await llm.call_json(
            RECONCILE_SYSTEM_PROMPT, build_reconcile_prompt(ledger_items, pack),
        )
        if isinstance(parsed, dict):
            break
    if not isinstance(parsed, dict):
        return None
    return validate_score_rows(parsed, ledger_items, pack, key_index)

