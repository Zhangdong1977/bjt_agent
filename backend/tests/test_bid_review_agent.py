"""Tests for BidReviewAgent - TDD approach."""

import json
import inspect
import pytest
from unittest.mock import MagicMock, AsyncMock, patch
import tempfile
import asyncio

from backend.agent import bid_review_agent as review_agent_module
from backend.agent.bid_review_agent import BidReviewAgent
from backend.utils.review_report_md import (
    extract_field,
    inline_severity,
    parse_section_severity,
    parse_severity_text,
    split_check_item_sections,
)
from mini_agent.schema import Message


class TestBidReviewAgentNormalization:
    """Tests for BidReviewAgent finding normalization methods."""

    @pytest.fixture
    def agent(self):
        """Create agent instance without full initialization."""
        with tempfile.NamedTemporaryFile(mode='w', suffix='.md', delete=False) as f:
            f.write("# Test Rule\n检查规则内容")
            rule_doc_path = f.name

        agent = BidReviewAgent(
            project_id="test_project",
            tender_doc_path="/tmp/test_tender.md",
            bid_doc_path="/tmp/test_bid.md",
            user_id="test_user",
            rule_doc_path=rule_doc_path,
            max_steps=5,
        )
        return agent

    # === RED: Write failing test first ===

    def test_normalize_finding_requires_requirement_content(self, agent):
        """RED: Finding without requirement_content should return None."""
        result = agent._normalize_finding({"explanation": "some text"}, counter=1)
        assert result is None

    def test_normalize_finding_rejects_json_fragment_as_requirement(self, agent):
        """RED: Finding with JSON fragment as requirement_content should return None."""
        result = agent._normalize_finding({
            "requirement_content": '"explanation": "some text"'
        }, counter=1)
        assert result is None

    def test_normalize_finding_rejects_table_header_as_requirement(self, agent):
        """RED: Finding with table header as requirement_content should return None."""
        result = agent._normalize_finding({
            "requirement_content": "要求 | 符合状态 | 严重程度"
        }, counter=1)
        assert result is None

    def test_normalize_finding_accepts_valid_finding(self, agent):
        """RED: Valid finding should be normalized correctly."""
        result = agent._normalize_finding({
            "requirement_key": "req_001",
            "requirement_content": "投标人必须具有ISO9001认证",
            "bid_content": "我司具有ISO9001认证",
            "is_compliant": True,
        }, counter=1)

        assert result is not None
        assert result["requirement_key"] == "req_001"
        assert result["requirement_content"] == "投标人必须具有ISO9001认证"
        assert result["is_compliant"] is True
        assert result["severity"] is None

    def test_normalize_finding_defaults_severity_for_non_compliant(self, agent):
        """RED: Non-compliant finding without severity should default to 'major'."""
        result = agent._normalize_finding({
            "requirement_content": "投标人必须具有ISO9001认证",
            "is_compliant": False,
        }, counter=1)

        assert result is not None
        assert result["is_compliant"] is False
        assert result["severity"] == "major"

    def test_normalize_finding_infers_minor_for_optional_requirement(self, agent):
        """RED: Non-compliant optional requirement should be severity 'minor'."""
        result = agent._normalize_finding({
            "requirement_content": "可提供ISO14001认证（如有）",
            "bid_content": None,
            "is_compliant": False,
            "severity": "major",  # Explicitly set but should be overridden
        }, counter=1)

        assert result is not None
        assert result["severity"] == "minor"

    def test_try_parse_json_direct(self, agent):
        """RED: Direct JSON string should be parsed."""
        result = agent._try_parse_json('{"key": "value"}')
        assert result == {"key": "value"}

    def test_try_parse_json_in_code_block(self, agent):
        """RED: JSON inside markdown code block should be parsed."""
        result = agent._try_parse_json('```json\n{"key": "value"}\n```')
        assert result == {"key": "value"}

    def test_try_parse_json_invalid_returns_none(self, agent):
        """RED: Invalid JSON should return None."""
        result = agent._try_parse_json('not valid json at all')
        assert result is None

    def test_infer_severity_critical(self, agent):
        """RED: Text with critical keywords should return 'critical'."""
        assert agent._infer_severity("这是严重的问题") == "critical"
        assert agent._infer_severity("这是critical问题") == "critical"

    def test_infer_severity_major(self, agent):
        """RED: Text with major keywords should return 'major'."""
        assert agent._infer_severity("这是重要的问题") == "major"
        assert agent._infer_severity("这是major问题") == "major"

    def test_infer_severity_minor(self, agent):
        """RED: Text with minor keywords should return 'minor'."""
        assert agent._infer_severity("这是轻微的问题") == "minor"

    def test_infer_severity_default_minor(self, agent):
        """RED: Text without keywords should default to 'minor'."""
        assert agent._infer_severity("这是一个普通的问题") == "minor"

    def test_parse_findings_from_text_review_pass(self, agent):
        """RED: Review passing text should return compliant finding."""
        text = "投标文件完全符合招标要求，无不符合项"
        findings = agent._parse_findings_from_text(text)

        assert len(findings) == 1
        assert findings[0]["is_compliant"] is True

    def test_parse_findings_from_text_extracts_json_findings(self, agent):
        """RED: Text with JSON array should extract structured findings."""
        text = '''
        以下是审查结果：
        ```json
        [
            {"requirement_key": "req_001", "requirement_content": "要求1", "is_compliant": false, "severity": "major"}
        ]
        ```
        '''
        findings = agent._parse_findings_from_text(text)

        assert len(findings) >= 1
        non_compliant = [f for f in findings if not f["is_compliant"]]
        assert len(non_compliant) >= 1

    def test_load_rule_doc_returns_content(self, agent):
        """RED: _load_rule_doc should return rule document content."""
        content = agent._load_rule_doc()
        assert content is not None
        assert len(content) > 0

    def test_load_rule_doc_raises_on_missing_file(self, agent):
        """RED: _load_rule_doc should raise FileNotFoundError for missing file."""
        agent.rule_doc_path = "/nonexistent/path/rule.md"
        with pytest.raises(FileNotFoundError):
            agent._load_rule_doc()

    def test_build_system_prompt_includes_rule_content(self, agent):
        """RED: System prompt should include rule document content."""
        rule_content = "# Test Rule\n这是测试规则内容"
        prompt = agent._build_system_prompt(rule_content)
        assert "这是测试规则内容" in prompt

    def test_decide_merge_calls_merge_decider_tool(self, agent):
        """RED: decide_merge should call MergeDeciderTool and return result."""
        new_finding = {
            "requirement_key": "req_001",
            "requirement_content": "Test requirement",
            "is_compliant": False,
            "severity": "major",
        }
        existing_findings = []

        with patch('backend.agent.bid_review_agent.MergeDeciderTool') as MockTool:
            mock_instance = MagicMock()
            mock_result = MagicMock(success=True, content="Should merge")
            mock_instance.execute = AsyncMock(return_value=mock_result)
            MockTool.return_value = mock_instance

            result = asyncio.run(agent.decide_merge(new_finding, existing_findings))

            assert result == "Should merge"
            mock_instance.execute.assert_called_once()


class TestBidReviewAgentIntegration:
    """Integration tests for BidReviewAgent with mocked dependencies."""

    @pytest.fixture
    def temp_rule_doc(self):
        """Create temporary rule document."""
        with tempfile.NamedTemporaryFile(mode='w', suffix='.md', delete=False) as f:
            f.write("# 评标规则\n\n## 检查项1\n- 规则内容...")
            path = f.name
        yield path
        import os
        os.unlink(path)

    @pytest.mark.asyncio
    async def test_run_review_with_mocked_llm_and_tools(self, temp_rule_doc):
        """RED: run_review should complete with mocked LLM and tools."""
        agent = BidReviewAgent(
            project_id="test_project",
            tender_doc_path="/tmp/test_tender.md",
            bid_doc_path="/tmp/test_bid.md",
            user_id="test_user",
            rule_doc_path=temp_rule_doc,
            max_steps=3,
        )

        # Mock initialize to skip MCP tool loading
        async def mock_initialize():
            pass
        agent.initialize = mock_initialize

        # Mock LLM to return a simple compliant response
        async def mock_generate(**kwargs):
            from mini_agent.schema import Message
            return Message(
                role="assistant",
                content='[{"requirement_key": "req_001", "requirement_content": "测试要求", "bid_content": "测试投标", "is_compliant": true}]',
                thinking=None,
                tool_calls=[]
            )

        agent.llm_client.generate = mock_generate

        # Mock tools
        for tool in agent.tools.values():
            tool.execute = AsyncMock(return_value=MagicMock(success=True, content="mocked"))

        findings = await agent.run_review()

        assert isinstance(findings, list)
        await agent.close()

    @pytest.mark.asyncio
    async def test_run_review_handles_missing_output_file(self, temp_rule_doc):
        """RED: run_review should return empty list when output file is missing."""
        agent = BidReviewAgent(
            project_id="test_project",
            tender_doc_path="/tmp/test_tender.md",
            bid_doc_path="/tmp/test_bid.md",
            user_id="test_user",
            rule_doc_path=temp_rule_doc,
            max_steps=1,
        )

        async def mock_initialize():
            pass
        agent.initialize = mock_initialize

        # Mock LLM that doesn't write output file
        async def mock_generate(**kwargs):
            from mini_agent.schema import Message
            return Message(
                role="assistant",
                content="审查完成",
                thinking=None,
                tool_calls=[]
            )

        agent.llm_client.generate = mock_generate

        for tool in agent.tools.values():
            tool.execute = AsyncMock(return_value=MagicMock(success=True, content="mocked"))

        findings = await agent.run_review()

        assert isinstance(findings, list)
        await agent.close()


class TestKeywordFallbackComplianceGuard:
    """Regression tests for the false-risk-item bug.

    Reproduces the production incident where a fully-compliant D002 verdict
    ("损失分值 0 分 / 无缺失资质") was misread by the keyword fallback
    (_extract_keyword_findings) as a non-compliant finding, producing a phantom
    risk item. The fix has three layers, each tested below.
    """

    @pytest.fixture
    def agent(self):
        with tempfile.NamedTemporaryFile(mode='w', suffix='.md', delete=False) as f:
            f.write("# Test Rule\n检查规则内容")
            rule_doc_path = f.name
        agent = BidReviewAgent(
            project_id="test_project",
            tender_doc_path="/tmp/test_tender.md",
            bid_doc_path="/tmp/test_bid.md",
            user_id="test_user",
            rule_doc_path=rule_doc_path,
            max_steps=5,
        )
        return agent

    def _assistant(self, content: str) -> Message:
        return Message(role="assistant", content=content, thinking=None, tool_calls=[])

    # --- Layer 1: negation-context filter in _extract_keyword_findings ---------

    def test_keyword_fallback_skips_compliant_summary(self, agent):
        """A compliant verdict containing neutral words like '缺失' inside a
        negation ('无缺失资质', '损失 0 分') must NOT produce a finding.
        This is the exact production D002 case.
        """
        agent.messages = [self._assistant(
            "## 检查项5：企业证书得分情况汇总\n\n"
            "- 企业证书满分分值：8 分\n"
            "- 实际可得分值：8 分（6项得分项全部满足）\n"
            "- 损失分值：0 分（无缺失资质）\n\n"
            "关键合规要点确认：全部6项证书的拥有方均与投标人名称完全一致；"
            "所有体系认证证书均在有效期内，符合评分标准要求。\n"
            "最终结论：企业证书能力得分项可得满分 8 分，无扣分项。"
        )]
        findings = agent._extract_keyword_findings()
        assert findings == [], (
            f"Compliant summary must yield zero findings, got {len(findings)}: "
            f"{[f.get('explanation') for f in findings]}"
        )

    def test_keyword_fallback_keeps_genuine_non_compliance(self, agent):
        """A genuine non-compliance statement ('不满足要求', no negation context)
        must still be caught by the fallback."""
        agent.messages = [self._assistant(
            "## 检查项2\n经核查，投标人提供的ISO9001证书已过有效期，不满足评分标准中"
            "'有效期内'的要求，该可得分项不得分。"
        )]
        findings = agent._extract_keyword_findings()
        # '不满足' is a strong keyword, sentence has no negation phrase -> should fire
        assert len(findings) == 1
        assert findings[0]["is_compliant"] is False

    def test_keyword_fallback_downgrades_severity_to_minor(self, agent):
        """Keyword fallback is low-confidence; its findings must be 'minor',
        not 'major' (production incident had a phantom 'major' risk)."""
        agent.messages = [self._assistant(
            "经核查，该章节内容不符合评分标准要求，存在明显问题。"
        )]
        findings = agent._extract_keyword_findings()
        assert len(findings) >= 1
        assert all(f["severity"] == "minor" for f in findings), (
            f"fallback findings must be minor, got {[f['severity'] for f in findings]}"
        )

    def test_neutral_words_removed_from_strong_keywords(self, agent):
        """'缺失'/'缺少'/'不一致' etc. must no longer be in the strong keyword
        list (they were the root cause: '无缺失资质' matched '缺失')."""
        removed = {"缺失", "缺少", "不一致", "未体现", "未说明", "未明确", "未包含", "未提供"}
        for w in removed:
            assert w not in BidReviewAgent._NON_COMPLIANCE_KEYWORDS, (
                f"'{w}' should be removed from strong keywords"
            )

    # --- Layer 2: _llm_extract_findings empty-list flag ------------------------

    @pytest.mark.asyncio
    async def test_llm_extract_empty_list_sets_all_compliant_flag(self, agent):
        """When the LLM returns a well-formed empty JSON array, that is a
        deliberate 'all compliant' verdict — the flag must be set so run_review
        can skip the keyword fallback."""
        from mini_agent.schema import Message as M

        async def mock_generate(**kwargs):
            return M(role="assistant", content="[]", thinking=None, tool_calls=[])
        agent.llm_client.generate = mock_generate

        result = await agent._llm_extract_findings("some markdown")
        assert result == []
        assert agent._llm_extract_all_compliant is True

    @pytest.mark.asyncio
    async def test_llm_extract_no_content_does_not_set_flag(self, agent):
        """When the LLM returns nothing (extraction failure), the flag must
        stay False so the keyword fallback can still run."""
        from mini_agent.schema import Message as M

        async def mock_generate(**kwargs):
            return M(role="assistant", content="", thinking=None, tool_calls=[])
        agent.llm_client.generate = mock_generate

        result = await agent._llm_extract_findings("some markdown")
        assert result == []
        assert agent._llm_extract_all_compliant is False

    # --- Layer 3: end-to-end guard (flag suppresses keyword fallback) -----------

    def test_flag_initially_false(self, agent):
        """The all-compliant flag must start False so it only affects runs where
        the LLM genuinely returned an empty verdict."""
        assert agent._llm_extract_all_compliant is False


class TestKeywordFallbackContextBlock:
    """Regression tests for the truncated-explanation bug.

    The keyword fallback (_extract_keyword_findings) previously extracted a
    hard ~200-char window around each keyword, which sliced the explanation
    mid-sentence / mid-date (e.g. production finding cut off at "...2027-09-"
    with no ellipsis). The fix (_extract_context_block) expands to paragraph
    boundaries so the explanation stays coherent.
    """

    @pytest.fixture
    def agent(self):
        with tempfile.NamedTemporaryFile(mode='w', suffix='.md', delete=False) as f:
            f.write("# Test Rule\n检查规则内容")
            rule_doc_path = f.name
        agent = BidReviewAgent(
            project_id="test_project",
            tender_doc_path="/tmp/test_tender.md",
            bid_doc_path="/tmp/test_bid.md",
            user_id="test_user",
            rule_doc_path=rule_doc_path,
            max_steps=5,
        )
        return agent

    def _assistant(self, content: str) -> Message:
        return Message(role="assistant", content=content, thinking=None, tool_calls=[])

    def test_explanation_not_truncated_mid_date(self, agent):
        """A finding whose explanation is longer than 200 chars must NOT be cut
        mid-token. This reproduces the production case where the date
        "2027-09-02" was truncated to "2027-09-".
        """
        long_para = (
            "## 检查项2：企业体系认证证书得分检查\n\n"
            "经核查，投标人提供的ISO9001证书存在问题：证书有效期标注不清晰，"
            "不满足评分标准中关于有效期的要求。该证书有效期至2026-05-10，"
            "而CMMI证书有效期至2027-01-27，CCRC证书有效期至2027-09-02，"
            "但ISO9001证书的发证机构信息存在明显矛盾，与评分标准要求不符。"
            "综合判定该项不得分，损失1分。"
        )
        agent.messages = [self._assistant(long_para)]
        findings = agent._extract_keyword_findings()
        assert len(findings) >= 1
        expl = findings[0]["explanation"]
        # The full date must survive — no mid-date truncation.
        assert "2027-09-02" in expl, f"date truncated in explanation: ...{expl[-60:]}"
        assert "2026-05-10" in expl, f"earlier date lost: {expl[:80]}..."

    def test_context_block_respects_paragraph_boundary(self, agent):
        """The context should expand to the surrounding paragraph (\\n\\n
        delimited), not stop at an arbitrary fixed window. A multi-sentence
        paragraph that mentions a keyword once should be returned whole."""
        para = (
            "前一段无关内容，这里是一些背景介绍，投标人基本情况说明。\n\n"
            "检查项：该章节内容不符合评分标准要求，详细原因如下所述。"
            "第一，证书扫描件模糊不清无法识别。"
            "第二，证书拥有方名称与投标人名称不一致。"
            "第三，证书已过有效期。"
            "因此综合判定为不符合，该项不得分。\n\n"
            "下一段无关内容，继续其他检查项的说明。"
        )
        agent.messages = [self._assistant(para)]
        findings = agent._extract_keyword_findings()
        assert len(findings) == 1
        expl = findings[0]["explanation"]
        # The middle paragraph must be returned in full (both ends present)
        assert "检查项：该章节内容不符合" in expl
        assert "因此综合判定为不符合，该项不得分。" in expl
        # And must NOT bleed into neighboring paragraphs
        assert "前一段无关内容" not in expl
        assert "下一段无关内容" not in expl

    def test_context_block_capped_for_oversized_paragraph(self, agent):
        """An extremely long paragraph is bounded by max_chars so a runaway
        explanation can't overwhelm the results page / PDF."""
        huge = "A" * 5000 + " 不符合 " + "B" * 5000
        agent.messages = [self._assistant(huge)]
        findings = agent._extract_keyword_findings()
        assert len(findings) == 1
        # Default cap is 2000; explanation must respect it.
        assert len(findings[0]["explanation"]) <= 2000


class TestParseMdFindingsAnchoring:
    """页码/整改建议小节的规则解析（历史缺陷：两字段恒 None）。"""

    @pytest.fixture
    def agent(self):
        with tempfile.NamedTemporaryFile(mode='w', suffix='.md', delete=False) as f:
            f.write("# Test Rule\n检查规则内容")
            rule_doc_path = f.name
        return BidReviewAgent(
            project_id="test_project",
            tender_doc_path="/tmp/test_tender.md",
            bid_doc_path="/tmp/test_bid.md",
            user_id="test_user",
            rule_doc_path=rule_doc_path,
            max_steps=5,
        )

    def test_extracts_page_and_suggestion_sections(self, agent):
        md = """## 检查项1: 投标人公章检查

### 规则项
投标人公章检查

### 招标书要求
响应文件所要求盖章的盖章齐全。

### 投标文件内容
投标函落款处未加盖公章。

### 不符合项说明
所有要求盖章的落款处均未实际盖章，存在投标无效风险。

### 严重程度
critical

### 页码
第 12 页

### 整改建议
在投标函落款处补盖投标人公章。
"""
        findings = agent._parse_md_findings(md)
        assert findings is not None and len(findings) == 1
        assert findings[0]["location_page"] == 12
        assert findings[0]["suggestion"] == "在投标函落款处补盖投标人公章。"

    def test_legacy_md_without_sections_yields_none_fields(self, agent):
        md = """## 检查项1: 投标函检查

### 招标书要求
投标函须按模板填写。

### 投标文件内容
投标函中报价大小写不一致。

### 不符合项说明
报价金额大小写不一致。

### 严重程度
major
"""
        findings = agent._parse_md_findings(md)
        assert findings is not None and len(findings) == 1
        assert findings[0]["location_page"] is None
        assert findings[0]["suggestion"] is None

    def test_unknown_page_text_stays_none(self, agent):
        md = """## 检查项1: 签字检查

### 招标书要求
签字齐全。

### 投标文件内容
授权书未签字。

### 不符合项说明
缺少签字。

### 严重程度
critical

### 页码
未知

### 建议
补签。
"""
        findings = agent._parse_md_findings(md)
        assert findings is not None and len(findings) == 1
        assert findings[0]["location_page"] is None
        assert findings[0]["suggestion"] == "补签。"


class TestNoIssueSeverityParsing:
    """「无不符合项」的小节不能被当成严重问题（38 号复盘 P0-1：2026-12-03 生产 30 条发现 /
    清单 35 行，`### 严重程度` 写的是「无（不适用 critical/major/minor）」，旧解析按子串命中
    critical；末节还把文末汇总表里的等级吞了进来）。"""

    @pytest.fixture
    def agent(self):
        with tempfile.NamedTemporaryFile(mode='w', suffix='.md', delete=False) as f:
            f.write("# Test Rule\n检查规则内容")
            rule_doc_path = f.name
        return BidReviewAgent(
            project_id="test_project",
            tender_doc_path="/tmp/test_tender.md",
            bid_doc_path="/tmp/test_bid.md",
            user_id="test_user",
            rule_doc_path=rule_doc_path,
            max_steps=5,
        )

    # 12-03 生产报告里「没有不符合项」的全部写法（原文）
    @pytest.mark.parametrize("text", [
        "无（无不符合项，不适用 critical／major／minor 定级）。",
        "无（本检查项未发现不符合项）\n\n---",
        "无（不适用 critical/major/minor；企业证书类可得分项不存在，无失分）\n\n---",
        "无（不适用 critical/major/minor；该项无可得分分值可损失）\n\n---",
        "无（不适用 critical/major/minor；损失分值为 0）",
        "无（不适用 critical/major/minor）",
        "无（不适用）\n\n---",
        "无（检查通过）\n\n---",
        "无\n\n---",
        "不适用（无不符合项，critical/major/minor 均不成立）\n\n---",
        "不适用（无不符合项）\n\n---",
        # 近 8 天 880 份报告里出现过的其余写法（r1 回放）
        "无（提示性风险，等级：minor，不影响得分）",
        "无（不适用；如必须取值，参考 minor）",
        "无不符合项（不适用 critical/major/minor）",
        "—（合规）",
        "无（无实质性不符合项；形式瑕疵为 minor，已在检查项1列明）",
        "无（本检查项通过，附加风险提示）",
        "不适用（本检查项为要求识别）。所识别要求中，A1～A6为实质性（critical）条款，B类为得分项（major）。",
        "不适用（本检查项无不符合项；健康证缺失的严重程度已在检查项 2 中判定为 critical）",
        "无（本项汇总无不符合项，整体结论为\"招标文件无项目负责人要求，检查跳过\"；不适用 critical/major/minor）",
        # 没见过的变体
        "N/A（不适用 critical/major/minor）",
        "无（符合要求，不适用 critical/major/minor）",
        "本项检查未发现异常（不适用 critical/major/minor）",
        "- 无\n- 不适用 critical/major/minor",
        "无。\n\n| 检查项 | 严重程度 |\n|---|---|\n| 1 | — |",
    ])
    def test_no_issue_texts_have_no_severity(self, text):
        assert parse_severity_text(text) is None

    @pytest.mark.parametrize("text, expected", [
        ("critical", "critical"),
        ("major", "major"),
        ("minor", "minor"),
        # 一行里几条各有等级：取最高
        ("major（第1项属自填信息与证明材料不符）\nminor（第2项属合同文本内部表述冲突）", "major"),
        ("1. 测绘资质证书编号不一致：major\n2. 经营范围表述不一致：minor", "major"),
        ("- 不符合项1：**major**\n- 不符合项2：**critical**", "critical"),
        # 中文标签写法
        ("严重", "critical"),
        ("严重程度：严重", "critical"),
        ("轻微", "minor"),
        ("一般", "minor"),
        ("重要", "major"),
        ("minor（仅信息性识别项，无不符合内容）", "minor"),
        # 括号外说了等级、等级词在括号里
        ("该问题严重（critical）", "critical"),
        ("问题程度：重大（critical）", "critical"),
        # 列两个等级不算量表说明
        ("major/minor", "major"),
        # 旧解析按子串命中括号里的说明（r1 回放里 23 条被改错的，取最高一条的真实写法）
        ("major（关联风险项为 major，项目负责人主体要求本身无 critical 不符合项）", "major"),
        ("minor（整体无 critical / major 不符合项；3 处均为轻微不符合，不构成废标风险）", "minor"),
        ("minor（共 4 处，均为轻微问题，不影响项目主体识别，无 major／critical 项）", "minor"),
        ("minor（形式类缺陷；若经人工核验落款处确未盖章/未签字，则应升级为 critical）", "minor"),
        ("major（投标函整体缺失，检查项全部信息项无法核验；若随报价文件仍未提交投标函，则升为 critical，构成无效投标风险）", "major"),
        ("| 不符合项 | 严重程度 |\n|---|---|\n| 不符合项1 招标人名称缺失 | major |\n| 不符合项3 工期未响应 | major（若核对原件确无正文，应升为 critical） |", "major"),
    ])
    def test_real_severity_texts(self, text, expected):
        assert parse_severity_text(text) == expected

    def test_section_severity_is_the_highest_of_all_blocks(self):
        """报告给每个不符合项各写一个严重程度块：小节的等级取最高的（只看第一块会把
        「major 在前、critical 在后」定成 major——r1 回放里 0d8af1ce 的 A002 / A003 就是这样）."""
        md = (
            "## 检查项1: 投标文件结构与招标文件提供的模板一致性检查\n\n"
            "**不符合项1：缺少模板\"一、封面\"章节**\n\n### 严重程度\nmajor\n\n### 页码\n未知\n\n### 整改建议\n补封面。\n\n"
            "---\n\n**不符合项2：缺少模板\"二、响应函\"章节**\n\n### 严重程度\ncritical\n\n### 页码\n未知\n\n"
            "### 整改建议\n补响应函。\n\n---\n\n**不符合项4：章节编号整体不一致**\n\n### 严重程度\nminor\n\n### 页码\n1\n"
        )
        assert parse_severity_text(extract_field(md, "严重程度")) == "major"      # 只看第一块
        assert parse_section_severity(md) == "critical"                            # 小节取最高

    def test_section_cut_at_next_heading_and_last_field_does_not_swallow_summary(self):
        md = (
            "## 检查项1: 投标人公章检查\n\n### 招标书要求\n盖章齐全。\n\n### 严重程度\ncritical\n\n"
            "## 检查项2: 法定代表人或委托代理人签字检查\n\n### 招标书要求\n签字齐全。\n\n"
            "### 严重程度\n无（不适用 critical/major/minor）\n\n---\n\n"
            "## 审查结果汇总\n\n| 检查项 | 结论 | 不符合项数 | 最高严重程度 |\n|---|---|---|---|\n"
            "| 1 投标人公章检查 | 不通过 | 1 | critical |\n"
        )
        sections = split_check_item_sections(md)
        assert [s.no for s in sections] == [1, 2]
        assert "审查结果汇总" not in sections[1].text
        assert extract_field(sections[1].text, "严重程度") == "无（不适用 critical/major/minor）"
        assert parse_section_severity(sections[0].text) == "critical"
        assert parse_section_severity(sections[1].text) is None

    def test_underscore_fill_line_does_not_end_a_field(self):
        """投标文件表单的「____」填写线会被原样引用进字段正文：它不是分隔线，不能把字段截断."""
        md = (
            "## 检查项1: 投标函填写检查\n\n### 招标书要求\n按格式填写。\n\n"
            "### 投标文件内容\n投标函：\n法定代表人（签字）：\n________\n授权代表（签字）：\n________\n\n"
            "### 不符合项说明\n法定代表人签字栏空白。\n\n### 严重程度\nmajor\n"
        )
        content = extract_field(md, "投标文件内容")
        assert "授权代表（签字）：" in content and content.rstrip().endswith("________")
        assert extract_field(md, "不符合项说明") == "法定代表人签字栏空白。"
        assert parse_section_severity(md) == "major"

    @pytest.mark.parametrize("tail", [
        "\n\n---\n\n## 审查结果汇总\n\n| 检查项 | 严重程度 |\n|---|---|\n| 1 | critical |",
        "\n\n## 汇总\n\n| 检查项 | 严重程度 |\n|---|---|\n| 1 | major |",
        "\n\n# 审查结果汇总\n\n| 检查项 | 严重程度 |\n|---|---|\n| 1 | critical |",
        "\n\n---\n\n**审查结果汇总**\n\n| 检查项 | 严重程度 |\n|---|---|\n| 1 | major |",
        "\n\n## 附：检索依据（工具核查记录）\n\n| 检查项 | 关键词 | 是否有 minor 偏离 |\n|---|---|---|",
    ])
    def test_summary_after_last_check_item_is_not_a_severity(self, tail):
        md = (
            "## 检查项1: 法定代表人身份证明证件是否提供检查\n\n### 招标书要求\n提供身份证明。\n\n"
            "### 不符合项说明\n投标文件已提供法定代表人身份证明。\n\n### 严重程度\n无（不适用）" + tail
        )
        assert parse_section_severity(md) is None

    def test_parsed_findings_treat_no_issue_section_as_compliant(self, agent):
        md = (
            "## 检查项1: 投标文件待填项检查\n\n### 规则项\n投标文件待填项检查\n\n### 招标书要求\n不得有待填项。\n\n"
            "### 投标文件内容\n全文无空白待填项。\n\n### 不符合项说明\n无（无不符合项，不适用 critical／major／minor 定级）。\n\n"
            "### 严重程度\n无（无不符合项，不适用 critical／major／minor 定级）。\n"
        )
        findings = agent._parse_md_findings(md)
        assert len(findings) == 1
        assert findings[0]["is_compliant"] is True and findings[0]["severity"] is None
        assert findings[0]["check_item_name"] == "投标文件待填项检查"

    def test_real_issue_section_still_carries_severity(self, agent):
        md = (
            "## 检查项1: 最高限价符合性检查\n\n### 招标书要求\n报价不得超过最高限价。\n\n"
            "### 投标文件内容\n投标总价高于最高限价。\n\n### 不符合项说明\n投标总价超过最高限价。\n\n"
            "### 严重程度\ncritical\n\n### 页码\n第 12 页\n\n### 整改建议\n调整报价。\n"
        )
        findings = agent._parse_md_findings(md)
        assert len(findings) == 1
        assert findings[0]["is_compliant"] is False and findings[0]["severity"] == "critical"
        assert findings[0]["location_page"] == 12 and findings[0]["suggestion"] == "调整报价。"

    @pytest.mark.parametrize("text, expected", [
        ("投标函日期与授权委托书日期表述不一致（轻微）", "minor"),
        ("2（轻微）：业绩表与合同金额不一致", "minor"),
        ("（minor）资质证书扫描件模糊", "minor"),
        ("严重程度：轻微", "minor"),
        ("承诺函落款处未盖公章（严重）", "critical"),
        ("（轻微/形式缺项）投标函格式与模板不一致", "minor"),
        ("1（轻微）：A 处表述不一致；2（重大）：B 处未提供", "critical"),
        # 句子里的"轻微""一般""严重"不是标签
        ("格式存在轻微差异", None),
        ("一般而言应当提供", None),
        ("可能严重影响评审", None),
        ("（一般格式）文件排版", None),
        ("", None),
        (None, None),
    ])
    def test_inline_severity_labels(self, text, expected):
        assert inline_severity(text) == expected


class TestTaskPromptRequirements:
    """任务提示词里的硬要求（38 号复盘 P0-1 / P1-5）：只能靠提示词单测 + 预发布 E2E + 上线后观察来验证."""

    def test_no_issue_section_must_say_only_none(self):
        assert "critical/major/minor 三者之一" in review_agent_module._SEVERITY_FIELD_RULE
        assert "没有不符合项时只写「无」" in review_agent_module._SEVERITY_FIELD_RULE

    def test_missing_material_conclusion_must_check_bid_own_declaration(self):
        lines = review_agent_module._TASK_EXEC_REQUIREMENTS.splitlines()
        assert len(lines) == 14 and lines[0] == "执行要求：" and lines[1] == "对上述每一个检查项，你必须："
        # 25 号的硬门禁（第 6 条）原样保留；新增的第 7 条在它之后
        assert lines[7].startswith("6. 判定\"未提供某证明材料图片\"前，必须先用 get_section_images 核对")
        rule7 = lines[8]
        assert rule7.startswith("7. 判定投标文件\"未提供/缺失\"某材料、印章或签字之前，先在投标文件中检索该材料自身有无声明或递交方式说明")
        assert "声明不能替代招标文件要求随投标文件提交的材料" in rule7
        assert "材料未随投标文件附上（投标文件声明为 XX 方式递交）" in rule7
        assert "招标文件允许另行递交/现场递交的，不高于 minor" in rule7
        assert "招标文件要求随附而未附的，按缺失判定" in rule7
        # 2026-12-05 用户反馈：第 8～10 条（数值单位 / 发现即报 / 定级口径）在第 7 条之后、"继续下一个检查项"之前
        assert lines[9].startswith("8. 数值类逐项核对单位与量纲")
        assert lines[10].startswith("9. 发现即报")
        assert lines[11].startswith("10. 定级口径") and "至少定 major" in lines[11]
        # 2026-12-29 生产反馈（615 页扫描标书被当成 55 页、报了一串「全篇未见」）：扫描件上的缺失类断言先核文件大小
        rule11 = lines[12]
        assert rule11.startswith("11. 投标文件是扫描件")
        assert "不得按搜索结果或图片清单的条数推断文件页数" in rule11
        assert "先识别投标文件自己的目录页" in rule11
        assert "只能写\"无法确认（已识别 X 页 / 共 Y 页" in rule11 and "不得写\"全篇未见\"、不得定 critical" in rule11
        assert lines[13] == "12. 记录结果后，继续下一个检查项"

    def test_run_review_uses_these_constants(self):
        source = inspect.getsource(BidReviewAgent.run_review)
        assert "{_TASK_EXEC_REQUIREMENTS}" in source and "{_SEVERITY_FIELD_RULE}" in source
        assert "{_OBSERVATION_SECTION_RULE}" in source and "{precheck_section}" in source


class TestCheckItemNameAttribution:
    """检查项归位（历史缺陷：_parse_md_findings 提取了节标题却丢弃，全部落到
    _enrich_findings 的第一个检查项兜底，总体报告按（规则×检查项）聚合时同规则
    多条问题被并成一组、只留一条摘要）。"""

    @pytest.fixture
    def agent(self):
        with tempfile.NamedTemporaryFile(mode='w', suffix='.md', delete=False) as f:
            f.write("# Test Rule\n检查规则内容")
            rule_doc_path = f.name
        return BidReviewAgent(
            project_id="test_project",
            tender_doc_path="/tmp/test_tender.md",
            bid_doc_path="/tmp/test_bid.md",
            user_id="test_user",
            rule_doc_path=rule_doc_path,
            max_steps=5,
        )

    def test_parse_md_findings_keeps_section_check_item_name(self, agent):
        md = """## 检查项1: 招标编号全文一致性

### 招标书要求
招标编号为 AN3J-2026-005。

### 投标文件内容
变更说明引用了 AN3J-2026-004。

### 不符合项说明
编号与本项目不符。

### 严重程度
critical

## 检查项2: 单位名称一致性与白名单核查

### 招标书要求
致函单位为招标人蛟河分公司。

### 投标文件内容
抬头写为武汉分公司。

### 不符合项说明
致函单位错误。

### 严重程度
critical
"""
        findings = agent._parse_md_findings(md)
        assert findings is not None and len(findings) == 2
        assert findings[0]["check_item_name"] == "招标编号全文一致性"
        assert findings[1]["check_item_name"] == "单位名称一致性与白名单核查"

    def test_enrich_findings_respects_parsed_check_item_name(self, agent):
        findings = [{"requirement_key": "req_001", "check_item_name": "单位名称一致性与白名单核查"}]
        enriched = agent._enrich_findings(findings)
        assert enriched[0]["check_item_name"] == "单位名称一致性与白名单核查"

    def test_normalize_finding_passes_through_check_item_name(self, agent):
        result = agent._normalize_finding(
            {
                "requirement_content": "项目名称须与招标文件一致",
                "bid_content": "引用了其他项目名称",
                "is_compliant": False,
                "severity": "major",
                "check_item_name": "项目名称全文一致性",
            },
            counter=1,
        )
        assert result["check_item_name"] == "项目名称全文一致性"

    def test_normalize_finding_without_check_item_name_keeps_key_absent(self, agent):
        """键必须保持不存在（而非 None）——_enrich_findings 以「键不存在」判定兜底。"""
        result = agent._normalize_finding(
            {
                "requirement_content": "项目名称须与招标文件一致",
                "bid_content": "引用了其他项目名称",
                "is_compliant": False,
                "severity": "major",
            },
            counter=1,
        )
        assert "check_item_name" not in result


class TestReportMisnamedRecovery:
    """LLM 抄错输出路径的自愈：预期报告缺失时按内容标题找回兄弟文件。

    背景（2026-11-16 生产事故）：任务 prompt 要求 LLM 把报告写到
    review_{task_id}_{rule_stem}.md，LLM 调 write_file 时把 A002 抄成 A02，
    文件落错名而 DB report_path 仍记预期路径 → 结果页「无法加载报告内容」。
    """

    TASK_ID = "e2b1b057-f4d0-4359-8825-9fadbafaeb50"
    STEM = "A002 检查投标文件结构与招标文件提供的模板一致性"

    @pytest.fixture
    def agent(self, tmp_path):
        rule = tmp_path / f"{self.STEM}.md"
        rule.write_text("# 评标规则\n\n## 检查项1\n- 规则内容", encoding="utf-8")
        agent = BidReviewAgent(
            project_id="test_project",
            tender_doc_path="/tmp/test_tender.md",
            bid_doc_path="/tmp/test_bid.md",
            user_id="test_user",
            rule_doc_path=str(rule),
            max_steps=5,
        )
        agent.workspace_dir = tmp_path  # 输出目录指回测试沙箱
        return agent

    @staticmethod
    def _report(rule_stem: str) -> str:
        return (
            f"# 投标文件合规审查报告（{rule_stem}）\n\n"
            "## 检查项1: 投标文件结构与招标文件提供的模板一致性检查\n\n"
            "### 规则项\n结构与模板一致\n\n"
            "### 招标书要求\n按招标文件第六章模板编写\n\n"
            "### 投标文件内容\n缺少开标一览表整个章节\n\n"
            "### 不符合项说明\n必交组成文件整章缺失\n\n"
            "### 严重程度\nmajor\n"
        )

    def _expected_path(self, tmp_path):
        return tmp_path / f"review_{self.TASK_ID}_{self.STEM}.md"

    def test_adopts_mistyped_sibling(self, agent, tmp_path):
        """复现事故：文件名 A002→A02，正文标题仍含正确规则名 → 采用实际文件."""
        wrong = tmp_path / f"review_{self.TASK_ID}_{self.STEM.replace('A002', 'A02', 1)}.md"
        wrong.write_text(self._report(self.STEM), encoding="utf-8")

        recovered = agent._recover_misnamed_report(str(self._expected_path(tmp_path)))

        assert recovered == str(wrong)

    def test_ignores_other_rules_siblings(self, agent, tmp_path):
        """同任务其他规则的报告在、但无本规则错名文件 → 不误领，返回 None."""
        for other in ("A001 检查投标文件填写完整性", "A003 基本招标要求符合性检查"):
            p = tmp_path / f"review_{self.TASK_ID}_{other}.md"
            p.write_text(self._report(other), encoding="utf-8")

        assert agent._recover_misnamed_report(str(self._expected_path(tmp_path))) is None

    def test_newest_match_wins(self, agent, tmp_path):
        """两个错名变体都命中（LLM 重写场景）→ 取 mtime 最新的."""
        import os
        older = tmp_path / f"review_{self.TASK_ID}_{self.STEM.replace('A002', 'A02', 1)}.md"
        newer = tmp_path / f"review_{self.TASK_ID}_{self.STEM.replace('A002', 'A0022', 1)}.md"
        for p in (older, newer):
            p.write_text(self._report(self.STEM), encoding="utf-8")
        os.utime(older, (1000000000, 1000000000))
        os.utime(newer, (2000000000, 2000000000))

        recovered = agent._recover_misnamed_report(str(self._expected_path(tmp_path)))

        assert recovered == str(newer)

    def test_returns_none_without_siblings(self, agent, tmp_path):
        """目录里没有任何同前缀文件 → None（走原消息兜底）."""
        assert agent._recover_misnamed_report(str(self._expected_path(tmp_path))) is None

    @pytest.mark.asyncio
    async def test_run_review_adopts_misnamed_report(self, agent, tmp_path, monkeypatch):
        """端到端：报告被写错名时 run_review 采用实际文件——
        _output_md_path（写入 DB 的 report_path）指向真实存在的文件，
        findings 直接从找回的文件解析（不再依赖消息兜底）."""
        import time as time_mod
        monkeypatch.setattr(time_mod, "time", lambda: 1700000000.0)

        wrong = tmp_path / f"review_1700000000_{self.STEM.replace('A002', 'A02', 1)}.md"
        wrong.write_text(self._report(self.STEM), encoding="utf-8")

        async def mock_initialize():
            pass
        agent.initialize = mock_initialize

        async def mock_generate(**kwargs):
            # 基类 run() 消费 LLMResponse（读 usage/finish_reason），
            # 返回 Message 会在循环里抛 AttributeError（现有集成测试即如此假绿）。
            from mini_agent.schema import LLMResponse, TokenUsage
            return LLMResponse(
                content="审查完成",
                thinking=None,
                tool_calls=None,
                finish_reason="stop",
                usage=TokenUsage(),
            )

        agent.llm_client.generate = mock_generate
        for tool in agent.tools.values():
            tool.execute = AsyncMock(return_value=MagicMock(success=True, content="mocked"))

        findings = await agent.run_review()

        assert agent._output_md_path == str(wrong)
        assert findings, "findings 应从找回的报告文件解析"
        assert findings[0]["severity"] == "major"
        await agent.close()
