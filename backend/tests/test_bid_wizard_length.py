"""篇幅口径 / 大纲字数对账 / 撰写续写 / 全稿字数核对（2026-12-09 生产复盘引入）。

复盘事实：要求 50 万字的任务只写出 62%（父章节预算计入规划却只写导语；单章产出随预算大幅
浮动），要求 100 万字的大纲只规划出 32% 且确认前无任何提示。这里固化：

  - 篇幅口径：图表数据源不计入字数；可写篇幅 = 正文小节预算 + 父章节导语上限（与前端
    writablePlanWords 的层级判定等价）
  - 对账：只在可写篇幅不足时按同一倍数上调正文小节预算，不越字段范围、不动父章节；
    调到上限仍不足要如实记录并在说明里告诉用户
  - 续写：只有正文小节且初稿明显不足才续写；续写失败或模型判定无需续写时保留初稿
  - generate_spec 的接线：不足时对账、有余量时重排一次、重排结果不劣才采纳
"""

import random

import pytest

import backend.agent.bid_wizard_agent as wiz

_TARGET = {"word_count": 100_000, "parts": ["technical"], "charts": True, "outline_depth": 4}


def _spec(budgets: list[tuple[int, int, int | None]]) -> list[dict]:
    """按 (level, 预算, 段数) 列表生成规范化大纲；预算平分到段数×每段字数。"""
    raw = []
    for index, (level, budget, article) in enumerate(budgets):
        article = article or 2
        raw.append(
            {
                "title": f"章节{index}",
                "level": level,
                "summary": "摘要",
                "article_count": article,
                "text_count": max(100, budget // article),
            }
        )
    return wiz.normalize_spec(raw)


def _parents_by_level(spec: list[dict]) -> set[str]:
    """前端 writablePlanWords 的判定：紧随其后的节点层级更深即为父章节。"""
    return {
        str(node["node_id"])
        for index, node in enumerate(spec)
        if index + 1 < len(spec) and int(spec[index + 1]["level"]) > int(node["level"])
    }


# ---------------------------------------------------------------- 篇幅口径


def test_visible_word_count_excludes_chart_payload_but_keeps_tables():
    content = (
        "# 1.1 标题\n\n正文一段。\n\n| 列一 | 列二 |\n|---|---|\n| 甲 | 乙 |\n\n"
        "```bidfig\n{\"kind\":\"pie\",\"title\":\"图\",\"data\":[1,2,3]}\n```\n\n结尾段。\n"
    )
    assert wiz.visible_word_count(content) == len("#1.1标题正文一段。|列一|列二||---|---||甲|乙|结尾段。")
    assert wiz.visible_word_count("") == 0
    # 围栏没闭合：其后内容属于数据源，不计入
    assert wiz.visible_word_count("正文\n```bidfig\n{\"a\": 1}\n") == 2


def test_writable_plan_counts_parents_at_intro_cap():
    spec = _spec([(1, 16_000, 8), (2, 2_400, 2), (2, 16_000, 8), (1, 3_000, 2), (2, 3_000, 2)])
    plan = wiz.writable_plan_words(spec)
    # 两个父章节按导语上限 800 字计，而不是各自的 16,000 / 3,000
    assert plan == {
        "leaf_words": 2_400 + 16_000 + 3_000,
        "intro_words": 800 + 800,
        "total": 21_400 + 1_600,
        "leaf_count": 3,
        "parent_count": 2,
    }
    # 全部是叶子时，可写篇幅就是预算之和
    flat = _spec([(1, 2_000, 1), (1, 3_000, 1)])
    assert wiz.writable_plan_words(flat)["total"] == 5_000


def test_writable_plan_matches_frontend_level_rule_on_random_outlines():
    """后端按编号前缀判父子，前端按「下一行层级更深」判父子：规范化大纲上两者必须一致。"""
    rng = random.Random(20261209)
    for _ in range(300):
        raw, level = [], 1
        for index in range(rng.randint(1, 40)):
            level = max(1, min(4, level + rng.choice([-1, 0, 0, 0, 1])))
            raw.append({"title": f"t{index}", "level": level,
                        "article_count": rng.randint(1, 8), "text_count": rng.randint(100, 3_000)})
        spec = wiz.normalize_spec(raw)
        if not spec:
            continue
        parents = _parents_by_level(spec)
        assert wiz.spec_leaf_ids(spec) == {str(n["node_id"]) for n in spec} - parents
        expected = sum(
            wiz.chapter_intro_budget(n) if str(n["node_id"]) in parents else wiz.node_budget_words(n)
            for n in spec
        )
        assert wiz.writable_plan_words(spec)["total"] == expected


def test_max_writable_words_follows_leaf_share_by_depth():
    cap = wiz.LEAF_BUDGET_MAX
    # 2026-12-09 规划章数上限自 60 扩到 500（分段扩写后允许的总章数），估算随之放大
    assert wiz.max_writable_words(2) == int(500 * 0.80 * cap)
    assert wiz.max_writable_words(4) == int(500 * 0.60 * cap)
    assert wiz.max_writable_words(4) > wiz.max_writable_words(6)
    # 上限要能落成「段数 × 每段字数」且在字段范围内，否则对账时永远调不到
    node = wiz._set_node_budget({"article_count": 7, "text_count": 600}, cap)
    assert wiz.node_budget_words(node) == cap
    assert 1 <= node["article_count"] <= 8 and node["text_count"] <= 3_000


# ---------------------------------------------------------------- 字数对账


def test_reconcile_leaves_outline_untouched_when_within_target():
    spec = _spec([(1, 800, 2), (2, 20_000, 8), (2, 20_000, 8), (2, 20_000, 8), (2, 20_000, 8), (2, 20_000, 8)])
    new, report = wiz.reconcile_spec_word_target(spec, _TARGET)
    assert new is spec
    assert report.scaled == 0 and report.short is False and report.notice == ""


def test_reconcile_scales_only_leaves_within_field_bounds():
    spec = _spec([(1, 16_000, 8)] + [(2, 4_000, 2)] * 8)
    new, report = wiz.reconcile_spec_word_target(spec, _TARGET)
    assert report.scaled == 8 and report.short is False
    assert report.after["total"] >= report.low == 80_000
    for before, after in zip(spec, new):
        is_leaf = str(before["node_id"]) in wiz.spec_leaf_ids(spec)
        if not is_leaf:
            assert after == before  # 父章节原样保留
        else:
            assert 1 <= after["article_count"] <= 8 and 100 <= after["text_count"] <= 3_000
            assert wiz.node_budget_words(after) > wiz.node_budget_words(before)
            assert wiz.node_budget_words(after) <= wiz.LEAF_BUDGET_MAX
    # 节点顺序、标题、层级不变
    assert [(n["node_id"], n["title"], n["level"]) for n in new] == [
        (n["node_id"], n["title"], n["level"]) for n in spec
    ]


def test_reconcile_reports_short_when_even_cap_is_not_enough():
    spec = _spec([(1, 800, 2), (2, 5_000, 8)] * 10)
    new, report = wiz.reconcile_spec_word_target(spec, dict(_TARGET, word_count=1_000_000))
    assert report.short is True and report.scaled == 10
    assert report.after["leaf_words"] == 10 * wiz.LEAF_BUDGET_MAX
    assert "写满后全稿约" in report.notice and "100 万字" in report.notice
    assert "可以调低字数要求" in report.notice


def test_reconcile_without_word_target_is_noop():
    spec = _spec([(1, 800, 2), (2, 5_000, 8)])
    new, report = wiz.reconcile_spec_word_target(spec, {"parts": ["technical"]})
    assert new is spec and report.notice == "" and report.target == 0


def test_reconcile_never_scales_down_an_overlong_outline():
    spec = _spec([(1, 800, 2), (2, 24_000, 8), (2, 24_000, 8), (2, 24_000, 8), (2, 24_000, 8)])
    new, report = wiz.reconcile_spec_word_target(spec, dict(_TARGET, word_count=10_000))
    assert new is spec and report.scaled == 0 and report.short is False


def test_set_node_budget_stays_in_bounds_and_not_above_target():
    for article in range(1, 9):
        for words in (100, 333, 2_400, 11_999, 12_000, 12_001):
            node = wiz._set_node_budget({"article_count": article, "text_count": 620}, words)
            assert 1 <= node["article_count"] <= 8 and 100 <= node["text_count"] <= 3_000
            assert wiz.node_budget_words(node) <= max(words, 100)
            assert wiz.node_budget_words(node) >= words - 8


def test_scale_leaf_budgets_invariants_on_random_outlines():
    """上调后：可写篇幅达到目标，或每个正文小节都到上限；只动正文小节；不越字段范围。"""
    rng = random.Random(1209)
    for _ in range(400):
        raw, level = [], 1
        for index in range(rng.randint(1, 30)):
            level = max(1, min(5, level + rng.choice([-1, 0, 0, 1])))
            raw.append({"title": f"t{index}", "level": level,
                        "article_count": rng.randint(1, 8), "text_count": rng.randint(100, 3_000)})
        spec = wiz.normalize_spec(raw)
        if not spec:
            continue
        leaves = wiz.spec_leaf_ids(spec)
        before = wiz.writable_plan_words(spec)
        reachable = sum(
            max(wiz.node_budget_words(n), wiz.LEAF_BUDGET_MAX) if str(n["node_id"]) in leaves
            else wiz.chapter_intro_budget(n)
            for n in spec
        )
        floor_total = rng.randint(1, 400_000)
        new, stats = wiz.scale_leaf_budgets(spec, floor_total)
        after = wiz.writable_plan_words(new)
        assert after["total"] >= min(floor_total, reachable)
        if floor_total <= before["total"]:
            assert stats == {"scaled": 0, "raised": 0} and after == before
            continue
        assert stats["raised"] == after["total"] - before["total"]
        for old, node in zip(spec, new):
            if str(old["node_id"]) not in leaves:
                assert node == old
                continue
            assert 1 <= node["article_count"] <= 8 and 100 <= node["text_count"] <= 3_000
            assert wiz.node_budget_words(node) <= max(wiz.LEAF_BUDGET_MAX, wiz.node_budget_words(old))
            assert wiz.node_budget_words(node) >= wiz.node_budget_words(old)
        assert stats["scaled"] == sum(
            1 for old, node in zip(spec, new)
            if str(old["node_id"]) in leaves and wiz.node_budget_words(node) > wiz.node_budget_words(old)
        )


def test_word_target_check_only_below_tolerance():
    assert wiz.word_target_check(100_000, 80_000) is None
    assert wiz.word_target_check(0, 1_000) is None
    item = wiz.word_target_check(100_000, 62_400)
    assert item["type"] == "word_target_short" and item["severity"] == "warning" and item["node_id"] == ""
    assert "62%" in item["detail"] and "10 万字" in item["detail"]


# ---------------------------------------------------------------- 撰写续写


def test_should_continue_section_thresholds(monkeypatch):
    monkeypatch.delenv("BID_WIZARD_SECTION_CONTINUE_RATIO", raising=False)
    assert wiz.should_continue_section(5_000, 10_000) is True
    assert wiz.should_continue_section(7_000, 10_000) is False  # 正好到 70%
    assert wiz.should_continue_section(6_900, 10_000) is True
    assert wiz.should_continue_section(500, 1_999) is False  # 预算太小的章节不续写
    assert wiz.should_continue_section(500, 1_900) is False  # 预算太小的章节不续写
    monkeypatch.setenv("BID_WIZARD_SECTION_CONTINUE_RATIO", "0")
    assert wiz.should_continue_section(1_000, 10_000) is False
    monkeypatch.setenv("BID_WIZARD_SECTION_CONTINUE_RATIO", "0.9")
    assert wiz.should_continue_section(8_000, 10_000) is True


def test_append_continuation_joins_and_trims_whole_paragraphs():
    body = "第一段。\n\n第二段。"
    assert wiz.append_continuation(body, "续写段。") == "第一段。\n\n第二段。\n\n续写段。"
    # 放不下时按空行整段裁掉，不截断半句话
    addition = "\n\n".join(f"第{i}段。" + "长" * 900 for i in range(40))
    limit = 5_000
    joined = wiz.append_continuation(body, addition, limit=limit)
    assert len(joined) <= limit and joined.endswith("长")
    assert 0 < joined.count("段。") < 40
    # 裁完会留下半截围栏时放弃续写：最后一个可裁的空行落在围栏内部（围栏尚未闭合）
    fenced = "甲" * 3_000 + "\n\n```bidfig\n" + "乙" * 1_500 + "\n\n" + "丙" * 2_000
    assert wiz.append_continuation(body, fenced, limit=5_000) == body
    # 围栏完整闭合时正常保留：裁剪点落在围栏闭合之后
    closed = "甲" * 3_000 + "\n\n```bidfig\n{}\n```\n\n" + "乙" * 1_500 + "\n\n" + "丙" * 2_000
    joined_fenced = wiz.append_continuation(body, closed, limit=5_000)
    assert joined_fenced != body and joined_fenced.count("```") == 2
    # 一段都放不下时原样返回
    assert wiz.append_continuation(body, "长" * 10_000, limit=5_000) == body


class _FakeLLM:
    def __init__(self, replies: list[str]):
        self.replies = list(replies)
        self.calls: list[tuple[str, str]] = []

    async def generate(self, system_prompt: str, user_prompt: str) -> str:
        self.calls.append((system_prompt, user_prompt))
        if not self.replies:
            raise AssertionError("unexpected extra LLM call")
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply


def _make_agent(monkeypatch, tmp_path, replies):
    fake = _FakeLLM(replies)
    monkeypatch.setattr(wiz, "WizardLLM", lambda **kwargs: fake)
    agent = wiz.BidWizardWriteAgent(task_id="t-length", workspace_dir=tmp_path, session_factory=None)

    async def noop_set_status(node_id, **fields):
        return None

    agent._set_section_status = noop_set_status
    return agent, fake


_SHORT_DRAFT = "初稿内容。\n\n" + "这一段是初稿已经写好的正文，包含具体的做法和指标。" * 30  # 约 700 字
_ADEQUATE_DRAFT = "正文。\n\n" + "这一段是已经写好的正文，包含具体的做法、指标和对应关系。" * 150  # 约 4,000 字
_ADDITION = "#### 补充的小节\n\n" + "续写补充的是初稿没有展开的内容：异常情形的应对步骤、职责分工与时限。" * 12


def _run_section(agent, node, spec, intro_children=None):
    import asyncio

    return asyncio.run(
        agent._generate_section(
            node,
            analysis={"project_name": "测试项目"},
            requirements_text="无",
            spec=spec,
            material_refs=[],
            prev_sections=[],
            charts_enabled=False,
            intro_children=intro_children,
            fig_mode="bidfig",
            score_items_text="",
        )
    )


def test_section_short_draft_is_continued(monkeypatch, tmp_path):
    agent, fake = _make_agent(monkeypatch, tmp_path, [_SHORT_DRAFT, _ADDITION])
    spec = _spec([(1, 8_000, 8)])
    result = _run_section(agent, spec[0], spec)
    assert len(fake.calls) == 2
    assert result["continued"] is True
    assert result["word_count"] > result["first_draft_words"] + 200
    assert "补充的小节" in result["content"] and "初稿内容。" in result["content"]
    # 续写提示词点名缺口并带上初稿
    assert "还缺约" in fake.calls[1][1] and "初稿内容。" in fake.calls[1][1]


def test_section_adequate_draft_is_not_continued(monkeypatch, tmp_path):
    agent, fake = _make_agent(monkeypatch, tmp_path, [_ADEQUATE_DRAFT])
    spec = _spec([(1, 5_000, 5)])
    result = _run_section(agent, spec[0], spec)
    assert len(fake.calls) == 1 and result["continued"] is False


def test_section_continue_failure_keeps_first_draft(monkeypatch, tmp_path):
    agent, fake = _make_agent(monkeypatch, tmp_path, [_SHORT_DRAFT, RuntimeError("timeout")])
    spec = _spec([(1, 8_000, 8)])
    result = _run_section(agent, spec[0], spec)
    assert result["continued"] is False
    # 没有续写正文：成稿字数 = 初稿字数 + 标题行
    heading = result["content"].splitlines()[0].replace(" ", "")
    assert result["word_count"] == result["first_draft_words"] + len(heading)
    assert "初稿内容。" in result["content"]


def test_section_parent_intro_is_never_continued(monkeypatch, tmp_path):
    agent, fake = _make_agent(monkeypatch, tmp_path, ["本章导语，概述定位与安排。"])
    spec = _spec([(1, 16_000, 8), (2, 2_000, 2)])
    result = _run_section(agent, spec[0], spec, intro_children=[spec[1]["title"]])
    assert len(fake.calls) == 1 and result["continued"] is False


def test_section_declined_continuation_is_not_appended(monkeypatch, tmp_path):
    agent, fake = _make_agent(monkeypatch, tmp_path, [_SHORT_DRAFT, "（本章内容已完整，无需续写）"])
    spec = _spec([(1, 8_000, 8)])
    result = _run_section(agent, spec[0], spec)
    assert len(fake.calls) == 2 and result["continued"] is False
    assert "无需续写" not in result["content"]


def test_section_continue_env_switch(monkeypatch, tmp_path):
    monkeypatch.setenv("BID_WIZARD_SECTION_CONTINUE_RATIO", "0")
    agent, fake = _make_agent(monkeypatch, tmp_path, [_SHORT_DRAFT])
    spec = _spec([(1, 8_000, 8)])
    result = _run_section(agent, spec[0], spec)
    assert len(fake.calls) == 1 and result["continued"] is False


def test_short_section_check_uses_seventy_percent():
    from backend.agent.bid_doc_checks import draft_checks

    sections = [
        {"node_id": "1", "title": "小节", "content": "## 1 小节\n\n" + "字" * 650,
         "word_count": 655, "article_count": 5, "text_count": 200},  # 规划 1,000 字，65%
        {"node_id": "2", "title": "够长", "content": "## 2 够长\n\n" + "字" * 720,
         "word_count": 725, "article_count": 5, "text_count": 200},  # 72%
    ]
    short = [i for i in draft_checks(sections) if i["type"] == "short_section"]
    assert [i["node_id"] for i in short] == ["1"] and short[0]["severity"] == "warning"


# ---------------------------------------------------------------- generate_spec 接线


def _raw(levels_and_budgets):
    return [
        {"title": f"章节{index}", "level": level, "summary": "摘要",
         "article_count": article, "text_count": max(100, budget // article), "charts": []}
        for index, (level, budget, article) in enumerate(levels_and_budgets)
    ]


class _OutlineLLM:
    """按提示词内容区分轮次：带「篇幅不足」追加说明的那一次返回 retry_outline。

    分段扩写（2026-12-09 章节上限扩到 500）的调用单独记在 expansion_prompts 里、返回 expansion
    （缺省空结果＝没有可细分的子小节，大纲保持扩写前），不与大纲生成的轮次混计。
    """

    def __init__(self, first, retry=None, expansion=None):
        self.first, self.retry_outline, self.prompts = first, retry, []
        self.expansion, self.expansion_prompts = expansion, []

    async def generate_json(self, system_prompt, user_prompt):
        if "待细分的正文小节" in user_prompt:
            self.expansion_prompts.append(user_prompt)
            return [] if self.expansion is None else self.expansion
        self.prompts.append(user_prompt)
        if "上一次输出篇幅不足" in user_prompt:
            assert self.retry_outline is not None, "不应发起篇幅重排"
            return self.retry_outline
        return self.first


def _run_generate(llm, options):
    import asyncio

    report = wiz.SpecFitReport()
    spec = asyncio.run(
        wiz.generate_spec(
            llm, analysis={}, requirements_text="无", material_index_text="",
            generation_options=options, time_budget_seconds=300, report=report,
        )
    )
    return spec, report


def test_generate_spec_adopts_larger_outline_from_word_retry():
    llm = _OutlineLLM(
        first=_raw([(1, 800, 2), (2, 1_000, 1), (2, 1_000, 1)] * 2),
        retry=_raw([(1, 800, 2), (2, 24_000, 8), (2, 24_000, 8), (2, 24_000, 8)] * 2),
    )
    spec, report = _run_generate(llm, _TARGET)
    assert len(llm.prompts) == 2 and len(spec) == 8
    assert report.word_notice == "" and report.word.short is False
    assert wiz.writable_plan_words(spec)["total"] >= 80_000


def test_generate_spec_keeps_outline_when_retry_is_flat():
    llm = _OutlineLLM(
        first=_raw([(1, 800, 2), (2, 1_000, 1), (2, 1_000, 1)] * 2),
        retry=_raw([(1, 24_000, 8)] * 5),  # 全部一级 = 平级劣化
    )
    spec, report = _run_generate(llm, _TARGET)
    assert len(llm.prompts) == 2 and len(spec) == 6
    assert report.word.scaled == 4 and report.word.short is True
    assert "达不到" in report.word_notice


def test_generate_spec_skips_word_retry_when_nodes_already_at_plan_cap():
    llm = _OutlineLLM(
        first=_raw([(1, 800, 2), (2, 1_000, 1), (2, 1_000, 1)] * 20),  # 60 个节点，可写篇幅 5.6 万
    )
    spec, report = _run_generate(llm, _TARGET)
    assert len(llm.prompts) == 1 and len(spec) == 60
    assert report.word.scaled == 40 and report.word.short is False  # 40 × 12,000 已过 80,000


def test_generate_spec_word_retry_cannot_exceed_plan_node_cap():
    """真实模型实测：只要求「增加正文小节」时重排会把 54 章膨胀到 119 章。重排是单次调用的整份重写，
    结果必须按单次调用的章数上限取舍（规划上限扩到 500 之后多出来的篇幅由分段扩写补齐）。"""
    llm = _OutlineLLM(
        first=_raw([(1, 800, 2), (2, 1_000, 1), (2, 1_000, 1)] * 2),
        retry=_raw([(1, 800, 2), (2, 16_000, 8), (2, 16_000, 8)] * 34),  # 102 个节点
    )
    spec, report = _run_generate(llm, _TARGET)
    assert len(llm.prompts) == 2 and not llm.expansion_prompts
    assert len(spec) == wiz.SPEC_PASS_MAX_NODES
    assert f"章节总数仍不超过 {wiz.SPEC_PASS_MAX_NODES} 个" in llm.prompts[1]
    assert report.word.short is False and report.word.llm_retried is True


def test_generate_spec_without_word_target_never_retries_for_length():
    llm = _OutlineLLM(first=_raw([(1, 800, 2), (2, 1_000, 1), (2, 1_000, 1)] * 2))
    spec, report = _run_generate(llm, {"parts": ["technical"], "charts": True})
    assert len(llm.prompts) == 1 and report.word_notice == ""


def test_generate_spec_prompt_tells_model_parents_do_not_count():
    llm = _OutlineLLM(first=_raw([(1, 800, 2), (2, 20_000, 5), (2, 20_000, 5)] * 2))
    _run_generate(llm, _TARGET)
    assert "含子节的父章节只写一段章首导语，不计入总字数" in llm.prompts[0]


# ---------------------------------------------------------------- 质检修订后的篇幅回补


def _restore_setup(monkeypatch, tmp_path, *, continue_impl):
    """打桩的 review agent：_revise_section 把 1.1 改短（去掉失效引用），continue_section 用可编程假实现。"""
    monkeypatch.setattr(wiz, "WizardLLM", lambda **kwargs: object())
    agent = wiz.BidWizardReviewAgent(task_id="task-restore-test", workspace_dir=tmp_path, session_factory=None)
    spec = _spec([(1, 800, 2), (2, 16_000, 8), (2, 16_000, 8)])
    calls: list[dict] = []

    async def fake_revise(node, *, current_content, node_findings, **kwargs):
        calls.append({"revise": node["node_id"]})
        short = "## 修订后的正文\n\n" + "修订时压缩了的正文内容。" * 500  # 约 6,000 字，不足 16,000 的 70%
        return {"node_id": node["node_id"], "title": node["title"], "content": short,
                "word_count": wiz.visible_word_count(short), "article_count": 8, "text_count": 2_000}

    async def fake_continue(llm, node, **kwargs):
        calls.append({"continue": node["node_id"], "draft_words": wiz.visible_word_count(kwargs["draft"])})
        return continue_impl(node["node_id"])

    persisted: list[dict] = []

    async def fake_persist(item, content):
        persisted.append({"node_id": item["node_id"], "content": content})

    agent._revise_section = fake_revise
    agent._persist_section_content = fake_persist
    monkeypatch.setattr(wiz, "continue_section", fake_continue)
    long_body = "正文内容。" * 2_400  # 约 12,000 字，达到 16,000 的 75%
    sections = [
        {"node_id": "1", "title": spec[0]["title"], "content": "# 大章\n\n本章导语。", "word_count": 6,
         "article_count": 1, "text_count": 400},
        # 1.1 带失效的章节引用 → 机检 error → 被修订 → 修订后偏短 → 应回补
        {"node_id": "1.1", "title": spec[1]["title"], "content": "## 1.1\n\n" + long_body + "\n\n详见 9.9 节。",
         "word_count": 12_000, "article_count": 8, "text_count": 2_000},
        # 1.2 本来就偏短但没有 error → 没被修订 → 不在回补范围
        {"node_id": "1.2", "title": spec[2]["title"], "content": "## 1.2\n\n本来就短的正文。" * 100,
         "word_count": 1_000, "article_count": 8, "text_count": 2_000},
    ]
    return agent, spec, sections, calls, persisted


_RESTORE_ADDITION = "#### 回补的小节\n\n" + "回补的是修订时压缩掉的内容：具体做法、参数指标与对应的安排。" * 30


def test_auto_fix_restores_length_of_revised_short_sections(monkeypatch, tmp_path):
    import asyncio

    agent, spec, sections, calls, persisted = _restore_setup(
        monkeypatch, tmp_path, continue_impl=lambda node_id: _RESTORE_ADDITION
    )
    final, checks, info = asyncio.run(
        agent.auto_fix_machine_errors(spec=spec, requirements={}, analysis={}, sections=sections)
    )
    assert info["length_restored"] == ["1.1"]
    continue_calls = [c for c in calls if "continue" in c]
    assert [c["continue"] for c in continue_calls] == ["1.1"]
    assert continue_calls[0]["draft_words"] < 16_000 * 0.7  # 是按修订后的篇幅判断的
    assert info["remaining_errors"] == 0
    restored = next(item for item in final if item["node_id"] == "1.1")
    # 修订后约 6,000 字，回补后应明显增加，且续写接在修订稿的正文后面
    assert restored["word_count"] > 6_000 + 500 and "回补的小节" in restored["content"]
    assert restored["content"].startswith("## 修订后的正文")  # 标题行保留，续写接在正文后面
    assert [p["node_id"] for p in persisted] == ["1.1"]
    untouched = next(item for item in final if item["node_id"] == "1.2")
    assert untouched["content"] == sections[2]["content"]


def test_auto_fix_restore_keeps_revised_content_when_nothing_to_add(monkeypatch, tmp_path):
    import asyncio

    agent, spec, sections, calls, persisted = _restore_setup(
        monkeypatch, tmp_path, continue_impl=lambda node_id: ""
    )
    final, _, info = asyncio.run(
        agent.auto_fix_machine_errors(spec=spec, requirements={}, analysis={}, sections=sections)
    )
    assert info["length_restored"] == [] and persisted == []
    assert "修订后的正文" in next(item for item in final if item["node_id"] == "1.1")["content"]


def test_auto_fix_restore_failure_does_not_break_auto_fix(monkeypatch, tmp_path):
    import asyncio

    def boom(node_id):
        raise RuntimeError("continue timeout")

    agent, spec, sections, calls, persisted = _restore_setup(monkeypatch, tmp_path, continue_impl=boom)
    final, checks, info = asyncio.run(
        agent.auto_fix_machine_errors(spec=spec, requirements={}, analysis={}, sections=sections)
    )
    assert info["length_restored"] == [] and info["fixed_total"] >= 1
    assert any(c["type"] == "short_section" and c["node_id"] == "1.1" for c in checks)


def test_revise_spec_reconciles_word_target():
    import asyncio

    current = _spec([(1, 800, 2)] + [(2, 4_000, 2)] * 5)

    class _ReviseLLM:
        async def generate_json(self, system_prompt, user_prompt):
            return _raw([(1, 800, 2)] + [(2, 4_000, 2)] * 5)

    report = wiz.SpecFitReport()
    spec = asyncio.run(
        wiz.revise_spec(
            _ReviseLLM(), current_spec=current, instruction="调整措辞",
            generation_options=dict(_TARGET, word_count=40_000), analysis={}, report=report,
        )
    )
    assert report.word.scaled == 5 and report.word_notice.startswith("大纲篇幅偏短")
    assert wiz.writable_plan_words(spec)["total"] >= 32_000
