"""严重度判定表（doc 33 的 3.3）：按「规则 + 检查项」把问题措辞映射到固定等级.

根因（复盘 P1）：64 个检查项里 56 个横跨 ≥3 个严重度，"签章缺失"667 条里待确认 310 /
critical 225 / major 119 / minor 13。严重度一直由各子代理的 LLM 自由判定——四份规则文档
里都没有 severity 口径（26 号事故的根因之一就是"定级无引导"），同一性质的问题在不同
任务被判成不同等级。

做法（26 号"负面断言必须封死例外口子"的同一原则）：

- 表里声明过的 symptom → 用表的等级，不允许模型自行升降（severity_source="table"）；
- 该检查项有表、但这条的措辞一个 symptom 都没对上 → needs_confirmation，**不允许自行
  升为 critical**（severity_source="table_unmatched"）；
- 该规则没有表 → 维持现状（模型判定 + 继承检查项等级，severity_source="llm"/"inherited"）。

两个补充（2026-11-29 预发布任务 B，上线前抓到）：

- 关键词处在否定语境里不算命中（「逐条响应无遗漏」「未发现不符合项」里的"遗漏""不符合"），
  见 _is_negated；
- 「合规说明行」（标题以「…未发现不符合项」结尾、正文没有任何问题措辞）不是修改事项：按 minor
  列出、不标待确认（severity_source="compliant_statement"），见 is_compliant_statement。

等级口径（按后果定，与 26 号给 A011 定的口径一致）：

- critical：按招标文件的表述会直接导致否决 / 废标 / 无效，或属于典型废标情形
  （证照缺失 / 过期 / 伪造 / 主体不一致，关键位置未签章，否决条款未响应）；
- major：实质性不符合但通常扣分 / 澄清，或形式瑕疵；
- minor：轻微用字 / 格式差异，不影响有效性；
- needs_confirmation：现有代码里它是独立布尔字段 needs_confirmation（不是 severity 的取值）。
  "看不清 / 无法辨认"类问题统一为 major + 待确认——定 critical 过重、定 minor 过轻，
  也不沿用模型的原判（那正是口径不统一的来源）。

本模块只是数据 + 纯函数；接线见 atomize.apply_severity_table。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Optional

# 开关在 config：review_severity_table_enabled（REVIEW_SEVERITY_TABLE_ENABLED），默认 True——
# 2026-11-29 用户看过口径说明后决定开启（此前默认 False，等业务口径确认）。读取点：pipeline._severity_table_step。

CRITICAL, MAJOR, MINOR = "critical", "major", "minor"
KEEP = "keep"                 # 严重度不动（保持模型 / 检查项给的等级）


@dataclass(frozen=True)
class Symptom:
    """一类问题的定级：match 是一组正则（多数是字面量），任一命中即匹配.

    level = critical / major / minor（按表定级）或 keep（严重度不动，只用于"只能人工确认"的
    检查项与兜底行）；confirm = 要人工核对（落到行上的 needs_confirmation）。
    """

    level: str
    match: tuple = ()          # 空 = 兜底行（前面的 symptom 都没命中时落到这里）
    confirm: bool = False


def _s(level: str, *match: str, confirm: bool = False) -> Symptom:
    assert level in (CRITICAL, MAJOR, MINOR, KEEP), level
    return Symptom(level=level, match=match, confirm=confirm)


def _catch_all() -> Symptom:
    """兜底行：前面的 symptom 都没命中 → 表外，一律待确认（由调用方保证不以 critical 出现）."""
    return _s(KEEP, confirm=True)


def _review_only(*match: str, max_severity: str = MAJOR) -> tuple[list[Symptom], str]:
    """一个"只能人工确认"的检查项：列出的措辞 → 待确认；没列出的 → 表外待确认.

    这类检查项（识别清单是否建全、汇总输出是否完整）的问题本身不是对投标文件的实质
    判定，模型给的 critical 不可信——整个检查项的严重度封顶在 max_severity。
    """
    return [_s(KEEP, *match, confirm=True), _catch_all()], max_severity


# ---------------------------------------------------------------------------
# 判定表：规则编码 → 检查项名 → ([Symptom…], 该检查项的严重度上限)
# 先匹配先得，顺序即优先级。检查项名取自 docs/rules-all 下各规则文档的「检查项名称」，
# 匹配时两边都做归一化。
# ---------------------------------------------------------------------------

_NO_CAP = CRITICAL

SEVERITY_TABLES: dict[str, dict[str, tuple[list[Symptom], str]]] = {
    # ------------------------------------------------------------------
    # A009 明确否决条款检查：本规则项项都对应否决条款，未响应 / 不满足即废标
    # ------------------------------------------------------------------
    "A009": {
        # 检查清单没建全 = 后面所有响应检查都不可信；这是对检查过程的评价，不是对投标文件的判定
        "招标文件否决条款识别与分类": _review_only("未完整识别", "遗漏重要否决", "未准确分类", "未形成清晰"),
        "集中列出否决条款的响应检查": (
            [_s(CRITICAL,
                "未提供", "未响应", "未按要求签署", "未按要求盖章", "未加盖", "未签章", "未签字",
                "仅响应", "遗漏", "响应表述模糊", "空白", "缺失"),
              _s(MAJOR, "无法确认", "待确认", "待核实", "未能确认", "无法核实", "不清晰", confirm=True),
              _catch_all()],
            _NO_CAP,
        ),
        "分散否决条款的响应检查": (
            [  # 证照主体 / 真伪问题：典型废标情形
                _s(CRITICAL,
                   "弄虚作假", "伪造", "冒用", "不一致", "不符", "未提供", "未响应", "已过期", "失效",
                   "不符合", "缺少", "缺失"),
                # 看不清 = 要人工核对原件才能定性
                _s(MAJOR, "模糊", "无法识别", "无法辨认", "不清晰", "无法确认", "待确认", "待核实", "未能确认",
                  confirm=True),
                _catch_all(),
            ],
            _NO_CAP,
        ),
        # 汇总行是对前面检查项的复述，不独立定级
        "否决条款检查结果汇总输出": _review_only("未完整", "未清晰", "缺少", "未给出", "不完整"),
    },
    # ------------------------------------------------------------------
    # B001 资格项检查：资格条件不满足 = 废标
    # ------------------------------------------------------------------
    "B001": {
        "资格项要求提取与确认": _review_only("未完整提取", "遗漏关键", "未明确"),
        "仅需图片型证明材料检查": (
            [_s(CRITICAL,
                "未提供", "无任何图片", "缺失", "空白占位", "不一致", "已过期", "失效", "不符合资格",
                "晚于", "早于", "伪造", "弄虚作假", "冒用"),
              _s(MAJOR, "模糊", "破损", "遮挡", "无法识别", "无法辨认", "无法确认", "待确认", "待核实",
                "未能确认", "未识别", confirm=True),
              _catch_all()],
            _NO_CAP,
        ),
        "图片+文字型证明材料检查": (
            [_s(CRITICAL,
                "未提供", "缺失", "未填写", "空缺", "遗漏", "不一致", "已过期", "失效", "不符合",
                "伪造", "弄虚作假", "冒用"),
              _s(MAJOR, "模糊", "破损", "遮挡", "无法识别", "无法辨认", "无法确认", "待确认", "待核实",
                "未能确认", "未识别", confirm=True),
              _catch_all()],
            _NO_CAP,
        ),
        "仅需文字型信息检查": (
            [_s(CRITICAL, "未填写", "空缺", "遗漏", "不一致", "不符合", "前后不一致", "弄虚作假"),
              _s(MAJOR, "无法确认", "待确认", "待核实", "未能确认", confirm=True),
              _catch_all()],
            _NO_CAP,
        ),
        "资格项有效期检查": (
            [_s(CRITICAL, "已失效", "过期", "失效", "早于", "晚于", "无法覆盖", "未完全覆盖", "不满足"),
              _s(MAJOR, "无法确认", "待确认", "待核实", "未能确认", "无法识别", confirm=True),
              _catch_all()],
            _NO_CAP,
        ),
    },
    # ------------------------------------------------------------------
    # C001 重点项（加星项）检查：重点项分"废标项"与"扣分项"，按结论里的判定词分
    # ------------------------------------------------------------------
    "C001": {
        "招标文件重点项识别与确认": _review_only("未完整识别", "遗漏", "未明确", "未准确记录"),
        "重点项响应情况检查": (
            [  # 明确写了废标 / 否决的 → critical；写了扣分的 → major
                _s(CRITICAL, "废标", "否决", "无效", "不予受理"),
                _s(MAJOR, r"扣\d", r"扣[一二三四五六七八九十0-9.]+分", "扣分", "失分"),
                # 既没说废标也没说扣分：判定标准没落到这一条上 → 表外，待确认且不许是 critical
                _catch_all(),
            ],
            _NO_CAP,
        ),
        "重点项检查结果汇总输出": _review_only("未完整", "未明确", "未准确", "不完整"),
    },
    # ------------------------------------------------------------------
    # E001 签字盖章检查：公章 / 签字缺失是典型废标情形；模糊 / 类型争议要人工确认
    # ------------------------------------------------------------------
    "E001": {
        "投标人公章检查": (
            [_s(MAJOR, "模糊", "无法辨认", "无法识别", "不清晰", "无法确认", "待确认", "待核实", "未能确认",
                confirm=True),
              _s(CRITICAL,
                 "未加盖", "未盖", "无公章", "无任何公章", "未提供", "空白", "缺失", "不一致", "伪造", "冒用",
                 "合同章", "财务章", "业务章", "部门章"),
              _catch_all()],
            _NO_CAP,
        ),
        "法定代表人或委托代理人签字检查": (
            [_s(MAJOR, "模糊", "无法辨认", "无法识别", "不清晰", "无法确认", "待确认", "待核实", "未能确认",
                confirm=True),
              _s(CRITICAL,
                 "空白", "未提供", "未签字", "无签字", "无手写签字", "打印", "不一致", "缺失", "伪造"),
              _catch_all()],
            _NO_CAP,
        ),
        "签字盖章完整性检查": (
            [_s(MAJOR, "模糊", "无法辨认", "无法识别", "不清晰", "无法确认", "待确认", "待核实", "未能确认",
                confirm=True),
              _s(CRITICAL,
                 "仅加盖", "仅有签字", "仅盖", "仅签", "只提供", "未加盖", "未签字", "遗漏", "部分遗漏",
                 "缺失", "不完整", "空白"),
              _catch_all()],
            _NO_CAP,
        ),
    },
}


# ---------------------------------------------------------------------------
# 匹配
# ---------------------------------------------------------------------------

def _norm(name: Any) -> str:
    """检查项名比对用的归一化：去掉全部非字母数字汉字（与 common.norm_name 同口径）."""
    return re.sub(r"[\W_]+", "", str(name or ""), flags=re.UNICODE)


def _rule_key(rule_code: Any) -> str:
    return str(rule_code or "").split(" ", 1)[0]


def _table_item_name(rule: str, check_item: Any) -> Optional[str]:
    """检查项名 → 判定表里的键名（完全相等优先；子代理改写标题首尾时按互为子串认）."""
    key = _norm(check_item)
    if not key:
        return None
    exact = [item for item in SEVERITY_TABLES[rule] if _norm(item) == key]
    if exact:
        return exact[0]
    loose = [
        item for item in SEVERITY_TABLES[rule]
        if min(len(_norm(item)), len(key)) >= 6 and (_norm(item) in key or key in _norm(item))
    ]
    return loose[0] if loose else None


_RANK = {MINOR: 1, MAJOR: 2, CRITICAL: 3}


# ---------------------------------------------------------------------------
# 否定语境（2026-11-29 预发布任务 B）：关键词命中即算，会把「没有这个问题」的句子判成有问题——
# 「…均已提供且逐条响应无遗漏」「…未发现不符合项」被判成 critical（"遗漏""不符合"命中）。
# 关键词紧前面（不看隔着标点的更早文字）是否定词时，这次命中不算。
# ---------------------------------------------------------------------------
# 多字否定词：对任何关键词都算否定，包括「未提供 / 不符合」这类本身以否定词开头的
# （「未发现不符合项」「没有未盖章的页面」）。
_NEGATOR_EXPLICIT = (
    r"未发现|不存在|未出现|未见|并非|并不能|无法认定|不得|没有|并无|均无|都没有|都无|全无|并不|均未|并未"
)
# 单字的「未 / 无 / 不」只对本身不是否定式的关键词算否定（「未失效」「无空白」「不构成废标」）：
# 它们紧挨着「不符合 / 未响应」时是「并不符合」这种别的词，或者「无不…」这种双重否定（下面单独认）。
_NEGATOR_ANY = _NEGATOR_EXPLICIT + r"|未|无|不"
# 否定词与关键词之间允许的衬字：「无任何遗漏」「未发现存在缺失」「没有出现空白」「不构成废标」。
# 只认这些词——中间隔了别的成分（「未盖章处缺失」「未逐条响应存在遗漏」「无日期的承诺函遗漏了」）
# 否定词说的就不是这个关键词，仍按命中。
_FILLER = (
    r"任何|一处|一项|存在|出现|发现|发生|构成|导致|属于|触及|达到|造成|认定为|视为|所谓|明显|实质"
    r"|有|的|了"
)
_EXPLICIT_NEGATION_RE = re.compile(r"(?:%s)(?:%s){0,3}$" % (_NEGATOR_EXPLICIT, _FILLER))
_ANY_NEGATION_RE = re.compile(r"(?:%s)(?:%s){0,3}$" % (_NEGATOR_ANY, _FILLER))
_NEGATION_PREFIX = ("未", "不", "无", "非")


def _is_negated(blob: str, start: int, keyword: str) -> bool:
    """``blob[start:]`` 处的这次 ``keyword`` 命中是否处在否定语境里（只看紧前面的文字）."""
    ctx = blob[max(0, start - 12):start]
    if not ctx:
        return False
    if keyword.startswith(_NEGATION_PREFIX):
        if ctx.endswith("无") and keyword.startswith("不"):
            return True                           # 「无不符合要求」= 没有不符合的
        return bool(_EXPLICIT_NEGATION_RE.search(ctx))
    return bool(_ANY_NEGATION_RE.search(ctx))


# 合规说明行：标题以「…未发现不符合项」这类纯合规表述结尾。原子化会把检查项说明里的
# 「已全部响应，未发现不符合项」也拆成一行（顶层问题行必须被覆盖），它不是修改事项——
# 既不该按表定级，也不该标「待确认」让用户去核对一个没问题的点。
# 三个条件都要满足（见 is_compliant_statement）：标题是纯合规表述；标题和问题描述里没有任何一张表认得的
# 问题措辞（引用里对上不算——引用的常是招标文件的要求原文，如「未提供承诺函的作否决处理」）；
# 问题和引用里没有转折 / 建议 / 待办类标志（「…均已满足，但第 3 页未盖章」仍按问题处理）。
_COMPLIANT_TITLE = re.compile(
    r"(?:未发现(?:任何)?(?:不符合项?|不符合情形|问题|异常|异常情形|违规|违规情形)"
    r"|无不符合项?|没有不符合项?|不存在不符合项?)$"
)
_TITLE_TAIL_PUNCT = re.compile(r"[。．.!！；;，,\s]+$")
_ISSUE_MARKERS = re.compile(
    r"但|然而|不过|却未|却仍|却没有|却将|除[^，。；,;]{1,12}外"
    r"|建议|需要|须|应当|应该|应予|需[补核完整改注说明确进]"
    r"|无法|未能|尚未|仍|待[补确核完改提明]"
)


def has_issue_phrase(text_value: Any) -> bool:
    """文本里有没有任何一张判定表认得的「问题措辞」（不在否定语境里）."""
    blob = re.sub(r"[\*`_]+", "", str(text_value or ""))
    return any(not _is_negated(blob, m.start(), m.group(0)) for m in _ALL_KEYWORDS_RE.finditer(blob))


def is_compliant_statement(title: Any, problem: Any, source_quote: Any) -> bool:
    """这一行是否只是「说明某处合规」，而不是一个需要修改的问题.

    三个条件都要满足，缺一个就按普通行走判定表：
    1. 标题以纯合规表述结尾（「…未发现不符合项」）；
    2. 标题和问题描述里没有任何一张表认得的问题措辞——按**全部判定表的关键词并集**查，不只查本检查项的表
       （「承诺函未按要求盖章」只在 A009 的表里，出现在 B001 的行里同样是问题，不能因为本表没有这个词就当合规；
       纯话题名词不算，见 _TOPIC_NOUNS）；
    3. 问题和引用里没有转折 / 建议 / 待办类标志（「…均已满足，但第 3 页未盖章」仍按问题处理）。
    引用里对上判定表不算（第 2 条不看引用）：引用的常是招标文件的要求原文，如「未提供承诺函的作否决处理」。
    """
    t = _TITLE_TAIL_PUNCT.sub("", str(title or ""))
    if not _COMPLIANT_TITLE.search(t):
        return False
    if has_issue_phrase(f"{t}\n{problem or ''}"):
        return False
    return not _ISSUE_MARKERS.search(f"{problem or ''}\n{source_quote or ''}")


@dataclass(frozen=True)
class SeverityTable:
    """一个检查项编译好的判定表."""

    rule: str
    check_item: str                                          # 判定表里的键名（规则文档里的检查项名）
    symptoms: tuple                                          # ((Symptom, 正则)…)，顺序即优先级
    max_severity: str = CRITICAL                             # 该检查项的严重度上限（"只能人工确认"的检查项为 major）

    def cap(self, severity: Any) -> str:
        """超过上限的降到上限（keep / 未知等级原样返回）."""
        s = str(severity or "")
        if s in _RANK and _RANK[s] > _RANK[self.max_severity]:
            return self.max_severity
        return s


def _compile(rule: str, check_item: str, table: tuple) -> SeverityTable:
    symptoms, max_severity = table
    assert symptoms[-1].match == (), f"{rule}/{check_item}：判定表必须以兜底行结尾"
    return SeverityTable(
        rule=rule, check_item=check_item, max_severity=max_severity,
        symptoms=tuple((s, re.compile("|".join(s.match)) if s.match else None) for s in symptoms),
    )


_COMPILED: dict[str, dict[str, SeverityTable]] = {
    rule: {item: _compile(rule, item, table) for item, table in items.items()}
    for rule, items in SEVERITY_TABLES.items()
}

# 全部判定表的关键词并集（长的在前）：只用来认合规说明行，见 has_issue_phrase。
# 剔除纯话题名词——合规说明里本来就会说到它们（A009 的标题必带「否决条款」，E001 的合规说明会说
# 「加盖公章及财务章」）；它们在自己那张表里照常参与匹配，只是不拿来否决「合规说明」。
_TOPIC_NOUNS = {"否决", "废标", "合同章", "财务章", "业务章", "部门章"}
_ALL_KEYWORDS_RE = re.compile("|".join(sorted(
    {kw for items in _COMPILED.values() for t in items.values() for s, _ in t.symptoms for kw in s.match}
    - _TOPIC_NOUNS,
    key=len, reverse=True,
)))


def table_for(rule_code: Any, check_item: Any) -> Optional[SeverityTable]:
    """该规则 + 检查项的判定表；规则没有表、或表里没有这个检查项 → None（维持现状）."""
    rule = _rule_key(rule_code)
    if rule not in SEVERITY_TABLES:
        return None
    name = _table_item_name(rule, check_item)
    return _COMPILED[rule][name] if name else None


_SEAL_CRITICAL_TERMS = frozenset({
    "未按要求签署",
    "未按要求盖章",
    "未加盖",
    "未盖章",
    "未签章",
    "未签字",
})


def match_symptom(
    table: SeverityTable,
    text_value: Any,
    *,
    ignore_seal_terms: bool = False,
) -> Symptom:
    """文本按顺序匹配判定表的第一条 symptom.

    匹配文本 = 清单行的标题 + 问题 + 引用（调用方拼好传入），去掉 markdown 强调标记。
    处在否定语境里的命中不算（见 _is_negated）：一条 symptom 的全部命中都被否定，就当它没命中。
    ignore_seal_terms=True（任务未勾选 E001）时，跳过签字/盖章类触发词。
    表里最后一个 symptom 是兜底行（没有 match），所以总有返回。
    """
    blob = re.sub(r"[\*`_]+", "", str(text_value or ""))
    for s, pattern in table.symptoms:
        if pattern is None:
            return s
        for m in pattern.finditer(blob):
            if ignore_seal_terms and m.group(0) in _SEAL_CRITICAL_TERMS:
                continue
            if not _is_negated(blob, m.start(), m.group(0)):
                return s
    return table.symptoms[-1][0]                  # 理论上到不了：兜底行总在最后


def resolve_severity(
    rule_code: Any,
    check_item: Any,
    text_value: Any,
    *,
    title: Any = None,
    problem: Any = None,
    source_quote: Any = None,
    ignore_seal_terms: bool = False,
) -> dict:
    """按判定表给一条清单行定级；没有表返回 {source: None}（维持现状）.

    text_value 是判定用的全文（标题 + 问题 + 引用）；title / problem / source_quote 单独传，
    用来认「合规说明行」——不传就不认（一律按 text_value 匹配）。

    source：
    - "table"               对上了表里某条有措辞的 symptom（不在否定语境里）：level 是表定的等级或是 "keep"（不动），
                             confirm 表示要人工核对；
    - "compliant_statement"  合规说明行（见 is_compliant_statement）：按 minor 列出、不标待确认；
    - "table_unmatched"      该检查项有表、措辞一条都没对上 → 待确认，且不许以 critical 出现。
    max_severity 是该检查项的严重度上限，几种来源都适用。
    """
    table = table_for(rule_code, check_item)
    if table is None:
        return {"matched": None, "level": None, "source": None}
    s = match_symptom(table, text_value, ignore_seal_terms=ignore_seal_terms)
    if is_compliant_statement(title, problem, source_quote):
        return {
            "matched": s,
            "level": MINOR,
            "confirm": False,
            "source": "compliant_statement",
            "max_severity": MAJOR,
        }
    return {
        "matched": s,
        "level": s.level,
        "confirm": s.confirm,
        "source": "table" if s.match else "table_unmatched",
        "max_severity": table.max_severity,
    }


def severity_kinds(rule_code: Any, check_item: Any) -> list[str]:
    """该检查项判定表里声明了哪几种实质严重度（critical / major / minor）——验收用.

    needs_confirmation 是独立布尔字段、不是严重度取值，不计入；keep（不动）也不计。
    """
    table = table_for(rule_code, check_item)
    if table is None:
        return []
    return sorted(
        {s.level for s, _ in table.symptoms if s.match and s.level in _RANK} | {table.max_severity},
        key=_RANK.get,
    )
