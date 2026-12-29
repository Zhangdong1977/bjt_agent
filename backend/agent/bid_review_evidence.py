# -*- coding: utf-8 -*-
"""审读-修订轮的招标原文证据与回查门禁（2026-12-21 复盘 50 号 §六）。

生产事故（审读任务 ec41cf6e，学生作业本采购标）：审读/修订 prompt 里叫「招标要求原文」的那一段，
其实是解读步骤归纳的要点——只取前 20 条、每条 200 字、合计 3,000 字（bid_wizard_agent.
tender_requirements_text）。公告最高限价表里的成品尺寸 185mm×260mm、评分表的「★项 15 分 /
▲项 10 分」、第 23 条要点（合同期满前 30 日考核续签）都不在里面，审读模型据此断言「招标要求
原文未给出 / 无依据 / 虚构」，修订照办：20 个修订章把招标明文的尺寸、分值、续签条款删了。
近 30 天 11 个审读任务 49 条同类断言。

本模块全是确定性逻辑、不调模型，给审读补三样东西：

1. tender_context_text      要点区如实标注「系统归纳、不是原文」，带项目概况与评分标准，不再截到 20 条；
2. TenderEvidence           按章节正文里的尺寸 / 标准号 / 数值 / 引号短语到招标文件解析全文里检索命中的
                            原文片段——Reader 与 Revise 拿到的是能核对的原文；
3. guard_absence_findings   回查门禁：意见断言「招标文件未给出 X」而 X 在招标原文里检索得到时降为 low
                            （只进报告、不进修订），并在意见前写明回查结果；
   lost_tender_facts        修订回看：修订稿把驱动意见质疑过、且招标原文里有的规格 / 分值 / 时限删没了，
                            这次修订不采用（保留审读前正文）。

匹配一律在归一化后的文本上做（_norm_map：去空白、全角转半角、×/x/* 同形、毫米=mm、天=日……），
两侧文本走同一套规则；展示与日志用原文。招标文件解析文本会在短语中间换行（「后5\\n个日历日内」），
所以索引按整篇归一后的连续文本建、不按行拼。
"""

from __future__ import annotations

import bisect
import re
import unicodedata
from dataclasses import dataclass
from typing import Any, Iterable, Optional

__all__ = [
    "TenderEvidence",
    "extract_tokens",
    "guard_absence_findings",
    "is_absence_claim",
    "lost_tender_facts",
    "render_evidence",
    "tender_context_text",
]


# ---------------------------------------------------------------------------
# 归一化（带原文下标映射：展示片段、回写意见前缀都要用原文）
# ---------------------------------------------------------------------------

# 标点同形：破折号/波浪号统一成 "-"，乘号统一成 "x"
_DASH_TRANS = {
    "—": "-", "–": "-", "‑": "-", "−": "-", "―": "-", "－": "-", "~": "-", "～": "-",
    "×": "x", "✕": "x", "＊": "x", "*": "x",
}
# 计量单位同义（先长后短）
_WORD_UNITS = (
    ("平方毫米", "mm2"), ("平方厘米", "cm2"), ("平方米", "m2"), ("立方米", "m3"),
    ("毫米", "mm"), ("厘米", "cm"), ("公里", "km"), ("千米", "km"),
    ("千克", "kg"), ("公斤", "kg"), ("千瓦", "kw"), ("兆帕", "mpa"), ("千帕", "kpa"),
    ("毫升", "ml"),
)
# 「3个日历日 / 3日历日」的「个」可省略，两种写法要认成同一个
_GE_OPTIONAL_RE = re.compile(r"(?:日历日|工作日|工作天|个月|周|小时)")


def _norm_map(text: str) -> tuple[str, list[int]]:
    """归一化文本，并返回每个归一后字符在原文中的下标（两侧文本走同一套规则）。"""
    if not text:
        return "", []
    # 逐字 NFKC，保住「归一后下标 → 原文下标」
    chars: list[str] = []
    raw_index: list[int] = []
    for idx, raw in enumerate(text):
        for ch in unicodedata.normalize("NFKC", raw):
            chars.append(ch)
            raw_index.append(idx)
    s = "".join(chars)
    out: list[str] = []
    src: list[int] = []
    i, n = 0, len(s)
    while i < n:
        ch = s[i]
        if ch.isspace():
            i += 1
            continue
        word_hit = False
        for word, unit in _WORD_UNITS:
            if s.startswith(word, i):
                out.append(unit)
                src.extend(raw_index[i:i + len(unit)])
                i += len(word)
                word_hit = True
                break
        if word_hit:
            continue
        prev = out[-1] if out else ""
        if ch == "米" and (prev.isdigit() or prev == "x"):
            out.append("m")
            src.append(raw_index[i])
            i += 1
            continue
        if ch == "天" and prev.isdigit():
            out.append("日")
            src.append(raw_index[i])
            i += 1
            continue
        if ch == "个" and prev.isdigit() and _GE_OPTIONAL_RE.match(s, i + 1):
            i += 1
            continue
        out.append(_DASH_TRANS.get(ch, ch).lower())
        src.append(raw_index[i])
        i += 1
    return "".join(out), src


def _norm(text: str) -> str:
    return _norm_map(text)[0]


# ---------------------------------------------------------------------------
# 事实片段（token）抽取：在归一化文本上做
# ---------------------------------------------------------------------------

_N = r"\d+(?:\.\d+)?"
_PHYS_UNIT = (
    r"(?:日历日|工作日|工作天|小时|分钟|秒|个月|周|星期|日|mm|cm|km|m2|m3|kg|kw|ml|mpa|kpa|℃|°c|%"
    r"|克|吨|升|倍|m(?![a-z])|g(?![a-z])|l(?![a-z])|t(?![a-z]))"
)
_SPEC_UNIT = rf"(?:{_PHYS_UNIT}|年|页|字|万元|亿元|千元|元|分)"
_GEN_UNIT = (
    r"(?:个|人|名|位|家|种|类|级|档|台|套|辆|艘|架|间|层|栋|座|处|项|条|份|张|本|册|卷|箱|包|袋"
    r"|桶|瓶|盒|批|次|期|届|场|段|步|道|遍|轮|回)"
)
_QUOTE_RE = re.compile(r"[「『“‘]([^」』”’\n]{4,60})[」』”’]")
_DIM_RE = re.compile(rf"(?<![\d.])({_N}(?:mm|cm|m|km)(?:x{_N}(?:mm|cm|m|km))+)(?![a-z\d])")
_CODE_RE = re.compile(r"(?<![a-z0-9])([a-z]{1,6}(?:/[a-z]{1,8})?)(\d{2,6}(?:[.\-]\d{1,4}){0,3})(?![a-z0-9])")
_NUM_UNIT_RE = re.compile(rf"(?<![\d.])({_N})({_SPEC_UNIT}|{_GEN_UNIT})(?![a-z])")
_SPEC_UNIT_RE = re.compile(_SPEC_UNIT)
_YEAR_TOKEN_RE = re.compile(r"20\d{2}年")
# 引号前是「原文/规定/明确…」的，引的是招标原话，不是被质疑的正文取值
_TENDER_INTRO_RE = re.compile(r"(?:原文|规定|明确|写明|载明|列明|要求|仅|只)(?:为|系|：|:)?$")

_CN_DIGITS = "零一二三四五六七八九"
# 修订回看认的数值片段：时限、评分、物理量（年份、金额、页数这类修订时正常会改的不认）
_LOOKBACK_UNIT_RE = re.compile(
    rf"^{_N}(?:日历日|工作日|工作天|小时|分钟|个月|周|星期|日|分|mm|cm|km|m2|m3|kg|kw|ml|mpa|kpa"
    rf"|℃|°c|%|克|吨|升|倍|m|g|l|t)$"
)


def _cn_num(value: int) -> str:
    """1～99 的中文数字（「30 日」在招标原文里可能写作「三十日」）。"""
    if value <= 0 or value >= 100:
        return ""
    tens, ones = divmod(value, 10)
    if tens == 0:
        return _CN_DIGITS[ones]
    head = "十" if tens == 1 else _CN_DIGITS[tens] + "十"
    return head if ones == 0 else head + _CN_DIGITS[ones]


@dataclass
class Token:
    norm: str            # 归一化形态（匹配用）
    raw: str             # 原文形态（展示用）
    kind: str            # dim=尺寸 / code=标准号 / quote=引号短语 / num=带具体单位的数值 / generic=泛单位数值
    start: int = 0       # 在归一化文本里的起始下标
    ctx: str = ""        # 归一化前文（最多 6 个汉字）：带上下文优先匹配，「30日」这类短片段才不会乱命中
    tender_quote: bool = False   # 引号短语是在引招标原话（不是被质疑的正文取值）


def _ctx_prefix(norm_text: str, start: int) -> str:
    m = re.search(r"[\u4e00-\u9fff]{1,6}$", norm_text[max(0, start - 8):start])
    return m.group(0) if m else ""


def extract_tokens(text: str) -> list[Token]:
    """从一段文本里抽出可到招标原文里核对的事实片段（按出现顺序去重）。

    抽取顺序即优先级：引号短语（4～60 字，须含数字或汉字）→ 尺寸（185mm×260mm）→ 标准号
    （GB 40070—2021、T/JYBZ 006—2018）→ 带具体单位的数值（5个日历日、15分、70克）→ 泛单位数值
    （3项、2名）。引号里的数值、尺寸照抽（「期满前30日…」整句在原文里找不到，「30日」找得到）；
    其余已被高优先级片段覆盖的区间不再重复抽（「185mm×260mm」不会再抽出两个「mm」数值）。

    引号前是「原文/规定/明确…」的短语是在引招标原话（tender_quote），其中的数值、尺寸同样标记——
    回查门禁不拿审读自己已经引到的招标原话当「被质疑的取值在原文里有」的证据。
    """
    norm, src = _norm_map(text or "")
    if not norm:
        return []
    work = list(norm)        # 已覆盖的区间用空格盖掉（等长，下标不变）
    found: list[Token] = []
    quoted_spans: list[tuple[int, int]] = []     # 引招标原话的引号区间

    def take(start: int, end: int, value: str, kind: str, *, mask: bool = True) -> None:
        last = min(end, len(src)) - 1
        raw = text[src[start]:src[last] + 1] if last >= start else value
        inside_quote = any(a <= start < b for a, b in quoted_spans)
        found.append(Token(norm=value, raw=raw.strip() or value, kind=kind, start=start,
                           ctx=_ctx_prefix(norm, start), tender_quote=inside_quote))
        if mask:
            for k in range(start, min(end, len(work))):
                work[k] = " "

    for m in _QUOTE_RE.finditer(norm):
        inner = m.group(1)
        if not re.search(r"[\d\u4e00-\u9fff]", inner):
            continue
        is_tender_quote = bool(_TENDER_INTRO_RE.search(norm[max(0, m.start() - 6):m.start()]))
        if is_tender_quote:
            quoted_spans.append((m.start(1), m.end(1)))
        take(m.start(1), m.end(1), _norm(inner), "quote", mask=False)
        work[m.start()] = " "
        work[m.end() - 1] = " "      # 只盖引号：引号里的数值、尺寸下面还要抽
    for m in _DIM_RE.finditer("".join(work)):
        take(m.start(1), m.end(1), m.group(1), "dim")
    for m in _CODE_RE.finditer("".join(work)):
        take(m.start(), m.end(), m.group(1) + m.group(2), "code")
    for m in _NUM_UNIT_RE.finditer("".join(work)):
        unit = m.group(2)
        take(m.start(), m.end(), m.group(1) + unit, "num" if _SPEC_UNIT_RE.fullmatch(unit) else "generic")

    result: list[Token] = []
    seen: set[str] = set()
    for token in sorted(found, key=lambda item: item.start):
        # 纯年份（2027年）在哪份招标文件里都有，拿它检索只会把公告抬头翻出来
        if token.norm not in seen and not _YEAR_TOKEN_RE.fullmatch(token.norm):
            seen.add(token.norm)
            result.append(token)
    return result


# ---------------------------------------------------------------------------
# 招标原文索引
# ---------------------------------------------------------------------------

class TenderEvidence:
    """招标文件解析全文的索引：某个片段在不在原文里、命中的是哪一行、前后文是什么。

    归一化后的全文连成一串（不按行拼）——解析文本会在短语中间换行（「后5\\n个日历日内」），
    按行建索引这类片段永远检索不到。
    """

    def __init__(self, markdown: str, *, max_chars: int = 3_000_000) -> None:
        text = (markdown or "")[:max_chars]
        self._text = text
        self._blob, self._src = _norm_map(text)        # _src：归一化下标 → 原文下标（单调不减）
        # 各行首个非空白字符在归一化全文里的下标与行号（空行、纯图片引用行没有归一化字符，跳过）
        self._starts: list[int] = []
        self.line_numbers: list[int] = []
        offset = 0
        for number, raw in enumerate(text.split("\n"), start=1):
            first = offset + (len(raw) - len(raw.lstrip()))
            pos = bisect.bisect_left(self._src, first)
            if pos < len(self._src) and (not self._starts or pos > self._starts[-1]):
                self._starts.append(pos)
                self.line_numbers.append(number)
            offset += len(raw) + 1

    def __len__(self) -> int:
        return len(self._starts)

    @property
    def available(self) -> bool:
        return bool(self._blob)

    @staticmethod
    def _variants(token: Token) -> list[str]:
        """同一个片段的几种写法：带前文的优先（「合同期满前30日」比裸「30日」准），前文由长到短，
        最后是裸片段与中文数字写法。"""
        variants: list[str] = []
        for size in (6, 4, 2):
            if len(token.ctx) >= size and not token.tender_quote:
                variants.append(token.ctx[-size:] + token.norm)
        variants.append(token.norm)
        m = re.fullmatch(r"(\d{1,2})(日历日|工作日|工作天|个月|周|星期|小时|分钟|日|年)", token.norm)
        if m:
            cn = _cn_num(int(m.group(1)))
            if cn:
                if token.ctx and not token.tender_quote:
                    variants.append(token.ctx[-4:] + cn + m.group(2))
                variants.append(cn + m.group(2))
        return variants

    def _find(self, token: Token) -> tuple[int, str]:
        """返回 (命中位置, 命中的写法)；没命中为 (-1, "")。"""
        for variant in self._variants(token):
            pos = self._blob.find(variant)
            if pos >= 0:
                return pos, variant
        return -1, ""

    def line_number(self, token: Token) -> Optional[int]:
        pos, _ = self._find(token)
        if pos < 0:
            return None
        return self.line_numbers[bisect.bisect_right(self._starts, pos) - 1]

    def has(self, token: Token) -> bool:
        return self._find(token)[0] >= 0

    def _range(self, pos: int, length: int, *, width: int = 70) -> tuple[int, int]:
        """命中处前后的原文区间（解析文本每行只有二十来个字，按字数取窗口自然带上前后行）。"""
        start = max(0, self._src[pos] - width)
        last = min(pos + length, len(self._src)) - 1
        end = min(len(self._text), self._src[last] + width + 1)
        return start, end

    def _text_of(self, start: int, end: int) -> str:
        body = re.sub(r"\s*\n\s*", " ", self._text[start:end]).strip()
        return ("…" if start > 0 else "") + body + ("…" if end < len(self._text) else "")

    def excerpts(
        self, tokens: Iterable[Token], *, max_lines: int = 14, max_chars: int = 2_800
    ) -> list[dict[str, Any]]:
        """按片段检索原文：命中的片段越多越靠前，同分按原文顺序；受条数与字数预算约束。

        每条 = {line: 解析文本行号, hits: [命中片段…], text: 命中处前后的原文}。
        窗口重叠的命中合成一条（评分表一句话被拆成两行、相邻两个标准号各中一次时不必各占一条）。
        """
        found: list[tuple[int, Token, str]] = []
        for token in tokens:
            pos, variant = self._find(token)
            if pos >= 0:
                found.append((pos, token, variant))
        if not found:
            return []
        merged: list[dict[str, Any]] = []
        for pos, token, variant in sorted(found, key=lambda item: item[0]):
            start, end = self._range(pos, len(variant))
            for group in merged:
                if start <= group["end"] + 30 and end >= group["start"] - 30:
                    group["start"], group["end"] = min(group["start"], start), max(group["end"], end)
                    if all(item.norm != token.norm for item in group["tokens"]):
                        group["tokens"].append(token)
                    break
            else:
                merged.append({"start": start, "end": end, "pos": pos, "tokens": [token]})
        ranked = sorted(merged, key=lambda group: (-len(group["tokens"]), group["pos"]))
        result: list[dict[str, Any]] = []
        used = 0
        for group in ranked[:max_lines]:
            text = self._text_of(group["start"], group["end"])
            if used + len(text) > max_chars and result:
                break
            result.append(
                {
                    "line": self.line_number_of_pos(group["pos"]),
                    "hits": [item.raw or item.norm for item in group["tokens"]],
                    "text": text,
                }
            )
            used += len(text)
        return result

    def line_number_of_pos(self, pos: int) -> int:
        return self.line_numbers[max(0, bisect.bisect_right(self._starts, pos) - 1)]


def render_evidence(excerpts: list[dict[str, Any]]) -> str:
    """原文片段 → prompt 文本（没有命中时给一句实话，不编）。"""
    if not excerpts:
        return "（本批章节里的数值、标准号、引号短语在招标文件解析文本中没有检索到对应行——这不等于招标文件没有规定；下「招标文件未给出」类断言前须能指出出处）"
    return "\n".join(
        "- （解析文本第 %d 行｜命中：%s）%s" % (item["line"], "、".join(item["hits"][:4]), item["text"])
        for item in excerpts
    )


# ---------------------------------------------------------------------------
# 1. 要点区
# ---------------------------------------------------------------------------

_TENDER_CONTEXT_MAX_CHARS = 16_000
_BASIC_VALUE_MAX_CHARS = 600
_CONTEXT_HEADER = (
    "【说明】以下是系统从招标文件归纳的要点，不是原文：要点里没有的数值、条款、分值不等于招标文件没有；"
    "下文另附按本章内容检索出的招标文件原文片段，片段里出现的规格、数量、时限、分值、名称都是招标明文。"
)


def tender_context_text(analysis: dict[str, Any] | None) -> str:
    """审读/修订 prompt 的「招标要求」区：项目概况 + 评分标准 + 招标需求要点，如实标注是系统归纳。

    此前只给前 20 条要点（每条 200 字）：最高限价表里的成品尺寸、评分表的分值构成、排在第 20 条
    之后的续签条款都不在其中，审读却把这段叫「招标要求原文」（2026-12-21 复盘 50 号 §六）。
    """
    if not isinstance(analysis, dict):
        return ""
    sections: list[tuple[str, list[str]]] = []

    basic = analysis.get("basic") if isinstance(analysis.get("basic"), dict) else {}
    basic_lines = [
        "%s：%s" % (key, str(value).strip()[:_BASIC_VALUE_MAX_CHARS])
        for key, value in basic.items()
        if str(value or "").strip()
    ]
    if basic_lines:
        sections.append(("项目概况", basic_lines))

    scores: list[str] = []
    raw_scores = analysis.get("scoring_items")
    for raw in raw_scores[:40] if isinstance(raw_scores, list) else []:
        if not isinstance(raw, dict):
            continue
        title = str(raw.get("title") or "").strip()
        if not title:
            continue
        weight = str(raw.get("weight") or "").strip()
        criteria = str(raw.get("criteria") or "").strip()[:300]
        scores.append("%s（%s）：%s" % (title[:80], weight, criteria) if weight else "%s：%s" % (title[:80], criteria))
    if scores:
        sections.append(("评分标准", scores))

    raw_items = analysis.get("tender_requirements")
    requirement_lines = [
        str(raw or "").strip()[:400]
        for raw in (raw_items[:60] if isinstance(raw_items, list) else [])
        if str(raw or "").strip()
    ]
    if requirement_lines:
        sections.append(("招标需求要点", requirement_lines))

    if not sections:
        return ""
    parts = [_CONTEXT_HEADER]
    for title, lines in sections:
        parts.append("【%s】" % title)
        parts.extend("- %s" % line for line in lines)
    return "\n".join(parts)[:_TENDER_CONTEXT_MAX_CHARS]


# ---------------------------------------------------------------------------
# 3. 回查门禁
# ---------------------------------------------------------------------------

# 一句话是否在断言「招标文件里没有某内容」——三类写法，都要求这句话里有招标 / 评标字样
_TENDER_MENTION_RE = re.compile(r"招标|比选文件|采购文件|采购要求|评分(?:标准|办法|细则)|评标(?:办法|细则|标准)")
# 无依据式（强）：直接下「没有依据」结论的措辞。「严禁虚构」「避免被质疑虚构」是引用口径卡或描述风险，不算
_BASISLESS_STRONG_RE = re.compile(
    r"无出处|无依据|无对应|凭空|(?<!严禁)(?<!不得)(?<!避免)(?<!防止)(?<!杜绝)(?<!质疑)虚构|编造|臆造|杜撰"
)
# 无依据式（弱）：「擅自 / 自拟」——同一句里若是在对照草稿写错（「写成」「弱化」「不一致」），不算
_BASISLESS_WEAK_RE = re.compile(r"自拟|擅自")
_COMPARISON_CUE_RE = re.compile(r"写成|改为|改写|弱化|不一致|矛盾|偏离|相反|不符")
# 主语式：招标文件 / 招标要求原文 …（并、均、只、仅）未 / 没有 / 无 + 谓语；两者之间不超过二十四个字
_TENDER_SUBJECT_NEG_RE = re.compile(
    r"(?:招标|比选|采购)(?:文件|公告|要求|原文|需求)[^。；;]{0,24}?(?:并|均|也|只|仅|再|曾|亦)?"
    r"(?:未|没有|并无|并未|不曾|未曾|无|没)"
    r"(?:给出|明确|规定|提供|写明|列明|载明|提及|设置|限定|约定|注明|涉及|包含|说明|指出|公布|要求|允许|指定|提到|写出|列出|出现|对应)"
    r"|招标(?:未|没有|无)(?:给出|明确|规定|提供|要求|允许|设置|限定|提及)"
)
# 描述后果的分句（「可能被认定未提供检测报告」——否定的是评审结论，不是招标文件）
_CONSEQUENCE_RE = re.compile(r"可能|会被|被认定|认定为|视为|判为|质疑")
_QUOTED_SPAN_RE = re.compile(r"「[^」]*」|“[^”]*”|‘[^’]*’|『[^』]*』")


def is_absence_claim(issue: str) -> bool:
    """审读意见是否在断言「招标文件里没有某内容」。按句判断（。；换行切分）。

    两类写法算（都要求这句话里有招标 / 评标字样）：
    - 主语式：招标文件 / 招标要求原文 …（并、均、只、仅）未 / 没有 / 无 + 给出、明确、规定、提供、设置、
      出现、对应…——招标字样与否定谓语之间（引号内容、描述后果的分句不计）不超过二十四个字；
    - 无依据式：无出处、无依据、无对应、凭空、虚构、编造、臆造、杜撰（「擅自 / 自拟」在同句没有
      对照措辞时才算）。
    不算的：「未回应招标要求」「未按原文响应」（否定谓语不在表里）、「可能被认定未提供检测报告」
    （否定的是评审结论）、「严禁虚构」「避免被质疑虚构」（引用口径卡 / 描述风险）。
    """
    for sentence in re.split(r"[。；;\n]", issue or ""):
        if not _TENDER_MENTION_RE.search(sentence):
            continue
        if _BASISLESS_STRONG_RE.search(sentence):
            return True
        if _BASISLESS_WEAK_RE.search(sentence) and not _COMPARISON_CUE_RE.search(sentence):
            return True
        stripped = _QUOTED_SPAN_RE.sub("“”", sentence)
        joined = "".join(
            part for part in re.split(r"[，,]", stripped) if not _CONSEQUENCE_RE.search(part)
        )
        if _TENDER_SUBJECT_NEG_RE.search(joined):
            return True
    return False


def _tender_hits(issue: str, evidence: "TenderEvidence", kinds: tuple[str, ...]) -> list[Token]:
    hits: list[Token] = []
    for token in extract_tokens(issue):
        if token.kind not in kinds or token.tender_quote:
            continue
        if all(item.norm != token.norm for item in hits) and evidence.has(token):
            hits.append(token)
    return hits


_GUARD_PREFIX = (
    "〔系统回查招标原文：「{hits}」在招标文件中有原文命中，「招标文件未给出/无依据」的断言不成立或存疑，未自动修订〕"
)


def guard_absence_findings(
    findings: list[dict[str, str]], evidence: Optional[TenderEvidence]
) -> tuple[list[dict[str, str]], list[dict[str, str]]]:
    """回查门禁：断言「招标文件未给出 X」而 X 在招标原文里检索得到的 high/medium 意见降为 low。

    返回 (处理后的清单, 被降级的意见)。只降级、不删除——意见连同回查结果照常进报告，用户看得到。
    引的是招标原话的引号短语（「原文仅规定“…”」）不算命中：那是审读手里已有的出处，不是被质疑的取值。
    没有招标原文（老向导 / 文件读不到）时不做任何事。
    """
    if evidence is None or not evidence.available:
        return findings, []
    kept: list[dict[str, str]] = []
    downgraded: list[dict[str, str]] = []
    for item in findings or []:
        issue = str(item.get("issue") or "")
        if item.get("severity") in ("high", "medium") and not issue.startswith("〔") and is_absence_claim(issue):
            hits = _tender_hits(issue, evidence, ("dim", "code", "quote", "num"))
            if hits:
                downgraded.append(dict(item))
                item = {
                    **item,
                    "severity": "low",
                    "issue": _GUARD_PREFIX.format(hits="、".join(t.raw or t.norm for t in hits[:3])) + issue,
                }
        kept.append(item)
    return kept, downgraded


def lost_tender_facts(
    before: str, after: str, issue_text: str, evidence: Optional[TenderEvidence]
) -> list[Token]:
    """修订回看：审读前正文里有、修订稿里没了、招标原文里有、且驱动意见提到过的事实片段。

    三个条件缺一不可——
    - 驱动意见须是「招标文件未给出 / 无依据」类断言：意见明确给出了正确取值的修订（如「招标要求
      为 3 个工作日，本节写成 3 个日历日」）删掉写错的值是应该的，不在回看范围；
    - 片段须在驱动意见里出现过：修订代理自己顺手删的不算（那由 prompt 约束）；
    - 片段须在招标原文里：招标原文里没有的值被删，正是审读该干的。
    返回被删掉的片段（空列表＝修订可以采用）。
    """
    if evidence is None or not evidence.available or not is_absence_claim(issue_text):
        return []
    after_norm = _norm(after or "")
    issue_norm = _norm(issue_text)
    lost: list[Token] = []
    for token in extract_tokens(before or ""):
        if token.kind not in ("dim", "code") and not _LOOKBACK_UNIT_RE.fullmatch(token.norm):
            continue
        if token.norm in after_norm or token.norm not in issue_norm or not evidence.has(token):
            continue
        lost.append(token)
    return lost
