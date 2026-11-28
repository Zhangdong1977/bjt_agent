"""B 归组：重复报出的事项归为一组（只标记不删除）.

先做一次确定性预归组（不同大类的两行，材料、页码、标题归一化后完全相同），
再一次 LLM 调用处理其余。两类重复可以归组：
- 跨大类重复：同一问题被多个检查大类各报一次；
- 汇总行复述：规则文档末尾的"汇总输出"检查项把前面检查项的问题再写一遍
  （真实报告里很常见，如"不符合项 4-1（对应 3-1）"），汇总行与它复述的那条明细行归组。
任何失败都不归组，行照常保留。校验与应用是纯函数，异步编排见 group_items。
"""

from __future__ import annotations

import logging
from typing import Any

from backend.services.review_consolidation.common import (
    SEVERITY_RANK,
    normalize_for_match,
    sort_key,
)
from backend.services.review_consolidation.llm import ConsolidationLlm

logger = logging.getLogger(__name__)

# 归组输入超过这个行数就分批
MAX_GROUP_ROWS = 150
# 每组行数范围
GROUP_MIN, GROUP_MAX = 2, 6
# 输入表里标题 / 材料的截断长度
GROUP_TITLE_MAX = 50
GROUP_DOC_MAX = 40

GROUP_SYSTEM_PROMPT = (
    "你是投标文件审查结果的整理员。给你一份修改清单（每行一条问题），"
    "你要找出被重复报出的同一个问题。"
    "只依据给出的清单内容判断。"
    "只输出一个合法 JSON 对象，不要输出任何其他文字或代码块标记。"
)

GROUP_USER_PROMPT = """归组规则：
只把“改了其中一条，另一条同时解决”的行归为一组，即同一份材料、同一处、同一个问题被重复报出。
同类问题出现在不同材料或不同位置的不归组。
同一大类里的行一般不归组。例外：来源为“汇总”的行，是“汇总输出”类检查项对前面检查项结论的复述，它可以和它所复述的那一条明细行归为一组（一组里只能有一条明细行）。

行键 | 大类 | 标题 | 材料 | 页码 | 来源
__ROWS__

没有可归组的行时输出 {"groups":[]}。输出格式（groups 是二维数组，每个内层数组是一组的行键）：
{"groups":[["A001-01-01","A009-02-02"]]}
"""


def _row_line(row: dict) -> str:
    loc = row.get("location") or {}
    pages = ",".join(str(p) for p in (loc.get("pages") or []))
    return " | ".join([
        row["key"],
        str(row.get("rule_code") or ""),
        str(row.get("title") or "")[:GROUP_TITLE_MAX],
        str(loc.get("doc") or "")[:GROUP_DOC_MAX],
        pages,
        "汇总" if row.get("_summary") else "明细",
    ])


def build_group_prompt(rows: list[dict]) -> str:
    table = "\n".join(_row_line(r) for r in rows)
    return GROUP_USER_PROMPT.replace("__ROWS__", table)


def pre_group(rows: list[dict]) -> list[list[str]]:
    """确定性预归组：不同大类的行，材料、页码、标题归一化后完全相同即一组.

    每个大类只取最先出现的那一行——归组只处理跨大类的重复。
    """
    buckets: dict[tuple, list[dict]] = {}
    for row in rows:
        title = normalize_for_match(row.get("title"))
        if not title:
            continue
        loc = row.get("location") or {}
        key = (normalize_for_match(loc.get("doc")), tuple(loc.get("pages") or []), title)
        buckets.setdefault(key, []).append(row)
    groups: list[list[str]] = []
    for bucket in buckets.values():
        first_by_rule: dict[str, str] = {}
        for row in bucket:
            first_by_rule.setdefault(str(row.get("rule_code") or ""), row["key"])
        if len(first_by_rule) >= GROUP_MIN:
            groups.append(list(first_by_rule.values()))
    return groups


def validate_groups(
    raw_groups: Any,
    key_index: dict[str, dict],
    taken: set[str],
) -> list[list[str]]:
    """行键必须存在；一个行键最多出现在一个组里；每组 2–6 行，且满足其一：.

    - 至少跨两个大类（跨大类重复报出）；
    - 同一大类内恰好一条明细行 + 若干"汇总输出"行的复述（汇总行只复述、不独立成条）。

    不满足的组整组丢弃。``taken`` 就地更新，返回通过校验的组。
    """
    out: list[list[str]] = []
    if not isinstance(raw_groups, list):
        return out
    for group in raw_groups:
        if not isinstance(group, list):
            continue
        keys: list[str] = []
        for k in group:
            key = k if isinstance(k, str) else str(k)
            if key in key_index and key not in keys and key not in taken:
                keys.append(key)
        if not (GROUP_MIN <= len(keys) <= GROUP_MAX):
            continue
        rules = {key_index[k]["rule_code"] for k in keys}
        summary_rows = sum(1 for k in keys if key_index[k].get("_summary"))
        restatement = len(rules) == 1 and summary_rows >= 1 and len(keys) - summary_rows == 1
        if len(rules) >= 2 or restatement:
            out.append(keys)
            taken.update(keys)
    return out


def apply_groups(rows: list[dict], groups: list[list[str]]) -> int:
    """就地写 group_id / group_primary / group_size；返回组数（任何一行都不删除）.

    组内主行 = 明细行优先（汇总行是复述），再取等级最高者，同级取规则编码靠前者；
    组号按主行的展示顺序编排。
    """
    key_index = {r["key"]: r for r in rows}

    def _primary(keys: list[str]) -> dict:
        return min(
            (key_index[k] for k in keys),
            key=lambda r: (
                bool(r.get("_summary")), -SEVERITY_RANK.get(r["severity"], 0), r["rule_code"], r["key"],
            ),
        )

    ordered = sorted(groups, key=lambda keys: sort_key(_primary(keys)))
    for idx, keys in enumerate(ordered, start=1):
        primary = _primary(keys)
        for k in keys:
            row = key_index[k]
            row["group_id"] = f"G{idx}"
            row["group_size"] = len(keys)
            row["group_primary"] = row is primary
    return len(ordered)


def _batches(rows: list[dict], size: int) -> list[list[dict]]:
    return [rows[i:i + size] for i in range(0, len(rows), size)]


async def group_items(rows: list[dict], *, llm: ConsolidationLlm) -> int:
    """对已分配行键的清单行做归组（就地修改）：跨大类重复 + 汇总行复述；任何失败都不归组."""
    if len(rows) < GROUP_MIN:
        return 0
    key_index = {r["key"]: r for r in rows}
    taken: set[str] = set()
    groups = validate_groups(pre_group(rows), key_index, taken)
    remaining = [r for r in rows if r["key"] not in taken]
    for batch in _batches(remaining, MAX_GROUP_ROWS):
        try:
            parsed = await llm.call_json(GROUP_SYSTEM_PROMPT, build_group_prompt(batch))
        except Exception:  # noqa: BLE001 — 归组失败只是不归组
            logger.exception("[Consolidation] grouping call crashed")
            parsed = None
        if parsed:
            groups.extend(validate_groups(parsed.get("groups"), key_index, taken))
    return apply_groups(rows, groups)
