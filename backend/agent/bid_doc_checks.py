# -*- coding: utf-8 -*-
"""组装期全文档机检（P1）——assemble 阶段对 joined md 做纯文本机器检查。

方法论同应标项目机检脚本：规则零依赖、结果量化进任务 summary，供运营/用户
在交付前看到"哪些章节是空的、术语口径是否混用、围栏是否闭合"。只报告不改写
（写改由人工/上游环节决策），每类问题聚合成一条 {type, detail}，整体封顶 20 条。
"""
from __future__ import annotations

import re
from typing import Any, Optional

# 模板/占位残留（"（请补充）"事实缺口已由 chart_quality_stats.fact_gaps 统计）
_PLACEHOLDER_PATTERNS = ("XXX", "TODO", "TBD", "{{", "【待补充】", "[待补充]")

# 术语口径：同义自称/称谓在同一份标书内混用是评标观感问题（只提示不强制）
_SYNONYM_PAIRS = (("我司", "我公司"),)

# 口径卡（23 号 O4）驱动：统一称谓候选池——style_card.self_reference 指定其一后，
# 其余变体与统一称谓（或变体彼此）在同一份标书内并现即告警
_SELF_REFERENCE_VARIANTS = ("我司", "我公司", "我方", "本公司")

# AI 输出痕迹（2026-10-24 用户反馈：思考过程/解释写法/对话语气不应出现在正文）——
# 高置信短语层报警，宁漏勿误：只收几乎必为 AI 痕迹的表述，"我们"等单词级不查
# （素材引用会误伤）；"综上所述/总而言之"等模板腔与措辞铁律双保险。warning 级只提示。
# 2026-10-25 复核扩充（真实 49 章成稿 0 命中、扩充候选亦 0 误报后加入）：
# 解释性插入语与营销腔一并纳入。
_AI_FLAVOR_MARKERS = (
    "作为AI", "作为人工智能", "作为语言模型", "AI助手",
    "好的，", "以下是", "接下来我们", "让我们", "我来为您", "我们将为您",
    "希望以上", "对您有所帮助", "本章将介绍", "本节将介绍", "下面我们从",
    "综上所述", "总而言之", "众所周知", "毋庸置疑", "我们相信",
    "值得注意的是", "需要指出的是", "总的来说", "综合来看", "可以看出", "不难看出",
    "保驾护航",
)

# 措辞铁律①自夸形容词的机检面（prompt 已禁、机检兜底；warning 人工确认——
# 素材/招标原文引用可能合法包含，不升级 error）。2026-10-25 真实成稿 0 命中。
_SELF_PRAISE_MARKERS = (
    "全方位", "多维度", "一站式", "赋能", "助力", "打造", "强大的", "优秀的", "完善的",
)


def _ai_flavor_marker_hits(text: str) -> list[tuple[str, int]]:
    """命中的 AI 痕迹短语与次数（每个短语一条，避免同类刷屏）。"""
    return [(marker, text.count(marker)) for marker in _AI_FLAVOR_MARKERS if marker in text]


# 指令元话语泄漏（2026-11-28 生产复盘 32 号 §5.2）：口径模板把「本系统已实现」写死，套到施工图
# 设计标上产出 21 章 30 处病句，其中两处把**编写指令原文**当引号短语写进了标书——
#   「本章按照"本系统已实现"的口径，对…作出统筹设计安排」
#   「我公司按"本系统已实现"的口径组织本章：…」
# 评标专家一眼可辨是 AI 痕迹。error 级：auto_fix 据此定向改写（见 bid_wizard_agent.AUTO_FIX_TYPE_HINTS）。
# 两类命中（都是高置信、宁漏勿误）：
#   ① 指令元话语——正文在「复述写作指令」而不是在写方案（任何标的都不该出现）；
#   ② 非软件标里的「本系统」——只有标的物本身是软件/系统时这个自称才成立，判定见
#      subject_is_software_bid（拿不准不报）。
_AI_INSTRUCTION_LEAK_PATTERNS = (
    # 「…按照/按…的口径」——写作指令被抄进正文。判据要能和正常文本区分：造价/施工类标书里
    #   「工程量按招标工程量清单的口径计算」「按综合单价口径统计」是完全正常的表述（计算口径），
    #   不能报。指令元话语（表述口径）有两种高置信形态，二者取一：
    #   ①「按/按照」+ 带引号的口径名 +「的口径」（引号短语是模板原文的标志）：
    #      生产原文「本章按照"本系统已实现"的口径，对…」「我公司按"本系统已实现"的口径组织本章」
    #      ——后者没有「本章」前缀，不设主语前缀才不漏；
    #   ②「…的口径」后面紧跟**对「本章/本节」的叙述动作**（组织本章/展开本章/阐述本章…）：
    #      「按现有已实现的口径组织本章」。动词表必须窄——「口径编制」（编制报价）「口径安排」
    #      （安排工序）「口径说明」（说明计算方法）在正常文本里都常见，不能收。
    re.compile(r"(?:按照|按)[^。\n]{0,16}[\"“「『][^。\n]{1,24}[\"”」』][^。\n]{0,4}的口径"),
    re.compile(r"的口径[^。\n]{0,6}(?:组织|展开|阐述|陈述|撰写|叙述|论述)(?:本(?:章|节|方案|部分)|下文|如下)"),
    # 「表述为「…」」——口径模板的措辞指令原文（正文不该告诉作者"表述为什么"）
    re.compile(r"表述为[「『“][^。\n]{1,24}[」』”]"),
    # 口径标签名：带方括号的 [口径-现有已实现] / [口径卡] / [生成要求]，以及**裸的**
    # 「口径-现有已实现/本项目建设/待确认」（连字符标签是系统内部固定名，正常写作不会出现——
    # 「本节依据口径-现有已实现的口径说明如下」这种不带引号、不带方括号的抄法靠这条抓）
    re.compile(r"\[(?:口径[^\]\n]{0,8}|口径卡|生成要求|已补充素材)\]"),
    re.compile(r"口径-(?:现有已实现|本项目建设|待确认)"),
    # 能力三态的内部术语（existing/build/confirm 是系统内部状态名，不是投标用语）
    re.compile(r"(?:口径|能力|条目)[^。\n]{0,6}(?:existing|build|confirm)\b"),
)
# 「本系统已实现」不进上面的模式表：它是旧口径模板原文，但软件标里「本系统已实现 X」是正常
# 写法（标的物就是系统）——只在判定为非软件标时，由「本系统」规则统一报出（见 _ai_instruction_leak_hits）。


def subject_is_software_bid(analysis: Any) -> bool | None:
    """标的物是否软件/系统（决定「本系统」这个自称是否成立）。

    没有专门的标的物类型字段，用保守启发，信号分强弱两档：
    - 强信号（项目名 basic.project_name 或招标需求要点里出现即判软件标）：软件/平台/信息化/
      研发/数字化/智能化/人工智能/算法/SaaS… —— 这些词几乎只出现在信息化项目里；
    - 弱信号「系统」只看项目名：项目名是标的物本身（「XX管理系统建设」→ 软件标）。
      需求要点里的「系统」**不算**——施工类标书照样满篇「雨水系统/消防系统/通风系统」，
      生产事故向导 08ebf7ed（施工图设计标）就属这种，若据此判成软件标则「本系统」永远报不出来。
    两处都有内容但无任何信号 → 非软件标（False）；拿不到可用文本 → None＝拿不准，不报。
    """
    if not isinstance(analysis, dict):
        return None
    basic = analysis.get("basic") if isinstance(analysis.get("basic"), dict) else {}
    project_name = str(basic.get("project_name") or "").strip()
    requirements = [
        str(item or "").strip() for item in (analysis.get("tender_requirements") or []) if str(item or "").strip()
    ]
    if not project_name and not requirements:
        return None
    if _SOFTWARE_BID_STRONG_MARKERS_RE.search(project_name) or any(
        _SOFTWARE_BID_STRONG_MARKERS_RE.search(item) for item in requirements
    ):
        return True
    if _SYSTEM_WORD_RE.search(project_name):
        return True
    return False


# 软件标强信号：几乎只出现在信息化项目里的词。词表用 2026-10-29~11-28 生产 49 个向导的真实
# 招标文件名校准过（复盘 C-wizards.csv）——下面这些**非软件标**不得命中：
#   电梯更新改造 / 外墙改造 / 食材采购 / 框架协议施工 / 裂缝处理工程 / 涂料挤塑板 / 决算审计 /
#   物业综合服务 / 地基及桩基检测服务 / 医疗设备采购 / 「智慧作业批阅机采购」(硬件) /
#   「沉降自动化监测服务」(设备+服务)；软件标 3 个必须命中：
#   AI辅助投标系统建设 / IP网流量分析平台建设 / 主要工作软件采购。
# 所以「智慧」「自动化」「运维」「开发」「监测」这类施工/设备/服务标也常见的词**不收**。
_SOFTWARE_BID_STRONG_MARKERS_RE = re.compile(
    r"软件|平台|信息化|研发|数字化|信息系统|管理系统|业务系统|应用系统|软件系统|"
    r"数据(?:库|中台|治理)|人工智能|算法|云(?:计算|服务)|"
    r"SaaS|PaaS|IaaS|ERP|CRM|GIS|小程序|中间件|APP|API|操作系统|数据库"
)
# 「系统」单看项目名（标的物本身是不是一套系统）；需求要点里的「系统」不算（施工标满篇
# 「雨水系统/消防系统/通风系统」）
_SYSTEM_WORD_RE = re.compile(r"系统")


def _ai_instruction_leak_hits(content: str, is_software_bid: bool | None) -> list[str]:
    """正文里的指令元话语 / 误用的「本系统」（去重，保持出现顺序）。

    「本系统已实现」这个五字短语是旧口径模板的原文：软件标里「本系统已实现 X」是**正常写法**
    （标的物就是系统），不报；只有判定为非软件标时才与「本系统」合并成一条报出，
    避免同一章下发两条修订 finding。
    """
    hits: list[str] = []
    for pattern in _AI_INSTRUCTION_LEAK_PATTERNS:
        for match in pattern.finditer(content):
            snippet = match.group(0).strip()
            if snippet and snippet not in hits:
                hits.append(snippet[:40])
    if is_software_bid is False and "本系统" in content:
        hits.append("本系统")
    return hits


# 禁用词技术用语豁免（2026-10-25 真实成稿复盘：唯一×17 里多数是「唯一键/唯一标识/
# 归属唯一项目」等数据模型表述、「绝对时间节点」是工期对照术语——裸计数把技术用语
# 也按措辞红线报警，噪音淹没真问题）。豁免仅减计不改判：剩余出现仍按红线计。
# 措辞红线本意是禁自我评价性排他承诺（"国内唯一/业界第一"），不是禁技术术语。
_FORBIDDEN_TECH_EXEMPT_PATTERNS: dict[str, re.Pattern[str]] = {
    "唯一": re.compile(r"唯一(?:键|标识|索引|编号|匹配|ID|id|性|对应|确定|约束)|归属唯一"),
    "绝对": re.compile(r"绝对时间"),
    "第一": re.compile(r"第一(?:章|节|部分|阶段|步|批|层|级|优先|时间|道防线|环节|类|次|方|产业|责任人)"),
}


def _forbidden_residual_count(joined: str, word: str) -> tuple[int, int]:
    """(剩余次数, 豁免次数)：总出现减去技术用语复合词出现。"""
    total = joined.count(word)
    if not total:
        return 0, 0
    exempt = 0
    pattern = _FORBIDDEN_TECH_EXEMPT_PATTERNS.get(word)
    if pattern is not None:
        exempt = len(pattern.findall(joined))
    return max(0, total - exempt), exempt


def _style_card_consistency_issues(joined: str, style_card: dict | None) -> list[dict[str, str]]:
    """口径卡驱动的术语/禁词检查（23 号 O4）：统一称谓混用 + 禁用词出现。

    style_card 结构见 bid_wizard_agent.normalize_style_card；None/非 dict 时无口径卡
    行为（assemble_checks 回退到硬编码 _SYNONYM_PAIRS）。只报告不改写。
    禁用词 2026-10-25 起带技术用语豁免（_forbidden_residual_count）。
    """
    if not isinstance(style_card, dict):
        return []
    issues: list[dict[str, str]] = []
    chosen = str(style_card.get("self_reference") or "").strip()
    if chosen in _SELF_REFERENCE_VARIANTS:
        used = [(term, joined.count(term)) for term in _SELF_REFERENCE_VARIANTS if joined.count(term)]
        mixed_others = [(term, count) for term, count in used if term != chosen]
        if len(used) >= 2 and mixed_others:
            detail_terms = "、".join(f"「{term}」×{count}" for term, count in mixed_others)
            issues.append({
                "type": "term_consistency",
                "detail": f"统一称谓为「{chosen}」，但存在 {detail_terms} 混用，建议全稿统一口径",
            })
    for raw in style_card.get("forbidden_words") or []:
        word = str(raw or "").strip()
        if not word:
            continue
        residual, exempt = _forbidden_residual_count(joined, word)
        if residual:
            extra = f"（另有 {exempt} 次技术用语已豁免）" if exempt else ""
            issues.append({
                "type": "forbidden_word",
                "detail": "口径卡禁用词「%s」出现 %d 次%s——按措辞红线应改写（如改为方案交付表述；技术术语除外）"
                          % (word[:40], residual, extra),
            })
    return issues

_HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*$")
_BOLD_LINE_RE = re.compile(r"^\*\*(.+?)\*\*\s*$")
# 标题归一：剥编号前缀（"5.3.1 "、"三、"）与空白/加粗标记，用于标题比对
_NUM_PREFIX_RE = re.compile(r"^(?:\d+(?:[.．]\d+)*|[一二三四五六七八九十]+)[、.．\s:：\-—]*")
_MAX_ISSUES = 20


def assemble_checks(
    md: str,
    skip_types: tuple[str, ...] = (),
    style_card: dict | None = None,
    limit: int = _MAX_ISSUES,
) -> list[dict[str, str]]:
    """纯文本全文档机检；返回问题列表（空列表=全部通过）。

    limit：返回条数上限（默认 _MAX_ISSUES）。wizard draft_checks 按章数放宽——全稿同名标题一多，
    固定 20 条会把排在后面的禁用词 error 挤掉（2026-12-09 章节上限扩到 500）。

    skip_types：在封顶前丢弃的检查类型。wizard draft_checks 用它排除 empty_section——
    拼接的章节标题行后紧跟正文小节标题会产生大量空章节假阳性，若截断后才过滤，
    噪音会占满 _MAX_ISSUES 配额、把 duplicate_heading 等真问题整体挤掉
    （2026-10-23 预发布实测：60 节全稿 3 处双标题被挤成 doc_checks=0）。
    style_card（23 号 O4）：口径卡驱动术语/禁词检查替代硬编码同义对；不传时保持
    既有行为（V1 assemble_checks 无口径卡，默认参数不变）。
    """
    issues: list[dict[str, str]] = []
    lines = (md or "").split("\n")

    # 1) 围栏配平：``` 开头行必须成对，落单=某图表围栏未闭合（会级联吞正文）
    fence_lines = [i for i, ln in enumerate(lines) if ln.lstrip().startswith("```")]
    if len(fence_lines) % 2:
        issues.append({
            "type": "fence_balance",
            "detail": "存在未闭合的 ``` 围栏（共 %d 个围栏行，奇数）——图表块可能吞掉后续正文" % len(fence_lines),
        })

    # 2) 空章节：标题后到下一个标题之间有效正文 < 30 字
    headings = [(i, m.group(2)) for i, ln in enumerate(lines) if (m := _HEADING_RE.match(ln))]
    for k, (idx, title) in enumerate(headings):
        end = headings[k + 1][0] if k + 1 < len(headings) else len(lines)
        body = "".join(lines[idx + 1:end])
        body = re.sub(r"\s|```|\W", "", body, flags=re.UNICODE)
        if len(body) < 30:
            issues.append({"type": "empty_section", "detail": "章节「%s」正文疑似为空（<30 字）" % title[:40]})

    # 3) 重复标题（跨章节完全同名，多为大纲/生成重复）
    seen: dict[str, int] = {}
    for _, title in headings:
        seen[title] = seen.get(title, 0) + 1
    for title, cnt in seen.items():
        if cnt > 1:
            issues.append({"type": "duplicate_heading", "detail": "标题「%s」出现 %d 次" % (title[:40], cnt)})

    # 4) 模板残留
    joined = "\n".join(lines)
    for pat in _PLACEHOLDER_PATTERNS:
        cnt = joined.count(pat)
        if cnt:
            issues.append({"type": "placeholder_leftover", "detail": "发现模板残留 %r × %d" % (pat, cnt)})

    # 5) 术语口径混用：有口径卡（O4）走口径卡驱动检查；否则维持硬编码同义对
    if isinstance(style_card, dict):
        issues.extend(_style_card_consistency_issues(joined, style_card))
    else:
        for a, b in _SYNONYM_PAIRS:
            ca, cb = joined.count(a), joined.count(b)
            if ca and cb:
                issues.append({
                    "type": "term_consistency",
                    "detail": "「%s」(%d 次) 与「%s」(%d 次) 混用，建议统一口径" % (a, ca, b, cb),
                })

    # 6) AI 输出痕迹：思考/解释写法/对话语气（wizard draft_checks 会逐章定位并跳过此处，避免重复）
    for marker, cnt in _ai_flavor_marker_hits(joined):
        issues.append({
            "type": "ai_flavor",
            "detail": "发现 AI 输出痕迹「%s」× %d——思考/解释写法/对话语气不应出现在投标正文" % (marker, cnt),
        })

    if skip_types:
        issues = [issue for issue in issues if issue["type"] not in skip_types]
    return issues[:limit]


# --------------------------------------------------------------------------- wizard 撰写期全稿机检（23 号 O1/O6）

# 只报告不改写；severity: error=建议重生成该章，warning=人工确认
# 全稿条数上限：章数不多时封顶 30 条；2026-12-09 章节上限扩到 500 起按「每两章一条」放宽——
# 固定 30 条时排在后面的章节有 error 也进不了清单，自动修复与终态报告都看不到它们。
_DRAFT_MAX_ISSUES = 30
# 叶子节篇幅低于规划值的该比例时告警（SOP check_leaf ≥500 字的产品化：按各章规划值比例而非硬编码）。
# 2026-12-09 起由 0.5 提到 0.7：撰写阶段对不足 70% 的正文小节已自动续写过一轮，仍不足的才值得提示
# （此前 50 万字的任务全稿只到规划的 56%，终态机检只报出 3 条偏短提示）
_LEAF_WORD_RATIO = 0.7
# 叶子节篇幅高于规划值的该比例时提示（2026-10-23 预发布实测：表格+长文惯性让全稿到规划的 2 倍，
# 超稿无判据则篇幅与费用悄悄翻倍——只提示不阻断）
_LEAF_OVER_WORD_RATIO = 2.0


def _normalize_title(text: str) -> str:
    """标题归一（比对用）：去空白/加粗号 → 剥编号前缀 → 再去空白。"""
    stripped = re.sub(r"[\s*#]+", "", text or "")
    return _NUM_PREFIX_RE.sub("", stripped)


def _direct_children(node_id: str, all_ids: list[str]) -> list[str]:
    prefix = node_id + "."
    return [
        other
        for other in all_ids
        if other.startswith(prefix) and "." not in other[len(prefix):]
    ]


def strip_leading_title_headings(body: str, title: str) -> str:
    """剥掉正文开头与章节标题同名（归一比较）的标题行。

    拼装 content 时系统会拼接标题行，而模型时常忽略「不含本节标题」指令、
    正文又以同名标题开头——成稿连排两个同名标题（2026-10-23 预发布实测 60 节出现 3 处），
    同时给机检制造 duplicate_heading/empty_section 假信号。只处理正文最前面的连续
    同名标题段（#/加粗行，编号前缀归一），不触碰正文中间的任何标题；开头标题与
    章节标题不同名则原样返回。
    """
    target = _normalize_title(title)
    if not target:
        return body or ""
    lines = (body or "").split("\n")
    index = 0
    while index < len(lines):
        line = lines[index]
        if not line.strip():
            index += 1
            continue
        heading_text = ""
        if (match := _HEADING_RE.match(line)):
            heading_text = match.group(2)
        elif (match := _BOLD_LINE_RE.match(line)):
            heading_text = match.group(1)
        if not heading_text or _normalize_title(heading_text) != target:
            break
        index += 1
    if not index:
        return body or ""
    return "\n".join(lines[index:]).lstrip("\n")


# 跨章口径组合告警（2026-10-24 质量轮：在线算力/数据出内网在成稿里三套说法并存，
# 直触★保密义务与验收承诺）：同一主题的「开放类」与「受限类」表述分别落在不同章节时
# 报全稿级 error。开放类词必须自带「在线/算力」语境（第 2 轮质量轮教训：裸「自动降级」
# 把进度推送通道降级误归因在线算力口径）；ruling=检出冲突后下发给涉事章节的裁决口径
# （保守方向可兑现：默认关闭+书面授权，降级只作为授权后的应对手段描述）。
_STANCE_TOPIC_PATTERNS = (
    {
        "topic": "在线模型通道与数据出内网",
        "open": (
            "降级至在线", "降级到在线", "降级调用在线", "先以在线算力", "在线算力承接",
            "以在线算力补充", "在线算力为补充",
        ),
        "restricted": ("默认关闭", "不将业务数据外发", "不外发", "不出内网", "书面授权"),
        "ruling": (
            "在线模型通道默认关闭，不自动降级启用；确需启用须先取得采购人书面授权、"
            "经数据脱敏与出口白名单，启用与降级动作在管理端留痕可查；未经授权业务数据不出采购人内网。"
            "本地算力不足时的应对写为「经授权后可启用在线通道补充」，不写自动降级。"
        ),
    },
)


# 开放类命中的否定式豁免（2026-10-24 终审：2.5「不自动降级至在线服务」被「降级至在线」
# 子串命中，把受限派标准表述误判成开放派）——命中点前 8 字符内出现否定词即不算开放口径。
# 「不足/不但/不仅…」是否定词的常见假朋友（"本地算力不足时降级"恰是开放口径），
# 用负向先行排除。宁漏勿误：漏检的真开放表述由审读轮兜底，误报会卡死全稿门禁。
_STANCE_NEGATION_PREFIX_RE = re.compile(
    r"(?:避免|防止|绝不|不得|不(?!足|但|仅|过|断|乏|论|管)|非|未|无|禁|勿|莫)[^。；;,\n]{0,8}$"
)


def _has_open_stance_hit(content: str, patterns: tuple[str, ...]) -> bool:
    for pattern in patterns:
        idx = content.find(pattern)
        while idx != -1:
            prefix = content[max(0, idx - 8):idx]
            if not _STANCE_NEGATION_PREFIX_RE.search(prefix):
                return True
            idx = content.find(pattern, idx + 1)
    return False


def stance_conflict_targets(sections: list[dict]) -> list[dict]:
    """检出冲突的主题组：[{topic, ruling, open_nodes, restricted_nodes}]。

    开放类/受限类分别命中不同章节才算冲突（同一章内两类并存多为「默认关闭＋授权后
    可启用」的自洽限定）；供审读-修订链路把裁决口径定向下发给涉事章节。
    """
    targets: list[dict] = []
    for group in _STANCE_TOPIC_PATTERNS:
        open_nodes: set[str] = set()
        restricted_nodes: set[str] = set()
        for section in sections:
            content = str(section.get("content") or "")
            if not content.strip():
                continue
            if _has_open_stance_hit(content, group["open"]):
                open_nodes.add(str(section.get("node_id") or ""))
            if any(pattern in content for pattern in group["restricted"]):
                restricted_nodes.add(str(section.get("node_id") or ""))
        if (
            open_nodes
            and restricted_nodes
            and (open_nodes - restricted_nodes or restricted_nodes - open_nodes)
        ):
            targets.append(
                {
                    "topic": group["topic"],
                    "ruling": str(group.get("ruling") or ""),
                    "open_nodes": open_nodes,
                    "restricted_nodes": restricted_nodes,
                }
            )
    return targets


def _stance_conflict_issues(sections: list[dict]) -> list[dict[str, str]]:
    """跨章口径组合：开放类/受限类分别命中不同章节 → 一条全稿级 error。"""
    issues: list[dict[str, str]] = []
    for target in stance_conflict_targets(sections):
        issues.append({
            "severity": "error", "node_id": "", "type": "stance_conflict",
            "detail": "「%s」口径跨章并存两种说法（自动/降级使用在线算力：%s｜默认关闭/须授权不外发：%s）"
                      "——直触保密义务与验收承诺，须全稿统一为一种口径" % (
                target["topic"],
                "、".join(sorted(target["open_nodes"]))[:80],
                "、".join(sorted(target["restricted_nodes"]))[:80],
            ),
        })
    return issues


# 章节引用形态（精度优先、宁漏勿误）：显式「第X.Y…节」「详见/参见/见X.Y…」「章节X.Y…」，
# 以及「对应章节」表格列内的编号（★条款响应总表类表格的引用列）。「见X.Y」后紧跟「条」
# 的是招标条款号（如「见 1.2.3 条」）不是大纲引用，排除；(?![\d.]) 防编号被回溯截短
# （「见 1.2.3 条」排除整段失败时引擎会退而匹配「1.2」，第 2 轮质量轮实测）。
_OUTLINE_REF_PATTERNS = (
    re.compile(r"第\s*(\d{1,2}(?:\.\d{1,2})+)\s*节"),
    re.compile(r"(?:详见|参见|见)\s*(\d{1,2}(?:\.\d{1,2})+)(?![\d.])(?!\s*条)"),
    re.compile(r"章节\s*(\d{1,2}(?:\.\d{1,2})+)"),
)
_OUTLINE_REF_TOKEN_RE = re.compile(r"\d{1,2}(?:\.\d{1,2})+")
_TABLE_ROW_RE = re.compile(r"^\s*\|")


def _table_cells(line: str) -> list[str]:
    return [cell.strip() for cell in line.strip().strip("|").split("|")]


def _outline_ref_issues(sections: list[dict], outline_ids: set[str]) -> list[dict[str, str]]:
    """显式引用的大纲编号必须命中大纲集合（或存在以其为编号前缀的节点）。

    「对应章节」表格只收该列单元格内的编号——同表其他列（如「条款编号」列的 ★1.2.3
    招标条款号）不是大纲引用，全行收集会误报（第 2 轮质量轮：1.2.3/1.2.4/1.2.7/4.3.1）。
    """
    issues: list[dict[str, str]] = []
    for section in sections:
        content = str(section.get("content") or "")
        if not content.strip():
            continue
        refs: list[str] = []
        in_ref_table = False
        ref_col = -1
        for line in content.split("\n"):
            if "对应章节" in line and _TABLE_ROW_RE.match(line):
                in_ref_table = True
                cells = _table_cells(line)
                ref_col = next(
                    (idx for idx, cell in enumerate(cells) if "对应章节" in cell), -1
                )
                continue  # 表头行本身不收编号
            if in_ref_table:
                if _TABLE_ROW_RE.match(line):
                    cells = _table_cells(line)
                    if 0 <= ref_col < len(cells):
                        refs.extend(_OUTLINE_REF_TOKEN_RE.findall(cells[ref_col]))
                else:
                    in_ref_table = False
            refs.extend(
                match.group(1) for pattern in _OUTLINE_REF_PATTERNS for match in pattern.finditer(line)
            )
        invalid = sorted({
            ref
            for ref in refs
            if ref not in outline_ids and not any(node_id.startswith(ref + ".") for node_id in outline_ids)
        })
        if invalid:
            issues.append({
                "severity": "error", "node_id": str(section.get("node_id") or ""),
                "type": "invalid_outline_ref",
                "detail": "正文引用了大纲中不存在的大纲编号 %s——核对指向实际存在的章节（编号须与大纲一致）"
                          % "、".join(invalid)[:60],
            })
    return issues


# 「第N章」一级章引用（2026-11-28 生产复盘 32 号 §5.3：6c7c21e6 的索引章「应急预案3.0分对应第9章」
# 「与第8章安全文明作业措施衔接」「…第10章：10.1列评估记录」——大纲只有 7 个一级章，第 8/9/10/11 章
# 不存在，评标专家按图索骥全是死链；而上面的 _OUTLINE_REF_PATTERNS 全部要求带小数点的节号，
# 「第N章」永远匹配不上，该向导 12 条 doc_checks 里没有一条 invalid_outline_ref）。
# 按一级章编号集合校验；**按出现位置逐条报**（复盘口径数的是引用次数，一个索引章里 ≥8 处）。
# 排除：章号后紧跟「节/条/款」的不是章引用（「第8条」是招标条款号）；「本章节」类固定搭配。
_CHAPTER_REF_RE = re.compile(r"第\s*(\d{1,3})\s*章(?!\s*[节条款])")


def _chapter_ref_issues(sections: list[dict], chapter_ids: set[int]) -> list[dict[str, str]]:
    """「第N章」引用的 N 必须是一级章编号；不存在 → 每处一条 error（带行列位置）。

    chapter_ids 为空（调用方没传大纲/大纲没有一级章）时不报——拿不准不报。
    """
    if not chapter_ids:
        return []
    issues: list[dict[str, str]] = []
    for section in sections:
        content = str(section.get("content") or "")
        if not content.strip():
            continue
        node_id = str(section.get("node_id") or "")
        for line_no, line in enumerate(content.split("\n"), start=1):
            for match in _CHAPTER_REF_RE.finditer(line):
                chapter = int(match.group(1))
                if chapter in chapter_ids:
                    continue
                snippet = line.strip()
                if len(snippet) > 50:
                    start = max(0, match.start() - 18)
                    snippet = "…" + line[start : match.end() + 18].strip() + "…"
                issues.append({
                    "severity": "error", "node_id": node_id, "type": "invalid_outline_ref",
                    "detail": "正文引用「第%d章」，但大纲只有 %d 个一级章（%s）——该章不存在，"
                              "评标专家按此查找会是死链；改为大纲中实际存在的章节或删除该引用［第 %d 行：%s］"
                              % (chapter, len(chapter_ids), _chapter_range_text(chapter_ids), line_no, snippet[:60]),
                })
    return issues


def _chapter_range_text(chapter_ids: set[int]) -> str:
    ordered = sorted(chapter_ids)
    if ordered == list(range(1, len(ordered) + 1)):
        return "第 1-%d 章" % len(ordered)
    return "第 %s 章" % "、".join(str(item) for item in ordered[:12])


# 图表内占位（第 2 轮质量轮：2.2.3 架构图节点标签与部署表 7 处「请补充」审读点名未修）：
# mermaid 图节点/表格单元格内的占位直接以"未完成方案"观感交付给评标专家，error 级驱动修订
# ——能确定建议值的写建议值（如 GPU 显存/型号参考），确属待投标人补充的移出图表放正文占位。
_CHART_PLACEHOLDER_TOKEN = "请补充"


def chart_placeholder_issues(sections: list[dict]) -> list[dict[str, str]]:
    """图表内占位（公开供审读-修订链路把 error 转为定向修订 finding，第 3 轮质量轮）。"""
    issues: list[dict[str, str]] = []
    for section in sections:
        content = str(section.get("content") or "")
        if _CHART_PLACEHOLDER_TOKEN not in content:
            continue
        hits = 0
        in_fence = False
        for line in content.split("\n"):
            stripped = line.strip()
            if stripped.startswith("```"):
                in_fence = not in_fence
                continue
            if (in_fence or _TABLE_ROW_RE.match(line)) and _CHART_PLACEHOLDER_TOKEN in line:
                hits += line.count(_CHART_PLACEHOLDER_TOKEN)
        if hits:
            issues.append({
                "severity": "error", "node_id": str(section.get("node_id") or ""),
                "type": "chart_placeholder",
                "detail": "图表（mermaid 节点标签/表格单元格）内出现「请补充」×%d——图表占位交付"
                          "观感为方案未完成：能确定建议值的写建议值（可注明按采购人环境调整），"
                          "确属待投标人补充的移出图表、在正文占位" % hits,
            })
    return issues


# 图表编号体例（2026-10-25 真实成稿复盘：图5-1×2、表5-1×3、表7-1×3——各节独立生成
# 时各自从 X-1 起号，措辞铁律⑧"按章编号"没有全局执行者，成稿出现同号异图）。编号
# token 兼容全角/破折号变体；"题注"判定＝行首的编号行（表X-Y 标题 / 图X-Y 标题）或
# bidfig JSON title 字段内的编号，行内引用（见表X-Y）不算题注。
_CAPTION_TOKEN_RE = re.compile(r"([图表])\s?(\d{1,2})\s*[-－—–.．]\s*(\d{1,3})")
_JSON_TITLE_LINE_RE = re.compile(r'"title"')


def _caption_occurrences(content: str) -> list[dict[str, Any]]:
    """全稿编号 token 出现清单：[{kind, chapter, num, start, end, is_caption}]。

    is_caption＝行首编号（题注行）或所在行含 "title"（bidfig JSON 图题）。start/end
    为 token 在 content 中的字符区间（重编号替换用）。
    """
    out: list[dict[str, Any]] = []
    for match in _CAPTION_TOKEN_RE.finditer(content):
        line_start = content.rfind("\n", 0, match.start()) + 1
        line = content[line_start: content.find("\n", match.end()) if content.find("\n", match.end()) != -1 else len(content)]
        at_line_head = content[line_start:match.start()].strip() == ""
        is_caption = at_line_head or bool(_JSON_TITLE_LINE_RE.search(line))
        kind, chapter, num = match.group(1), match.group(2), match.group(3)
        out.append({
            "key": (kind, chapter, num), "kind": kind, "chapter": chapter, "num": num,
            "start": match.start(), "end": match.end(), "is_caption": is_caption,
        })
    return out


def caption_duplication_issues(sections: list[dict]) -> list[dict[str, str]]:
    """图表编号全稿唯一性（error）：同一（类别,章,序号）被多章用作题注 → 在后出现章节报错。

    auto_fix 先跑确定性重编号（renumber_captions），常态下此项零残留；机检保留为
    兜底——重编号改不动的结构（如引用无法消歧）仍要可见。
    """
    issues: list[dict[str, str]] = []
    seen: dict[tuple[str, str, str], str] = {}
    for section in sections:
        node_id = str(section.get("node_id") or "")
        content = str(section.get("content") or "")
        duplicates: dict[tuple[str, str, str], int] = {}
        for hit in _caption_occurrences(content):
            if not hit["is_caption"]:
                continue
            key = hit["key"]
            if key in seen and seen[key] != node_id:
                duplicates[key] = duplicates.get(key, 0) + 1
            elif key not in seen:
                seen[key] = node_id
        for key, count in sorted(duplicates.items(), key=lambda kv: (kv[0][0], kv[0][1], kv[0][2])):
            issues.append({
                "severity": "error", "node_id": node_id, "type": "caption_duplication",
                "detail": "图表编号「%s%s-%s」已在本稿「%s」章用作题注、本章再次使用（%d 处）——"
                          "全稿图表编号必须唯一：本章该图表及其正文引用改用本章未占用的编号"
                          % (key[0], key[1], key[2], seen[key], count),
            })
    return issues[: max(8, len(sections) // 25)]


# 图表围栏语言 → 计数（规划图缺失核对实际成稿图数；mermaid/bidfig 两种引擎）
_FENCE_LANG_RE = re.compile(r"^```([\w-]+)", re.M)


def _figure_block_count(content: str) -> int:
    return sum(1 for lang in _FENCE_LANG_RE.findall(content) if lang in ("mermaid", "bidfig"))


def planned_chart_issues(
    sections: list[dict], planned_figures: dict[str, list[dict[str, Any]]] | None
) -> list[dict[str, str]]:
    """大纲图表规划 vs 成稿兑现（2026-10-25 复盘：规划 21 图兑现 17，缺的正是章级
    规划图与两张模块流程图，此前无检查项覆盖该差距）。

    - 叶子节：规划图数 > 成稿图数 → error（auto_fix 按本章图表计划补图）；
    - 章级节（正文按约定只是导语、不承载图表）：规划了图 → warning 提示把图挪到小节规划。
    planned_figures：{node_id: [{type, title, ...}]}（type != table 视为图）。
    """
    if not planned_figures:
        return []
    issues: list[dict[str, str]] = []
    all_ids = [str(s.get("node_id") or "") for s in sections if isinstance(s, dict)]
    for section in sections:
        node_id = str(section.get("node_id") or "")
        plans = planned_figures.get(node_id) or []
        fig_plans = [p for p in plans if str(p.get("type") or "").lower() != "table"]
        if not fig_plans:
            continue
        content = str(section.get("content") or "")
        actual = _figure_block_count(content)
        titles = "、".join(str(p.get("title") or "")[:30] for p in fig_plans[:3])
        has_children = any(other.startswith(node_id + ".") for other in all_ids if other != node_id)
        if has_children:
            issues.append({
                "severity": "warning", "node_id": node_id, "type": "planned_chart_on_chapter",
                "detail": "本章（父章节正文只是导语、不承载图表）的图表规划含 %d 张图（%s）——"
                          "建议在大纲中把这些图改规划到所属小节，否则成稿不兑现" % (len(fig_plans), titles),
            })
        elif actual < len(fig_plans):
            issues.append({
                "severity": "error", "node_id": node_id, "type": "planned_chart_missing",
                "detail": "本章图表规划 %d 张图，成稿仅 %d 张（计划：%s）——按图表计划补齐缺图，"
                          "图表数据与本章正文一致，不得删除既有内容" % (len(fig_plans), actual, titles),
            })
    # 上限随章数放宽：固定 12 条时章数一多，后面章节缺图的 error 进不了清单、不会被自动修复
    return issues[: max(12, len(sections) // 4)]


def renumber_captions(sections: list[dict]) -> tuple[list[dict], dict[str, Any]]:
    """全稿图表编号确定性重排（零 LLM 成本）：每章每类按题注出现顺序编为 X-1..X-N，
    题注与正文引用同步替换，输出统一半角连字符。

    sections 顺序即文档顺序（调用方按 spec 顺序排好）。策略与边界：
    - 无重号且章内已连续 → 原样返回（零改动）；
    - 题注按出现位置逐个定新号（同旧号多处题注＝重号，各得其位：第 1/2/3 处分别
      编为新序号）；正文引用只认旧号、无法消歧，统一替换为该旧号**首处题注**的新编号
      （成稿本已歧义，任一一致选择都不劣于现状）；
    - 只重排确有题注的（类别,章,旧号）；引用了不存在题注的编号不动。
    返回 (新 sections, stats)；stats＝{captions, remapped, changed_nodes, ambiguous}。
    """
    stats = {"captions": 0, "remapped": 0, "changed_nodes": [], "ambiguous": 0}
    ordered = [dict(s) for s in sections]
    per_section_hits = [
        [hit for hit in _caption_occurrences(str(section.get("content") or "")) if hit["is_caption"]]
        for section in ordered
    ]
    stats["captions"] = sum(len(hits) for hits in per_section_hits)
    if not stats["captions"]:
        return ordered, stats

    # 第一遍：按文档顺序给每个题注定新号；旧号首处题注的新号兼作引用替换映射
    counters: dict[tuple[str, str], int] = {}
    caption_new_num: list[list[Optional[int]]] = [[] for _ in ordered]
    ref_mapping: dict[tuple[str, str, str], str] = {}
    ambiguous_keys: set[tuple[str, str, str]] = set()
    for index, hits in enumerate(per_section_hits):
        for position, hit in enumerate(hits):
            group = (hit["kind"], hit["chapter"])
            counters[group] = counters.get(group, 0) + 1
            caption_new_num[index].append(counters[group])
            new_suffix = "%s-%d" % (hit["chapter"], counters[group])
            old_suffix = "%s-%s" % (hit["chapter"], hit["num"])
            if hit["key"] in ref_mapping:
                ambiguous_keys.add(hit["key"])
            else:
                ref_mapping[hit["key"]] = new_suffix if old_suffix != new_suffix else None
    stats["ambiguous"] = len(ambiguous_keys)
    # 只有当存在"题注新旧号不同"或"重号"时才需要改写
    needs_change = any(
        "%s-%s" % (hit["chapter"], hit["num"]) != "%s-%d" % (hit["chapter"], new_num)
        for hits, nums in zip(per_section_hits, caption_new_num)
        for hit, new_num in zip(hits, nums)
    ) or ambiguous_keys
    if not needs_change:
        return ordered, stats

    remapped_captions = 0
    for index, section in enumerate(ordered):
        content = str(section.get("content") or "")
        caption_spans = {(hit["start"], hit["end"]): num for hit, num in zip(per_section_hits[index], caption_new_num[index])}
        replacements: list[tuple[int, int, str]] = []
        for hit in _caption_occurrences(content):
            span = (hit["start"], hit["end"])
            if span in caption_spans:
                token = "%s%s-%d" % (hit["kind"], hit["chapter"], caption_spans[span])
                replacements.append((hit["start"], hit["end"], token))
                if content[hit["start"]:hit["end"]] != token:
                    remapped_captions += 1
            else:
                suffix = ref_mapping.get(hit["key"])
                if suffix:
                    replacements.append((hit["start"], hit["end"], "%s%s" % (hit["kind"], suffix)))
        if not replacements:
            continue
        # 倒序区间替换（互不重叠，token 级匹配保证）
        new_content = content
        for start, end, token in sorted(replacements, key=lambda item: item[0], reverse=True):
            if new_content[start:end] != token:
                new_content = new_content[:start] + token + new_content[end:]
        if new_content != content:
            ordered[index]["content"] = new_content
            stats["changed_nodes"].append(str(section.get("node_id") or ""))
    stats["remapped"] = remapped_captions
    return ordered, stats


# ---- 图题唯一权威（2026-10-25 复盘：成稿图题「图 2-1-1 图2-1 …」双编号）----
# bidfig JSON 的 title 由 LLM 填写、常自带「图X-Y」编号；前端写入 Word 时按节号再拼
# 系统编号，两者叠加成双编号。编号唯一权威在系统侧：title 一律剥号，按章内出现顺序
# 补「图X-Y 题文」占位号（最终号随 renumber_captions 与表格、正文引用一并确定性重排）；
# 围栏邻位的冗余手写题注行删除（成稿题注=图内 <title> 渲染，保留会双出）。
_BIDFIG_FENCE_BLOCK_RE = re.compile(r"(```bidfig[ \t]*\n)(.*?)(\n```)", re.S)
_BIDFIG_TITLE_FIELD_RE = re.compile(r'("title"\s*:\s*")([^"]*)(")')
_FIGURE_NUM_PREFIX_RE = re.compile(
    r"^\s*[图表]\s?\d{1,2}(?:\s*[－—–.\uff0e-]\s*\d{1,3}){1,2}\s*[\u3000 ]*"
)
_STRAY_FIGURE_CAPTION_RE = re.compile(
    r"^\s*图\s?\d{1,2}(?:\s*[－—–.\uff0e-]\s*\d{1,3}){1,2}(?!\d)\s*\S"
)


def _strip_figure_number(title: str) -> tuple[str, bool]:
    m = _FIGURE_NUM_PREFIX_RE.match(title)
    if not m:
        return title, False
    return title[m.end():].lstrip("\u3000 "), True


def normalize_figure_captions(sections: list[dict]) -> tuple[list[dict], dict[str, Any]]:
    """bidfig 图题归一：剥 title 自带编号 → 按章内出现顺序补占位号 → 删围栏邻位
    冗余图题注行。占位号交给随后的 renumber_captions 终排（图/表/题注/引用同一次
    遍历收口）。返回 (新 sections, stats)。"""
    stats: dict[str, Any] = {"titles": 0, "stripped": 0, "removed_lines": 0, "changed_nodes": []}
    out: list[dict] = []
    counters: dict[str, int] = {}
    for section in sections:
        node_id = str(section.get("node_id") or "")
        content = str(section.get("content") or "")
        chapter = node_id.split(".")[0] or "1"
        changed = False

        def _retitle(match: re.Match) -> str:
            counters[chapter] = counters.get(chapter, 0) + 1
            stats["titles"] += 1

            def _fix_title(inner: re.Match) -> str:
                title, stripped = _strip_figure_number(inner.group(2))
                if stripped:
                    stats["stripped"] += 1
                return "%s图%s-%d %s%s" % (
                    inner.group(1), chapter, counters[chapter], title.strip(), inner.group(3)
                )

            return match.group(1) + _BIDFIG_TITLE_FIELD_RE.sub(_fix_title, match.group(2)) + match.group(3)

        new_content = _BIDFIG_FENCE_BLOCK_RE.sub(_retitle, content)
        if new_content != content:
            changed = True
        # 围栏开栏前 2 行/闭栏后 2 行内手写的「图X-Y …」题注行＝冗余（成稿题注由图内
        # title 渲染）——真实成稿 10.2 即此形态，双题注其一必须删除
        lines = new_content.split("\n")
        fence_ranges: list[tuple[int, int]] = []
        i = 0
        while i < len(lines):
            if lines[i].strip().lower().startswith("```bidfig"):
                j = i + 1
                while j < len(lines) and not lines[j].strip().startswith("```"):
                    j += 1
                fence_ranges.append((i, min(j, len(lines) - 1)))
                i = j + 1
            else:
                i += 1
        drop: set[int] = set()
        for open_i, close_i in fence_ranges:
            for k in list(range(max(0, open_i - 2), open_i)) + list(
                range(close_i + 1, min(len(lines), close_i + 3))
            ):
                if _STRAY_FIGURE_CAPTION_RE.match(lines[k]):
                    drop.add(k)
        if drop:
            stats["removed_lines"] += len(drop)
            changed = True
            lines = [ln for k, ln in enumerate(lines) if k not in drop]
            new_content = "\n".join(lines)
        if changed:
            stats["changed_nodes"].append(node_id)
            item = dict(section)
            item["content"] = new_content
            out.append(item)
        else:
            out.append(section)
    return out, stats


# 无出处产能数据（第 3 轮质量轮：1.1「4 个工作日内形成 301 页正文、215 个标题、232 张表格、
# 40 幅插图、14 万字以上」三轮审读结论摇摆后回归——沉淀为永久机检；warning 级人工确认，
# 素材里真实存在的业绩数字由人分辨，机检只兜「N 个工作日 + N 页/表/字」自证句式）。
_UNSOURCED_METRICS_RE = re.compile(
    r"[^\n。；！？]{0,40}\d+\s*个?工作日[^\n。；！？]{0,60}\d{2,6}\s*(?:页|万字|字以上|张表格|张表|幅插图|个标题)"
)


def _unsourced_metrics_issues(sections: list[dict]) -> list[dict[str, str]]:
    issues: list[dict[str, str]] = []
    for section in sections:
        content = str(section.get("content") or "")
        if not content:
            continue
        hits = _UNSOURCED_METRICS_RE.findall(content)
        if hits:
            issues.append({
                "severity": "warning", "node_id": str(section.get("node_id") or ""),
                "type": "unsourced_metrics",
                "detail": "发现「N 个工作日产出 N 页/表/字」式产能数据 %d 处——无素材出处的自证数字"
                          "无法举证又易被质疑夸大，确认素材可佐证或删除（措辞铁律⑥）" % len(hits),
            })
    return issues


def draft_checks(
    sections: list[dict],
    style_card: dict | None = None,
    outline_ids: set[str] | None = None,
    planned_figures: dict[str, list[dict[str, Any]]] | None = None,
    is_software_bid: bool | None = None,
) -> list[dict[str, str]]:
    """wizard 撰写完成期全稿机检（逐章 md 已含各自标题行）。

    sections 每项：{node_id, title, content, word_count?, article_count?, text_count?}
    返回 [{severity, node_id, type, detail}]（node_id 为空串=全稿级），章数不多时封顶 30 条、
    随章数放宽（见 _DRAFT_MAX_ISSUES）。

    style_card（23 号 O4）：口径卡驱动的统一称谓/禁用词检查（不传=硬编码同义对，兼容存量）。
    planned_figures（2026-10-25）：{node_id: 大纲图表规划项列表}，启用规划图兑现核对。
    is_software_bid（2026-11-28）：标的物是否软件/系统（见 subject_is_software_bid）。False 时
    正文的「本系统」按 ai_instruction_leak 报 error；True/None（拿不准）时不报——宁可漏报不误报。

    覆盖：既有五项全稿检查（拼合后复用 assemble_checks，empty_section 与 ai_flavor 在封顶前
    跳过——前者父章导语/「标题行后紧跟小节标题」的拼接模式会假阳性，后者逐章定位更可操作）
    + 逐章检查——
    ① 章内成对重复（2026-10-22 生产工单类型：父章正文里出现与直属子节同名的标题行）；
    ② 叶子节篇幅达标（实际字数 < 规划 article_count×text_count × 0.5 告警，
       > 2.0 提示超稿——篇幅与费用防护）；
    ③ 章节正文缺失/为空（content 空或过短）；
    ④ AI 输出痕迹（思考/解释写法/对话语气，2026-10-24 用户反馈——高置信短语、warning 级）
    ④c 指令元话语泄漏（ai_instruction_leak，2026-11-28——正文复述编写指令/口径模板原文，
       或非软件标里的「本系统」；error 驱动 auto_fix 定向改写）
    + 全稿级检查（2026-10-24 质量轮 / 2026-10-25 复盘轮）——
    ⑤ 跨章口径组合（在线模型通道/数据出内网等主题的开放类与受限类表述分布在不同章，
       error——直触保密与验收承诺）；
    ⑥ 大纲引用有效性（outline_ids 传入时启用：显式「第X.Y节/详见X.Y」及「对应章节」表格列
       中的编号须命中大纲 node_id 集合，未命中 error——评标核查入口不能指向不存在的章节；
       2026-11-28 起含「第N章」一级章引用：N 须是一级章编号，不存在则每处一条 error）；
    ⑦ 图表内占位（mermaid 节点标签/表格单元格内的「请补充」，error——图表占位交付观感
       为方案未完成）；
    ⑧ 无出处产能数据（「N 个工作日产出 N 页/表/字」式自证句式，warning 人工确认——
       第 3 轮质量轮：同类问题三轮审读结论摇摆后回归，沉淀为永久规则）；
    ⑨ 图表编号唯一性（caption_duplication，error——2026-10-25 复盘：真实成稿图5-1×2、
       表7-1×3，各节独立起号没有全局唯一性保障）；
    ⑩ 规划图兑现（planned_chart_missing 叶子 error / planned_chart_on_chapter 父章 warning
       ——2026-10-25 复盘：规划 21 图兑现 17 无任何检查覆盖）；
    ⑪ 口径卡禁用词（技术用语豁免后仍有残留 → error 驱动 auto_fix 改写——用户设置的
       措辞红线必须闭环，不再是只读警告）。
    """
    issues: list[dict[str, str]] = []
    valid = [s for s in sections if isinstance(s, dict) and str(s.get("node_id") or "")]
    if not valid:
        return issues
    max_issues = max(_DRAFT_MAX_ISSUES, len(valid) // 2)

    joined = "\n\n".join(str(s.get("content") or "") for s in valid)
    # 空章节检查换成本模块逐节口径：父章与直属子节同批时只写导语（合法地短）、
    # 拼接标题后紧跟正文小节标题也合法——empty_section 让 assemble_checks 在封顶前跳过，
    # 防止 40+ 条噪音占满配额挤掉真问题；同等问题由下方 missing_content + short/overlong 覆盖。
    # ai_flavor 同理跳过拼合层（下方逐章定位更可操作，避免同一条痕既报全稿又报章节）
    for base in assemble_checks(
        joined, skip_types=("empty_section", "ai_flavor"), style_card=style_card, limit=max_issues
    ):
        # 口径卡禁用词（残留）升级 error（⑪）：其余 assemble 层问题维持 warning
        severity = "error" if base["type"] == "forbidden_word" else "warning"
        issues.append(
            {"severity": severity, "node_id": "", "type": base["type"], "detail": base["detail"]}
        )

    all_ids = [str(s.get("node_id")) for s in valid]
    by_id = {str(s.get("node_id")): s for s in valid}

    for section in valid:
        node_id = str(section.get("node_id"))
        title = str(section.get("title") or node_id)
        content = str(section.get("content") or "")
        if not content.strip():
            issues.append(
                {"severity": "error", "node_id": node_id, "type": "missing_content",
                 "detail": "章节「%s」没有可检查的正文" % title[:40]}
            )
            continue

        # ① 章内成对重复：父章正文中的标题行（#/加粗行）与直属子节标题同名
        child_titles = [
            _normalize_title(str(by_id.get(child, {}).get("title") or ""))
            for child in _direct_children(node_id, all_ids)
        ]
        child_titles = [t for t in child_titles if t]
        if child_titles:
            for ln in content.split("\n"):
                heading_text = ""
                if (m := _HEADING_RE.match(ln)):
                    heading_text = m.group(2)
                elif (m := _BOLD_LINE_RE.match(ln)):
                    heading_text = m.group(1)
                if not heading_text:
                    continue
                normalized = _normalize_title(heading_text)
                if normalized and normalized in child_titles:
                    issues.append(
                        {"severity": "error", "node_id": node_id, "type": "paired_duplication",
                         "detail": "父章正文出现与直属子节同名的标题行「%s」——同主题疑似写了两遍，建议重生成本章" % heading_text[:40]}
                    )

        # ④ AI 输出痕迹逐章定位（思考/解释写法/对话语气）——warning 只提示，按短语去重不刷屏
        for marker, cnt in _ai_flavor_marker_hits(content):
            issues.append(
                {"severity": "warning", "node_id": node_id, "type": "ai_flavor",
                 "detail": "「%s」出现 %d 次——思考/解释写法/对话式 AI 痕迹，建议删除或改为陈述句" % (marker, cnt)}
            )
        # ④c 指令元话语泄漏（2026-11-28 生产复盘：口径指令原文「本章按照"本系统已实现"的口径」
        # 被写进标书 21 章 30 处）——error 驱动 auto_fix 定向改写；与 ai_flavor 并列、逐章定位。
        # 一章只报一条、命中片段合并进 detail：error 会占 30 条封顶、auto_fix 按章下发 finding，
        # 一章多条会把别的章的真 error 挤出封顶（静默漏修），同一章也会被重复下发修订。
        leak_hits = _ai_instruction_leak_hits(content, is_software_bid)
        if leak_hits:
            issues.append(
                {"severity": "error", "node_id": node_id, "type": "ai_instruction_leak",
                 "detail": "正文出现编写指令/口径模板原文 %s——应改写为面向评标专家的方案陈述%s"
                           % ("、".join("「%s」" % hit for hit in leak_hits[:4])[:120],
                              "（非软件标的不得用「本系统」指代投标人）" if "本系统" in leak_hits else "")}
            )
        # ④b 自夸形容词（措辞铁律①机检面，2026-10-25）：warning 人工确认（素材/招标原文
        # 引用可能合法包含），按短语去重
        for marker, cnt in ((m, content.count(m)) for m in _SELF_PRAISE_MARKERS if m in content):
            issues.append(
                {"severity": "warning", "node_id": node_id, "type": "self_praise",
                 "detail": "「%s」出现 %d 次——措辞铁律①自夸形容词：改为具体做法/指标/依据表述" % (marker, cnt)}
            )

        # ② 叶子节篇幅达标
        is_leaf = not any(
            other.startswith(node_id + ".") for other in all_ids if other != node_id
        )
        if is_leaf:
            article = int(section.get("article_count") or 2)
            text = int(section.get("text_count") or 400)
            planned = max(article * text, 1)
            actual = int(section.get("word_count") or 0) or len(re.sub(r"\s", "", content))
            if actual < planned * _LEAF_WORD_RATIO:
                issues.append(
                    {"severity": "warning", "node_id": node_id, "type": "short_section",
                     "detail": "「%s」约 %d 字，仅为规划篇幅（约 %d 字）的 %d%%" % (
                         title[:40], actual, planned, int(actual * 100 / planned))}
                )
            elif actual > planned * _LEAF_OVER_WORD_RATIO:
                issues.append(
                    {"severity": "warning", "node_id": node_id, "type": "overlong_section",
                     "detail": "「%s」约 %d 字，达规划篇幅（约 %d 字）的 %d%%——确认表格与展开是否必要，超稿同步推高篇幅与费用" % (
                         title[:40], actual, planned, int(actual * 100 / planned))}
                )

    # ⑤ 跨章口径组合（全稿级）；⑥ 大纲引用有效性（传 outline_ids 才启用，引用未生成
    # 章节的合法引用靠调用方传全量 spec node_id 区分）；⑦ 图表内占位（第 2 轮质量轮）；
    # ⑧ 无出处产能数据（第 3 轮质量轮）；⑨ 图表编号唯一性 + ⑩ 规划图兑现（2026-10-25 复盘）
    issues.extend(_stance_conflict_issues(valid))
    if outline_ids is not None:
        ids = {str(item) for item in outline_ids if str(item)}
        if ids:
            issues.extend(_outline_ref_issues(valid, ids))
            # 「第N章」一级章引用（2026-11-28）：一级章编号 = node_id 不含小数点的那些
            chapter_ids = {int(node_id) for node_id in ids if node_id.isdigit()}
            issues.extend(_chapter_ref_issues(valid, chapter_ids))
    issues.extend(chart_placeholder_issues(valid))
    issues.extend(_unsourced_metrics_issues(valid))
    issues.extend(caption_duplication_issues(valid))
    issues.extend(planned_chart_issues(valid, planned_figures))

    # error 优先保留（2026-10-25 复盘：24 条 overlong warning 曾把 7 条规划图缺失
    # error 挤出 30 条封顶——auto_fix 与前端"是否合格"都消费 error，不能被噪音淹没）；
    # overlong 是逐节同质噪音，限 10 条防占满警告位
    errors_first = [item for item in issues if str(item.get("severity")) == "error"]
    others = [item for item in issues if str(item.get("severity")) != "error"]
    overlong = [item for item in others if item.get("type") == "overlong_section"][:10]
    others = [item for item in others if item.get("type") != "overlong_section"] + overlong
    return (errors_first + others)[:max_issues]
