"""官方方案列表的模糊检索（任务 40）：归一与切词、容忍度、带权近似匹配、相关性排序、部分命中、高亮区间。

``fuzzy_span`` 另外与一份朴素的全矩阵动态规划对拍：随机小样本上代价要一致，返回的区间单独重算代价相同、
再去头去尾就对不上（区间是最短的那一个）。
"""

from __future__ import annotations

import random

import pytest

from backend.services import blind_check_scheme_search as m

pytestmark = pytest.mark.unit

HARD, SKIP = m.HARD, m.SKIP


# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------

def doc(key: str, **fields: str) -> m.SearchDoc:
    return m.SearchDoc(key, fields)


def ids(outcome: m.SearchOutcome) -> list[str]:
    return [item.key for item in outcome.items]


def reference(pattern: str, text: str, budget: m.Budget, fixed_end: bool = False) -> int | None:
    """朴素的全矩阵动态规划：不看上限、不提前退出，最后再筛。没有漏打——多打的字只在 find_term 里去掉开头 / 结尾。"""
    size, length = len(pattern), len(text)
    if not size or length < size:
        return None
    hard_max = min(budget.hard, max(size - 1, 0))
    infinity = 10 ** 9
    dp = [[[infinity] * (length + 1) for _ in range(size + 1)] for _ in range(hard_max + 1)]
    for column in range(length + 1):
        dp[0][0][column] = 0  # 一个词字都没对上：出现在哪里开始都不花跳字
    for hard in range(hard_max + 1):
        for row in range(size + 1):
            for column in range(length + 1):
                current = dp[hard][row][column]
                if current == infinity:
                    continue
                if row < size and column < length and text[column] == pattern[row]:
                    dp[hard][row + 1][column + 1] = min(dp[hard][row + 1][column + 1], current)
                if column < length:
                    dp[hard][row][column + 1] = min(dp[hard][row][column + 1], current + SKIP)
                if hard < hard_max and row < size and column < length and text[column] != pattern[row] \
                        and (budget.general or m.homophones(pattern[row], text[column])):
                    dp[hard + 1][row + 1][column + 1] = min(dp[hard + 1][row + 1][column + 1], current)
    best = None
    for hard in range(hard_max + 1):
        cap = budget.skip if hard == 0 else budget.skip_with_hard
        for column in ([length] if fixed_end else range(length + 1)):
            skips = dp[hard][size][column]
            if skips <= cap:
                cost = HARD * hard + skips
                best = cost if best is None else min(best, cost)
    return best


# ---------------------------------------------------------------------------
# 归一、切词、读音
# ---------------------------------------------------------------------------

def test_skeleton_normalizes_and_keeps_original_offsets():
    assert m.skeleton("桂建发〔2026〕4号") == ("桂建发20264号", (0, 1, 2, 4, 5, 6, 7, 9, 10))  # 标点不占下标
    assert m.skeleton(" 丙省 某市 ")[0] == "丙省某市"
    assert m.skeleton("ＡＢＣ ＥＰＣ")[0] == "abcepc"
    assert m.skeleton("") == ("", ())
    assert m.skeleton(None) == ("", ())  # type: ignore[arg-type]
    # 一个字符展开成几个字符时记同一个原文下标
    assert m.skeleton("①②") == ("12", (0, 1))
    assert m.skeleton("㎡") == ("m2", (0, 0))


def test_split_terms_cuts_on_whitespace_and_punctuation_and_drops_repeats():
    assert m.split_terms(" 广东 潮州 ") == ("广东", "潮州")
    assert m.split_terms("潮州、清远，广州") == ("潮州", "清远", "广州")
    assert m.split_terms("桂建发〔2026〕4号") == ("桂建发", "2026", "4号")  # 文号按括号切成三段，三段都要对上
    assert m.split_terms("水利 水利 公路") == ("水利", "公路")
    assert m.split_terms("EPC epc") == ("epc",)
    assert m.split_terms("，，，  ") == ()
    assert m.split_terms("字" * 101) == ("字" * 101,)
    assert len(m.split_terms(" ".join(f"词{index}" for index in range(20)))) == m.MAX_TERMS


def test_budgets_relax_with_length_and_short_words_only_forgive_same_sound_typos():
    assert m.budgets(1) == m.Budget(0, 0, 0, False)
    assert m.budgets(2) == m.Budget(1, 1, 0, False)
    assert m.budgets(3) == m.Budget(1, 2, 0, False)
    assert m.budgets(4) == m.Budget(1, 3, 1, True)
    assert m.budgets(9) == m.Budget(2, 5, 2, True)
    assert m.budgets(20) == m.Budget(3, 8, 3, True)
    for length in (1, 2, 3):
        assert m.relaxed(length) == m.budgets(length)  # 短词不放宽
    assert m.relaxed(9) == m.Budget(3, 8, 4, True)


def test_homophones_follow_the_pinyin_table():
    assert m.homophones("洲", "州") and m.homophones("沅", "远")
    assert not m.homophones("广", "潮") and not m.homophones("潮", "潮")
    assert not m.homophones("a", "b") and not m.homophones("①", "1")  # 表里没有的字不算
    table = m.pinyin_table()
    assert len(table) > 20000 and table["潮"] == "chao" and "_source" not in table


def test_missing_or_broken_pinyin_table_only_disables_same_sound_typos(tmp_path, monkeypatch, caplog):
    assert m.find_term("潮洲", "广东省潮州市", m.budgets(2), m._Cells(10 ** 6)) is not None
    for name, content in (("missing", None), ("broken", "{not json")):
        path = tmp_path / name
        path.mkdir()
        if content is not None:
            (path / m.PINYIN_FILE).write_text(content, encoding="utf-8")
        monkeypatch.setattr(m, "__file__", str(path / "blind_check_scheme_search.py"))
        m.pinyin_table.cache_clear()
        assert m.find_term("潮洲", "广东省潮州市", m.budgets(2), m._Cells(10 ** 6)) is None, name
        assert m.find_term("示苑文本", "标准示范文本", m.budgets(4), m._Cells(10 ** 6)) is not None  # 四个字起不靠读音表
    assert "读音表" in caplog.text
    m.pinyin_table.cache_clear()


# ---------------------------------------------------------------------------
# 带权近似匹配
# ---------------------------------------------------------------------------

def cells() -> m._Cells:
    return m._Cells(10 ** 6)


def test_fuzzy_span_costs_skips_less_than_typos():
    assert m.fuzzy_span("广东潮州", "广东省潮州市", m.budgets(4), cells()) == (1, 0, 5)  # 跳过「省」，市不算在内
    assert m.fuzzy_span("示苑文本", "标准示范文本", m.budgets(4), cells()) == (HARD, 2, 6)
    assert m.fuzzy_span("潮洲", "广东省潮州市", m.budgets(2), cells()) == (HARD, 3, 5)  # 同音错字
    assert m.fuzzy_span("潮洲市", "潮州市住房", m.budgets(3), cells()) == (HARD, 0, 3)
    assert m.fuzzy_span("房屋建筑和市政工程", "房屋建筑和市政基础设施工程", m.budgets(9), cells()) == (4, 0, 13)
    assert m.fuzzy_span("黔发改法规196", "黔发改法规2026196号", m.budgets(8), cells()) == (4, 0, 12)  # 跳过「2026」
    assert m.fuzzy_span("工程总承包", "工程总承", m.budgets(5), cells()) is None  # 原文比词还短


def test_fuzzy_span_refuses_what_the_budgets_do_not_allow():
    # 两个字的词：错字只认同音，「广州」撞不到「广东省潮州」
    assert m.fuzzy_span("广州", "广东省潮州市", m.budgets(2), cells()) is None
    assert m.fuzzy_span("某区", "丙省某市", m.budgets(2), cells()) is None
    # 三个字的词不认漏打、不认不同音的错字
    assert m.fuzzy_span("州市区", "潮州市", m.budgets(3), cells()) is None
    # 有错字时跳过的字管得严：「暗标评审办法」撞不上「暗标评审的通知（黔发改法」
    assert m.fuzzy_span("暗标评审办法", "暗标评审的通知黔发改法规", m.budgets(6), cells()) is None
    # 整个词都当漏打等于对上任何文本
    assert m.fuzzy_span("abcde", "通知", m.relaxed(5), cells()) is None
    # 短词不认开头 / 结尾多打的字：「泉州市」撞不到「潮州市」；四个字起才认
    assert m.find_term("泉州市", "潮州市住房和城乡建设局", m.budgets(3), cells()) is None
    assert m.find_term("去潮州市", "潮州市住房和城乡建设局", m.budgets(4), cells()) == m.TermHit(HARD, ((0, 3),))
    assert m.find_term("潮州市政", "潮州市住房和城乡建设局", m.budgets(4), cells()) == m.TermHit(HARD, ((0, 4),))  # 错字比去尾先试
    assert m.find_term("潮州市政区", "广东省潮州市区", m.budgets(5), cells()) is None  # 中间多打的不认
    # 至少要有「词长 − 错字数」个字出现在原文里
    assert m.fuzzy_span("abcdefgh", "xxxxxxxx", m.budgets(8), cells()) is None
    assert m.fuzzy_span("办法", "", m.budgets(2), cells()) is None


def test_fuzzy_span_returns_the_tightest_window_and_the_earliest_of_equal_costs():
    # 同样代价下区间最短：不把前面能跳的字算进来
    cost, start, end = m.fuzzy_span("潮州", "潮潮州市", m.budgets(2), cells())
    assert (cost, start, end) == (0, 1, 3)
    assert m.fuzzy_span("总包", "工程总承包", m.budgets(2), cells()) == (1, 2, 5)


def test_fuzzy_span_stops_when_the_cell_budget_runs_out():
    budget = m.budgets(4)
    enough = m._Cells(2 * 4 * 10)  # 两层（零个错字、一个错字）× 词长 × 原文长，刚好够
    assert m.fuzzy_span("示苑文本", "标准示范文本本本本本", budget, enough) == (HARD, 2, 6)
    assert enough.left == 0  # 算过的格从预算里扣
    empty = m._Cells(0)
    assert m.fuzzy_span("示苑文本", "标准示范文本", budget, empty) is None
    assert m.find_term("示范文本", "标准示范文本", budget, empty) is not None  # 完全一致不花预算


def test_fuzzy_span_agrees_with_a_naive_reference_on_random_inputs():
    rng = random.Random(20261221)
    alphabet = "abcd潮州洲远沅市政标z"
    for _ in range(1500):
        size = rng.randint(1, 7)
        pattern = "".join(rng.choice(alphabet) for _ in range(size))
        text = "".join(rng.choice(alphabet) for _ in range(rng.randint(0, 10)))
        budget = m.budgets(size) if rng.random() < 0.7 else m.relaxed(size)
        found = m.fuzzy_span(pattern, text, budget, cells())
        cost = None if found is None else found[0]
        assert cost == reference(pattern, text, budget), (pattern, text, budget)
        if found is None:
            continue
        piece = text[found[1]:found[2]]
        assert reference(pattern, piece, budget, fixed_end=True) == cost, (pattern, text, found)
        # 区间两头都是紧的：去掉最后一个字就对不上或更贵
        assert reference(pattern, piece[:-1], budget) != cost or cost == 0 and piece == pattern, (pattern, text, found)


# ---------------------------------------------------------------------------
# 检索：排序、与的关系、部分命中、高亮
# ---------------------------------------------------------------------------

DOCS = (
    doc("04-46", title="潮州市住房和城乡建设局 关于在房屋市政工程招投标活动中推行暗标和异地评审的通知",
        doc_no="", issuer="潮州市住房和城乡建设局", scope="潮州市房屋市政工程招投标活动（招标文件编制中的技术标暗标评审）",
        region="广东省潮州市", province="广东"),
    doc("04-48", title="清远市住房和城乡建设局 关于全面执行房屋建筑和市政基础设施工程招标项目技术标暗标评审的通知",
        doc_no="", issuer="清远市住房和城乡建设局", scope="清远市行政区域内依法必须招标的房屋建筑和市政基础设施工程招标项目",
        region="广东省清远市", province="广东"),
    doc("06-1", title="贵州省五部门 关于在全省工程建设招标投标领域试行暗标评审的通知（黔发改法规〔2026〕196号）",
        doc_no="黔发改法规〔2026〕196号", issuer="贵州省发展和改革委员会、贵州省水利厅", scope="全省房屋建筑、市政基础设施、水利、交通等工程",
        region="", province="贵州"),
    doc("08-108", title="郑州航空港经济综合实验区建设局 郑州航空港经济综合实验区房屋建筑和市政基础设施工程建设项目暗标评审暂行办法",
        doc_no="", issuer="郑州航空港经济综合实验区建设局", scope="郑州航空港经济综合实验区范围内依法必须招标项目的技术标暗标部分",
        region="河南省郑州市", province="河南"),
    doc("12-2", title="吉林省 关于扩大“双盲”评审适用范围的通知", doc_no="吉政数联〔2025〕16号", issuer="吉林省水利厅",
        scope="全省依法必须进行招标的工程建设项目", region="", province="吉林"),
)


def test_without_keyword_everything_keeps_its_order_and_nothing_is_highlighted():
    outcome = m.search(DOCS, "   ")
    assert ids(outcome) == [entry.key for entry in DOCS] and outcome.mode == m.MODE_EXACT
    assert all(item.highlights == {} and item.term_costs == () for item in outcome.items)


def test_single_word_lists_exact_matches_first_and_scores_by_field():
    outcome = m.search(DOCS, "水利")
    assert ids(outcome) == ["06-1", "12-2"] and outcome.mode == m.MODE_EXACT  # 发布机关里命中
    # 标题 > 文号 > 发布机关 / 地区 > 适用范围 > 省份；同分保持原来的顺序
    ranked = m.search(DOCS, "水利")
    assert [round(item.score, 2) for item in ranked.items] == [3.0, 3.0]
    by_title = (doc("a", title="水利厅通知", scope="水利项目"), doc("b", scope="水利项目"), doc("c", region="某省水利市"), doc("d", province="水利"))
    assert ids(m.search(by_title, "水利")) == ["a", "c", "b", "d"]
    assert [item.score for item in m.search(by_title, "水利").items] == [5.0, 3.0, 2.0, 1.0]


def test_highlights_are_merged_and_map_back_to_the_original_text():
    outcome = m.search(DOCS, "清远 房屋建筑和市政工程")
    assert ids(outcome) == ["04-48"] and outcome.mode == m.MODE_FUZZY
    item = outcome.items[0]
    assert item.term_costs == (0, 4)  # 第二个词跳过了「基础设施」
    title = DOCS[1].fields["title"]
    assert item.highlights["title"] == ((title.index("清远"), title.index("清远") + 2), (title.index("房屋"), title.index("工程") + 2))
    assert item.highlights["region"] == ((3, 5),)
    assert item.highlights["scope"] == ((0, 2), (15, 28))  # 适用范围里两处：清远 + 房屋建筑和市政基础设施工程
    assert set(item.highlights) == {"title", "issuer", "scope", "region"}  # 「广东」没搜，省份字段不亮
    # 同一个字段里首尾相接的区间合并，隔着字的各标各的
    both = m.search((doc("x", title="暗标评审暂行办法"),), "暗标评审 办法")
    assert both.items[0].highlights == {"title": ((0, 4), (6, 8))}
    assert m.search((doc("x", title="暗标评审暂行办法"),), "暗标 评审").items[0].highlights == {"title": ((0, 4),)}


def test_multiple_words_must_all_match_but_may_hit_different_fields():
    assert ids(m.search(DOCS, "广东 潮州")) == ["04-46"]
    assert ids(m.search(DOCS, "潮州暗标")) == ["04-46"]  # 没有空格也拆得开：标题里「潮州…暗标」
    # 没有方案两个词都有：回落到对上了「水利」的（对上的不到一半，算有区分度）
    assert ids(m.search(DOCS, "水利 公路")) == ["06-1", "12-2"] and m.search(DOCS, "水利 公路").mode == m.MODE_PARTIAL
    # 两个词都在标题里的排在分散在不同字段的前面；只有「暗标」的 04-46 不算
    assert ids(m.search(DOCS, "房屋建筑 暗标")) == ["04-48", "08-108", "06-1"]
    assert m.search(DOCS, "房屋建筑 暗标").mode == m.MODE_EXACT


def test_same_sound_typos_and_skipped_characters_count_as_fuzzy_matches():
    outcome = m.search(DOCS, "潮洲")
    assert ids(outcome) == ["04-46"] and outcome.mode == m.MODE_FUZZY
    assert outcome.items[0].term_costs == (HARD,) and outcome.items[0].highlights["region"] == ((3, 5),)
    assert ids(m.search(DOCS, "广东潮州")) == ["04-46"] and m.search(DOCS, "广东潮州").mode == m.MODE_FUZZY
    assert ids(m.search(DOCS, "黔发改法规196")) == ["06-1"]  # 文号省掉年份
    assert ids(m.search(DOCS, "广州")) == [] and ids(m.search(DOCS, "泉州市")) == []  # 别的城市撞不上来


def test_a_long_word_that_matches_nothing_is_retried_once_more_loosely():
    assert ids(m.search(DOCS, "技术标暗标评审办法")) == ["04-48", "04-46"] and m.search(DOCS, "技术标暗标评审办法").mode == m.MODE_FUZZY
    # 04-48 是放宽后靠两个错字对上的（「办法」对上「的通知」），04-46 是切两段也对不上、放宽后对上的
    assert m.search(DOCS, "技术标暗标评审办法").items[0].highlights["title"] == ((35, 44),)
    # 没打空格的两个词：切开两段，两段都对上才算；只对上一段的走部分命中
    split = m.search(DOCS, "潮州暗标评审")
    assert ids(split) == ["04-46"] and split.mode == m.MODE_FUZZY and split.items[0].term_costs == (0, 0)
    assert ids(split).count("04-48") == 0  # 「潮州」对不上的方案不列
    # 短词不放宽：放宽了任何城市名都会撞到别的城市
    assert ids(m.search(DOCS, "清沅市")) == ["04-48"]  # 同音错字本来就在容忍度里


def test_partial_matches_when_no_scheme_has_every_word():
    outcome = m.search(DOCS, "潮州 暗标评审办法")
    assert outcome.mode == m.MODE_PARTIAL
    assert ids(outcome) == ["04-46", "08-108"]  # 对上有区分度的词的在前
    assert [item.term_costs for item in outcome.items] == [(0, None), (None, 2)]
    # 「暗标」谁都有，不算有区分度：没有别的词可回落就是空
    assert m.search(DOCS, "成都 暗标").items == () and m.search(DOCS, "成都 暗标").mode == m.MODE_EXACT
    assert m.search(DOCS, "不存在的地区").items == ()
    # 对上的有区分度的词一样多时，对上的词多的在前，其次相关性：「房屋建筑」对上的超过一半，不算有区分度
    trio = m.search(DOCS, "水利 房屋建筑 潮州")
    assert ids(trio) == ["06-1", "04-46", "12-2"] and trio.mode == m.MODE_PARTIAL
    assert [item.term_costs for item in trio.items] == [(0, 0, None), (None, None, 0), (0, None, None)]


def test_budget_exhaustion_only_drops_fuzzy_matches(monkeypatch):
    assert ids(m.search(DOCS, "潮洲")) == ["04-46"]
    monkeypatch.setattr(m, "CELL_BUDGET", 0)
    assert m.search(DOCS, "潮洲").items == ()
    assert ids(m.search(DOCS, "潮州")) == ["04-46"]  # 完全一致不花预算
    monkeypatch.setattr(m, "CELL_BUDGET", 10 ** 9)
    assert m.search(DOCS, "字" * 100).items == ()  # 再长的词也不会算不完


def test_very_long_words_are_only_matched_exactly_and_only_split_near_the_start():
    # 四十个字以外的词不做近似匹配（整句标题近似匹配既慢又没有意义），只认完全一致
    assert m.find_term("字" * 40 + "仔", "字" * 41, m.budgets(41), cells()) is None
    assert m.find_term("字" * 39 + "仔", "字" * 41, m.budgets(40), cells()) is not None
    # 试切两段只在前 12 个字里找切点：短词在前面的切得开，在第 12 个字之后的切不出来
    fields = {"title": m.skeleton("甲乙丙丁戊己庚辛壬癸子丑寅卯施工组织设计的技术标函排版要求与页数限制说明暗标编制")}
    alphabet = set(fields["title"][0])
    assert m._match_split([fields], "暗标编制甲乙丙丁戊己庚辛壬癸子丑寅卯", cells(), alphabet) is not None
    assert m._match_split([fields], "甲乙丙丁戊己庚辛壬癸子丑寅卯暗标编制", cells(), alphabet) is None
    # 一百个字的关键字也很快就算完（切点有上限、预算有上限）
    assert m.search(DOCS, "字" * 100).items == ()
