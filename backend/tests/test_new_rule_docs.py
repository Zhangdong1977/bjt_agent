"""新规则文档：A012 承诺与声明专项检查 / A013 语言与逻辑检查（2026-12-05 用户反馈 P1-5 / P1-6）.

规则文档由子代理整篇读进系统提示词，检查项名由 bid_review_agent._parse_check_items 按标题切出来；
这里用同一套切法核对结构，并钉住两份文档里的硬性要求。
"""

from __future__ import annotations

import re
from pathlib import Path

RULES_DIR = Path(__file__).resolve().parents[2] / "docs" / "rules-all"
_SUBSECTIONS = ("检查项名称", "检查项规则描述", "正例", "反例")


def _read(filename: str) -> str:
    return (RULES_DIR / filename).read_text(encoding="utf-8")


def _check_items(doc: str) -> list[str]:
    """与 BidReviewAgent._parse_check_items 同样的切法：每个检查项都必须带全四个小节."""
    names: list[str] = []
    for section in re.split(r'(?=##+\s*检查项\d+)', doc):
        index = re.match(r'##+\s*检查项(\d+)', section)
        if not index:
            continue
        for subsection in _SUBSECTIONS:
            assert re.search(rf"##+\s*{subsection}\s*\n", section), (index.group(1), subsection)
        names.append(re.search(r'##+\s*检查项名称\s*\n\s*(.+)', section).group(1).strip())
    return names


def test_a012_commitment_rule_doc():
    doc = _read("A012 承诺与声明专项检查.md")
    assert "### 前置执行规则" in doc and "### 响应文件检查项定义" in doc
    assert _check_items(doc) == [
        "招标文件要求的声明承诺逐份核对",
        "声明承诺内容要点完整性",
        "声明承诺之间及与其他内容的一致性",
    ]
    # 硬性要求：先建清单再核对；代码预检列出的条目逐条给结论；检索不到先换同义词；按后果定级；
    # 签章归 E001；范围外的写进其他观察
    for required in (
        "第一步·建清单", "逐份", "代码预检", "同义写法", "可能缺失 / 疑似未提供", "严重程度口径",
        "作否决投标 / 无效投标处理", "由 E001 规则负责", "其他观察（非本规则范围）",
    ):
        assert required in doc, required
    # 三个等级的口径都写明了（critical 按"是否载明否决"分，major 是未载明否决的缺项，minor 是名称 / 格式瑕疵）
    head = doc.split("### 响应文件检查项定义")[0]
    assert "critical：" in head and "major：" in head and "minor：" in head


def test_a013_language_logic_rule_doc():
    doc = _read("A013 语言与逻辑检查.md")
    assert "### 前置执行规则" in doc and "### 响应文件检查项定义" in doc
    assert _check_items(doc) == [
        "场景不符用词检查",
        "模板残留与未替换内容检查",
        "近似重复与冗余段落检查",
        "语句通顺与表述规范检查",
        "前后逻辑一致性检查",
    ]
    # 硬性要求：先定场景基准；标点与错别字留给 A010；预检里的模板残留 / 重复段落线索逐条核实；
    # 发现即报；按后果定级
    for required in (
        "场景基准", "A010", "代码预检", "发现即报", "其他观察（非本规则范围）", "严重程度口径",
        "整章写错场景", "进度计划", "病句",
    ):
        assert required in doc, required
    head = doc.split("### 响应文件检查项定义")[0]
    assert "critical：" in head and "major：" in head and "minor：" in head
