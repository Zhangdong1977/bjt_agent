"""废标风险等级由代码按清单判定（doc 33 的 3.4）单测.

纯函数，不依赖数据库与 LLM：rejection_level_from_items / compute_rejection_risk /
build_user_prompt 的规则替换 / 兜底报告自洽。随机性质测试覆盖三种等级与边界。
"""

from __future__ import annotations

import json
import random

import pytest

from backend.agent.report_agent import (
    REPORT_USER_PROMPT,
    _LEVEL_HINTS,
    assemble_report,
    build_report_input,
    build_user_prompt,
    compute_rejection_risk,
    compute_rejection_risk_with_source,
    rejection_level_from_items,
)


def _row(key, *, severity="major", rejection=False, pending=False, origin="atomic", primary=True):
    return {
        "key": key, "severity": severity, "rejection_related": rejection,
        "needs_confirmation": pending, "origin": origin, "group_primary": primary,
        "title": f"问题{key}",
    }


def _reference_level(rows):
    """独立写出的规则原文，用来对照实现（性质测试的判据）."""
    primary = [r for r in rows if r["group_primary"]]
    rej = [r for r in primary if r["rejection_related"]]
    if not rej:
        return "低"
    if any(r["severity"] == "critical" and not r["needs_confirmation"] for r in rej):
        return "高"
    return "中"


# ---------------------------------------------------------------------------
# 规则本身
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "rows, expected",
    [
        ([_row("a")], "低"),                                             # 没有涉废标行
        ([_row("a", severity="critical")], "低"),                        # critical 但非涉废标 → 不高
        ([_row("a", severity="critical", rejection=True)], "高"),        # 涉废标 + 严重 + 已坐实
        ([_row("a", severity="critical", rejection=True, pending=True)], "中"),   # 涉废标但待确认
        ([_row("a", rejection=True)], "中"),                             # 涉废标 + 重要：未坐实成废标
        ([_row("a", rejection=True, pending=True)], "中"),
        # 一条坐实即可判高，别的行待确认不影响
        ([_row("a", severity="critical", rejection=True, pending=True),
          _row("b", severity="critical", rejection=True)], "高"),
        # 同组次要行不计：主行待确认、次要行坐实 → 中
        ([_row("a", severity="critical", rejection=True, pending=True),
          _row("b", severity="critical", rejection=True, primary=False)], "中"),
    ],
)
def test_level_rules(rows, expected):
    assert rejection_level_from_items(rows) == (
        expected, rejection_level_from_items(rows)[1], "atomic",
    )
    assert rejection_level_from_items(rows)[0] == expected


def test_empty_checklist_is_low_and_unmarked_rows_fall_back():
    # 给了空清单 = 没有任何不合规项 → 低，且算按清单判（不是退回旧规则）
    assert rejection_level_from_items([]) == ("低", "修改清单中没有直接触及否决/废标条款的问题", "check_item")
    # 不给清单行 / 清单行没带标记：不能按清单判，返回 None（由调用方退回旧规则）
    assert rejection_level_from_items(None) is None
    assert rejection_level_from_items([{"key": "a", "severity": "critical"}]) is None
    assert rejection_level_from_items([{"key": "a", "rejection_related": True}]) is None
    assert rejection_level_from_items([{"key": "a", "rejection_related": "yes", "needs_confirmation": False}]) is None
    # 主行缺标记时退回旧规则，哪怕同组次要行带了标记
    assert rejection_level_from_items([
        {"key": "a", "rejection_related": True, "needs_confirmation": False, "group_primary": False},
        {"key": "b"},
    ]) is None
    # 清单里有东西但没有一行是可用的主行（归组异常 / 数据损坏）：不能当成"没有问题"
    assert rejection_level_from_items([None, "x"]) is None
    assert rejection_level_from_items([_row("a", primary=False)]) is None


def test_level_basis_reports_check_item_granularity():
    # 全是检查项一行：待确认是对整个检查项做的关键词判定，等级可能偏保守
    rows = [_row("a", severity="critical", rejection=True, pending=True, origin="check_item")]
    assert rejection_level_from_items(rows)[2] == "check_item"
    # 规则切分 / 模型拆分的行都算行级
    assert rejection_level_from_items([_row("a", origin="rule_split")])[2] == "atomic"
    assert rejection_level_from_items([_row("a", origin="check_item"), _row("b", origin="rule_split")])[2] == "atomic"


def test_fallback_reason_names_the_confirmed_items():
    rows = [_row("a", severity="critical", rejection=True), _row("b", severity="critical", rejection=True)]
    level, reason, _ = rejection_level_from_items(rows)
    assert level == "高" and "2 项已坐实" in reason and "问题a" in reason and "问题b" in reason
    many = [_row(f"r{i}", severity="critical", rejection=True) for i in range(7)]
    assert "等共 7 条" in rejection_level_from_items(many)[1]


# ---------------------------------------------------------------------------
# 随机性质测试
# ---------------------------------------------------------------------------

def _random_rows(rng):
    """随机清单行；保证至少一行主行（真实清单里每组恰有一个主行，不会全是次要行）."""
    rows = []
    group_id = None
    for i in range(rng.randint(1, 8)):
        if rng.random() < 0.2:
            group_id = f"G{i}"
        primary = group_id is None or rng.random() < 0.6
        rows.append(_row(
            f"r{i}",
            severity=rng.choice(["critical", "major", "minor"]),
            rejection=rng.random() < 0.5,
            pending=rng.random() < 0.5,
            origin=rng.choice(["atomic", "rule_split", "check_item"]),
            primary=primary,
        ))
    rows[0]["group_primary"] = True
    return rows


def test_random_rows_match_reference_rules():
    rng = random.Random(20261128)
    seen = set()
    for _ in range(3000):
        rows = _random_rows(rng)
        level = rejection_level_from_items(rows)[0]
        assert level == _reference_level(rows), rows
        seen.add(level)
    assert seen == {"高", "中", "低"}                      # 三种等级都被覆盖到


def test_random_level_only_depends_on_primary_rejection_rows():
    """非涉废标主行与全部次要行怎么改，都不该改变等级."""
    rng = random.Random(7)
    for _ in range(1000):
        rows = _random_rows(rng)
        before = rejection_level_from_items(rows)[0]
        noisy = []
        for r in rows:
            r = dict(r)
            if not r["rejection_related"] or not r["group_primary"]:
                r["severity"] = rng.choice(["critical", "major", "minor"])
                r["needs_confirmation"] = rng.random() < 0.5
            noisy.append(r)
        assert rejection_level_from_items(noisy)[0] == before, rows


def test_random_level_is_monotone_in_confirmation():
    """把一条待确认的涉废标严重行改成已确认，等级只会不变或升高（中 → 高），绝不下降."""
    rng = random.Random(11)
    for _ in range(1000):
        rows = _random_rows(rng)
        before = rejection_level_from_items(rows)[0]
        changed = []
        for r in rows:
            r = dict(r)
            if r["rejection_related"] and r["severity"] == "critical":
                r["needs_confirmation"] = False
            changed.append(r)
        after = rejection_level_from_items(changed)[0]
        rank = {"低": 0, "中": 1, "高": 2}
        assert rank[after] >= rank[before], rows
        if any(r["rejection_related"] and r["severity"] == "critical" and r["group_primary"] for r in rows):
            assert after == "高"


# ---------------------------------------------------------------------------
# compute_rejection_risk：两种模式
# ---------------------------------------------------------------------------

def _sections(critical=(), major=(), minor=()):
    return {"critical": list(critical), "major": list(major), "minor": list(minor)}


def test_with_checklist_rows_level_comes_from_rows_not_sections():
    # 风险条目说"有涉废标严重项"（旧规则=高），但清单行显示它待确认 → 按清单判中
    sections = _sections(critical=[{"count": 1, "rejection_related": True}])
    rows = [_row("a", severity="critical", rejection=True, pending=True)]
    level, reason, source, basis = compute_rejection_risk_with_source(sections, None, rows)
    assert (level, source, basis) == ("中", "code", "atomic")
    assert "待人工确认" in reason
    # 反过来：风险条目没有涉废标严重项（旧规则=中），清单行坐实 → 高
    sections = _sections(critical=[{"count": 1, "rejection_related": False}])
    level, reason, source, _ = compute_rejection_risk_with_source(sections, None, [_row("a", severity="critical", rejection=True)])
    assert (level, source) == ("高", "code")
    # 两参数的旧签名仍可用，返回二元组
    assert compute_rejection_risk(sections, None)[0] == "中"
    assert compute_rejection_risk(sections, None, [_row("a", severity="critical", rejection=True)])[0] == "高"


def test_llm_reason_is_kept_but_never_decides_the_level():
    rows = [_row("a", severity="critical", rejection=True)]
    # 模型理由里自说"低"，等级仍是代码判的高
    level, reason, source, _ = compute_rejection_risk_with_source(
        _sections(), {"rejection_reason": "整体风险较低，无废标风险"}, rows,
    )
    assert (level, source) == ("高", "code") and reason == "整体风险较低，无废标风险"
    # 模型没给理由 / 理由不是字符串 → 用代码的说明
    assert "已坐实" in compute_rejection_risk_with_source(_sections(), None, rows)[1]
    assert "已坐实" in compute_rejection_risk_with_source(_sections(), {"rejection_reason": "  "}, rows)[1]
    assert "已坐实" in compute_rejection_risk_with_source(_sections(), {"rejection_reason": 42}, rows)[1]


def test_without_checklist_rows_keeps_legacy_rule():
    """清单行不可得（或没带标记）：保持原有计算，不回退成全低."""
    hi = _sections(critical=[{"count": 2, "rejection_related": True}])
    mid = _sections(critical=[{"count": 1, "rejection_related": False}], major=[{"count": 2}])
    low = _sections(minor=[{"count": 3}])
    assert compute_rejection_risk_with_source(hi, None, None)[:2] == ("高", "存在 2 项严重风险直接涉及否决/废标条款")
    assert compute_rejection_risk_with_source(mid, None, None)[0] == "中"
    assert compute_rejection_risk_with_source(low, None, None)[0] == "低"
    assert compute_rejection_risk_with_source(_sections(), None, None)[:2] == ("低", "未发现风险项")
    for sections in (hi, mid, low, _sections()):
        assert compute_rejection_risk_with_source(sections, None, None)[2:] == ("rule", "risk_sections")
    # 清单行存在但缺标记：同样退回旧规则，而不是当成"没有涉废标行"判低
    unmarked = [{"key": "a", "severity": "critical"}]
    assert compute_rejection_risk_with_source(hi, None, unmarked)[0] == "高"
    assert compute_rejection_risk_with_source(hi, None, unmarked)[2] == "rule"


# ---------------------------------------------------------------------------
# 提示词：等级已定，只写依据
# ---------------------------------------------------------------------------

def _sample_input():
    todos = [{"rule_doc_name": "A009 明确否决条款检查.md", "status": "completed", "check_items": [{"index": 1, "name": "x"}]}]
    findings = [{
        "rule_doc_name": "A009 明确否决条款检查.md", "check_item_name": "否决条款响应",
        "requirement_key": "req_1", "requirement_content": "须响应", "is_compliant": False,
        "severity": "critical", "explanation": "承诺函仅响应3/5项", "location_page": None,
        "location_line": None, "suggestion": None,
    }]
    return build_report_input(todos, findings)


def test_prompt_without_level_is_byte_identical_to_legacy():
    report_input = _sample_input()
    expected = REPORT_USER_PROMPT.replace(
        "__INPUT_JSON__",
        json.dumps({k: v for k, v in report_input.items() if k != "item_keys"}, ensure_ascii=False),
    )
    assert build_user_prompt(report_input) == expected
    assert build_user_prompt(report_input, rejection_level=None) == expected
    assert build_user_prompt(report_input, rejection_level="xxx") == expected   # 未知等级不动提示词


@pytest.mark.parametrize("level", ["高", "中", "低"])
def test_prompt_rule_3_is_replaced_with_fixed_level(level):
    prompt = build_user_prompt(_sample_input(), rejection_level=level)
    assert "3. rejection_reason：针对全部严重风险与废标判定的总体结论" not in prompt   # 旧规则 3 已换掉
    assert f"废标风险等级已由系统按修改清单判定为「{level}」" in prompt
    assert "不需要你评定级" in prompt and _LEVEL_HINTS[level] in prompt
    assert "__LEVEL__" not in prompt and "__LEVEL_HINT__" not in prompt
    # 其余三条规则原样保留，且顺序不变
    assert "1. category_summaries：仅对存在风险项" in prompt
    assert "2. rejection_judgments：仅对 severity=critical" in prompt
    assert "4. score_items：仅针对 is_scoring=true" in prompt
    assert prompt.index("2. rejection_judgments") < prompt.index("3. rejection_reason") < prompt.index("4. score_items")
    # 只动规则 3：去掉规则 3 那一行后，其余部分与不传等级时逐字相同
    legacy = build_user_prompt(_sample_input())
    assert _without_rule3(prompt) == _without_rule3(legacy)


def _without_rule3(prompt):
    start = prompt.find("3. rejection_reason：")
    end = prompt.find("4. score_items：")
    return prompt[:start] + prompt[end:]


def test_rule_3_markers_exist_in_prompt_template():
    """切片替换依赖的行首标记必须一直在模板里，否则替换会静默失效."""
    assert REPORT_USER_PROMPT.count("3. rejection_reason：") == 1
    assert REPORT_USER_PROMPT.count("4. score_items：") == 1
    assert REPORT_USER_PROMPT.index("3. rejection_reason：") < REPORT_USER_PROMPT.index("4. score_items：")


# ---------------------------------------------------------------------------
# assemble_report：rejection_risk 带上来源字段，旧键不变
# ---------------------------------------------------------------------------

def test_assemble_report_carries_level_source_without_breaking_old_keys():
    report_input = _sample_input()
    legacy = assemble_report(report_input, None)
    assert legacy["schema_version"] == 1
    assert set(legacy["rejection_risk"]) == {"level", "reason", "level_source", "level_basis"}
    assert legacy["rejection_risk"]["level_source"] == "rule"
    assert legacy["rejection_risk"]["level"] == "高"                     # A009 规则直接涉废标 → 旧规则也是高

    rows = [_row("A009-01-01", severity="critical", rejection=True, pending=True)]
    v2 = assemble_report(report_input, None, action_items=rows)
    assert v2["rejection_risk"]["level"] == "中"                          # 按清单：待确认 → 中
    assert v2["rejection_risk"]["level_source"] == "code"
    assert v2["rejection_risk"]["level_basis"] == "atomic"
    # 顶层键不增不减（前端 / PDF / 任务日志只认 level 与 reason）
    assert set(v2) == set(legacy)
    assert v2["summary"] == legacy["summary"]
