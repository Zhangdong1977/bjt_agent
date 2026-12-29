# -*- coding: utf-8 -*-
"""「第 N 章」引用机检（33 号 §5.3）——纯逻辑测试，不连库/Redis。

生产证据（32 号 §5.3）：
- 6c7c21e6：索引章「2.1.2 技术评分点与章节响应索引」写着「应急预案3.0分对应第9章」「与第8章
  安全文明作业措施衔接」「评估档案移交与培训2.0分对应第10章：10.1列评估记录」，而大纲只有
  7 个一级章、59 节——第 8/9/10/11 章不存在，死链 ≥8 处；旧 _OUTLINE_REF_PATTERNS 只认带
  小数点的节号，该向导 12 条 doc_checks 里没有一条 invalid_outline_ref。
- 0b7feb92：「见第13章」而大纲 12 章，1 处。
- 误报须为 0：「按10.3条」是招标条款号、「按0.4～0.5调整」是技术参数。
"""
from __future__ import annotations

from backend.agent.bid_doc_checks import _CHAPTER_REF_RE, draft_checks


def _ids(chapters: int, per_chapter: int = 8) -> set[str]:
    ids: set[str] = set()
    for chapter in range(1, chapters + 1):
        ids.add(str(chapter))
        for section in range(1, per_chapter + 1):
            ids.add("%d.%d" % (chapter, section))
            for sub in range(1, 3):
                ids.add("%d.%d.%d" % (chapter, section, sub))
    return ids


def _leak_issues(sections: list[dict], outline_ids: set[str]) -> list[dict]:
    return [i for i in draft_checks(sections, outline_ids=outline_ids) if i["type"] == "invalid_outline_ref"]


# ------------------------------------------------------------------ 6c7c21e6：索引章引用不存在的章

# 按 C-findings 原文复原的索引表（评分项 × 对应章）；8 行引用了第 8/9/10/11 章
_6C7_INDEX_TABLE = """# 2.1.2 技术评分点与章节响应索引

本索引表供评标专家按评分项快速定位对应章节。

| 评分项 | 分值 | 对应章节 |
| --- | --- | --- |
| 应急预案 | 3.0分 | 第9章 |
| 安全文明作业措施 | 2.0分 | 与第8章安全文明作业措施衔接 |
| 评估档案移交 | 2.0分 | 第10章 |
| 培训安排 | 2.0分 | 第10章：10.1列评估记录 |
| 设备配置 | 4.0分 | 第11章 |
| 质量保证措施 | 3.0分 | 第9章 |
| 进度保障 | 2.0分 | 第11章 |
| 售后服务 | 3.0分 | 第8章 |

其余评分项见第3章、第4章、第5章、第6章、第7章。
"""


def test_6c7c21e6_index_chapter_dead_links_reported():
    """验收：2.1.2 索引章引用第 8/9/10/11 章而大纲仅 7 章 → invalid_outline_ref ≥8 条。"""
    sections = [{"node_id": "2.1.2", "title": "技术评分点与章节响应索引", "content": _6C7_INDEX_TABLE}]
    issues = _leak_issues(sections, _ids(7))
    assert len(issues) >= 8
    assert {i["node_id"] for i in issues} == {"2.1.2"}
    assert all(i["severity"] == "error" for i in issues)
    # 按来源分开数：新规则（第N章）8 条——表内 8 行各 1 处；最后一行的第 3～7 章都存在，不报
    chapter_issues = [i for i in issues if "一级章" in i["detail"]]
    section_issues = [i for i in issues if "一级章" not in i["detail"]]
    assert len(chapter_issues) == 8
    # 既有节号规则另报 1 条：「第10章：10.1列评估记录」里的 10.1 也是不存在的节号（真死链，本就该报）
    assert len(section_issues) == 1 and "10.1" in section_issues[0]["detail"]
    # 每条点名被引的不存在章号与行位置，修订代理据此定位
    joined = "\n".join(i["detail"] for i in chapter_issues)
    for chapter in (8, 9, 10, 11):
        assert "「第%d章」" % chapter in joined
    assert "大纲只有 7 个一级章" in chapter_issues[0]["detail"]
    assert "第 8 行" in joined  # 表格第 1 行数据在正文第 8 行


def test_6c7c21e6_old_pattern_only_misses_these():
    """对照：改前的节号模式对「第N章」一条都匹配不上（证明这是新增覆盖，不是重复报告）。"""
    text = _6C7_INDEX_TABLE
    hits = [m.group(0) for m in _CHAPTER_REF_RE.finditer(text)]
    assert len(hits) == 13  # 8 处死链 + 5 处合法（第 3～7 章）
    assert all("章" in hit for hit in hits)


# ------------------------------------------------------------------ 0b7feb92：见第13章


def test_0b7feb92_chapter_13_dead_link_reported_once():
    sections = [
        {"node_id": "1.3", "title": "技术方案总述", "content": (
            "# 1.3 技术方案总述\n\n本项目的实施组织详见第13章。质量目标为合格工程。"
        )},
        {"node_id": "2", "title": "正常章", "content": "# 2 正常章\n\n本章叙述总体架构，相关措施见第3章与第 12 章。"},
    ]
    issues = _leak_issues(sections, _ids(12))
    assert len(issues) == 1
    assert issues[0]["node_id"] == "1.3"
    assert "「第13章」" in issues[0]["detail"]
    assert "大纲只有 12 个一级章" in issues[0]["detail"]


# ------------------------------------------------------------------ 0 误报


def test_tender_clause_numbers_not_flagged():
    """「按10.3条」「按 10.3 条」是招标条款号——不是章引用；技术参数「按0.4～0.5调整」同理。"""
    sections = [
        {"node_id": "2.3", "title": "技术参数", "content": (
            "# 2.3 技术参数\n\n压实度按10.3条执行，孔隙率按 10.3 条取值。"
            "沥青用量按0.4～0.5调整，含水量按 0.4~0.5 控制。"
        )},
    ]
    assert _leak_issues(sections, _ids(7)) == []


def test_legitimate_chapter_refs_not_flagged():
    sections = [
        {"node_id": "1", "title": "总述", "content": (
            "# 1 总述\n\n本方案共分七章。详见第 2 章、第3章及第 7 章。"
            "第8条、第9条为招标条款；本章第2节略述。"
        )},
    ]
    assert _leak_issues(sections, _ids(7)) == []


def test_no_chapter_ids_means_no_report():
    """拿不准不报：没传大纲、或大纲没有一级章（全是小数编号）时不报。"""
    sections = [{"node_id": "1", "title": "t", "content": "详见第 99 章。"}]
    assert _leak_issues(sections, set()) == []
    assert _leak_issues(sections, {"1.1", "1.2"}) == []
    assert [i for i in draft_checks(sections) if i["type"] == "invalid_outline_ref"] == []


def test_non_contiguous_chapter_numbers_listed():
    """一级章编号不连续（合并/取舍后）：合法引用不报，非法引用列出实际存在的章号。"""
    ids = {"1", "2", "5", "6"} | {"%d.%d" % (c, s) for c in (1, 2, 5, 6) for s in range(1, 4)}
    sections = [{"node_id": "1", "title": "t", "content": "见第 5 章；另见第3章。"}]
    issues = _leak_issues(sections, ids)
    assert len(issues) == 1
    assert "第 1、2、5、6 章" in issues[0]["detail"]


def test_chapter_ref_regex_edge_cases():
    text = "第8条 第 九 章 第12章节 第3章 第 4 章 第二百章 第十章"
    hits = [m.group(0) for m in _CHAPTER_REF_RE.finditer(text)]
    # 「第8条」不是章引用；「第12章节」的「章」后紧跟「节」不算；中文数字不收（只收阿拉伯数字——
    # 生产索引表用的是阿拉伯数字；中文数字另有「第十章」等大量正常用法，宁漏勿误）
    assert "第8条" not in hits and "第12章节" not in hits and "第二百章" not in hits
    assert "第 九 章" not in hits and "第十章" not in hits
    assert hits == ["第3章", "第 4 章"]


def test_existing_section_ref_check_unchanged():
    """既有节号引用检查行为不变（第N.N节 / 详见N.N / 对应章节列）。"""
    sections = [
        {"node_id": "1.1", "title": "架构设计", "content": "本方案详见 9.9 节的部署架构。"},
        {"node_id": "1.2", "title": "部署", "content": "# 1.2 部署方案\n\n内网部署。"},
    ]
    issues = _leak_issues(sections, {"1", "1.1", "1.2"})
    assert [i["node_id"] for i in issues] == ["1.1"]
    assert "9.9" in issues[0]["detail"]
