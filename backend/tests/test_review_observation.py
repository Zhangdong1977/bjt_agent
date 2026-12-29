"""「其他观察（非本规则范围）」出口与「发现即报」执行要求（2026-12-05 用户反馈 P0-1）.

子代理在审查中顺带注意到、但不属于本规则检查范围的问题，以前没有出口（规则写着「合规项不输出」，
模型又怕多报）：投标函附录「履约担保 8」被看出缺单位，以「可能是格式问题」放过。现在报告末尾可以有一个
「其他观察」小节，解析成检查项名固定为 OBSERVATION_CHECK_ITEM 的明细。纯函数，不依赖数据库与 LLM。
"""

from __future__ import annotations

import tempfile

import pytest

from backend.agent.bid_review_agent import _OBSERVATION_SECTION_RULE, _TASK_EXEC_REQUIREMENTS, BidReviewAgent
from backend.utils.review_report_md import (
    OBSERVATION_CHECK_ITEM,
    OBSERVATION_MAX_ITEMS,
    extract_observation_section,
    parse_observation_items,
    parse_section_severity,
    split_check_item_sections,
    strip_observation_section,
)

CHECK_ITEM_MD = """## 检查项1: 投标函检查

### 规则项
投标函检查

### 招标书要求
投标函附录各条款与招标文件约定一致。

### 投标文件内容
附录序号 6 履约担保金额写作「8」。

### 不符合项说明
履约担保金额未注明单位，与招标文件「合同总价的8%」不一致。

### 严重程度
major

### 页码
第 3 页

### 整改建议
补写百分号。
"""


@pytest.fixture
def agent():
    with tempfile.NamedTemporaryFile(mode="w", suffix=".md", delete=False, encoding="utf-8") as f:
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


# ---------------------------------------------------------------------------
# 小节解析
# ---------------------------------------------------------------------------

def test_numbered_list_with_inline_fields():
    section = """## 其他观察（非本规则范围）

以下是审查中注意到、但不属于本规则范围的问题，仅供参考：

1. 位置：投标函附录第 6 行；现象：履约担保金额写作「8」，未注明单位，疑似缺百分号；建议：核对招标文件 7.3.1 的比例要求
2. 位置：响应性承诺书第 2 段；现象：「拟派王本项目」语句不通，疑似漏字；建议：改为「拟派项目负责人王××」
"""
    items = parse_observation_items(section)
    assert [i["title"] for i in items] == ["履约担保金额写作「8」，未注明单位，疑似缺百分号", "「拟派王本项目」语句不通，疑似漏字"]
    assert items[0]["location"] == "投标函附录第 6 行"
    assert items[0]["suggestion"] == "核对招标文件 7.3.1 的比例要求"


def test_subheaders_and_indented_sub_lines():
    section = """## 其他观察（非本规则范围）

### 观察1: 开标一览表税率与报价明细不一致
- 位置：开标一览表第 2 行
- 现象：一览表税率 13%，报价明细表同项为 9%
- 建议：核对后统一

### 观察二：承诺书条款重复
- 位置：无拖欠农民工工资承诺书第 1、2 条
- 现象：两条内容近似重复
"""
    items = parse_observation_items(section)
    assert [i["title"] for i in items] == ["开标一览表税率与报价明细不一致", "承诺书条款重复"]
    assert items[0]["location"] == "开标一览表第 2 行" and items[0]["suggestion"] == "核对后统一"
    assert "13%" in items[0]["detail"] and "开标一览表第 2 行" not in items[0]["detail"]
    assert items[1]["location"] == "无拖欠农民工工资承诺书第 1、2 条" and items[1]["suggestion"] == ""


def test_plain_paragraphs_and_empty_section():
    body = """## 其他观察（非本规则范围）

审查过程中没有发现其他需要提示的问题。
"""
    assert parse_observation_items(body) == []
    for empty in ("无", "无。", "未发现其他问题", "暂无", "没有需要提示的事项"):
        assert parse_observation_items(f"## 其他观察（非本规则范围）\n\n{empty}\n") == [], empty
    paras = """## 其他观察（非本规则范围）

以下是审查中注意到的其他问题。

投标函第 2 段「我方承诺……」一句缺主语，语句不通。

投标文件第 41 页与第 58 页的承诺书内容近似重复。
"""
    items = parse_observation_items(paras)
    assert [i["title"] for i in items] == ["投标函第 2 段「我方承诺……」一句缺主语，语句不通",
                                           "投标文件第 41 页与第 58 页的承诺书内容近似重复"]
    assert extract_observation_section(CHECK_ITEM_MD) == ""


def test_observation_heading_never_leaks_into_check_item_sections():
    """模型把小节写成三级标题、紧跟在检查项后面：不能并进最后一个检查项（等级 / 字段都不受影响）."""
    for heading in ("## 其他观察（非本规则范围）", "### 其他观察（非本规则范围）", "## 其他观察"):
        md = CHECK_ITEM_MD + f"\n{heading}\n\n1. 现象：某处错别字；建议：更正\n\n### 严重程度\nminor\n"
        sections = split_check_item_sections(md)
        assert len(sections) == 1, heading
        assert "错别字" not in sections[0].text
        assert parse_section_severity(sections[0].text) == "major"
        assert strip_observation_section(md).count("其他观察") == 0
        assert "错别字" not in strip_observation_section(md)
        assert extract_observation_section(md).startswith(heading)
    # 标题里只是提到「其他观察」四个字的检查项不受影响
    assert len(split_check_item_sections(CHECK_ITEM_MD + "\n## 检查项2: 其他观察事项核对\n\n### 招标书要求\nx\n")) == 2


# ---------------------------------------------------------------------------
# 明细解析：观察与检查项明细并存
# ---------------------------------------------------------------------------

def test_parse_md_findings_appends_observations_as_minor(agent):
    md = CHECK_ITEM_MD + """## 其他观察（非本规则范围）

1. 位置：投标函第 2 段；现象：「拟派王本项目」语句不通；建议：改为「拟派项目负责人」
2. 投标文件第 41 页与第 58 页的承诺书内容近似重复
"""
    findings = agent._parse_md_findings(md)
    assert len(findings) == 3
    real = [f for f in findings if f["check_item_name"] != OBSERVATION_CHECK_ITEM]
    obs = [f for f in findings if f["check_item_name"] == OBSERVATION_CHECK_ITEM]
    assert len(real) == 1 and real[0]["severity"] == "major" and real[0]["check_item_name"] == "投标函检查"
    assert len(obs) == 2
    for f in obs:
        assert f["severity"] == "minor" and f["is_compliant"] is False
        assert "其他观察" in f["requirement_content"]
    assert obs[0]["location_page"] is None and obs[0]["suggestion"] == "改为「拟派项目负责人」"
    assert obs[0]["explanation"].startswith("「拟派王本项目」语句不通")
    assert obs[1]["suggestion"] == "请结合招标文件要求人工核对"
    # 行键不重复
    assert len({f["requirement_key"] for f in findings}) == 3


def test_only_observations_is_a_valid_result(agent):
    """检查项全部合规（「严重程度：无」）时：合规明细照旧保留，观察明细追加在后，等级 minor."""
    md = """## 检查项1: 投标函检查

### 规则项
投标函检查

### 招标书要求
投标函须按招标文件要求填写。

### 投标文件内容
投标函各填写项与招标文件一致。

### 不符合项说明
无

### 严重程度
无

## 其他观察（非本规则范围）

1. 现象：第 12 页一处错别字；建议：更正
"""
    findings = agent._parse_md_findings(md)
    non_compliant = [f for f in findings if not f["is_compliant"]]
    assert [f["check_item_name"] for f in non_compliant] == [OBSERVATION_CHECK_ITEM]
    assert non_compliant[0]["severity"] == "minor" and non_compliant[0]["suggestion"] == "更正"
    assert non_compliant[0]["explanation"].startswith("第 12 页一处错别字")


def test_observations_are_capped(agent):
    lines = "\n".join(f"{i}. 现象：第 {i} 处错别字；建议：更正" for i in range(1, 9))
    md = CHECK_ITEM_MD + f"## 其他观察（非本规则范围）\n\n{lines}\n"
    findings = agent._parse_md_findings(md)
    obs = [f for f in findings if f["check_item_name"] == OBSERVATION_CHECK_ITEM]
    assert len(obs) == OBSERVATION_MAX_ITEMS


def test_llm_fallback_extraction_never_sees_the_observation_section(agent, monkeypatch):
    """规则解析失败、走 LLM 抽取时：观察小节先摘掉（它不是不符合项），再作为观察明细追加回来."""
    seen = {}

    async def fake_extract(md_content):
        seen["md"] = md_content
        return []

    monkeypatch.setattr(agent, "_llm_extract_findings", fake_extract)
    md = "## 检查项1\n写得不成小节的报告\n\n## 其他观察（非本规则范围）\n\n1. 现象：疑似重复段落；建议：核对\n"
    import asyncio
    with tempfile.NamedTemporaryFile(mode="w", suffix=".md", delete=False, encoding="utf-8") as f:
        f.write(md)
        md_path = f.name
    findings = asyncio.run(agent._post_process(md_path))
    assert "其他观察" not in seen["md"] and "疑似重复段落" not in seen["md"]
    assert [f["check_item_name"] for f in findings] == [OBSERVATION_CHECK_ITEM]
    assert findings[0]["severity"] == "minor"


# ---------------------------------------------------------------------------
# 提示词
# ---------------------------------------------------------------------------

def test_task_prompt_requires_report_and_numeric_criteria():
    assert "发现即报" in _TASK_EXEC_REQUIREMENTS
    assert "不得以\"数值相同\"\"应为笔误\"\"格式问题\"略过" in _TASK_EXEC_REQUIREMENTS
    assert "至少定 major" in _TASK_EXEC_REQUIREMENTS
    assert OBSERVATION_CHECK_ITEM in _OBSERVATION_SECTION_RULE
    assert "签字、盖章、公章类的问题不属于其他观察" in _OBSERVATION_SECTION_RULE
    assert str(OBSERVATION_MAX_ITEMS) in _OBSERVATION_SECTION_RULE
