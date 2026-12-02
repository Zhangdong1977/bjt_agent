"""章节上限取舍规则的性质测试（固定种子随机大纲，2026-11-25 生产工单引入的 fit_spec_nodes_to_limit）。

取舍逻辑要同时满足几个会互相牵制的目标（评分项保护、不动用户原有章节、不制造被下游
「脱独生」连锁合并的独生、新增的先让位），手写用例很难覆盖它们之间的相互作用——开发时
正是靠随机形状 + 反例最小化才找到「去掉兄弟之一 → 另一个被脱独生并入 → 一次取舍拿掉两个
原有小节」「新增叶子挂在原有叶子下时拿原有章节换名额」等缺陷。这里把那套检查固化下来。

不变式（对随机形状逐一验证）：
  P1 结果装得下、不超删；不超限时不做任何取舍
  P2 取舍记录与实际去掉的一致
  P3 原有章节点名的评分项，取舍后至少还有一个原有章节点名它
  P4 不「暗中」伤及原有章节：保留下来的原有章节过了脱独生后不应额外消失
     （输入自带的独生结构本来就会被合并，作为基线扣除；走兜底 tail_cut 属名额不够的
     极端情形，只要求如实标记）
  P5 有「不伤原有章节的新增叶子」可去时，不会去动原有章节
"""
import random

import pytest

import backend.agent.bid_wizard_agent as wiz

_KEYS = ("评分甲", "评分乙")


def _node(title, level, summary=""):
    return {"title": title, "level": level, "summary": summary, "article_count": 1, "text_count": 400}


def _random_outline(rng, max_nodes=22):
    nodes, uid = [], [0]

    def build(level, budget):
        for _ in range(rng.randint(0, 4)):
            if len(nodes) >= budget:
                break
            uid[0] += 1
            nodes.append(_node(f"t{uid[0]}", level))
            if level < 5 and rng.random() < 0.5:
                build(level + 1, budget)

    target = rng.randint(3, max_nodes)
    while len(nodes) < target:
        before = len(nodes)
        build(1, target)
        if len(nodes) == before:
            uid[0] += 1
            nodes.append(_node(f"t{uid[0]}", 1))
    return nodes


def _titles_after_orphan_merge(nodes):
    return {wiz._spec_node_title_key(n) for n in wiz.merge_single_child_spec([dict(n) for n in nodes])}


def _violations(raw, limit, existing):
    report = wiz.SpecFitReport()
    fitted = wiz.fit_spec_nodes_to_limit(
        raw,
        protected_keys=_KEYS,
        is_added=(lambda n: n["title"] not in existing) if existing is not None else None,
        report=report,
        limit=limit,
    )
    laws = []
    over = len(raw) > limit
    if len(fitted) > limit:
        laws.append("P1-超上限")
    if over and len(fitted) < limit - 1:
        laws.append("P1-没装满")
    if not over and (len(fitted) != len(raw) or report.dropped_titles):
        laws.append("P1-不该取舍")
    if len(report.dropped_titles) != len(raw) - len(fitted):
        laws.append("P2-记录")
    if report.overflow != max(0, len(raw) - limit):
        laws.append("P2-超出数")
    is_old = lambda n: existing is None or n["title"] in existing  # noqa: E731
    fitted_titles = {n["title"] for n in fitted}
    for key in _KEYS:
        holders = [n for n in raw if key in (n.get("summary") or "") and is_old(n)]
        if holders and not any(n["title"] in fitted_titles for n in holders):
            laws.append("P3-评分项被删")
            break
    shape = lambda nodes: [{"title": n["title"], "level": n["level"]} for n in nodes]  # noqa: E731
    keys_of = lambda nodes: {wiz._spec_node_title_key(n) for n in nodes}  # noqa: E731
    # 基线=「模型动手之前的原有大纲」（与被测函数口径一致）：输入自带的独生结构本来就会被
    # 合并，与取舍无关。不能拿「保留全部节点」当基线——模型往原有叶子旁加兄弟会把原本
    # 合规的原有结构搅成另一种形态。
    original_only = [n for n in raw if is_old(n)]
    base_lost = keys_of(original_only) - _titles_after_orphan_merge(shape(original_only)) if original_only else set()
    final_lost = keys_of(fitted) - _titles_after_orphan_merge(shape(fitted))
    if not report.tail_cut and any(
        is_old(n) and n["title"] in (final_lost - base_lost) for n in fitted
    ):
        laws.append("P4-独生连锁")
    # P5 顺序（新增的先让位）：动了原有章节，新增节点必须已经全部让位——唯一的例外是
    # 「评分项持有者」：某个评分项没有任何原有章节点名时，点名它的新增章节是唯一响应，
    # 必须留下（保评分项章节 > 不动原有章节 > 新增先让位，2026-11-25 工单的核心目标）。
    if existing is not None and not report.tail_cut:
        covered_by_old = {
            key for n in raw if is_old(n) for key in _KEYS if key in (n.get("summary") or "")
        }
        kept_added = [
            n["title"] for n in fitted
            if not is_old(n) and not any(
                key in (n.get("summary") or "") and key not in covered_by_old for key in _KEYS
            )
        ]
        dropped_old = [t for t in report.dropped_titles if t in existing]
        if dropped_old and kept_added:
            laws.append("P5-顺序")
    return laws, report, fitted


@pytest.mark.parametrize("seed", [11, 23, 37, 51, 97, 173])
def test_fit_spec_nodes_to_limit_random_outlines(seed):
    rng = random.Random(seed)
    for _ in range(600):
        raw = _random_outline(rng)
        for node in raw:
            if rng.random() < 0.12:
                node["summary"] = rng.choice(_KEYS)
        limit = rng.randint(3, max(3, len(raw) - 1))
        existing = None
        if rng.random() < 0.6:
            existing = {n["title"] for n in raw[: rng.randint(1, len(raw) - 1)]}
        laws, report, fitted = _violations(raw, limit, existing)
        assert not laws, (
            f"{laws}  limit={limit} 输入={[(n['title'], n['level']) for n in raw]} "
            f"existing={sorted(existing) if existing else None} 去掉={report.dropped_titles} "
            f"剩下={[(n['title'], n['level']) for n in fitted]}"
        )


# ---- 开发期由反例最小化得到的具体形状（逐个固化，便于回归时直接定位）----


def test_fit_pair_of_existing_leaves_goes_together():
    """去掉兄弟之一会让另一个被脱独生并入父级：原有的成对小节要么都留、要么一起去；
    层级深的小节先于根级章节让位；只差 1 个名额时不为了凑数超删。"""
    nodes = [_node("甲", 1), _node("甲一", 2), _node("甲二", 2), _node("乙", 1), _node("乙一", 2), _node("乙二", 2), _node("丙", 1)]
    expected = {
        6: ["丙"],  # 根级的丙是单独一个，去它就够
        5: ["乙一", "乙二"],  # 只剩成对的小节可动：整对去，根级章节保住
        4: ["乙一", "乙二", "丙"],
        3: ["乙一", "乙二", "甲一", "甲二"],  # 两对小节都让位，三个一级章节全保
    }
    for limit, dropped in expected.items():
        report = wiz.SpecFitReport()
        kept = wiz.fit_spec_nodes_to_limit(nodes, limit=limit, report=report)
        assert report.dropped_titles == dropped and not report.tail_cut, limit
        assert len(kept) == limit
        # 过了下游脱独生后一个不少：取舍没制造出会被连锁合并的独生
        assert [n["title"] for n in wiz.merge_single_child_spec([dict(n) for n in kept])] == [n["title"] for n in kept]


def test_fit_added_leaf_under_scoring_chapter_leaves_first_and_keeps_it_intact():
    """模型在点名了评分项的原有章节下挂了一个子节点：新增的先让位；去掉后该章节变回叶子，
    但它在原大纲里就有兄弟，不构成独生——评分项章节完好无损（不能为了保它去动别的原有章节）。"""
    nodes = [
        _node("总则", 1),
        _node("维保期承诺", 2, "响应得分点：维保期承诺"),
        _node("新增细则", 3),
        _node("其他承诺", 2),
        _node("应急预案", 2),
    ]
    report = wiz.SpecFitReport()
    kept = wiz.fit_spec_nodes_to_limit(
        nodes, protected_keys=("维保期承诺",), is_added=lambda n: n["title"] == "新增细则", limit=4, report=report
    )
    assert report.dropped_titles == ["新增细则"] and report.dropped_added == 1
    assert [n["title"] for n in kept] == ["总则", "维保期承诺", "其他承诺", "应急预案"]
    final = wiz.merge_single_child_spec([dict(n) for n in kept])
    assert [n["title"] for n in final] == [n["title"] for n in kept]  # 没有任何连锁合并


def test_fit_added_tree_leaves_yield_before_existing_chapters():
    """新增子树里的叶子（不论嵌多深）全部让位之后，才轮到原有章节。"""
    existing = [_node(f"原{index}", 1) for index in range(1, 5)] + [_node("原五", 2)]
    added = [_node("新六", 1), _node("新七", 2), _node("新八", 3), _node("新九", 4), _node("新十", 3), _node("新十一", 2)]
    report = wiz.SpecFitReport()
    kept = wiz.fit_spec_nodes_to_limit(
        existing + added, is_added=lambda n: n["title"].startswith("新"), limit=len(existing), report=report
    )
    assert [n["title"] for n in kept] == [n["title"] for n in existing]
    assert set(report.dropped_titles) == {n["title"] for n in added} and len(report.dropped_titles) == len(added)
    assert report.dropped_added == 6 and not report.tail_cut


def test_fit_keeps_siblings_model_added_around_an_existing_leaf():
    """模型往原有叶子旁边加了兄弟：新增的整片让位、不拿原有小节换名额
    （反例来自随机形状：原有一对中的另一个被动，只因去掉新增叶子会让它成独生）。"""
    nodes = [_node("甲", 1), _node("乙", 1), _node("方案", 2), _node("要点", 3), _node("细目", 4), _node("新增一", 5), _node("新增二", 5), _node("新增三", 5)]
    existing = {n["title"] for n in nodes[:5]}
    report = wiz.SpecFitReport()
    kept = wiz.fit_spec_nodes_to_limit(
        nodes, is_added=lambda n: n["title"] not in existing, limit=len(existing), report=report
    )
    assert [n["title"] for n in kept] == [n["title"] for n in nodes[:5]]
    assert sorted(report.dropped_titles) == ["新增一", "新增三", "新增二"] and report.dropped_added == 3
