"""总体报告生成 Agent — 检查完成后汇总各子 agent 输出，生成结构化总体报告.

设计要点：
- 输入：TodoItem（各大类 check_items / result）+ ReviewResult（非合规 findings，
  评分类大类的合规项说明从 TodoItem.result 补充取）。
- 统计、分组、废标风险评级全部由代码确定性计算，不依赖 LLM 算数。
  清单行可得时（doc 33 的 3.4）：高 = 存在涉废标、严重、且不是待确认的清单行；
  中 = 有涉废标的待确认行，或严重项全部是待确认；低 = 没有涉废标行。
  LLM 只写评级理由，不定等级（rejection_risk.level_source = "code"）。
  拿不到清单行（或清单行没带这两个标记）时退回按风险条目的旧规则：
  高 = 存在涉及废标条款的严重风险；中 = 存在严重/重要风险但无废标相关；
  低 = 仅一般风险或无风险。
- 一次 LLM 调用只负责三件事：
  1) 每个大类×等级的风险描述精简合并（一句话、同大类多项合并、不加建议）；
  2) 规则标记（A009/B001/C001）之外的严重风险项是否"涉及废标条款"的语义判定；
  3) 评分类大类（D001/D002/D003）的满分/预估得分提取。
- LLM 失败 / 输出不合法 → 降级为规则聚合版（原文摘录截断，degraded=true），
  不向上抛异常，绝不阻塞审查主流程。
- 汇总层（doc 29，services/review_consolidation）挂在编排入口里：
  A 原子化 ∥ C1 评分台账 →（B 归组 ∥ C2 对账 ∥ 总体报告 LLM）→ 收尾，产出
  整体修改清单（action_checklist）与预估评分表（score_table），随报告落到
  overall_report（schema_version 2）。汇总层各部件独立降级，最坏退回
  "一个不合规明细一行"的 P0 粒度，任何失败都不阻塞报告。
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from datetime import datetime, timezone
from typing import Any, Callable, Optional

from sqlalchemy import select

from backend.services.llm_factory import create_llm_client
from backend.services.review_consolidation.common import (
    UNNAMED_CHECK_ITEM,
    build_check_item_rows,
    is_hint_finding,
    norm_name,
    page_limit_from_counts,
)
from backend.utils.llm_json import parse_json_object as _parse_json

from mini_agent.schema import Message

logger = logging.getLogger(__name__)

# 规则直接判定"涉及废标条款"的大类编码：A009 否决条款 / B001 资格项 / C001 加星重点项
REJECTION_RULE_DOC_CODES = ("A009", "B001", "C001")
# 评分类大类编码（满分/预估得分提取来源）
SCORE_RULE_DOC_CODES = ("D001", "D002", "D003")

SEVERITY_ORDER = ("critical", "major", "minor")
SEVERITY_LABELS = {"critical": "严重", "major": "重要", "minor": "一般"}
_SEVERITY_RANK = {"critical": 3, "major": 2, "minor": 1}

# 2 = 带 action_checklist / score_table；1 = 旧任务（前端据此走 P0 兜底）
SCHEMA_VERSION = 2

_REQUIREMENT_TRUNC = 200
_ISSUE_TRUNC = 200
_CHECK_ITEM_TRUNC = 80
_SCORE_NOTE_TRUNC = 300
_FALLBACK_PART_TRUNC = 50
_FALLBACK_SUMMARY_MAX = 160
_MAX_SCORE_EVIDENCE = 12
# 清单行标题进总体报告输入时的单条长度与条数上限
_ITEM_TITLE_TRUNC = 60
_ITEM_TITLE_MAX = 5
_ITEM_TITLES_TOTAL_MAX = 400
# 同项目查台账复用时回看的最近任务数
_LEDGER_REUSE_LOOKBACK = 5

REPORT_SYSTEM_PROMPT = (
    "你是标书审查总体报告撰写专家。你的任务是汇总各检查大类的审查发现，"
    "提炼成供投标人阅读的总体风险报告素材。"
    "语言要求：专业、客观、精炼，只描述问题本身，不添加改进建议，不夸大、不臆造。"
    "只输出一个合法 JSON 对象，不要输出任何其他文字或代码块标记。"
)

REPORT_USER_PROMPT = """以下是某投标文件审查的结构化结果（按检查大类组织，severity: critical=严重/major=重要/minor=一般）：

__INPUT_JSON__

请基于以上内容，严格输出如下 JSON（不要虚构未出现的大类或风险，不要改变风险数量）：

{
  "category_summaries": {
    "<大类编码>": {"critical": "一句话", "major": "一句话", "minor": "一句话"}
  },
  "rejection_judgments": {"<风险项id>": true},
  "rejection_reason": "一句话",
  "score_items": [
    {"code": "D001", "name": "业绩得分检查", "full_score": 8, "estimated_score": 5, "note": "一句话"}
  ]
}

规则：
1. category_summaries：仅对存在风险项（risk_groups 非空）的大类×等级输出；每条描述用一句话（不超过 60 字）概括该组风险的核心问题，同一大类多个风险项的要点用分号合并；只描述问题，不写整改建议；某大类没有某等级的风险时省略该键。
2. rejection_judgments：仅对 severity=critical 且所属大类 rejection_by_rule=false 的风险项（id 取 risk_groups[].id）逐项判断——该风险对应的要求若不满足，是否会导致投标被否决/废标/无效（依据 requirement 中是否含"否决/废标/无效/不予受理"等后果表述，或属于未按要求签字盖章、报价超最高限价、资格证明材料缺失等典型废标情形）。涉及为 true，不涉及为 false。
3. rejection_reason：针对全部严重风险与废标判定的总体结论，一句话说明是否触及废标条款及主要触发点；没有严重风险时说明整体风险水平。
4. score_items：仅针对 is_scoring=true 的大类，从 score_evidence 的 note 文本中提取"满分分值/可得（预估）分值/损失分值"；full_score、estimated_score 为数字（确实提取不到填 null）；note 一句话说明得分/失分要点；没有评分类大类时输出空数组。"""

# 清单行可得时，规则 3 换成这一条：等级由系统按清单判定，模型只写依据
_LEVEL_FIXED_RULE = (
    "3. rejection_reason：废标风险等级已由系统按修改清单判定为「__LEVEL__」，不需要你评定级、"
    "也不要在理由里写等级高低。请用一句话说明这一等级的依据：__LEVEL_HINT__"
    "只依据上面给出的风险项与清单标题，不添加输入里没有的问题。"
)
_LEVEL_HINTS = {
    "高": "指出是哪几条已坐实的涉废标严重问题（引用其清单标题）导致判定为高。",
    "中": "指出涉废标的问题目前都还需要人工确认，并列出其中最主要的一两条。",
    "低": "说明本次发现的问题都不直接触及否决/废标条款，并概括最主要的风险。",
}
# 提示词里规则 3 / 规则 4 的行首标记（_replace_level_rule 按它们切片）
_LEVEL_RULE_START = "3. rejection_reason："
_SCORE_RULE_START = "4. score_items："


# ---------------------------------------------------------------------------
# 基础工具
# ---------------------------------------------------------------------------

def _get(obj: Any, name: str, default: Any = None) -> Any:
    """Attribute-or-item accessor: works for ORM models and plain dicts."""
    if obj is None:
        return default
    if isinstance(obj, dict):
        return obj.get(name, default)
    return getattr(obj, name, default)


def _truncate(text: Any, limit: int) -> Optional[str]:
    s = str(text).strip() if text is not None else ""
    if not s:
        return None
    return s if len(s) <= limit else s[:limit] + "…"


def _rule_doc_code(name: str) -> str:
    """规则文档编号：文件名第一个空格前的部分，如 'A009 明确否决条款检查.md' → 'A009'."""
    return (name or "").split(" ", 1)[0].replace(".md", "")


def _rule_doc_label(name: str) -> str:
    return (name or "").replace(".md", "").strip() or "未分类"


def _normalize_severity(severity: Any) -> str:
    s = str(severity or "").lower()
    return s if s in SEVERITY_LABELS else "major"


def _num_or_none(value: Any) -> Optional[float]:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        s = value.strip().rstrip("%").rstrip("分")
        try:
            return float(s)
        except ValueError:
            return None
    return None


# ---------------------------------------------------------------------------
# 输入组装（纯函数，便于单测）
# ---------------------------------------------------------------------------

def _score_evidence(todo: Any) -> list[dict]:
    """评分类大类的得分信息来源：该大类子 agent 的全部 findings（合规项的
    说明里也带"满分/可得分/损失分值"），取 explanation/bid_content 摘要。"""
    result = _get(todo, "result") or {}
    findings = result.get("findings") or []
    out: list[dict] = []
    for f in findings:
        if not isinstance(f, dict):
            continue
        if is_hint_finding(f):
            continue          # 其他观察 / 预检提示不是得分依据
        note = f.get("explanation") or f.get("bid_content") or ""
        if not str(note).strip():
            continue
        out.append({
            "check_item": _truncate(f.get("check_item_name"), _CHECK_ITEM_TRUNC) or "",
            "note": _truncate(note, _SCORE_NOTE_TRUNC),
            "is_compliant": bool(f.get("is_compliant")),
        })
    return out[:_MAX_SCORE_EVIDENCE]


def _join_item_titles(titles: list[str]) -> str:
    joined = "；".join(titles[:_ITEM_TITLE_MAX])
    if len(titles) > _ITEM_TITLE_MAX:
        joined += f"（等共 {len(titles)} 条）"
    return joined[:_ITEM_TITLES_TOTAL_MAX]


def build_report_input(
    todos: list[Any],
    findings: list[Any],
    action_items: Optional[list] = None,
) -> dict:
    """从 TodoItem / ReviewResult 组装 LLM 输入与确定性统计.

    风险项按"检查项"去重（同一检查项多条 finding 合为一组，取最重等级），
    与前端结果页 risk_item_count 的口径一致。

    action_items 是汇总层的清单行（可选）。某个检查项有清单行时，风险组的
    issue 用该组各行的标题拼接（每行 ≤60 字，最多 5 条），取代"说明前 200 字"；
    等级取该组清单主行里最高的——清单行已按判定表定过级、矛盾调和也可能降过级，
    比子代理当初写在明细里的等级准（38 号复盘：严重段用的是定级前的等级，16 条
    critical 落错了段）；同时把行键记到返回值的 item_keys（供涉废标回填，不进 LLM 输入）。

    一个检查项的清单行等级不一（一对多拆分后各按判定表定了级）时，最高等级的行
    留在主组，其余各按自己的等级另立一组（split_lower，同检查项、同要求文字）：
    每一行只进与自己等级相同的那一段，不会被更高一段的条目算进"严重 N 项"、
    也不会跟着回填涉废标标记（38 号复盘 P1-2 的残余，12-04 预发布 E2E 实测）。
    severity_dist 按"检查项×等级"计（这种检查项在两处各计 1），risk_item_count
    仍是其中有问题的检查项数（拆出来的组不计）。
    """
    # unit -> [(标题, 行键, 等级)]，只收清单主行
    rows_by_unit: dict[tuple[str, str], list[tuple[str, str, str]]] = {}
    if action_items is not None:
        for row in action_items:
            if not isinstance(row, dict) or not row.get("group_primary", True):
                continue
            unit = (str(row.get("rule_code") or ""), norm_name(row.get("check_item")))
            rows_by_unit.setdefault(unit, []).append(
                (str(row.get("title") or ""), str(row.get("key") or ""), _normalize_severity(row.get("severity")))
            )

    def _unit_parts(unit: tuple[str, str]) -> list[tuple[str, list[str], list[str]]]:
        """一个检查项的清单行按等级拆开：[(等级, 标题, 行键)]，最高等级在前，没有行的等级不出现在结果里."""
        rows = rows_by_unit.get(unit, [])
        top = max((sev for _, _, sev in rows), key=lambda s: _SEVERITY_RANK[s], default=None)
        order = [top] + [sev for sev in SEVERITY_ORDER if sev != top]
        return [
            (sev, [t for t, _, s in rows if s == sev], [k for _, k, s in rows if s == sev])
            for sev in order
            if any(s == sev for _, _, s in rows)
        ]

    # 1) 非合规 findings → 按大类+检查项分组
    groups_by_category: dict[str, list[dict]] = {}
    identity_map: dict[tuple[str, str], dict] = {}
    for f in findings:
        if bool(_get(f, "is_compliant")):
            continue  # review_results 只存非合规，防御性过滤
        if is_hint_finding(f):
            continue  # 其他观察 / 预检提示：不进风险条目（报告里另有 hints）
        cat_name = _get(f, "rule_doc_name") or "未分类"
        named = bool(_get(f, "check_item_name"))
        ident = _get(f, "check_item_name") or _get(f, "requirement_key") or ""
        if not ident:
            ident = f"req-{sum(len(v) for v in groups_by_category.values()) + 1}"
        key = (cat_name, str(ident))
        severity = _normalize_severity(_get(f, "severity"))
        g = identity_map.get(key)
        if g is None:
            titles: list[str] = []
            unit_keys: list[str] = []
            lower_parts: list[tuple[str, list[str], list[str]]] = []
            if action_items is not None:
                unit = (
                    _rule_doc_code(cat_name),
                    norm_name(str(ident) if named else UNNAMED_CHECK_ITEM),
                )
                parts = _unit_parts(unit)
                if parts:
                    severity = parts[0][0]
                    titles, unit_keys = parts[0][1], parts[0][2]
                    lower_parts = parts[1:]
            g = {
                "id": None,  # 稍后统一编号
                "severity": severity,
                "check_item": _truncate(_get(f, "check_item_name"), _CHECK_ITEM_TRUNC),
                "requirement": _truncate(_get(f, "requirement_content"), _REQUIREMENT_TRUNC),
                "issue": (
                    _join_item_titles(titles) if titles
                    else _truncate(_get(f, "explanation"), _ISSUE_TRUNC)
                ),
                "count": 0,
                "_item_keys": unit_keys if titles else [],
                "_from_rows": bool(titles),
            }
            identity_map[key] = g
            bucket = groups_by_category.setdefault(cat_name, [])
            bucket.append(g)
            # 低于最高等级的行另立一组，紧跟主组
            for sev, low_titles, low_keys in lower_parts:
                bucket.append({
                    "id": None,
                    "severity": sev,
                    "check_item": g["check_item"],
                    "requirement": g["requirement"],
                    "issue": _join_item_titles(low_titles),
                    "count": len(low_keys),
                    "_item_keys": low_keys,
                    "_split_lower": True,
                })
        g["count"] += 1
        # 等级取自清单行的组不再按明细的等级上调
        if not g.get("_from_rows") and _SEVERITY_RANK[severity] > _SEVERITY_RANK[g["severity"]]:
            g["severity"] = severity

    # 2) 大类清单：以 todo 为主（保持 created_at 顺序），findings 兜底没跑 todo 的大类
    categories: list[dict] = []
    seen_names: set[str] = set()
    check_item_count = 0
    failed_categories: list[str] = []

    def _make_category(name: str, check_items: Any, status: str, result: Any) -> dict:
        code = _rule_doc_code(name)
        is_scoring = code in SCORE_RULE_DOC_CODES
        return {
            "code": code,
            "name": _rule_doc_label(name),
            "check_item_count": len(check_items or []),
            "status": status,
            "rejection_by_rule": code in REJECTION_RULE_DOC_CODES,
            "is_scoring": is_scoring,
            "risk_groups": groups_by_category.get(name, []),
            "score_evidence": _score_evidence({"result": result}) if is_scoring else [],
        }

    for todo in todos:
        name = _get(todo, "rule_doc_name") or "未分类"
        if name in seen_names:
            continue
        seen_names.add(name)
        check_items = _get(todo, "check_items")
        check_item_count += len(check_items or [])
        status = str(_get(todo, "status") or "")
        if status == "failed":
            failed_categories.append(_rule_doc_label(name))
        categories.append(
            _make_category(name, check_items, status, _get(todo, "result"))
        )

    for name in sorted(set(groups_by_category) - seen_names):
        categories.append(_make_category(name, [], "unknown", None))

    # 统一风险项编号（LLM 判定废标时的引用键），大类按编码字典序稳定排序
    categories.sort(key=lambda c: c["code"])
    dist = {sev: 0 for sev in SEVERITY_ORDER}
    item_keys: dict[str, list[str]] = {}
    risk_item_count = 0
    for cat in categories:
        for i, g in enumerate(cat["risk_groups"], start=1):
            g["id"] = f"{cat['code']}#{i}"
            keys = g.pop("_item_keys", [])
            g.pop("_from_rows", None)
            if not g.pop("_split_lower", False):
                risk_item_count += 1
            if keys:
                item_keys[g["id"]] = keys
            dist[g["severity"]] += 1

    summary = {
        "category_count": len(todos),
        "check_item_count": check_item_count,
        "risk_item_count": risk_item_count,
        "severity_dist": dist,
        "failed_categories": failed_categories,
    }
    return {"summary": summary, "categories": categories, "item_keys": item_keys}


# ---------------------------------------------------------------------------
# LLM 精简（一次调用 + 校验）
# ---------------------------------------------------------------------------

def build_user_prompt(report_input: dict, *, rejection_level: Optional[str] = None) -> str:
    """组装总体报告的用户提示.

    item_keys 只供代码回填涉废标标记，不进 LLM 输入。
    rejection_level 是系统已按清单判定的废标风险等级：给了就把规则 3 换成"等级已定，
    只写依据"，模型不再自行评级；不给（拿不到清单行）时沿用原规则 3。
    """
    # item_keys 只供代码回填涉废标标记，不进 LLM 输入
    payload = {k: v for k, v in report_input.items() if k != "item_keys"}
    input_json = json.dumps(payload, ensure_ascii=False)
    prompt = REPORT_USER_PROMPT.replace("__INPUT_JSON__", input_json)
    if rejection_level in _LEVEL_HINTS:
        prompt = _replace_level_rule(prompt, rejection_level)
    return prompt


def _replace_level_rule(prompt: str, level: str) -> str:
    """把提示词里的规则 3（模型自评废标结论）换成"等级已由系统判定，只写依据".

    规则 3 以行首 "3. rejection_reason：" 起、到行首 "4. score_items：" 止，按这两个
    稳定标记切片替换，不依赖整段原文逐字相等。找不到标记时原样返回并记日志——
    此时模型会沿用原规则 3 自行描述，但报告里的等级仍由代码判定，不受影响。
    """
    start = prompt.find(_LEVEL_RULE_START)
    end = prompt.find(_SCORE_RULE_START, start + 1)
    if start < 0 or end < 0:
        logger.warning(
            "[OverallReport] level rule markers not found; prompt keeps legacy rule 3 (level=%s)", level,
        )
        return prompt
    rule = (
        _LEVEL_FIXED_RULE.replace("__LEVEL__", level).replace("__LEVEL_HINT__", _LEVEL_HINTS[level])
    )
    return prompt[:start] + rule + "\n" + prompt[end:]


def _validated_summaries(llm_output: dict) -> dict[str, dict[str, str]]:
    raw = llm_output.get("category_summaries")
    if not isinstance(raw, dict):
        return {}
    out: dict[str, dict[str, str]] = {}
    for code, levels in raw.items():
        if not isinstance(levels, dict):
            continue
        clean = {}
        for sev in SEVERITY_ORDER:
            v = levels.get(sev)
            if isinstance(v, str) and v.strip():
                clean[sev] = v.strip()[:_FALLBACK_SUMMARY_MAX + 60]
        if clean:
            out[str(code)] = clean
    return out


def _validated_judgments(llm_output: dict) -> dict[str, bool]:
    raw = llm_output.get("rejection_judgments")
    if not isinstance(raw, dict):
        return {}
    return {str(k): bool(v) for k, v in raw.items() if v is True}


def _validated_score_items(llm_output: dict, categories: list[dict]) -> list[dict]:
    raw = llm_output.get("score_items")
    if not isinstance(raw, list):
        return []
    name_by_code = {c["code"]: c["name"] for c in categories}
    out: list[dict] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        code = str(item.get("code") or "").strip()
        if not code:
            continue
        # 只保留评分类大类，防止 LLM 幻觉出其它条目
        if not any(code.startswith(sc) for sc in SCORE_RULE_DOC_CODES):
            continue
        note = item.get("note")
        out.append({
            "code": code,
            "name": str(item.get("name") or name_by_code.get(code, code)).strip(),
            "full_score": _num_or_none(item.get("full_score")),
            "estimated_score": _num_or_none(item.get("estimated_score")),
            "note": _truncate(note, _SCORE_NOTE_TRUNC) or "",
        })
    return out


async def refine_with_llm(
    report_input: dict,
    *,
    llm_client=None,
    timeout: float = 180.0,
    meter_usage: bool = True,
    rejection_level: Optional[str] = None,
) -> Optional[dict]:
    """调用 LLM 生成精简描述/废标判定/得分提取；任何失败返回 None（由上层降级）.

    rejection_level：系统已按清单判定的废标风险等级，写进提示词让模型只写依据
    （见 build_user_prompt）；None 时模型沿用原规则自行描述。
    """
    from backend.services.usage_recorder import record_llm_usage

    client = llm_client or create_llm_client(timeout=timeout)
    categories = (report_input or {}).get("categories") or []
    has_e001 = any(
        str(c.get("code") or "").upper() == "E001"
        for c in categories
        if isinstance(c, dict)
    )
    system_prompt = (
        REPORT_SYSTEM_PROMPT
        if (has_e001 or not categories)
        else REPORT_SYSTEM_PROMPT.replace("未按要求签字盖章、", "")
    )
    messages = [
        Message(role="system", content=system_prompt),
        Message(role="user", content=build_user_prompt(report_input, rejection_level=rejection_level)),
    ]
    started = time.monotonic()
    try:
        response = await client.generate(messages=messages)
    except Exception as e:
        logger.warning(f"[OverallReport] LLM call failed: {e}")
        if meter_usage:
            try:
                record_llm_usage(
                    response=None,
                    latency_ms=int((time.monotonic() - started) * 1000),
                    status="error",
                    error_message=str(e)[:500],
                )
            except Exception:
                pass
        return None
    if meter_usage:
        try:
            record_llm_usage(
                response=response,
                latency_ms=int((time.monotonic() - started) * 1000),
                status="success",
            )
        except Exception:
            pass
    content = getattr(response, "content", None) or ""
    parsed = _parse_json(content)
    if parsed is None:
        logger.warning(
            "[OverallReport] LLM output is not valid JSON (len=%d), degrading", len(content),
        )
    return parsed


# ---------------------------------------------------------------------------
# 报告组装与评级（纯函数）
# ---------------------------------------------------------------------------

def _fallback_summary(risk_groups: list[dict]) -> str:
    """降级描述：风险项说明/检查项名原文摘录拼接。"""
    parts: list[str] = []
    for g in risk_groups:
        text = (g.get("issue") or g.get("check_item") or "").strip()
        if text:
            parts.append(_truncate(text, _FALLBACK_PART_TRUNC))
    joined = "；".join(parts)
    if not joined:
        joined = f"发现 {len(risk_groups)} 项风险"
    return joined[:_FALLBACK_SUMMARY_MAX] + ("…" if len(joined) > _FALLBACK_SUMMARY_MAX else "")


def _legacy_rejection_level(sections: dict[str, list[dict]]) -> tuple[str, str]:
    """按风险条目评级的旧规则（清单行不可得时沿用）：高=有废标相关严重项；中=有严重/重要但无废标相关；低=仅一般或无风险."""
    critical_entries = sections.get("critical", [])
    rejection_count = sum(
        e["count"] for e in critical_entries if e.get("rejection_related")
    )
    crit_total = sum(e["count"] for e in critical_entries)
    major_total = sum(e["count"] for e in sections.get("major", []))
    minor_total = sum(e["count"] for e in sections.get("minor", []))

    if rejection_count > 0:
        return "高", f"存在 {rejection_count} 项严重风险直接涉及否决/废标条款"
    if crit_total + major_total > 0:
        return "中", f"存在严重/重要风险 {crit_total + major_total} 项，未发现直接触发废标条款的问题"
    if minor_total > 0:
        return "低", f"仅存在一般风险 {minor_total} 项"
    return "低", "未发现风险项"


def rejection_level_from_items(action_items: list) -> Optional[tuple[str, str, str]]:
    """按清单行评定废标风险等级（doc 33 的 3.4）；清单行没带涉废标/待确认标记时返回 None.

    返回 (等级, 代码给出的说明, 判级所依据的清单粒度)，粒度取 "atomic"（有一行来自模型
    拆分或规则切分）或 "check_item"（全是检查项一行）。检查项粒度下"待确认"是对整个
    检查项说明做的关键词判定：同一检查项里只要混着一条"无法确认"，已坐实的严重问题
    也跟着被算成待确认，等级会偏保守——这个字段用来在线上观察它的占比。

    只看清单主行（同组其余行是重复报出，不重复计）：

    - 高：存在 涉废标 + 严重 + 不是待确认 的行——问题已坐实且直接触及否决条款；
    - 中：有涉废标的待确认行（含严重的），或严重行全部是待确认——触及否决条款但还需人工确认；
    - 低：没有涉废标行（其余问题再严重也不直接导致废标）。
    """
    if action_items is None:
        return None                                  # 没给清单：交回旧规则（空清单 [] 才是"没有问题"）
    rows = [row for row in action_items if isinstance(row, dict)]
    primary = [row for row in rows if row.get("group_primary", True)]
    # 给了清单但没有一行可用的主行（全是非字典 / 全被归成次要行），或主行没带涉废标/待确认
    # 标记：不能按清单判，交回旧规则——绝不把"读不懂的清单"当成"没有问题"
    if len(action_items) and (not primary or not all(
        isinstance(row.get("rejection_related"), bool) and isinstance(row.get("needs_confirmation"), bool)
        for row in primary
    )):
        return None
    basis = "atomic" if any(row.get("origin") in ("atomic", "rule_split") for row in primary) else "check_item"

    rejection_rows = [row for row in primary if row["rejection_related"]]
    if not rejection_rows:
        return "低", "修改清单中没有直接触及否决/废标条款的问题", basis
    confirmed = [
        row for row in rejection_rows
        if row.get("severity") == "critical" and not row["needs_confirmation"]
    ]
    if confirmed:
        titles = "；".join(_truncate(row.get("title"), _ITEM_TITLE_TRUNC) or "" for row in confirmed[:_ITEM_TITLE_MAX])
        suffix = f"（等共 {len(confirmed)} 条）" if len(confirmed) > _ITEM_TITLE_MAX else ""
        return "高", f"存在 {len(confirmed)} 项已坐实的涉废标严重问题：{titles}{suffix}", basis
    pending = [row for row in rejection_rows if row["needs_confirmation"]]
    if pending:
        return "中", f"存在 {len(pending)} 项涉废标问题待人工确认，确认后可能导致废标", basis
    if all(row.get("severity") == "critical" for row in rejection_rows):
        return "中", f"存在 {len(rejection_rows)} 项涉废标严重问题，均待人工确认", basis
    return "中", f"存在 {len(rejection_rows)} 项涉及否决条款的问题，尚未构成已坐实的废标风险", basis


def compute_rejection_risk(
    sections: dict[str, list[dict]],
    llm_output: Optional[dict],
    action_items: Optional[list] = None,
) -> tuple[str, str]:
    """废标风险评级（确定性规则），返回 (等级, 理由)；等级来源见 compute_rejection_risk_with_source.

    清单行可得且带涉废标/待确认标记时按清单行评定，否则退回按风险条目的旧规则。
    理由优先取 LLM 的 rejection_reason（模型只写依据，不定级），没有则用代码给出的说明。
    """
    level, reason, _source, _basis = compute_rejection_risk_with_source(sections, llm_output, action_items)
    return level, reason


def compute_rejection_risk_with_source(
    sections: dict[str, list[dict]],
    llm_output: Optional[dict],
    action_items: Optional[list] = None,
) -> tuple[str, str, str, str]:
    """同 compute_rejection_risk，多返回等级来源与判级粒度.

    等级来源："code"=按清单行评定；"rule"=退回旧规则。判级粒度见 rejection_level_from_items。
    """
    judged = rejection_level_from_items(action_items) if action_items is not None else None
    if judged is not None:
        level, source, basis, fallback = judged[0], "code", judged[2], judged[1]
    else:
        level, fallback = _legacy_rejection_level(sections)
        source, basis = "rule", "risk_sections"

    raw = (llm_output or {}).get("rejection_reason")
    reason = _truncate(raw, 200) if isinstance(raw, str) and raw.strip() else ""
    return level, reason or fallback, source, basis


def _primary_action_keys(action_items: Optional[list]) -> set[str]:
    """清单主行的行键集合（同组其余行不计）。"""
    return {
        str(row.get("key") or "") for row in action_items or []
        if isinstance(row, dict) and row.get("group_primary", True)
    }


def _final_severity_by_group(
    categories: list,
    item_keys: dict,
    action_items: Optional[list],
) -> dict[str, str]:
    """各风险条目的最终等级：其清单主行里最高的等级；条目下没有清单行的返回里没有它.

    组装输入之后清单行还可能被矛盾调和降级，条目的等级要跟着最终清单走
    （38 号复盘：严重段与清单口径不一）。没给清单行时返回空字典（按组装输入的等级）。
    """
    if action_items is None:
        return {}
    by_key = {str(r.get("key") or ""): r for r in action_items if isinstance(r, dict)}
    out: dict[str, str] = {}
    for cat in categories:
        for g in cat["risk_groups"]:
            levels = [
                _normalize_severity(by_key[k].get("severity"))
                for k in item_keys.get(g["id"], [])
                if k in by_key and by_key[k].get("group_primary", True)
            ]
            if levels:
                out[g["id"]] = max(levels, key=lambda s: _SEVERITY_RANK[s])
    return out


def _split_keys_by_level(
    keys: list[str],
    level: str,
    by_key: dict[str, dict],
) -> tuple[list[str], dict[str, list[str]]]:
    """把条目名下的清单行按最终等级拆开：返回 (与本段等级相同的行键, {其它等级: 行键}).

    清单里找不到的行留在本段（与拆分之前的行为一致）。
    """
    same: list[str] = []
    others: dict[str, list[str]] = {}
    for k in keys:
        row = by_key.get(k)
        sev = _normalize_severity(row.get("severity")) if row is not None else level
        if sev == level:
            same.append(k)
        else:
            others.setdefault(sev, []).append(k)
    return same, others


def _split_group(group: dict, level: str, keys: list[str], by_key: dict[str, dict]) -> dict:
    """组装时才发现等级不同的行（组装输入之后被矛盾调和降了级，或归并在别的组里的次要行）
    补成的风险组：同检查项、同要求文字，说明只取这些行的标题."""
    return {
        "id": f"{group.get('id')}@{level}",
        "severity": level,
        "check_item": group.get("check_item"),
        "requirement": group.get("requirement"),
        "issue": _join_item_titles([str(by_key[k].get("title") or "") for k in keys]),
        "count": len(keys),
        "split_lower": True,
    }


def _with_row_titles(group: dict, keys: list[str], by_key: dict[str, dict]) -> dict:
    """条目的说明只留还在它名下的行的标题（原说明是组装输入时按当时的行拼的）."""
    return dict(group, issue=_join_item_titles([str(by_key[k].get("title") or "") for k in keys]))


def assemble_report(
    report_input: dict,
    llm_output: Optional[dict],
    *,
    degraded: bool = False,
    generated_at: Optional[datetime] = None,
    action_items: Optional[list] = None,
    action_checklist: Optional[dict] = None,
    score_table: Optional[dict] = None,
) -> dict:
    """组装最终总体报告；LLM 输出逐项校验，缺失/不合法的部分就地降级.

    action_items：清单行（可选）。给了就给每个风险条目加 action_count（该条目
    下列出的清单主行数 = item_keys 里的主行数；原 count = 风险组数不动），
    并带上 item_keys 供回填涉废标标记；风险条目归到哪个严重段，以它名下清单主行的
    最终等级为准（见 _final_severity_by_group）——而条目里只列与该段等级相同的行：
    名下还有别的等级的行的（组装输入之后被调和降了级的，或后来归并进来的次要行），
    这些行按自己的等级在同大类对应段里另列一条（见 _split_keys_by_level / _split_group），
    每一行只出现在一段。
    action_checklist / score_table：给了才是 schema_version 2。
    """
    categories = report_input["categories"]
    item_keys = report_input.get("item_keys") or {}
    primary_keys = _primary_action_keys(action_items) if action_items is not None else set()
    summaries = _validated_summaries(llm_output or {})
    judgments = _validated_judgments(llm_output or {})
    final_severity = _final_severity_by_group(categories, item_keys, action_items)

    # 各大类按最终等级排好的 (风险组, 行键)：名下还有别的等级的行（组装输入之后被调和降了级的，
    # 或归并在别的组里的次要行），在这里按行自己的等级拆开
    by_key = (
        {str(r.get("key") or ""): r for r in action_items if isinstance(r, dict)}
        if action_items is not None else {}
    )
    placed_by_cat: list[list[tuple[dict, str, list[str]]]] = []
    split_cats: set[int] = set()
    for ci, cat in enumerate(categories):
        placed: list[tuple[dict, str, list[str]]] = []
        for g in cat["risk_groups"]:
            level = final_severity.get(g["id"], g["severity"])
            keys = list(item_keys.get(g["id"]) or [])
            others: dict[str, list[str]] = {}
            if by_key and keys:
                keys, others = _split_keys_by_level(keys, level, by_key)
                if others:
                    split_cats.add(ci)
                    if keys:
                        g = _with_row_titles(g, keys, by_key)
            # 名下的行全部拆去了别的段（比如后来都归并成了别的组的次要行）：这个组自己不再成条目
            if keys or not others:
                placed.append((g, level, keys))
            for sev in SEVERITY_ORDER:
                if others.get(sev):
                    placed.append((_split_group(g, sev, others[sev], by_key), sev, others[sev]))
        placed_by_cat.append(placed)

    sections: dict[str, list[dict]] = {sev: [] for sev in SEVERITY_ORDER}
    dist = {sev: 0 for sev in SEVERITY_ORDER}
    for ci, cat in enumerate(categories):
        placed = placed_by_cat[ci]
        # 组装输入之后又被调和降过级的条目，或名下的行被拆到了别的段：模型写的段落摘要
        # 没覆盖它（或提到了已挪走的行），这一大类的各段都用原文摘录
        reworded = ci in split_cats or any(level != g["severity"] for g, level, _ in placed)
        for sev in SEVERITY_ORDER:
            groups = [(g, ks) for g, level, ks in placed if level == sev]
            if not groups:
                continue
            dist[sev] += len(groups)
            summary = None if reworded else summaries.get(cat["code"], {}).get(sev)
            entry = {
                "rule_doc": cat["name"],
                "rule_doc_code": cat["code"],
                "count": len(groups),
                "summary": summary or _fallback_summary([g for g, _ in groups]),
            }
            keys = [k for _, ks in groups for k in ks]
            if action_items is not None:
                n = sum(1 for k in keys if k in primary_keys)
                if n:
                    entry["action_count"] = n
            if keys:
                entry["item_keys"] = keys
            if sev == "critical":
                entry["rejection_related"] = bool(
                    cat["rejection_by_rule"]
                    or any(judgments.get(g["id"]) for g, _ in groups)
                )
            sections[sev].append(entry)

    level, reason, level_source, level_basis = compute_rejection_risk_with_source(
        sections, llm_output, action_items,
    )
    if level_source == "code":
        logger.info("[OverallReport] rejection risk level=%s source=code basis=%s", level, level_basis)

    report = {
        "schema_version": SCHEMA_VERSION if action_checklist is not None else 1,
        "generated_at": (generated_at or datetime.now(timezone.utc)).isoformat(),
        "degraded": degraded,
        # 严重段分布按最终等级重算（与 risk_sections 一致）
        "summary": {**report_input["summary"], "severity_dist": dist},
        "rejection_risk": {
            "level": level, "reason": reason,
            "level_source": level_source, "level_basis": level_basis,
        },
        "risk_sections": sections,
        "score_items": _validated_score_items(llm_output or {}, categories),
    }
    if action_checklist is not None:
        report["action_checklist"] = action_checklist
    if score_table is not None:
        report["score_table"] = score_table
    return report


def _wants_score_table(ctx: Any) -> bool:
    """汇总层开关里评分表是否开启；上下文拿不到时按默认（开启）处理."""
    try:
        return bool(getattr(getattr(ctx, "options", None), "score_table_enabled", True))
    except Exception:  # noqa: BLE001
        return True


def _assemble_fallback_report(
    todos: list[Any],
    findings: list[Any],
    llm_output: Optional[dict],
    *,
    degraded: bool,
    score_table_enabled: bool = True,
    page_limit: Optional[int] = None,
) -> dict:
    """汇总层整体失败时的报告：P0 清单 + 与之自洽的风险条目 + 大类级评分表.

    这条路径自己绝不能再失败：清单和评分表各自兜底，最坏也要交出一份 schema 2 报告。
    """
    checklist: Optional[dict] = None
    try:
        checklist = build_check_item_rows(findings, todos, page_limit=page_limit)
    except Exception as e:  # noqa: BLE001 — 连 P0 清单都建不出来：只交旧键
        logger.exception(f"[OverallReport] fallback checklist failed: {e}")

    # 风险条目按 P0 清单重新组装：item_keys / action_count 指向的正是清单里的行
    report_input = build_report_input(
        todos, findings, action_items=checklist["items"] if checklist is not None else None,
    )
    report = assemble_report(
        report_input, llm_output, degraded=degraded,
        action_items=checklist["items"] if checklist is not None else None,
    )
    report["schema_version"] = SCHEMA_VERSION
    if checklist is not None:
        report["action_checklist"] = checklist
    if score_table_enabled:
        try:
            from backend.services.review_consolidation.scoring import category_table

            # 逐项对账已不可能完成：退回 3 行大类级（mode=category，前端与 PDF 都认这个值）
            report["score_table"] = category_table(report["score_items"], ledger_status="not_found")
        except Exception as e:  # noqa: BLE001 — 没有评分表不影响报告其余部分
            logger.exception(f"[OverallReport] fallback score table failed: {e}")
    return report


# ---------------------------------------------------------------------------
# 编排入口
# ---------------------------------------------------------------------------

async def find_reusable_ledger(
    session_factory,
    project_id: str,
    exclude_task_id: str,
    tender_doc_ids: list[str],
) -> Optional[dict]:
    """同项目最近的已完成任务里，评分台账记录的招标文件 id 集合与本次相同的，直接复用.

    台账只取决于招标文件；同项目重审时省掉一次提取调用。任何失败返回 None。
    """
    if not tender_doc_ids:
        return None
    from backend.models import ReviewTask

    try:
        async with session_factory() as db:
            rows = (await db.execute(
                select(ReviewTask.id, ReviewTask.overall_report)
                .where(
                    ReviewTask.project_id == project_id,
                    ReviewTask.id != exclude_task_id,
                    ReviewTask.task_type == "review",
                    ReviewTask.status == "completed",
                    ReviewTask.overall_report.isnot(None),
                )
                .order_by(ReviewTask.created_at.desc())
                .limit(_LEDGER_REUSE_LOOKBACK)
            )).all()
        wanted = set(tender_doc_ids)
        for _task_id, report in rows:
            ledger = (((report or {}).get("score_table") or {}).get("ledger")) or {}
            if ledger.get("items") and set(ledger.get("tender_doc_ids") or []) == wanted:
                return ledger
    except Exception as e:  # noqa: BLE001 — 复用只是省一次调用，失败就走正常提取
        logger.warning(f"[OverallReport] ledger reuse lookup failed: {e}")
    return None


async def generate_overall_report(
    task_id: str,
    session_factory,
    *,
    llm_client=None,
    event_callback: Optional[Callable] = None,
    meter_usage: bool = True,
) -> Optional[dict]:
    """为审查任务生成总体报告（不落库，由调用方持久化）.

    报告含汇总层产出的整体修改清单与预估评分表（schema_version 2）。

    Args:
        task_id: ReviewTask.id（= session_id）.
        session_factory: async session factory.
        llm_client: 可注入的 LLM 客户端（测试用）；缺省按 settings 创建.
        event_callback: 可选 SSE 回调 (event_type, data).
        meter_usage: 是否计量 LLM 用量（补生成场景任务用量已 finalize，关掉）.

    Returns:
        报告 dict；任务不存在或组装异常返回 None（尽力而为，不抛异常）.
    """
    from backend.models import Document, Project, ReviewResult, ReviewTask, TodoItem, User
    from backend.services.review_consolidation.pipeline import (
        ConsolidationContext,
        collect_tool_calls,
        finish,
        hint_entries,
        log_line,
        options_from_settings,
        p0_rows,
        run_stage1,
        run_stage2,
        table_pass,
    )

    def _emit(event_type: str, data: dict):
        if event_callback:
            try:
                event_callback(event_type, data)
            except Exception as e:
                logger.warning(f"[OverallReport] event callback failed: {e}")

    try:
        async with session_factory() as db:
            task = (
                await db.execute(select(ReviewTask).where(ReviewTask.id == task_id))
            ).scalar_one_or_none()
            if not task:
                logger.warning("[OverallReport] task not found: %s", task_id)
                return None
            project = (
                await db.execute(select(Project).where(Project.id == task.project_id))
            ).scalar_one_or_none()
            todos = (
                await db.execute(
                    select(TodoItem)
                    .where(TodoItem.session_id == task_id)
                    .order_by(TodoItem.created_at.asc())
                )
            ).scalars().all()
            findings = (
                await db.execute(
                    select(ReviewResult)
                    .where(ReviewResult.task_id == task_id)
                    .order_by(ReviewResult.created_at.asc())
                )
            ).scalars().all()
            documents = (await db.execute(
                select(Document.id, Document.original_filename, Document.parsed_markdown_path)
                .where(
                    Document.project_id == task.project_id,
                    Document.doc_type == "tender",
                    Document.status == "parsed",
                )
                .order_by(Document.created_at.asc())
            )).all()
            tender_docs = [(d.id, d.original_filename, d.parsed_markdown_path) for d in documents]
            # 投标文档的页数：汇总层据此把超过文档页数的页码置空（doc 33 的 3.5）。
            # 放在既有查询之后；拿不到（老任务 / 查询出错）就不做越界判断。
            bid_page_counts: list = []
            try:
                bid_page_counts = (await db.execute(
                    select(Document.page_count).where(
                        Document.project_id == task.project_id,
                        Document.doc_type == "bid",
                        Document.status == "parsed",
                    )
                )).scalars().all()
            except Exception as e:  # noqa: BLE001 — 只是少一道页码校验
                logger.warning(f"[OverallReport] bid page_count lookup failed: {e}")
            # 投标文档里预识别的图片行（document_image_annotations：状态、标签、OCR 文本）。
            # ① 预识别成功且拿到了内容的图片名（状态 ok 且有标签或 OCR 文本）：图片取证门禁把这些图也算
            #   "看过"——预识别的标签和文本已注入 get_section_images 的输出，子代理不调识图工具也看得到
            #   （38 号复盘：被门禁标出的行，涉及的图预识别表里全有记录）。
            # ② 全部行的 OCR 文本长度：扫描件可读性门禁据此判断这份扫描件读不读得出来（2026-12-29）。
            # 拿不到（老任务 / 查询出错 / 预识别没跑）就是空集合，门禁只认子代理调过的识图工具。
            annotated_images: set = set()
            annotation_rows: list = []
            try:
                from backend.models import DocumentImageAnnotation
                from backend.services.image_annotation import STATUS_OK

                annotation_rows = (await db.execute(
                    select(
                        DocumentImageAnnotation.document_id, DocumentImageAnnotation.image_name,
                        DocumentImageAnnotation.status, DocumentImageAnnotation.label,
                        DocumentImageAnnotation.ocr_text,
                    ).where(
                        DocumentImageAnnotation.document_id.in_(
                            select(Document.id).where(
                                Document.project_id == task.project_id, Document.doc_type == "bid",
                            )
                        )
                    )
                )).all()
                annotated_images = {
                    name for _doc, name, status, label, ocr in annotation_rows
                    if name and status == STATUS_OK and (label or ocr)
                }
            except Exception as e:  # noqa: BLE001 — 只是少一道取证认定
                logger.warning(f"[OverallReport] image annotation lookup failed: {e}")
                annotated_images = set()
                annotation_rows = []
            # 投标文档的扫描判定（coverage_summary.is_scanned / pages_total）：与上面的 OCR 文本长度一起，
            # 汇总层据此判断「扫描件读不出来」；拿不到就不判
            bid_coverage: dict = {}
            try:
                coverage_rows = (await db.execute(
                    select(Document.id, Document.coverage_summary).where(
                        Document.project_id == task.project_id,
                        Document.doc_type == "bid",
                        Document.status == "parsed",
                    )
                )).all()
                bid_coverage = {str(doc_id): coverage for doc_id, coverage in coverage_rows}
            except Exception as e:  # noqa: BLE001 — 只是少一道可读性判断
                logger.warning(f"[OverallReport] bid coverage lookup failed: {e}")
            bid_scan_facts = None
            try:
                from backend.services.review_consolidation.scan_gate import scan_facts_from_annotations

                bid_scan_facts = scan_facts_from_annotations(annotation_rows, bid_coverage)
            except Exception as e:  # noqa: BLE001 — 只是少一道门禁
                logger.warning(f"[OverallReport] scan facts failed: {e}")
            owner_id = str(project.user_id) if project else ""
            user = None
            if owner_id:
                user = (
                    await db.execute(select(User).where(User.id == owner_id))
                ).scalar_one_or_none()
            project_id = str(task.project_id) if task.project_id is not None else ""
            # 子代理的工具调用记录：汇总层的图片取证门禁用（doc 33 的 3.2）。放在既有查询之后；
            # 拿不到（老任务 / 查询出错）门禁不生效，不影响报告。
            agent_steps: list = []
            try:
                from backend.models import AgentStep

                agent_steps = (await db.execute(
                    select(AgentStep)
                    .where(AgentStep.task_id == task_id, AgentStep.todo_id.isnot(None))
                    .order_by(AgentStep.created_at.asc(), AgentStep.step_number.asc())
                )).scalars().all()
            except Exception as e:  # noqa: BLE001 — 只是少一道取证校验
                logger.warning(f"[OverallReport] agent steps lookup failed: {e}")

        _emit("report_llm_started", {"message": "正在汇总生成总体报告"})

        # 汇总层上下文：开关读不到（配置异常）时为 None，清单退回 P0 粒度
        ctx: Optional[ConsolidationContext] = None
        try:
            async def _reuse_lookup(tender_doc_ids: list[str]) -> Optional[dict]:
                return await find_reusable_ledger(session_factory, project_id, task_id, tender_doc_ids)

            ctx = ConsolidationContext(
                task_id=task_id,
                todos=todos,
                findings=findings,
                options=options_from_settings(),
                tender_docs=tender_docs,
                page_limit=page_limit_from_counts(bid_page_counts),
                tool_calls_by_rule=collect_tool_calls(agent_steps, todos),
                annotated_images=annotated_images,
                bid_scan_facts=bid_scan_facts,
                llm_client=llm_client,
                meter_usage=meter_usage,
                reuse_lookup=_reuse_lookup,
            )
        except Exception as e:
            logger.exception(f"[OverallReport] consolidation init failed: {e}")

        usage_token = None
        if meter_usage:
            try:
                from backend.services.usage_context import (
                    UsageContext,
                    set_usage_context,
                )
                usage_token = set_usage_context(UsageContext(
                    external_user_id=getattr(user, "external_user_id", None),
                    local_user_id=owner_id or None,
                    user_name=(getattr(user, "username", None) or owner_id or "unknown"),
                    enterprise_name=getattr(user, "enterprise_name", None),
                    interior_user=bool(getattr(user, "interior_user", False) or False),
                    project_id=project_id,
                    task_id=task_id,
                    todo_id=None,
                ))
            except Exception as e:
                logger.warning(f"[OverallReport] set_usage_context failed: {e}")

        try:
            # 第 1 步：A 原子化 ∥ C1 评分台账（共用阶段预算）
            if ctx is not None:
                _emit("progress", {"message": "正在整理修改清单与评分办法…"})
                try:
                    await run_stage1(ctx)
                except Exception as e:
                    logger.exception(f"[OverallReport] consolidation stage 1 failed: {e}")
                    ctx.rows = p0_rows(ctx)
                    try:
                        table_pass(ctx)        # 兜底行同样按判定表定级，下面的总体报告才看得到最终等级
                    except Exception as e2:  # noqa: BLE001 — 判定表失败只是不重写等级
                        logger.warning(f"[OverallReport] severity table on fallback rows failed: {e2}")
            action_items = ctx.rows if ctx is not None else None
            report_input = build_report_input(todos, findings, action_items=action_items)
            # 废标风险等级由代码按清单判定；先按手头的清单行预判一次写进提示词
            # （规则直接涉废标的行此时已知，其余大类的行要等下面的 LLM 判定后回填）
            prompt_level = None
            if ctx is not None:
                try:
                    prompt_level = rejection_level_from_items(ctx.rows or [])[0]
                except Exception as e:  # noqa: BLE001 — 预判失败只是让模型沿用原规则写理由
                    logger.warning(f"[OverallReport] pre-level failed: {e}")
                ctx.prompt_level = prompt_level

            # 第 2 步：B 归组 ∥ C2 对账 ∥ 总体报告 LLM（汇总层的两次调用与报告调用并行，
            # 不拖长报告等待）
            _emit("progress", {"message": "正在核对评分并生成总体报告…"})
            stage2 = asyncio.ensure_future(
                run_stage2(ctx) if ctx is not None else asyncio.sleep(0)
            )
            results = await asyncio.gather(
                refine_with_llm(
                    report_input, llm_client=llm_client, meter_usage=meter_usage,
                    rejection_level=prompt_level,
                ),
                stage2,
                return_exceptions=True,
            )
            llm_output, stage2_result = results
            if isinstance(llm_output, BaseException):
                logger.error("[OverallReport] refine crashed", exc_info=llm_output)
                llm_output = None
            if isinstance(stage2_result, BaseException):
                logger.error("[OverallReport] consolidation stage 2 crashed", exc_info=stage2_result)
                if ctx is not None:
                    ctx.score_failed = True
        finally:
            if usage_token is not None:
                try:
                    from backend.services.usage_context import reset_usage_context
                    reset_usage_context(usage_token)
                except Exception:
                    pass

        degraded = llm_output is None
        try:
            if ctx is None:
                raise RuntimeError("consolidation context unavailable")
            report = assemble_report(
                report_input, llm_output, degraded=degraded, action_items=ctx.rows,
            )
            finish(ctx, report)          # 就地挂上 action_checklist / score_table，schema_version → 2
        except Exception as e:
            # 汇总层整体失败：报告照常生成。清单退回 P0 粒度，风险条目与评分表都按这份
            # P0 清单重新组装——否则风险条目的 item_keys 指向已不存在的原子行，评分表缺失。
            logger.exception(f"[OverallReport] consolidation finish failed: {e}")
            report = _assemble_fallback_report(
                todos, findings, llm_output, degraded=degraded,
                score_table_enabled=_wants_score_table(ctx),
                page_limit=getattr(ctx, "page_limit", None) if ctx is not None else None,
            )
        # 补充提示（其他观察 / 预检提示）：不进风险条目与废标风险评级，单独列在报告里供前端展示
        try:
            report["hints"] = hint_entries(
                (report.get("action_checklist") or {}).get("items")
                or (ctx.rows if ctx is not None else [])
            )
        except Exception as e:  # noqa: BLE001 — 只是少一块提示
            logger.warning(f"[OverallReport] hint entries failed: {e}")
        # 检查范围（没勾选的规则）+ 要求覆盖对照表（评审因素逐条对到检查记录）：只做索引，失败只是少这两块
        try:
            from backend.config import get_settings
            from backend.services.review_coverage import build_scope_and_coverage

            report["scope"], report["requirement_coverage"] = build_scope_and_coverage(
                todos=todos,
                rows=(report.get("action_checklist") or {}).get("items")
                or (ctx.rows if ctx is not None else []),
                tender_docs=tender_docs,
                rule_library_path=get_settings().rule_library_path,
            )
        except Exception as e:  # noqa: BLE001 — 只是少一张对照表
            logger.warning(f"[OverallReport] scope / coverage table failed: {e}")
        logger.info(
            "[OverallReport] generated for task=%s: level=%s, risks=%d, degraded=%s",
            task_id,
            report["rejection_risk"]["level"],
            report["summary"]["risk_item_count"],
            degraded,
        )
        if ctx is not None:
            logger.info("[Consolidation] %s", log_line(ctx, report.get("action_checklist") or {}))
        return report
    except Exception as e:
        logger.exception(f"[OverallReport] generation failed for task {task_id}: {e}")
        return None
