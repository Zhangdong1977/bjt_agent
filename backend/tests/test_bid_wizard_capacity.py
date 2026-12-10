"""章节上限扩到 500（2026-12-09：用户要求生成与审读的章节数上限扩到 500）。

上限原先是「一个数管到底」，章节一多会在多处悄悄失效，这里逐处固化：

  - 大纲：系统上限 500；单次调用仍生成 60 章以内（模型把提示词里的上限当目标凑满），
    篇幅不够时由分段扩写把小节细分到所选目录深度内，总数不超过规划上限
  - 撰写：素材匹配分批并行；运行时限随章数伸缩（Celery 时限与对账看门狗同步）
  - 审读：机检条数、问题清单、单轮修订、自动修复的上限随章数伸缩
"""

import asyncio
import re
from types import SimpleNamespace

import pytest

import backend.agent.bid_doc_checks as doc_checks
import backend.agent.bid_wizard_agent as wiz
from backend.tasks import bid_wizard_tasks as wizard_tasks


def _raw(budgets: list[tuple[int, int, int | None]]) -> list[dict]:
    """按 (level, 预算, 段数) 列表生成待规范化的大纲节点；预算平分到段数 × 每段字数。"""
    raw = []
    for index, (level, budget, article) in enumerate(budgets):
        article = article or 2
        raw.append(
            {
                "title": f"章节{index}",
                "level": level,
                "summary": f"要点{index}",
                "article_count": article,
                "text_count": max(100, budget // article),
            }
        )
    return raw


def _four_level(count: int = 2, leaf_budget: int = 16_000) -> list[dict]:
    """count 个一级章，各 3 个二级小节，每个小节下 2 个三级正文小节（共 10 × count 个节点）。"""
    budgets = []
    for _ in range(count):
        budgets.append((1, 800, 2))
        for _ in range(3):
            budgets.append((2, 800, 2))
            budgets.append((3, leaf_budget, 8))
            budgets.append((3, leaf_budget, 8))
    return wiz.normalize_spec(_raw(budgets))


def _ids_in_prompt(prompt: str) -> list[str]:
    return re.findall(r"^- (\d+(?:\.\d+)*)「", prompt, re.M)


# ---------------------------------------------------------------- 上限与目录注入


def test_chapter_limits_are_500_while_one_pass_still_plans_60():
    import backend.agent.bid_draft_agent as bid_draft
    import backend.schemas.bid_draft as bid_draft_schema

    assert bid_draft.OUTLINE_MAX_NODES == bid_draft_schema.OUTLINE_MAX_NODES == 500
    assert wiz.SPEC_PLAN_MAX_NODES == 500 and wiz.SPEC_PASS_MAX_NODES == 60
    # 500 章的目录要能完整注入各章提示词：此前截断在 4,000 字，按真实大纲的标题长度
    # （十几到二十几个字一章）只够约 160 章，后面的章节看不到全稿结构
    long_titles = [
        {"title": f"第{index}章 系统总体架构设计与关键技术选型说明{index}", "level": 1} for index in range(500)
    ]
    spec = wiz.normalize_spec(long_titles)
    text = wiz._outline_text(spec)
    assert len(spec) == 500 and len(text) < bid_draft.OUTLINE_CONTEXT_MAX_CHARS
    assert len(text) > 4_000 and text.rstrip().endswith("说明499")


def test_word_count_ceiling_rose_to_5_million_and_one_pass_cap_scales_with_it():
    """字数上限自 100 万放到 500 万；单次生成的章数随字数要求放大（50 万字及以下仍是 60 章）。"""
    from pydantic import ValidationError

    from backend.schemas.bid_wizard import GenerationOptions

    assert wiz.GENERATION_WORD_COUNT_MAX == 5_000_000
    assert GenerationOptions(word_count=5_000_000).word_count == 5_000_000
    with pytest.raises(ValidationError):
        GenerationOptions(word_count=5_000_001)
    assert wiz.normalize_generation_options({"word_count": 3_000_000})["word_count"] == 3_000_000
    assert wiz.normalize_generation_options({"word_count": 6_000_000})["word_count"] is None

    def options(words: int, depth: int = 4) -> dict:
        return {"word_count": words, "parts": ["technical"], "charts": True, "outline_depth": depth}

    cap = wiz.spec_pass_node_cap
    assert cap(None) == 60 and cap(options(500_000)) == 60  # 50 万字及以下：行为不变
    assert cap(options(1_000_000)) == 84  # 80 万 ÷（1.6 万 × 0.6）
    assert cap(options(2_000_000)) == 167
    assert cap(options(3_000_000)) == 200 == cap(options(5_000_000))  # 单次调用封顶 200 章
    assert cap(options(1_000_000, 6)) == 91  # 目录越深、正文小节占比越低，同样字数需要更多章节


def test_normalize_spec_pairs_by_position_when_titles_repeat():
    """同名小节各拿各的摘要与图表规划（此前按标题配对，同名的几节全部拿到最后一节的）。"""
    spec = wiz.normalize_spec(
        [
            {"title": "方案", "level": 1, "summary": "导语"},
            {"title": "职责分工", "level": 2, "summary": "甲的要点", "article_count": 3},
            {"title": "保障措施", "level": 2, "summary": "甲的保障", "charts": [{"type": "pie", "title": "甲图"}]},
            {"title": "实施", "level": 1, "summary": "导语二"},
            {"title": "职责分工", "level": 2, "summary": "乙的要点", "article_count": 5},
            {"title": "保障措施", "level": 2, "summary": "乙的保障", "charts": [{"type": "bar", "title": "乙图"}]},
        ]
    )
    assert [str(node["node_id"]) for node in spec] == ["1", "1.1", "1.2", "2", "2.1", "2.2"]
    assert [node["summary"] for node in spec] == ["导语", "甲的要点", "甲的保障", "导语二", "乙的要点", "乙的保障"]
    assert spec[1]["article_count"] == 3 and spec[4]["article_count"] == 5
    assert spec[2]["charts"][0]["title"] == "甲图" and spec[5]["charts"][0]["title"] == "乙图"
    # 空标题 / 非字典的项被跳过，不影响后面节点的配对
    padded = wiz.normalize_spec(
        [{"title": "甲", "level": 1}, "不是节点", {"title": "  ", "level": 1}, {"title": "乙", "level": 1, "summary": "乙的"}]
    )
    assert [node["summary"] for node in padded] == [None, "乙的"]


# ---------------------------------------------------------------- 分段扩写：纯函数


def test_splittable_leaves_stay_within_chosen_depth():
    spec = _four_level(1)  # 三级正文小节 ×6
    assert wiz.splittable_leaf_ids(spec, 4) == [str(node["node_id"]) for node in spec if node["level"] == 3]
    # 目录深度 3：三级小节已在最深层，不能再分
    assert wiz.splittable_leaf_ids(spec, 3) == []
    assert wiz.splittable_leaf_ids(spec, 6) == wiz.splittable_leaf_ids(spec, 4)


def test_plan_spec_expansion_sizes_batches_from_the_shortfall():
    spec = _four_level(2)  # 20 个节点、12 个三级正文小节，每个 16,000 字
    plan = wiz.writable_plan_words(spec)["total"]
    assert not wiz.plan_spec_expansion(spec, low=plan, depth=4)  # 不缺篇幅就不扩写
    # 缺 15 万字：每个被拆的小节多出 2 个正文小节、每个按 1.6 万字的九成（约 1.44 万）估 → 拆 6 个；一批最多 8 个
    batches = wiz.plan_spec_expansion(spec, low=plan + 150_000, depth=4)
    targets = [node_id for batch in batches for node_id in batch]
    assert len(targets) == 6 and len(batches) == 1 and len(set(targets)) == 6
    assert set(targets) <= set(wiz.splittable_leaf_ids(spec, 4))
    # 各上级章节轮流取，而不是先把一个二级小节下的两个小节都拆掉
    assert len({node_id.rsplit(".", 1)[0] for node_id in targets}) == 6
    # 缺口很大：小节不够拆时全拆，并按 8 个一批分开
    batches = wiz.plan_spec_expansion(spec, low=plan + 5_000_000, depth=4)
    assert [len(batch) for batch in batches] == [8, 4]
    # 章节余量按模型最多可能给出的 4 个子小节留足：拆 2 个也只放得下 8 个节点时只拆 2 个
    small_room = wiz.plan_spec_expansion(spec, low=plan + 5_000_000, depth=4, limit=len(spec) + 11)
    assert [node_id for batch in small_room for node_id in batch] and all(
        len(batch) <= 2 for batch in small_room
    )


def test_merge_never_exceeds_the_node_limit_on_random_outlines():
    rng = __import__("random").Random(20261209)
    for _ in range(200):
        raw, level = [], 1
        for index in range(rng.randint(4, 60)):
            level = max(1, min(4, level + rng.choice([-1, 0, 0, 0, 1])))
            raw.append({"title": f"t{index}", "level": level, "summary": "要点"})
        spec = wiz.normalize_spec(raw)
        if len(spec) < 2:
            continue
        limit = len(spec) + rng.randint(0, 6)
        candidates = [str(node["node_id"]) for node in spec if node["level"] < 4]
        expansions = {
            node_id: [
                {"title": f"{node_id}-{child}", "summary": "子小节要点"}
                for child in range(rng.randint(2, 4))
            ]
            for node_id in candidates
        }
        merged = wiz.merge_spec_expansion(spec, expansions, limit=limit)
        assert len(merged) <= limit
        # 原有章节一个不少、顺序不变；子小节紧跟各自的小节、层级深一级、编号挂在它下面
        kept = [node for node in merged if not re.search(r"-\d+$", str(node["title"]))]
        assert [node["title"] for node in kept] == [node["title"] for node in spec]
        parent = None
        for node in merged:
            if not re.search(r"-\d+$", str(node["title"])):
                parent = node
                continue
            assert node["node_id"].startswith(parent["node_id"] + ".")
            assert node["level"] == parent["level"] + 1
        assert [node["node_id"] for node in merged] == [
            node["node_id"] for node in wiz._relabel_spec_ids(merged)
        ]


def test_merge_moves_chart_plans_and_shares_the_budget():
    spec = wiz.normalize_spec(
        _raw([(1, 800, 2), (2, 1_600, 2), (3, 9_000, 3)])
    )
    spec[2]["charts"] = [{"type": "pie", "title": "占比图"}, {"type": "arch", "title": "架构图"}]
    merged = wiz.merge_spec_expansion(
        spec, {"1.1.1": [{"title": "甲", "summary": "一"}, {"title": "乙", "summary": "二"}, {"title": "丙", "summary": "三"}]}
    )
    assert [node["node_id"] for node in merged] == ["1", "1.1", "1.1.1", "1.1.1.1", "1.1.1.2", "1.1.1.3"]
    assert [node["level"] for node in merged] == [1, 2, 3, 4, 4, 4]
    # 父章节正文只是导语、不承载图：图表规划下移给子小节
    assert merged[2]["charts"] is None and merged[2]["summary"] == "要点2"
    assert [node["charts"][0]["title"] for node in merged[3:5]] == ["占比图", "架构图"]
    assert merged[5]["charts"] is None
    assert [node["summary"] for node in merged[3:]] == ["一", "二", "三"]
    # 子小节的初始预算取原小节预算的平均值（9,000 ÷ 3），且落在字段范围内
    assert all(wiz.node_budget_words(node) == 3_000 for node in merged[3:])


def test_parse_spec_expansion_keeps_only_usable_splits():
    payload = {
        "expansion": [
            {"node_id": "1.1", "children": [{"title": "1.1.1 甲方案", "summary": " 写法 "}, "title-only"]},
            {"node_id": "1.2", "children": [{"title": "唯一子小节", "summary": "只挂一个"}]},
            {"node_id": "1.3", "children": [{"title": "甲"}, {"title": " 甲 "}, {"title": "乙"}, {"title": "丙"}, {"title": "丁"}]},
            {"node_id": "9.9", "children": [{"title": "x"}, {"title": "y"}]},
            "not-a-dict",
        ]
    }
    result = wiz.parse_spec_expansion(payload, {"1.1", "1.2", "1.3"})
    assert set(result) == {"1.1", "1.3"}
    assert result["1.1"] == [{"title": "甲方案", "summary": "写法"}, {"title": "title-only", "summary": ""}]
    # 标题重复的只留一个，最多 4 个
    assert [child["title"] for child in result["1.3"]] == ["甲", "乙", "丙", "丁"]
    assert wiz.parse_spec_expansion("不是数组", {"1.1"}) == {}
    assert wiz.parse_spec_expansion([{"node_id": "1.1", "subs": ["甲", "乙"]}], {"1.1"}) == {
        "1.1": [{"title": "甲", "summary": ""}, {"title": "乙", "summary": ""}]
    }
    # 另一种常见写法：{小节编号: [子小节, …]}
    assert wiz.parse_spec_expansion({"1.1": [{"title": "甲"}, {"title": "乙"}], "9.9": [{"title": "x"}]}, {"1.1"}) == {
        "1.1": [{"title": "甲", "summary": ""}, {"title": "乙", "summary": ""}]
    }


# ---------------------------------------------------------------- 分段扩写：阶段编排


class _ExpandLLM:
    """按提示词区分调用：大纲生成返回 first / retry，扩写按请求的小节返回 children 个子小节。

    raise_on：这批里只要含有其中任意一个小节，整批调用抛错（模拟超时 / 返回不了 JSON）。
    """

    def __init__(self, *, first=None, retry=None, children=3, raise_on=(), sleep=0.0, expansion=None):
        self.first, self.retry, self.children = first, retry, children
        self.raise_on, self.sleep, self.expansion = tuple(raise_on), sleep, expansion
        self.outline_prompts: list[str] = []
        self.expand_prompts: list[str] = []

    async def generate_json(self, system_prompt, user_prompt):
        if "待细分的正文小节" not in user_prompt:
            self.outline_prompts.append(user_prompt)
            if "上一次输出篇幅不足" in user_prompt:
                return self.retry
            return self.first
        self.expand_prompts.append(user_prompt)
        if self.sleep:
            await asyncio.sleep(self.sleep)
        if any(node_id in user_prompt for node_id in self.raise_on):
            raise RuntimeError("模拟扩写调用失败")
        if self.expansion is not None:
            return self.expansion
        return [
            {"node_id": node_id, "children": [{"title": f"{node_id}子{index}", "summary": "子小节要点"} for index in range(self.children)]}
            for node_id in _ids_in_prompt(user_prompt)
        ]


def _run(coro):
    return asyncio.run(coro)


def test_expand_stage_reaches_the_word_target_and_reports_it():
    spec = _four_level(2)
    options = {"word_count": 500_000, "parts": ["technical"], "charts": True, "outline_depth": 4}
    spec, report = wiz.reconcile_spec_word_target(spec, options)
    assert report.short  # 12 个正文小节各 16,000 字，只有约 20 万
    llm = _ExpandLLM()
    merged, merged_report = _run(
        wiz.expand_spec_for_word_target(
            llm, spec, analysis={}, requirements_text="无", generation_options=options, report=report
        )
    )
    # 缺 20 多万字 → 拆 7 个小节（每个多出 2 个正文小节），一批就能装下
    assert len(llm.expand_prompts) == 1 and "「章节2」" in llm.expand_prompts[0]
    assert len(merged) == 20 + 7 * 3 and len(merged) <= wiz.SPEC_PLAN_MAX_NODES
    assert merged_report.expanded == 7 and merged_report.short is False
    assert wiz.writable_plan_words(merged)["total"] >= 400_000
    # 只拆层级低于所选目录深度的小节：子小节最深到第 4 级
    assert max(node["level"] for node in merged) == 4
    assert "把 7 个正文小节细分为子小节" in merged_report.notice
    assert merged_report.before == report.before


def test_expand_stage_keeps_outline_on_failure_timeout_or_no_time():
    options = {"word_count": 700_000, "parts": ["technical"], "charts": True, "outline_depth": 4}
    spec, report = wiz.reconcile_spec_word_target(_four_level(2), options)

    # 模型给不出可用的子小节
    _, kept = _run(
        wiz.expand_spec_for_word_target(
            _ExpandLLM(expansion=[]), spec, analysis={}, requirements_text="无",
            generation_options=options, report=report,
        )
    )
    assert kept is report
    # 两批（8 + 4）里第二批调用失败：失败的那批丢弃，第一批照常并入
    second_batch = tuple(wiz.plan_spec_expansion(spec, low=report.low, depth=4)[1])
    llm = _ExpandLLM(raise_on=second_batch)
    merged, partial = _run(
        wiz.expand_spec_for_word_target(
            llm, spec, analysis={}, requirements_text="无", generation_options=options, report=report
        )
    )
    assert len(llm.expand_prompts) == 2 and partial is not report and partial.expanded == 8
    assert len(merged) == 20 + 8 * 3
    # 剩余时间不够就不发起扩写
    llm = _ExpandLLM()
    same, kept = _run(
        wiz.expand_spec_for_word_target(
            llm, spec, analysis={}, requirements_text="无", generation_options=options,
            report=report, seconds_left=wiz.SPEC_EXPAND_TIME_RESERVE_SECONDS - 1,
        )
    )
    assert same is spec and kept is report and not llm.expand_prompts


def test_expand_stage_timeout_keeps_outline(monkeypatch):
    options = {"word_count": 500_000, "parts": ["technical"], "charts": True, "outline_depth": 4}
    spec, report = wiz.reconcile_spec_word_target(_four_level(2), options)
    monkeypatch.setattr(wiz, "SPEC_EXPAND_MAX_SECONDS", 0.05)
    llm = _ExpandLLM(sleep=3.0)
    same, kept = _run(
        wiz.expand_spec_for_word_target(
            llm, spec, analysis={}, requirements_text="无", generation_options=options, report=report
        )
    )
    assert same is spec and kept is report and len(llm.expand_prompts) == 1


def test_generate_spec_expands_when_still_short_and_keeps_the_pass_cap():
    """重排之后仍不足 → 分段扩写补齐；单次调用的章数上限仍是 60，扩写后的总数不超过规划上限。"""
    options = {"word_count": 100_000, "parts": ["technical"], "charts": True, "outline_depth": 4}
    llm = _ExpandLLM(
        first=_raw([(1, 800, 2), (2, 1_000, 1), (2, 1_000, 1)] * 2),
        retry=_raw([(1, 24_000, 8)] * 5),  # 重排是平级的，不采纳
    )
    report = wiz.SpecFitReport()
    spec = _run(
        wiz.generate_spec(
            llm, analysis={}, requirements_text="无", material_index_text="",
            generation_options=options, time_budget_seconds=300, report=report,
        )
    )
    assert len(llm.outline_prompts) == 2 and "不超过 60 个节点" in llm.outline_prompts[0]
    assert len(llm.expand_prompts) == 1 and len(spec) == 6 + 3
    assert report.word.expanded == 1 and report.word.short is False
    assert "细分为子小节" in report.word_notice and wiz.writable_plan_words(spec)["total"] >= 80_000


def test_generate_spec_skips_full_retry_once_one_pass_is_full():
    """首轮章数已不少于单次生成的章数上限（100 万字要求下是 84 章）而篇幅不足：整份重排装不下更多章节，
    直接分段扩写。"""
    options = {"word_count": 1_000_000, "parts": ["technical"], "charts": True, "outline_depth": 4}
    assert wiz.spec_pass_node_cap(options) == 84
    # 12 组「一级章 + 两个二级小节（各带两个三级正文小节）」= 84 个节点：36 个导语章节 + 48 个正文小节，
    # 正文小节预算全部到上限也只有 796,800 字，仍不足 80 万
    llm = _ExpandLLM(
        first=_raw([(1, 800, 2), (2, 800, 2), (3, 1_000, 1), (3, 1_000, 1), (2, 800, 2), (3, 1_000, 1), (3, 1_000, 1)] * 12)
    )
    report = wiz.SpecFitReport()
    spec = _run(
        wiz.generate_spec(
            llm, analysis={}, requirements_text="无", material_index_text="",
            generation_options=options, time_budget_seconds=300, report=report,
        )
    )
    assert len(llm.outline_prompts) == 1 and len(llm.expand_prompts) == 1
    assert len(spec) == 84 + 3 and report.word.short is False


def test_generate_spec_does_not_expand_beyond_chosen_depth():
    """目录深度 2 级、正文小节已在最深层：不扩写，如实告知篇幅不足。"""
    options = {"word_count": 300_000, "parts": ["technical"], "charts": True, "outline_depth": 2}
    llm = _ExpandLLM(first=_raw([(1, 800, 2), (2, 1_000, 1), (2, 1_000, 1)] * 3))
    report = wiz.SpecFitReport()
    spec = _run(
        wiz.generate_spec(
            llm, analysis={}, requirements_text="无", material_index_text="",
            generation_options=options, time_budget_seconds=300, report=report,
        )
    )
    assert not llm.expand_prompts and max(node["level"] for node in spec) == 2
    assert report.word.short is True and "达不到" in report.word_notice


# ---------------------------------------------------------------- 撰写：素材匹配分批


class _MappingLLM:
    def __init__(self, fail_on=()):
        self.prompts: list[str] = []
        self.fail_on = set(fail_on)

    async def generate_json(self, system_prompt, user_prompt):
        self.prompts.append(user_prompt)
        if len(self.prompts) - 1 in self.fail_on:
            raise RuntimeError("模拟超时")
        ids = re.findall(r"^(\d+(?:\.\d+)*): ", user_prompt, re.M)
        return {"mapping": {node_id: ["doc1#1"] for node_id in ids}}


def test_chunk_selection_batches_sections_and_survives_a_failed_batch():
    spec = wiz.normalize_spec(_raw([(1, 800, 2)] * 130))
    llm = _MappingLLM(fail_on={1})  # 三批里的第二批失败
    mapping = _run(
        wiz.select_chunks_for_sections(llm, material_entries=[("doc1", "素材.md", "索引")], spec_scope=spec)
    )
    assert len(llm.prompts) == 3
    assert [len(re.findall(r"^(\d+(?:\.\d+)*): ", prompt, re.M)) for prompt in llm.prompts] == [60, 60, 10]
    # 失败的是第二批（第 61–120 章）：这些章节没有素材可引，其余 70 章照常
    assert len(mapping) == 130 and sum(1 for refs in mapping.values() if refs) == 70
    assert mapping["60"] == ["doc1#1"] and mapping["61"] == [] and mapping["120"] == [] and mapping["121"] == ["doc1#1"]
    # 章数不多时仍是一次调用，全部章节都在这一批里
    llm = _MappingLLM()
    mapping = _run(
        wiz.select_chunks_for_sections(
            llm, material_entries=[("doc1", "素材.md", "索引")], spec_scope=spec[:60]
        )
    )
    assert len(llm.prompts) == 1 and all(refs == ["doc1#1"] for refs in mapping.values())


# ---------------------------------------------------------------- 审读：上限随章数伸缩


def test_review_limits_scale_with_chapters_but_keep_their_floors():
    assert wiz.review_findings_limit(0) == wiz.REVIEW_FINDINGS_MAX == 60
    assert wiz.review_findings_limit(20) == 60 and wiz.review_findings_limit(500) == 1_500
    assert wiz.review_revision_limit(60) == 20 == wiz.REVIEW_MAX_REVISIONS
    assert wiz.review_revision_limit(100) == 30 and wiz.review_revision_limit(500) == 150
    assert wiz.auto_fix_nodes_per_round(60) == 12 == wiz.AUTO_FIX_MAX_NODES_PER_ROUND
    assert wiz.auto_fix_nodes_per_round(500) == 100
    bulk = [{"node_id": f"1.{index}", "severity": "high", "where": "本章", "issue": "问题"} for index in range(1_000)]
    assert len(wiz.dedupe_review_findings(bulk)) == 120
    assert len(wiz.dedupe_review_findings(bulk, limit=1_500)) == 1_000


@pytest.fixture()
def review_agent(monkeypatch, tmp_path):
    """打桩审读代理：上下文与章节清单直接给定，修订换成计数用的假实现。"""
    monkeypatch.setattr(wiz, "WizardLLM", lambda **kwargs: object())

    def _make(chapters: list[dict], findings_for_batch):
        agent = wiz.BidWizardReviewAgent(task_id="task-capacity", workspace_dir=tmp_path, session_factory=None)
        agent._load_context = _async(
            {
                "task": SimpleNamespace(summary=None),
                "wizard": SimpleNamespace(id="wizard-capacity"),
                "selected": set(),
                "spec": _review_spec(len(chapters)),
                "analysis": {},
                "requirements": None,
            }
        )
        agent._load_latest_chapters = _async(chapters)
        revised: list[str] = []

        async def fake_revise(node, **kwargs):
            revised.append(str(node["node_id"]))
            return {"node_id": node["node_id"], "title": node["title"], "content": "改后", "word_count": 2}

        agent._revise_section = fake_revise
        agent.auto_fix_machine_errors = _async((chapters, [], {}))

        class _LLM:
            async def generate_json(self, system_prompt, user_prompt):
                return findings_for_batch(user_prompt)

        agent.llm = _LLM()
        return agent, revised

    return _make


def _async(value):
    async def _return(*args, **kwargs):
        return value

    return _return


def _review_spec(count: int) -> list[dict]:
    return [{"node_id": f"1.{index}", "title": f"章节{index}", "level": 2, "summary": "要点"} for index in range(1, count + 1)]


def test_review_reads_every_chapter_and_revises_more_than_20_on_a_large_draft(review_agent):
    """100 章全稿、每章都有 high 问题：清单不再封顶 60 条，单轮修订 30 章（30%），其余进入待修订。"""
    chapters = [
        {"node_id": f"1.{index}", "title": f"章节{index}", "content": f"# 1.{index} 章节{index}\n\n正文。", "word_count": 5}
        for index in range(1, 101)
    ]

    def findings(prompt: str) -> list[dict]:
        return [
            {"node_id": node_id, "severity": "high", "where": "本章", "issue": f"问题{node_id}"}
            for node_id in re.findall(r"### 章节 (\d+(?:\.\d+)*) ", prompt)
        ]

    agent, revised = review_agent(chapters, findings)
    summary = _run(agent.run())
    assert summary["chapters_total"] == 100 and summary["findings_total"] == 100
    assert len(revised) == 30 == wiz.review_revision_limit(100)
    assert summary["revision_pending_total"] == 70 and summary["auto_fix"] == {}


def test_auto_fix_rewrites_more_than_12_sections_per_round_on_a_large_draft(monkeypatch, tmp_path):
    monkeypatch.setattr(wiz, "WizardLLM", lambda **kwargs: object())
    agent = wiz.BidWizardReviewAgent(task_id="task-capacity-fix", workspace_dir=tmp_path, session_factory=None)
    count = 100
    spec = [{"node_id": "1", "title": "总章", "level": 1, "summary": "导语"}] + _review_spec(count)
    sections = [
        {
            "node_id": f"1.{index}",
            "title": f"章节{index}",
            "content": "# 1.%d 章节%d\n\n| 项目 | （请补充） |\n| --- | --- |" % (index, index),
            "word_count": 20,
            "article_count": 2,
            "text_count": 400,
        }
        for index in range(1, count + 1)
    ]
    fixed = "# 标题\n\n正文已经补全，不再有占位内容。"
    revised: list[str] = []

    async def fake_revise(node, **kwargs):
        revised.append(str(node["node_id"]))
        return {"node_id": node["node_id"], "title": node["title"], "content": fixed, "word_count": 20}

    agent._revise_section = fake_revise
    final, checks, info = _run(
        agent.auto_fix_machine_errors(spec=spec, requirements=None, analysis=None, sections=sections)
    )
    # 每轮最多改写两成章节（100 章 → 20 章），三轮共 60 章；此前每轮固定 12 章
    assert info["rounds"] == 3 and len(revised) == 60
    assert revised[:20] == [f"1.{index}" for index in range(1, 21)]
    assert info["remaining_errors"] == 40 and len(final) == count


def test_auto_fix_reports_zero_remaining_when_renumbering_alone_clears_errors(monkeypatch, tmp_path):
    """图表重号由确定性重排清零（没有进入模型修订轮）时，摘要里的「剩余 error 数」也必须是 0——
    此前这个分支原样返回初始计数（预发布 130 章的任务：初始 6 条、重排后 0 条，摘要却写剩余 6 条）。"""
    monkeypatch.setattr(wiz, "WizardLLM", lambda **kwargs: object())
    agent = wiz.BidWizardReviewAgent(task_id="task-renumber-only", workspace_dir=tmp_path, session_factory=None)
    spec = [{"node_id": "1", "title": "总章", "level": 1, "summary": "导语"},
            {"node_id": "1.1", "title": "甲", "level": 2, "summary": "甲"}, {"node_id": "1.2", "title": "乙", "level": 2, "summary": "乙"}]
    body = "\n\n| 项目 | 指标 |\n| --- | --- |\n| 甲 | 乙 |\n\n表1-1 参数表\n"
    sections = [
        {"node_id": "1", "title": "总章", "content": "# 1 总章\n\n导语。", "word_count": 5, "article_count": 2, "text_count": 400},
        {"node_id": "1.1", "title": "甲", "content": "# 1.1 甲" + body, "word_count": 20, "article_count": 2, "text_count": 400},
        {"node_id": "1.2", "title": "乙", "content": "# 1.2 乙" + body, "word_count": 20, "article_count": 2, "text_count": 400},
    ]
    agent._revise_section = _async(AssertionError("不应调用模型修订"))
    agent._persist_section_content = _async(None)  # 重排后的回写不连库
    final, checks, info = _run(agent.auto_fix_machine_errors(spec=spec, requirements=None, analysis=None, sections=sections))
    assert info["initial_errors"] == 1 and info["rounds"] == 0  # 第二处「表1-1」与第一章重号
    assert info["remaining_errors"] == 0 and not [item for item in checks if item["severity"] == "error"]
    assert info["renumbered_captions"] >= 1 and len(final) == 3


# ---------------------------------------------------------------- 机检条数


def test_draft_checks_report_errors_beyond_the_30th_section():
    def section(index: int, broken: bool) -> dict:
        content = "# 3.%d 章节%d\n\n正文内容。" % (index, index)
        if broken:
            content += "\n\n| 项目 | （请补充） |\n| --- | --- |"
        return {"node_id": f"3.{index}", "title": f"章节{index}", "content": content, "word_count": 30}

    spec_ids = {"3"} | {f"3.{index}" for index in range(1, 81)}
    sections = [section(index, index > 40) for index in range(1, 81)]
    checks = doc_checks.draft_checks(sections, outline_ids=spec_ids)
    errors = [item for item in checks if item["severity"] == "error"]
    assert len(errors) == 40 and errors[-1]["node_id"] == "3.80"  # 此前全稿封顶 30 条
    # 章数不多时仍是 30 条
    small = [section(index, True) for index in range(1, 41)]
    small_ids = {"3"} | {f"3.{index}" for index in range(1, 41)}
    assert len([item for item in doc_checks.draft_checks(small, outline_ids=small_ids) if item["severity"] == "error"]) == 30


def test_planned_chart_errors_scale_with_sections():
    sections = [
        {"node_id": f"2.{index}", "title": "节", "content": "# 节\n\n正文。", "word_count": 5}
        for index in range(1, 101)
    ]
    planned = {f"2.{index}": [{"type": "pie", "title": "图"}] for index in range(1, 101)}
    issues = doc_checks.planned_chart_issues(sections, planned)
    assert len(issues) == 25 and issues[0]["severity"] == "error"  # 此前固定 12 条


def test_assemble_checks_limit_defaults_to_20_and_can_be_raised():
    headings = "\n\n".join(f"# 标题{index}\n\n正文" for index in range(30))
    assert len(doc_checks.assemble_checks(headings)) == 20
    assert len(doc_checks.assemble_checks(headings, limit=40)) == 30


# ---------------------------------------------------------------- 运行时限


def test_write_runtime_scales_with_sections_up_to_500():
    runtime = wizard_tasks.bid_wizard_write_runtime_seconds
    assert runtime(1) == runtime(60) == 6_600  # 60 章以内：仍是 110 分钟
    assert runtime(120) == 6_600 + 180 * 60 and runtime(500) == 85_800
    assert runtime(900) == runtime(500)  # 最多按 500 章取
    assert runtime(None) == runtime(0) == 85_800  # 没有章数信息时按上限等，宁多等不误杀


def test_watchdog_judges_each_write_task_by_its_own_runtime():
    """计费对账看门狗：几百章的任务跑到第 3 小时还在时限内，不能按 110 分钟的旧时限判成卡死。"""
    from datetime import datetime, timedelta, timezone

    now = datetime(2026, 12, 9, 8, 0, tzinfo=timezone.utc)
    grace = 600
    overdue = wizard_tasks.bid_wizard_write_overdue
    assert not overdue(now - timedelta(seconds=6_600 + grace - 60), 60, now=now, grace_seconds=grace)
    assert overdue(now - timedelta(seconds=6_600 + grace + 60), 60, now=now, grace_seconds=grace)
    assert not overdue(now - timedelta(hours=3), 500, now=now, grace_seconds=grace)
    assert overdue(now - timedelta(seconds=85_800 + grace + 60), 500, now=now, grace_seconds=grace)
    assert not overdue(None, 60, now=now, grace_seconds=grace)

    from backend.celery_app import celery_app

    limits = celery_app.conf.task_annotations["backend.tasks.bid_wizard_tasks.run_bid_wizard_write"]
    assert limits["soft_time_limit"] > wizard_tasks.BID_WIZARD_WRITE_MAX_RUNTIME_SECONDS
    assert limits["time_limit"] > limits["soft_time_limit"]
