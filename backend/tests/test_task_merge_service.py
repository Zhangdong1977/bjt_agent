"""Tests for TaskMergeService."""
import pytest
import sys
from unittest.mock import MagicMock

# 2026-11-28 之前这里是进程级永久替换 `sys.modules['mini_agent'] = MagicMock()`（不还原）。
# TaskMergeService 是 05-13 起的死代码，本模块只测它的入参校验，所以 mock 只在导入的
# 那一刻生效，导入完立刻还原，并把绑定到 mock 的 task_merge_service 从缓存弹掉，
# 免得别的测试拿到绑定了 MagicMock 的版本。
mock_schema = MagicMock()
mock_schema.Message = MagicMock()
_saved = {name: sys.modules.get(name) for name in ("mini_agent", "mini_agent.schema")}
sys.modules["mini_agent"] = MagicMock()
sys.modules["mini_agent.schema"] = mock_schema
try:
    from backend.services.task_merge_service import TaskMergeService
finally:
    for name, mod in _saved.items():
        if mod is not None:
            sys.modules[name] = mod
        else:
            sys.modules.pop(name, None)
    sys.modules.pop("backend.services.task_merge_service", None)


class TestTaskMergeServiceValidation:
    """Test finding validation in TaskMergeService."""

    @pytest.fixture
    def service(self):
        return TaskMergeService(agent=None)

    def test_invalid_findings_filtered(self, service):
        """Invalid findings should be filtered before merge."""
        findings = [
            {
                "requirement_key": "req_001",
                "requirement_content": "valid requirement",
                "bid_content": "valid bid",
                "is_compliant": False,
                "severity": "minor",
            },
            {
                "requirement_key": "req_002",
                "requirement_content": "",  # Invalid: empty
                "bid_content": "some content",
                "is_compliant": False,
                "severity": "minor",
            },
            {
                "requirement_key": "req_003",
                "requirement_content": "。",  # Invalid: punctuation only
                "bid_content": "some content",
                "is_compliant": False,
                "severity": "minor",
            },
            {
                "requirement_key": "req_004",
                "requirement_content": "valid requirement 2",
                "bid_content": '{"suggestion": "json"}',  # Invalid: JSON fragment
                "is_compliant": False,
                "severity": "minor",
            },
        ]
        # Manually test _is_valid_finding via the import
        from backend.services.merge_decision_parser import _is_valid_finding
        valid = [f for f in findings if _is_valid_finding(f)]
        assert len(valid) == 1
        assert valid[0]["requirement_key"] == "req_001"


class TestTaskMergeServiceEmptyFirstKeep:
    """Test empty-first keep logic."""

    @pytest.fixture
    def service(self):
        return TaskMergeService(agent=None)

    @pytest.mark.asyncio
    async def test_empty_merged_auto_keep(self, service):
        """When merged_findings is empty, discard should be overridden to keep."""
        # Create a finding that's clearly invalid but passes validation
        findings = [
            {
                "requirement_key": "req_001",
                "requirement_content": "real requirement",
                "bid_content": "some explanation here",
                "is_compliant": False,
                "severity": "minor",
            }
        ]
        result = await service.merge_sub_agent_results(findings)
        # With no agent, it should keep the finding
        assert result["total_findings"] == 1