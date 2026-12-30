"""官方方案列表的模糊检索（doc/workspace/49-blind-check-web-scheme.md §二 决定 10）：纯计算，不读方案库文件、不连库。

关键字按空白与标点切成若干个词，每个词在每个可检索字段里找「最省」的一次出现：

- **代价**：错字（原文这个位置是别的字）每个记 :data:`HARD`；原文里被跳过去的字（「广东潮州」对上「广东省潮州市」
  跳过了「省」）每个记 :data:`SKIP`。查询里多打的字只认开头或结尾的（每个也算一个错字），中间多打的不认——
  不然短词可以被删掉一半，等于对上任何文本。
- **容忍度按词长放宽**（:func:`budgets`）：一至三个字的词只认**同音**错字——不然「广州」会撞到「广东省潮州」、
  三个字的词会退化成两个字的前后缀匹配；四个字起任何错字都认。同音按 :func:`homophones`，
  读音表在同目录的 ``blind_check_search_pinyin.json``。
- **跳过的字单独限量**：有错字时最多跳过一两个，没有错字时才放宽——不然「暗标评审办法」会靠
  「暗标评审」加五个跳字撞上「暗标评审的通知（…法」。
- **多个词是与的关系**：每个词都要在方案的某个字段里对上（可以在不同字段），「广东 潮州」「水利 公路」都行。
- **只有一个词、按上面的容忍度一条都没有**时先试把它切成两段（「潮州暗标」=「潮州」+「暗标」），当成两个词照上面的
  规则找（切点只在前 12 个字里找）；切不出来才放宽一档（:func:`relaxed`）。这两种都标成近似。短词不放宽：
  放宽了任何城市名都会撞到别的城市。
- **多个词、没有方案同时对上全部词**时回落到「部分命中」：列出对上了其中**有区分度**的词（对上的方案不到一半）
  的那些，按对上的词数排。「成都 暗标」没有有区分度的词可回落，仍是空列表。
- **排序**：按字段权重（标题 > 文号 > 发布机关 / 地区 > 适用范围 > 省份）乘命中的好坏，从高到低；
  没有关键字时保持原顺序。

结果带每个方案在每个字段里命中的区间（原文下标），前端把命中的字标出来，近似匹配一眼能看出差在哪。

动态规划是纯 Python，一次检索里最多算 :data:`CELL_BUDGET` 格：超出后剩下的字段只认完全一致（结果可能少几条
近似命中，不会变慢）。
"""

from __future__ import annotations

import json
import logging
import unicodedata
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

logger = logging.getLogger(__name__)

# 一个错字（或开头 / 结尾多打的字）的代价
HARD = 16
# 原文里跳过一个字的代价
SKIP = 1
# 一次检索最多看几个词（关键字的长度上限是 100，再多的词没有意义）
MAX_TERMS = 10
# 这么长以上的词在一条都对不上时才试切两段、放宽一档
RELAX_MIN_LENGTH = 4
# 试切两段只在前这么多个字里找切点（切两段是为了拆开没打空格的两个短词，再长就不是这个词意了）
SPLIT_MAX_LENGTH = 12
# 这么长的词只认完全一致，不做近似匹配（再长就是整句标题了，近似匹配既慢又没有意义）
FUZZY_MAX_LENGTH = 40
# 一次检索里动态规划最多算多少格（一格大约 1 微秒）
CELL_BUDGET = 150_000
# 完全一致时每个字段最多标出多少处
MAX_EXACT_SPANS = 20
# 读音表：同目录，由 sales/scripts/blind-check-search/build_pinyin_table.py 从 Unihan 生成
PINYIN_FILE = "blind_check_search_pinyin.json"

# 可检索的字段与权重：命中在哪个字段
FIELD_WEIGHTS: dict[str, float] = {
    "title": 5.0, "doc_no": 4.0, "issuer": 3.0, "region": 3.0, "scope": 2.0, "province": 1.0,
}
SEARCH_FIELDS = tuple(FIELD_WEIGHTS)

MODE_EXACT = "exact"  # 每个词都在每个列出的方案里完全一致地出现
MODE_FUZZY = "fuzzy"  # 每个词都对上了，但有的词是近似对上的（有错字或跳过了字）
MODE_PARTIAL = "partial"  # 没有方案对上全部词，列出的是对上了其中一部分的


@dataclass(frozen=True)
class Budget:
    """一个词容忍到什么程度。"""

    # 最多几个错字（也算上开头 / 结尾多打的字）
    hard: int
    # 没有错字时，原文里最多跳过几个字
    skip: int
    # 有错字时，原文里最多跳过几个字
    skip_with_hard: int
    # 错字不限同音；短的词只认同音错字
    general: bool


@dataclass(frozen=True)
class SearchDoc:
    """一条可检索的记录：``key`` 是调用方自己的标识，``fields`` 是字段名 → 原文。"""

    key: str
    fields: dict[str, str]


@dataclass(frozen=True)
class TermHit:
    """一个词在一个字段里的命中：``cost`` 为 0 是完全一致（``spans`` 是每一处），否则是近似的那一处。"""

    cost: int
    spans: tuple[tuple[int, int], ...]


@dataclass(frozen=True)
class DocMatch:
    """一条记录对关键字的命中情况。"""

    key: str
    score: float
    # 每个词的最好一次的代价；None 表示这个词没对上（只在部分命中里出现）
    term_costs: tuple[int | None, ...]
    # 字段名 → 原文里要标出来的区间（左闭右开），已合并
    highlights: dict[str, tuple[tuple[int, int], ...]] = field(default_factory=dict)


@dataclass(frozen=True)
class SearchOutcome:
    items: tuple[DocMatch, ...]  # 按相关性从高到低
    mode: str  # MODE_EXACT / MODE_FUZZY / MODE_PARTIAL


class _Cells:
    """一次检索里动态规划还能算多少格。"""

    __slots__ = ("left",)

    def __init__(self, cells: int) -> None:
        self.left = cells

    def take(self, cells: int) -> bool:
        if cells > self.left:
            return False
        self.left -= cells
        return True


def budgets(n: int) -> Budget:
    """一个 ``n`` 字的词的容忍度。"""
    if n <= 1:
        return Budget(0, 0, 0, False)
    if n == 2:
        return Budget(1, 1, 0, False)
    if n == 3:
        return Budget(1, 2, 0, False)
    if n <= 5:
        return Budget(1, 3, 1, True)
    if n <= 7:
        return Budget(1, 5, 1, True)
    if n <= 9:
        return Budget(2, 5, 2, True)
    if n <= 13:
        return Budget(2, 8, 2, True)
    return Budget(3, 8, 3, True)


def relaxed(n: int) -> Budget:
    """放宽一档：只在一个词切两段也对不上时用。三个字以内的词不放宽——短词一放宽，任何城市名都会
    撞到别的城市（「广州」对上「广东省潮州」）。"""
    base = budgets(n)
    if n <= 3:
        return base
    return Budget(base.hard + 1, base.skip + 3, base.skip_with_hard + 2, True)


@lru_cache(maxsize=1)
def pinyin_table() -> dict[str, str]:
    """汉字 → 不带声调的拼音。表缺失或写坏时当成空表（短词不再认同音错字），记一条警告。"""
    try:
        raw = json.loads(Path(__file__).with_name(PINYIN_FILE).read_text(encoding="utf-8"))
        return {char: reading for char, reading in raw.items() if len(char) == 1}
    except (OSError, ValueError, AttributeError):
        logger.warning("[blind-check-search] 读音表 %s 读不出来，模糊检索不认同音错字", PINYIN_FILE)
        return {}


def homophones(left: str, right: str) -> bool:
    """两个字是不是同一个读音（都不带声调；表里没有的字不算）。"""
    if left == right:
        return False
    table = pinyin_table()
    reading = table.get(left)
    return bool(reading) and reading == table.get(right)


def quality(cost: int) -> float:
    """命中好坏：完全一致是 1，近似命中的代价越高越接近 0。"""
    if cost == 0:
        return 1.0
    return 1.0 / (1.0 + cost // HARD + (cost % HARD) / 5.0)


@lru_cache(maxsize=8192)
def skeleton(text: str) -> tuple[str, tuple[int, ...]]:
    """匹配用的归一：全角转半角、不分大小写，去掉空白与一切标点，只留文字、字母、数字。

    第二个返回值是每个归一后的字在原文里的下标（用来把命中的区间换算回原文）。逐个字符归一，
    所以一个字符展开成几个字符时（``①`` → ``1``）它们记同一个原文下标。
    """
    chars: list[str] = []
    offsets: list[int] = []
    for index, char in enumerate(text or ""):
        for piece in unicodedata.normalize("NFKC", char).casefold():
            if piece.isalnum():
                chars.append(piece)
                offsets.append(index)
    return "".join(chars), tuple(offsets)


def split_terms(keyword: str) -> tuple[str, ...]:
    """关键字 → 归一后的词：按空白与标点切，去掉重复，最多 :data:`MAX_TERMS` 个。"""
    terms: list[str] = []
    for term in unicodedata.normalize("NFKC", keyword or "").casefold().split():
        pieces: list[str] = []
        for char in term:
            if char.isalnum():
                pieces.append(char)
            elif pieces:
                terms.append("".join(pieces))
                pieces = []
        if pieces:
            terms.append("".join(pieces))
    return tuple(dict.fromkeys(terms))[:MAX_TERMS]


def fuzzy_span(pattern: str, text: str, budget: Budget, cells: _Cells) -> tuple[int, int, int] | None:
    """``pattern`` 在 ``text`` 里最省的一次出现：``(代价, 起点, 终点)``（终点不含），超过容忍度或预算用完返回 None。

    两个参数都必须是 :func:`skeleton` 归一后的。这是带权的近似子串匹配：第 0 行全是 0（出现在哪里都不花钱），
    最后一行取最小值。按「已经用了几个错字」分层算：每一层只在原文里跳字（花 :data:`SKIP`），错字从下一层
    的格子过来（花 :data:`HARD`），所以跳字的两个上限各自管得住。回溯时优先走「对上」再走「错字」，
    所以同一个代价下区间最短。
    """
    size, length = len(pattern), len(text)
    hard_max = min(budget.hard, max(size - 1, 0))  # 至少留一个字是对上的
    if not size or length < size:
        return None
    # 至少要有「词长 − 错字数」个字出现在字段里：按词里不同的字算，重复的字不必一个个查
    distinct = set(pattern)
    if not all(char in text for char in distinct)             and sum(pattern.count(char) for char in distinct if char not in text) > hard_max:
        return None
    if not cells.take((hard_max + 1) * size * length):
        return None

    caps = [budget.skip] + [budget.skip_with_hard] * hard_max  # 每一层最多跳过几个字
    inf = max(caps) + 1  # 超过本层上限的格子都记成它
    layers: list[list[list[int]]] = []
    for layer in range(hard_max + 1):
        below = layers[layer - 1] if layer else None
        cap = caps[layer]
        top = [0] * (length + 1) if not layer else [inf] * (length + 1)
        rows = [top]
        previous = top
        for row_index, pattern_char in enumerate(pattern, 1):
            current = [inf] * (length + 1)
            for column, text_char in enumerate(text, 1):
                best = inf
                if text_char == pattern_char:
                    diagonal = previous[column - 1]
                    if diagonal == 0:
                        current[column] = 0
                        continue
                    best = diagonal
                elif layer and (budget.general or homophones(pattern_char, text_char)):
                    best = below[row_index - 1][column - 1]
                skipped = current[column - 1] + SKIP
                if skipped < best:
                    best = skipped
                current[column] = best if best <= cap else inf
            rows.append(current)
            previous = current
        layers.append(rows)

    # 每一层各取最好的一次，再按总代价（错字 × HARD + 跳字）比；同代价取先出现的
    best: tuple[int, int, int] | None = None  # 代价、层、终点
    for layer, rows in enumerate(layers):
        last = rows[size]
        skipped = min(last)
        if skipped > caps[layer]:
            continue
        end = last.index(skipped)
        cost = HARD * layer + skipped
        if best is None or (cost, end) < (best[0], best[2]):
            best = (cost, layer, end)
    if best is None:
        return None

    layer, row_index, column = best[1], size, best[2]
    while row_index:
        target = layers[layer][row_index][column]
        if text[column - 1] == pattern[row_index - 1] and layers[layer][row_index - 1][column - 1] == target:
            row_index -= 1
            column -= 1
        elif layer and text[column - 1] != pattern[row_index - 1] and layers[layer - 1][row_index - 1][column - 1] == target:
            layer -= 1
            row_index -= 1
            column -= 1
        elif layers[layer][row_index][column - 1] + SKIP == target:
            column -= 1
        else:  # pragma: no cover — 回溯一定能走通
            raise AssertionError("fuzzy_span 回溯失败")
    return best[0], column, best[2]


def find_term(pattern: str, text: str, budget: Budget, cells: _Cells) -> TermHit | None:
    """一个词在一个字段里（都是归一后的）的命中：先找完全一致，找不到再做近似匹配。

    近似匹配之外再试去掉开头或结尾多打的字（剩下的至少两个字、不少于原词的一半），每个去掉的字算一个错字。
    短词不去：去掉一个字就成了两个字的前后缀匹配，「泉州市」会撞到「潮州市」。
    """
    position = text.find(pattern)
    size = len(pattern)
    if position >= 0:
        spans: list[tuple[int, int]] = []
        while position >= 0 and len(spans) < MAX_EXACT_SPANS:
            spans.append((position, position + size))
            position = text.find(pattern, position + size)
        return TermHit(0, tuple(spans))
    if not (budget.hard or budget.skip) or size > FUZZY_MAX_LENGTH:
        return None
    best = fuzzy_span(pattern, text, budget, cells)
    for cut in range(1, min(budget.hard, size // 2) + 1 if budget.general else 1):
        narrower = Budget(budget.hard - cut, budget.skip, budget.skip_with_hard, budget.general)
        for rest in (pattern[cut:], pattern[:size - cut]):
            if len(rest) < 2:
                continue
            found = fuzzy_span(rest, text, narrower, cells)
            if found is not None and (best is None or found[0] + HARD * cut < best[0]):
                best = (found[0] + HARD * cut, found[1], found[2])
    if best is None:
        return None
    return TermHit(best[0], ((best[1], best[2]),))


def _merge(spans: list[tuple[int, int]]) -> tuple[tuple[int, int], ...]:
    """把重叠或首尾相接的区间合并。"""
    merged: list[tuple[int, int]] = []
    for start, end in sorted(spans):
        if merged and start <= merged[-1][1]:
            if end > merged[-1][1]:
                merged[-1] = (merged[-1][0], end)
        else:
            merged.append((start, end))
    return tuple(merged)


def _to_original(spans: tuple[tuple[int, int], ...], offsets: tuple[int, ...]) -> tuple[tuple[int, int], ...]:
    """归一后的区间 → 原文里的区间：止点落在最后一个命中的字后面，不带上后面的标点。"""
    return tuple((offsets[start], offsets[end - 1] + 1) for start, end in spans)


def _plausible(term: str, budget: Budget, alphabet: set[str]) -> bool:
    """这个词有没有可能对上任何一条记录：至少要有「词长 − 容忍的错字数」个字在全部记录里出现过。"""
    return sum(1 for char in term if char in alphabet) >= len(term) - budget.hard


def _match_doc(
    fields: dict[str, tuple[str, tuple[int, ...]]],
    plans: tuple[tuple[str, Budget], ...],
    cells: _Cells,
    alphabet: set[str],
):
    """一条记录对每个词的命中：返回 (每个词的代价或 None, 得分, 每个字段要标出来的原文区间)。"""
    costs: list[int | None] = []
    score = 0.0
    highlights: dict[str, list[tuple[int, int]]] = {}
    for term, budget in plans:
        if not _plausible(term, budget, alphabet):
            costs.append(None)  # 整库都没有的字：不必逐个字段去算
            continue
        # 先在全部字段里找完全一致；有完全一致的字段就不再做近似匹配
        exact: dict[str, TermHit] = {}
        for name, (text, _) in fields.items():
            hit = find_term(term, text, Budget(0, 0, 0, False), cells)
            if hit is not None:
                exact[name] = hit
        if exact:
            used = exact
        else:
            fuzzy: dict[str, TermHit] = {}
            for name, (text, _) in fields.items():
                hit = find_term(term, text, budget, cells)
                if hit is not None:
                    fuzzy[name] = hit
            if not fuzzy:
                costs.append(None)
                continue
            best_cost = min(hit.cost for hit in fuzzy.values())
            used = {name: hit for name, hit in fuzzy.items() if hit.cost == best_cost}
        costs.append(min(hit.cost for hit in used.values()))
        score += max(FIELD_WEIGHTS[name] * quality(hit.cost) for name, hit in used.items())
        for name, hit in used.items():
            highlights.setdefault(name, []).extend(_to_original(hit.spans, fields[name][1]))
    return costs, score, {name: _merge(spans) for name, spans in highlights.items()}


def _select(results: list[tuple[list[int | None], float, dict]], term_count: int, doc_count: int, *, split: bool):
    """从逐条检索结果里挑要列出的方案并排好序：返回 (方案下标, 命中方式)。

    先取对上全部词的；一个都没有、且不止一个词时，回落到对上了「有区分度的词」的方案——对上的方案不到一半的词
    才算有区分度（「暗标」谁都有，拿它回落等于把全部方案列出来）。
    """
    full = [index for index, (costs, _, _) in enumerate(results) if all(cost is not None for cost in costs)]
    if full:
        # 有的词是近似对上的，或者这个词是切开两段才对上的，都算近似命中
        mode = MODE_FUZZY if split or any(cost for index in full for cost in results[index][0]) else MODE_EXACT
        full.sort(key=lambda index: (-results[index][1], index))
        return full, mode
    if term_count < 2:
        return [], MODE_EXACT
    matched_counts = [sum(1 for costs, _, _ in results if costs[term_index] is not None) for term_index in range(term_count)]
    selective = [term_index for term_index, count in enumerate(matched_counts) if 0 < count * 2 <= doc_count]
    chosen = [index for index, (costs, _, _) in enumerate(results) if any(costs[term_index] is not None for term_index in selective)]
    if not chosen:
        return [], MODE_EXACT
    # 对上的有区分度的词多的在前，其次对上的词多，其次相关性
    chosen.sort(key=lambda index: (
        -sum(1 for term_index in selective if results[index][0][term_index] is not None),
        -sum(1 for cost in results[index][0] if cost is not None),
        -results[index][1],
        index,
    ))
    return chosen, MODE_PARTIAL


def _match_split(fields_per_doc, term: str, cells: _Cells, alphabet: set[str]):
    """把一个词在每个位置切成两段（两段都至少两个字），当成两个词按原容忍度各找一遍。

    取「对上全部两段」的方案最多的那一种切法（一样多时取总分高的）；每种切法都没有方案对上两段时，
    退而取部分命中的方案最多的那一种。返回 (检索结果, 命中方式)；哪种切法都列不出方案返回 None。
    """
    best = None  # (是否全部对上, 方案数, 总分, results, 命中方式)
    for cut in range(2, min(len(term), SPLIT_MAX_LENGTH) - 1):
        plans = ((term[:cut], budgets(cut)), (term[cut:], budgets(len(term) - cut)))
        if not all(_plausible(part, part_budget, alphabet) for part, part_budget in plans):
            continue
        results = [_match_doc(fields, plans, cells, alphabet) for fields in fields_per_doc]
        chosen, mode = _select(list(results), 2, len(fields_per_doc), split=True)
        if not chosen:
            continue
        key = (mode == MODE_FUZZY, len(chosen), sum(results[index][1] for index in chosen))
        if best is None or key > best[:3]:
            best = (*key, results, mode)
    return None if best is None else (best[3], best[4])


def search(docs: tuple[SearchDoc, ...] | list[SearchDoc], keyword: str) -> SearchOutcome:
    """在 ``docs`` 里按关键字检索，结果按相关性从高到低。没有关键字时全部原样返回（:data:`MODE_EXACT`、没有高亮）。"""
    terms = split_terms(keyword)
    if not terms:
        return SearchOutcome(tuple(DocMatch(doc.key, 0.0, (), {}) for doc in docs), MODE_EXACT)

    plans = tuple((term, budgets(len(term))) for term in terms)
    cells = _Cells(CELL_BUDGET)
    fields_per_doc = [
        {name: skeleton(text) for name, text in doc.fields.items() if name in FIELD_WEIGHTS} for doc in docs
    ]
    alphabet = {char for fields in fields_per_doc for text, _ in fields.values() for char in text}
    results = [_match_doc(fields, plans, cells, alphabet) for fields in fields_per_doc]
    chosen, mode = _select(list(results), len(terms), len(docs), split=False)
    if not chosen and mode != MODE_PARTIAL and len(terms) == 1 and len(terms[0]) >= RELAX_MIN_LENGTH:
        # 只有一个词、按原容忍度一条都没有：先试切成两段，切不出来再放宽一档
        split = _match_split(fields_per_doc, terms[0], cells, alphabet)
        if split is None:
            wider = (terms[0], relaxed(len(terms[0])))
            results = [_match_doc(fields, (wider,), cells, alphabet) for fields in fields_per_doc]
        else:
            results = split[0]
        chosen, mode = _select(list(results), 2 if split is not None else 1, len(docs), split=split is not None)
    return SearchOutcome(
        tuple(DocMatch(docs[index].key, results[index][1], tuple(results[index][0]), results[index][2]) for index in chosen),
        mode,
    )
