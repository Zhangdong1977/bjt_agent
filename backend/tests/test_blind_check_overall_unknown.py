"""暗标熔断后「未查却出不通过」（2026-11-28 批次一 1.2）。

背景（32 号复盘 §4.2）：``text_style`` 第 2 块熔断后 4 个核心维度 ``coverage=none``，
页边距、页眉页脚各有 1 条违规，``_summarize`` 仍判 ``fail``——已查到的违规盖过了
「核心维度整体没查」。现在：任一核心维度 ``none`` → ``overall=unknown`` +
``summary.blocked_by``，违规计数与 findings 维持真实值。

纯单测：不连数据库 / Redis，不请求 conftest 的任何 fixture。
"""

from __future__ import annotations

import copy
import logging

import pytest

from backend.agent import blind_check_agent as agent_module
from backend.agent.blind_check_agent import _blocked_core_dimensions, _build_coverage_report, _summarize
from backend.agent.tools.vsto_remote import VstoRemoteTool


def _finding(verdict: str, severity: str = "critical", title: str = "页边距与要求不符") -> dict:
    return {"verdict": verdict, "severity": severity, "title": title}


def _failed(tool: str, error: str = "VSTO 工具长时间没有新的进展，已停止等待（文档过大或插件无响应）") -> dict:
    return {"tool": tool, "success": False, "content": "", "error": error, "data": {}}


def _passed(tool: str, violations: int = 0, coverage: str = "complete") -> dict:
    return {
        "tool": tool,
        "success": True,
        "content": "{}",
        "data": {"coverage": coverage, "checked_count": 10, "violation_count": violations},
    }


def _none(tool: str) -> dict:
    item = _build_coverage_report([_failed(tool)])[tool]
    assert item["coverage"] == "none", "前置：工具整体失败必须映射为 coverage=none"
    return item


def _complete(tool: str) -> dict:
    return _build_coverage_report([_passed(tool)])[tool]


def _partial(tool: str) -> dict:
    return _build_coverage_report([_passed(tool, coverage="partial")])[tool]


# ---------------------------------------------------------------------------
# 判定表（33 号方案 1.2 的验收标准）
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_violation_plus_one_core_dimension_none_is_unknown_and_lists_blocked_by():
    """复盘现场：页边距有 1 条违规，字体维度熔断后整体没查。"""
    coverage = {"word_check_page_setup": _complete("word_check_page_setup"), "word_check_text_style": _none("word_check_text_style")}
    summary = _summarize([_finding("violation")], coverage=coverage)
    assert summary["overall"] == "unknown"
    # 计数维持真实值：违规是真的，不能为了让结论变成 unknown 而抹掉
    assert summary["critical"] == 1
    assert summary["blocked_by"] == [{"tool": "word_check_text_style", "label": "字体与字号"}]
    assert summary["coverage_complete"] is False


@pytest.mark.unit
def test_multiple_blocked_dimensions_are_all_listed_in_tool_order():
    """复盘里熔断后是 4 个维度没查，blocked_by 必须一个不漏。"""
    coverage = {
        "word_scan_identity_clues": _complete("word_scan_identity_clues"),
        "word_check_text_style": _none("word_check_text_style"),
        "word_check_paragraph_format": _none("word_check_paragraph_format"),
        "word_check_page_setup": _complete("word_check_page_setup"),
        "word_check_objects": _none("word_check_objects"),
        "word_check_headers_footers": _none("word_check_headers_footers"),
    }
    summary = _summarize([_finding("violation")], coverage=coverage)
    assert summary["overall"] == "unknown"
    assert [item["tool"] for item in summary["blocked_by"]] == [
        "word_check_text_style",
        "word_check_paragraph_format",
        "word_check_objects",
        "word_check_headers_footers",
    ]
    assert all(item["label"] for item in summary["blocked_by"])


@pytest.mark.unit
def test_violation_with_only_non_core_partial_stays_fail():
    """只有非核心维度（scope）不完整、核心维度都查了 → 维持 fail。"""
    coverage = {
        "word_check_page_setup": _complete("word_check_page_setup"),
        "scope": {"status": "unknown", "coverage": "partial", "checked_count": 0, "violation_count": 0},
    }
    summary = _summarize([_finding("violation")], coverage=coverage)
    assert summary["overall"] == "fail"
    assert summary["blocked_by"] == []
    # 不完整明细照常包含 scope（顶部提示条仍要提示范围未确认）
    assert [item["tool"] for item in summary["coverage_incomplete_details"]] == ["scope"]


@pytest.mark.unit
def test_violation_with_core_dimension_only_partial_stays_fail():
    """核心维度只是 partial（查了一部分且有违规）→ 维持 fail。

    partial 与 none 的区别：partial 是「查过、有结论，只是没覆盖全」；none 是「一点没查」。
    """
    coverage = {"word_check_text_style": _partial("word_check_text_style"), "word_check_page_setup": _complete("word_check_page_setup")}
    summary = _summarize([_finding("violation")], coverage=coverage)
    assert summary["overall"] == "fail"
    assert summary["blocked_by"] == []


@pytest.mark.unit
def test_all_complete_with_violation_stays_fail():
    coverage = {"word_check_page_setup": _complete("word_check_page_setup"), "word_check_text_style": _complete("word_check_text_style")}
    summary = _summarize([_finding("violation", "major"), _finding("violation", "minor", "标题未用样式")], coverage=coverage)
    assert summary["overall"] == "fail"
    assert summary["critical"] == 0 and summary["major"] == 1 and summary["minor"] == 1
    assert summary["blocked_by"] == []
    assert summary["coverage_complete"] is True


@pytest.mark.unit
def test_all_complete_without_findings_is_pass_and_blocked_by_is_empty():
    summary = _summarize([], coverage={"word_check_page_setup": _complete("word_check_page_setup")})
    assert summary["overall"] == "pass"
    assert summary["blocked_by"] == []


@pytest.mark.unit
def test_no_violation_and_core_none_is_unknown_even_without_unknown_findings():
    """没有违规、没有待确认卡，但核心维度没查 → 不能是 pass（原有门禁保持）。"""
    coverage = {"word_check_text_style": _none("word_check_text_style")}
    summary = _summarize([_finding("compliant", "info", "页边距符合要求")], coverage=coverage)
    assert summary["overall"] == "unknown"
    assert [item["tool"] for item in summary["blocked_by"]] == ["word_check_text_style"]


@pytest.mark.unit
def test_blocked_core_dimension_keeps_violations_as_findings():
    """已查到的违规照常出卡：_summarize 不改 findings（调用方照常落库出卡）。"""
    findings = [_finding("violation", "critical", "上边距 3cm"), _finding("violation", "critical", "下边距 3cm")]
    before = copy.deepcopy(findings)
    coverage = {"word_check_page_setup": _complete("word_check_page_setup"), "word_check_text_style": _none("word_check_text_style")}
    summary = _summarize(findings, coverage=coverage)
    assert summary["overall"] == "unknown"
    assert summary["critical"] == 2
    assert findings == before
    assert [item["verdict"] for item in findings] == ["violation", "violation"]


# ---------------------------------------------------------------------------
# 核心维度的界定
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_only_whole_tool_failure_counts_as_blocked_not_ordinary_failure_text():
    """coverage=none 只来自工具整体失败；插件自己只会回 partial/complete。"""
    coverage = _build_coverage_report(
        [
            _passed("word_check_page_setup"),
            _passed("word_check_headers_footers", coverage="partial"),
            _failed("word_check_text_style"),
        ]
    )
    assert coverage["word_check_page_setup"]["coverage"] == "complete"
    assert coverage["word_check_headers_footers"]["coverage"] == "partial"
    assert coverage["word_check_text_style"]["coverage"] == "none"
    assert _blocked_core_dimensions(coverage) == [{"tool": "word_check_text_style", "label": "字体与字号"}]


@pytest.mark.unit
def test_scope_is_not_a_core_dimension():
    coverage = {
        "scope": {"coverage": "none", "checked_count": 0, "violation_count": 0},
        "word_check_page_setup": _complete("word_check_page_setup"),
    }
    assert _blocked_core_dimensions(coverage) == []
    summary = _summarize([_finding("violation")], coverage=coverage)
    assert summary["overall"] == "fail"


@pytest.mark.unit
def test_identity_scan_counts_as_core_dimension():
    """身份线索是暗标检查最核心的维度，它整体失败同样不能下结论。"""
    coverage = {
        "word_scan_identity_clues": _none("word_scan_identity_clues"),
        "word_check_page_setup": _complete("word_check_page_setup"),
    }
    summary = _summarize([_finding("violation")], coverage=coverage)
    assert summary["overall"] == "unknown"
    assert summary["blocked_by"] == [{"tool": "word_scan_identity_clues", "label": "身份线索扫描"}]


@pytest.mark.unit
def test_without_coverage_summary_has_no_blocked_by():
    """不传 coverage（既有用法）时行为不变：只按 findings 判。"""
    summary = _summarize([_finding("violation")])
    assert summary["overall"] == "fail"
    assert "blocked_by" not in summary


# ---------------------------------------------------------------------------
# 熔断事件必须留下带 task_id 的 WARNING
# ---------------------------------------------------------------------------

_CIRCUIT_ERROR = (
    "Word 工具累计无应答时间已超过上限，本次检查不再发起新的文档扫描；"
    "请确认插件是否仍在响应，或缩小文档后重新检查"
)


def _agent_with_one_tool(task_id: str, tool_name: str) -> "agent_module.BlindCheckAgent":
    """只搭 _collect_tool 用得到的属性（绕开 __init__：不出网、不连库）。"""
    agent = object.__new__(agent_module.BlindCheckAgent)
    agent.task_id = task_id
    agent._started_at = 0.0
    agent._clock = lambda: 500.0
    agent._tool_observations = []
    agent.budget_notes = []
    agent.total_budget_seconds = 1500
    agent.tools = {tool_name: VstoRemoteTool(tool_name=tool_name, broker=object())}
    return agent


def _stub_tool_result(agent, error: str) -> None:
    tool = next(iter(agent.tools.values()))
    result = VstoRemoteTool.to_tool_result({"success": False, "data": {}, "content": "", "error": error})

    async def _execute(**_kwargs):
        return result

    tool.execute = _execute


@pytest.mark.asyncio
@pytest.mark.unit
async def test_circuit_open_result_logs_warning_with_task_id(caplog):
    agent = _agent_with_one_tool("task-circuit", "word_check_text_style")
    _stub_tool_result(agent, _CIRCUIT_ERROR)

    with caplog.at_level(logging.WARNING, logger="backend.agent.blind_check_agent"):
        observation = await agent._collect_tool("word_check_text_style", snapshot_id="snap-1")

    assert observation["success"] is False
    warnings = [record for record in caplog.records if record.levelno == logging.WARNING]
    assert len(warnings) == 1
    message = warnings[0].getMessage()
    assert "circuit open" in message
    assert "task=task-circuit" in message
    assert "tool=word_check_text_style" in message
    assert "elapsed=500s" in message


@pytest.mark.asyncio
@pytest.mark.unit
async def test_ordinary_tool_failure_does_not_log_circuit_warning(caplog):
    """超时、会话失效等普通失败不是熔断，不该刷 WARNING。"""
    agent = _agent_with_one_tool("task-plain", "word_check_page_setup")
    _stub_tool_result(agent, "VSTO 工具调用超时，文档可能已关闭或页面未连接")

    with caplog.at_level(logging.WARNING, logger="backend.agent.blind_check_agent"):
        await agent._collect_tool("word_check_page_setup", snapshot_id="snap-1")

    assert not [record for record in caplog.records if record.levelno == logging.WARNING]


@pytest.mark.asyncio
@pytest.mark.unit
async def test_circuit_marker_matches_the_broker_error_text_exactly(monkeypatch):
    """agent 侧按文案识别熔断；broker 改那句话时这里必须先红。

    直接让 broker 走到熔断分支（不出网、不连库），拿它真实返回的 error 文案
    与 agent 的标记比对——比对源码字面量不如比对真实返回值。
    """
    from backend.services import vsto_tool_broker as broker_module
    from backend.services.vsto_tool_broker import VstoToolBroker

    broker = VstoToolBroker(
        session_factory=None,
        task_id="task-circuit",
        tool_session_id="session-1",
        wasted_budget_seconds=5,
    )
    # 熔断条件：累计无应答秒数 >= 预算；置位后 request 在任何 DB 访问之前就返回。
    broker.wasted_seconds = float(broker.wasted_budget_seconds)
    monkeypatch.setattr(broker_module, "_redis_client", lambda: None)
    result = await broker.request("word_check_text_style", {"snapshot_id": "snap-1"})
    assert result["circuit_open"] is True
    assert agent_module._CIRCUIT_OPEN_MARKER in result["error"]
