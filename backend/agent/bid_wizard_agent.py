"""AI编标（bid-wizard）Agent：素材分段索引 / 招标要素 / 问卷 / Spec / 逐章撰写。

与 V1 bid_draft_agent 共享章节生成内核（JSON 容错解析、编号规范化、mermaid
钳制/闭合），以 import 方式复用、**不修改 V1 代码路径**（doc/workspace/20-bid-wizard.md §5.3）。

分工：
- 同步交互（问卷生成 / Spec 生成与修订）由 API 请求内直接调用本模块函数；
- 异步任务（素材索引 / 逐章撰写）由 backend/tasks/bid_wizard_tasks.py 的 celery 包装调用。

素材消费采用两阶段上下文注入：先把（相关素材的）index.md 注入 prompt 让 LLM
挑分段号，代码再读选中分段拼进正式调用——不做 embedding、不走 Mini-Agent
工具循环（决策 23；material_* 工具定义留待后续演进）。
"""

from __future__ import annotations

import asyncio
import itertools
import json
import logging
import os
import re
import time
from dataclasses import dataclass, field
from decimal import ROUND_CEILING, Decimal
from pathlib import Path
from typing import Any, Callable, Optional, Sequence

from sqlalchemy import select

from backend.models import BidWizardMaterial, BidWizardSection, BidWritingTask, Document
from backend.services.llm_factory import create_llm_client
from backend.services.usage_recorder import instrument_llm_client

# ---- 共享内核：直接复用 V1 实现（V1 文件保持零改动） ----
from backend.agent.bid_draft_agent import (
    ANALYSIS_CONTEXT_MAX_CHARS,
    ANALYSIS_JSON_MAX_CHARS,
    ANALYSIS_SYSTEM_PROMPT,
    ANALYSIS_USER_TEMPLATE,
    OUTLINE_CONTEXT_MAX_CHARS,
    OUTLINE_MAX_NODES,
    SECTION_RESULT_MAX_CHARS,
    SECTION_SYSTEM_PROMPT_BIDFIG,
    _bound_analysis,
    clamp_mermaid_blocks,
    close_unterminated_mermaid_fence,
    extract_mermaid_fences,
    normalize_outline,
    parse_json_payload,
    strip_code_fence,
)
from backend.agent.bid_doc_checks import (
    chart_placeholder_issues,
    draft_checks,
    normalize_figure_captions,
    renumber_captions,
    stance_conflict_targets,
    strip_leading_title_headings,
    subject_is_software_bid,
)
# 审读-修订轮的招标原文证据与回查门禁（2026-12-21 复盘 50 号 §六）
from backend.agent.bid_review_evidence import (
    TenderEvidence,
    extract_tokens,
    guard_absence_findings,
    lost_tender_facts,
    render_evidence,
    tender_context_text,
)
from backend.agent.bidfig import (
    INVALID_PLACEHOLDER,
    bidfig_fence_payloads,
    clamp_bidfig_blocks,
    close_unterminated_bidfig_fence,
    extract_bidfig_fences,
)

logger = logging.getLogger(__name__)

MATERIAL_CHUNK_MAX_CHARS = 1_500
MATERIAL_CHUNK_META_CONTEXT_CHARS = 600
# 单素材索引上限＝字数预算 + 块数上限，取先到者（2026-11-28 生产复盘 32 号 §5.2：146,366 字的
# 概算书只索引到第 43,926 行、其后 66% 未进索引，索引任务却显示 completed/已索引）。
# - MATERIAL_MAX_CHARS 300_000：生产素材最长约 14.6 万字（803 页），留 2 倍余量；
#   按实际进索引的分块字符数计。
# - MATERIAL_MAX_CHUNKS 3_000：只作「超多小块」的保护，不能反过来成为字数预算内的瓶颈。
#   块上限原本是 200，而生产实测每块 111～732 字——同一块数上限下短段落文档只覆盖
#   2.2 万字、长表格文档 14.6 万字，覆盖率相差 6 倍，这才是截断的真因。
#   取值依据：要保证 300k 字预算内**任何**块尺寸分布都先到字数上限，块数上限须 ≥
#   预算 / 最小块尺寸 = 300_000 / 111 ≈ 2,703；取 3_000（留 11% 余量）。
#   注：方案文档里举例的 900 对应平均 333 字/块，150k 字的短段落文档仍会被 900 块先截断
#   在约 10 万字处（≈1,350 块），不满足「150k 字短段落文档不截断」的验收，故不取 900。
MATERIAL_MAX_CHARS = 300_000
MATERIAL_MAX_CHUNKS = 3_000
# 截断覆盖率写进 index_error / index.md 头部时的文案前缀（前端素材卡按此前缀识别「部分索引」）
MATERIAL_TRUNCATED_PREFIX = "已索引前"
QUESTIONNAIRE_MAX_QUESTIONS = 15
SPEC_CONTEXT_MAX_CHARS = 16_000
# AI 修改时「当前大纲」的上下文预算，单独给、不与上面的通用预算共用（2026-11-25 生产工单：
# 60 章大纲的 JSON 已达 1.75 万字，沿用 1.6 万字预算会把第 9 章起的 6 个节点截在模型视野之外，
# 模型每次修订都在凭印象重写看不到的那一段）。超预算时拒绝修订，绝不喂半份大纲。
# 预算随章节上限走（每章 1,000 字）：上限从 60 调到 120 后满额大纲不再被误拒。
REVISE_SPEC_CONTEXT_MAX_CHARS = 1_000 * OUTLINE_MAX_NODES
MATERIAL_CONTEXT_MAX_CHARS = 12_000
# 粗估：中文约 0.7 token/字（deepseek 系 tokenizer 量级），仅作上传前提示，
# 实际计费按 ai_usage_records 真实用量结算。
ESTIMATE_TOKENS_PER_CHAR = 0.7

# ---- 生成要求（决策 38-41，2026-09-14）：编写需求里固定的三项硬约束子结构 ----
GENERATION_PARTS: tuple[str, ...] = ("business", "technical")
GENERATION_PART_LABELS = {"business": "商务部分", "technical": "技术部分"}
# 2026-10-23 产品要求：屏蔽商务应标编写，只提供技术应标部分——parts 消费侧只放行 technical
GENERATION_PARTS_ENABLED: tuple[str, ...] = ("technical",)
# 图表引擎（23 号 O8）：bidfig=原语库确定性渲染。2026-10-24 用户反馈废弃纯 mermaid 制图——
# 存量 mermaid 选项在规范化/读取时一律归一为 bidfig（mermaid 分支仅作 charts=false 的纯文态）
GENERATION_FIG_MODES: tuple[str, ...] = ("bidfig",)
# 只勾一个部分时，告诉 Spec 生成器另一部分的典型章节不得出现
_GENERATION_PART_EXCLUSIONS = {
    "technical": "商务部分的章节（如资质证明、业绩证明、报价、商务条款响应/偏离表）",
    "business": "技术部分的章节（如技术方案、实施方案、质量保障、售后服务）",
}
GENERATION_WORD_COUNT_MIN = 1_000
# 2026-12-09 自 100 万放到 500 万（用户决定：字数上限随章节上限一起放开）。500 万是 500 章 × 每章约
# 1 万字的量级；按目录层数估算的可写篇幅（max_writable_words）在 4 级目录下约 480 万字，
# 更大的要求填写时会提示「预计只能写足一部分」，但不拦截。
GENERATION_WORD_COUNT_MAX = 5_000_000
# Spec 生成按目标总字数 ±20% 软约束规划章数与每章字数（决策 40）
GENERATION_WORD_COUNT_TOLERANCE = 0.2
# 目录层数（2026-11-19 用户需求）：用户可选的大纲层级，默认 4（与历史 1-4 级行为一致）
OUTLINE_DEPTH_MIN = 2
OUTLINE_DEPTH_MAX = 6
OUTLINE_DEPTH_DEFAULT = 4
# 各级名称（prompt 里给 LLM 的层级链条示意，按深度截取）
_OUTLINE_LEVEL_NAMES = ("一级大章", "二级小节", "三级条款", "四级细目", "五级要点", "六级子目")


def _outline_chain_text(depth: int) -> str:
    return " → ".join(_OUTLINE_LEVEL_NAMES[: max(1, min(depth, len(_OUTLINE_LEVEL_NAMES)))])
# 平级劣化判据（2026-09-15 预发布实证：字数约束下模型把 56 章全标 level=1）：
# 全部节点 level=1 且数量超过此值即视为结构劣化，带纠正指令重试一次；少量一级章节的小纲要属正常
SPEC_FLAT_DEGRADATION_MIN_NODES = 12
# 重试只在时间预算允许时进行：首轮耗时 × 该系数 < 总预算（重试耗时按与首轮同量级估），
# 否则宁可返回平级结果，也不能让整个同步微任务超时把首轮结果一起丢掉
_SPEC_RETRY_BUDGET_FACTOR = 2.2
# 生成提示词里单次调用的章数上限（__MAX_NODES__），不等于系统上限 OUTLINE_MAX_NODES。真实模型会把
# 提示词里的上限当成目标凑满——上限写 60，它恰好输出 60 个节点，生产 89% 的大纲在 55 章以上；
# 写系统上限会让所有用户的生成规模、撰写耗时与费用同步翻倍，而且单次调用出不了那么多章
# （真实模型实测 120 章已贴着 300 秒超时线）。所以一次调用生成多少由这里定，与系统上限无关：
# 系统上限只管「最多能有多少章」，生成超出本上限的节点照常保留，手工加章节 / AI 修改可以一直
# 加到 OUTLINE_MAX_NODES。
SPEC_PASS_MAX_NODES = 60
# 单次生成的章数上限随字数要求放大（2026-12-09 字数上限放到 500 万）：达到要求区间下限所需的节点数
# 按「每个节点平均承载 LEAF_BUDGET_MAX × 正文小节占比」估算。50 万字及以下所需的节点数不足 60，
# 上限仍是 60（行为不变）；100 万字约 83 章，200 万字以上到 200 章。不放到 500 是因为一次调用的输出
# 时长随章数涨、而同步请求只有 300 秒——余下的篇幅由分段扩写补齐。
SPEC_PASS_NODES_CEILING = 200
# AI 生成大纲的章节总数上限（含分段扩写补上的章节）。2026-12-09 自 60 扩到 500（用户要求：生成与
# 审读的章节数上限扩到 500）。一次调用出不了几百章：首轮与重排按 spec_pass_node_cap 生成，
# 可写篇幅仍不足时由分段扩写（expand_spec_for_word_target）把小节分批细分，总数不超过这里。
SPEC_PLAN_MAX_NODES = 500
# 分段扩写：把层级还没到所选目录深度、预算已到单节上限的正文小节拆成子小节（各批并行，每批
# 只输出新增的子小节）。只拆层级 < 目录深度的小节——子小节不超出用户选的目录层数，否则
# apply_generation_options_to_spec 的深度收口会把它们压回上一级、父子关系散架。
SPEC_EXPAND_CHILDREN = 3  # 每个被拆的正文小节拆成几个子小节
SPEC_EXPAND_BATCH_NODES = 8  # 每次扩写调用处理的小节数
# 进入扩写前要求剩余的时间预算、以及扩写阶段自身的时间上限（各批并行，单批几十秒；超时保留扩写前的大纲）。
# 门槛定得比一轮大纲调用短得多：大字数要求下首轮加一次重试往往已用掉 160～190 秒，门槛太高时扩写总被跳过
# （真实模型实测：剩余 76 秒时跳过，可写篇幅只有要求的 68%～76%；8 个批次实际不到 60 秒就跑完）。
SPEC_EXPAND_TIME_RESERVE_SECONDS = 50
SPEC_EXPAND_MAX_SECONDS = 150
# 撰写前的素材匹配：单次模型调用最多为多少个章节挑素材段落，超出时分批并行
SELECT_MAPPING_BATCH_NODES = 60

# ------------------------------------------------------------------ prompts

INDEX_META_SYSTEM_PROMPT = (
    "你是资料管理员。为素材的每个分段写一句摘要和几个关键词，供后续检索。"
    "只输出一个合法 JSON 数组，不要输出任何其他文字或代码块标记。"
)

INDEX_META_USER_TEMPLATE = """以下是素材的各分段（编号、标题、正文开头）：

__CHUNK_LIST__

请为每个分段输出一项 JSON：

[{"no": 1, "summary": "不超过 80 字的内容摘要", "keywords": ["关键词", "最多 5 个"]}]

要求：摘要必须基于该段原文，严禁推测段外内容；keywords 用短词。"""

QUESTIONNAIRE_SYSTEM_PROMPT = (
    "你是资深投标文件专家。基于招标要素与公司素材索引，设计一份结构化问卷，"
    "收集编写技术应标书还缺的必要补充知识（如实施方案约束、交付里程碑与验收口径、"
    "项目班子人员技术资历、培训与售后安排等）。"
    "本次投标编写仅面向技术应标部分（商务应标已关闭）：严禁围绕资质证书、业绩证明、"
    "财务报表、纳税社保证明、报价与商务条款等商务内容提问，也不要建议补充商务类材料。"
    "只输出一个合法 JSON 对象，不要输出任何其他文字或代码块标记。"
)

QUESTIONNAIRE_USER_TEMPLATE = """## 招标要素
__ANALYSIS_JSON__

## 公司素材索引（每行一段：编号｜标题｜摘要｜关键词）
__MATERIAL_INDEX__

## 检查范围（用户设定的生成内容，优先级高于下方通用规则）
__SCOPE_CONSTRAINTS__

请输出问卷 JSON：

{"questions": [
  {"topic": "主题（技术/人员/交付/其他）",
   "question": "向投标人提出的问题，一句话",
   "why": "为什么需要这个信息（与招标要求的关联）",
   "suggested_answer": "建议答案：优先采用素材索引中出现的真实事实，并注明来源；素材中没有则按常见做法推断",
   "source": "素材依据（如 '素材名#3'），推断时填 '推断'",
   "inferred": false}
]}

规则：
1. 共 6-15 题，按主题分组排序，只问「检查范围」内、编写标书真正必需、且招标文件与素材里都没有的信息；
2. 能从素材索引直接回答的不要问，直接写进 suggested_answer 并给 source；
3. 素材没有依据的建议答案必须 inferred=true，提示用户确认；
4. 严禁在答案里虚构公司资质、业绩、人员与数据。"""

SPEC_SYSTEM_PROMPT = (
    "你是资深投标文件编写专家。根据编写需求、招标要素与素材索引，设计多级目录结构的投标文件编写大纲（Spec）。"
    "只输出一个合法 JSON 数组，不要输出任何其他文字或代码块标记。"
)

SPEC_USER_TEMPLATE = """## 招标要素
__ANALYSIS_JSON__

## 编写需求（用户问卷确认）
__REQUIREMENTS_TEXT__

## 生成要求（用户设定的硬约束，优先级高于下方通用规则）
__GENERATION_CONSTRAINTS__

## 公司素材索引（每行一段：编号｜标题｜摘要｜关键词）
__MATERIAL_INDEX__
__TOC_REFERENCE__

请输出 Spec JSON 数组（不超过 __MAX_NODES__ 个节点；按目录顺序平铺，用 level 标注层级，最多 __OUTLINE_DEPTH__ 级），每项格式：

{"title": "章节标题", "level": 1,
 "summary": "本章内容要点摘要（1-3 句，写作时的执行纲领）",
 "article_count": 2, "text_count": 400,
 "charts": [{"type": "table|pie|bar|arch|flow|seq|gantt", "title": "图表标题", "points": "图表要呈现的要点"}]}

层级示例（小节紧跟其所属大章之后；示例省略了其他字段）：
[{"title": "技术方案", "level": 1}, {"title": "总体架构设计", "level": 2}, {"title": "网络架构", "level": 3},
 {"title": "数据架构", "level": 3}, {"title": "关键技术选型", "level": 2}, {"title": "实施方案", "level": 1}]

规则：
1. 大纲完整覆盖招标需求与评分标准对应的响应内容，与评分办法呼应；只覆盖「生成要求」指定的生成内容范围；
2. 必须是多级目录：一级大章（level=1）一般 6-12 个，其下按「生成要求」的目录层数逐级细分——目录层数是目标深度而非上限，主要分支应组织到该层级（如 4 级=大章→小节→条款→细目，5 级再往下分到要点），确无实质内容可分的小节可提前收叶；同级小节至少两个——父级下不得只挂一个子级（"独生章节"不符合标书目录要求），某内容点拆不出第二个同级小节时不设该级、内容并入父级；level 必须如实标注所属层级，严禁把全部章节都标成 level=1 平铺——只有目标总字数不足 5,000 字时才允许仅有一级章节；
3. summary 写清楚本章要回应什么、用什么素材支撑；
4. charts 按「生成要求」执行：需要配图时按内容需要规划（每章 0-3 项）——对比/参数/人员/进度明细用 table，占比构成用 pie，指标对比（招标要求 vs 应答值）用 bar，架构用 arch，流程用 flow，交互时序用 seq，进度横道图用 gantt；图（pie/bar/arch/flow/seq/gantt 类）只规划在叶子小节上，一级大章与含子节的父章节正文只是章首导语、不承载图（表格不限）；不配图时每章 charts 一律为 []；
5. 素材里有真实业绩/资质可引用的章节，在 summary 中点明引用方向；严禁虚构；
6. 「生成要求」给了目标总字数时，所有章节 article_count×text_count 之和必须落在允许区间——通过调整每章篇幅（article_count/text_count）与小节数量来满足，不得为凑字数把大纲压成只有一级章节的平级结构；
7. 招标要素含 scoring_items（评分台账）时：大纲必须让每个评分项至少有一个章节实质响应；响应某评分项的章节，其 summary 末尾以「响应得分点：<评分项标题>」点名（多项用顿号分隔，标题照抄台账原文不得改写）。技术类评分项一项都不能漏——确无现成章节可安放的（如逐条应答类评分项）必须增设专门章节承接，不得静默丢弃。"""

# 兜底重试时追加在 SPEC_USER_TEMPLATE 之后：把首轮不合格的事实喂回去，要求按规则 2 重排层级
SPEC_FLAT_RETRY_ADDENDUM = """

## 上一次输出不合格，必须修正后重新输出
上一次生成的大纲把全部 __FLAT_COUNT__ 个章节都标成了 level=1，没有任何二级/三级小节，违反规则 2。
请重新规划：归并为 6-12 个一级大章（level=1），其余章节作为所属大章下的二级小节（level=2，复杂处可设 level=3），
数组顺序保持「大章 → 其下小节」的目录顺序；总字数区间与其他规则不变。"""

# 评分覆盖重试（2026-10-25 复盘轮）：首轮大纲漏响应技术类评分项时，点名漏项要求补齐
_SPEC_COVERAGE_RETRY_ADDENDUM = """

## 上一次输出不合格，必须修正后重新输出
上一次生成的大纲没有任何章节响应下列技术类评分项（规则 7 要求每个评分项至少一个章节实质响应，
并在 summary 末尾以「响应得分点：<标题>」点名；确无现成章节安放的必须增设专门章节承接）：
__UNCOVERED_ITEMS__
请重新输出完整大纲：为上述每个评分项安排或指定响应章节，其余结构与内容尽量保持不变；
总字数区间、多级目录与其他规则不变。"""

# 篇幅不足重试（2026-12-09 生产复盘：要求 100 万字的大纲只规划出 32 万）：首轮大纲的正文小节
# 预算之和远低于要求区间时，点名可写篇幅与目标，要求增加正文小节（代码侧先按上限调过各节预算，
# 仍不足才走到这里；章节数已到规划上限时不再重试——加了也会被取舍掉）
_SPEC_WORD_RETRY_ADDENDUM = """

## 上一次输出篇幅不足，必须修正后重新输出
按上一次的大纲，正文小节（其下不再分小节的章节）的 article_count×text_count 之和只有约 __LEAF_WORDS__ 字，
而目标总字数（允许 ±20%）为 __LOW__–__HIGH__ 字；含子节的父章节只写章首导语，不计入总字数。
请重新输出完整大纲：优先给每个正文小节安排足够的篇幅（每节最多 8 段、每段最多 3000 字），必要时把内容多的
章节继续细分成可独立成节的正文小节（目录层数不变），使正文小节的 article_count×text_count 之和不低于 __LOW__ 字。
章节总数仍不超过 __MAX_NODES__ 个，不要靠大量增加章节来凑篇幅；章节数量上限、目录层数要求、评分项覆盖与其他规则
不变；不得为凑字数虚构章节或把目录压成平级。"""

REVISE_SYSTEM_PROMPT = (
    "你是资深投标文件编写专家。按用户的修改指令调整编写大纲（Spec），保持未涉及的部分不变。"
    "只输出一个合法 JSON 数组（完整的新大纲），不要输出任何其他文字或代码块标记。"
)

REVISE_USER_TEMPLATE = """当前 Spec：

__CURRENT_SPEC__

生成要求（用户设定，修订后的大纲仍须满足）：
__GENERATION_CONSTRAINTS__
__QUOTA_NOTE__
用户修改指令：
__INSTRUCTION__

请输出调整后的完整 Spec JSON 数组，字段格式与输入一致（title/level/summary/article_count/text_count/charts）；保持多级目录结构（大章 level=1、小节 level=2/3，level 如实标注所属层级），除非用户指令明确要求改变层级。"""

# 章节配额提示（2026-11-25）：大纲离上限不超过这个余量时才注入 revise prompt——真实模型实测，
# 满额大纲上让它「补三个评分项的章节」，它不知道有上限，铺开 22 个新节点。余量充足时 prompt 与此前逐字节一致。
REVISE_QUOTA_NOTE_HEADROOM = 10

SELECT_SYSTEM_PROMPT = (
    "你是素材检索员。根据任务描述，从素材索引中挑选需要引用原文的分段。"
    "只输出一个合法 JSON 对象，不要输出任何其他文字或代码块标记。"
)

SELECT_FLAT_USER_TEMPLATE = """## 素材索引（素材以【素材 文档ID｜文件名】分块，每行：编号｜标题｜摘要｜关键词）
__MATERIAL_INDEX__

## 任务
__INSTRUCTION__

请输出被选中分段的引用列表（格式 "文档ID#编号"）：

{"chunks": ["<文档ID>#<编号>"]}"""

SELECT_MAPPED_USER_TEMPLATE = """## 素材索引（素材以【素材 文档ID｜文件名】分块，每行：编号｜标题｜摘要｜关键词）
__MATERIAL_INDEX__

## 待撰写的章节（node_id: 标题 — 摘要）
__NODE_LIST__

请为每个章节挑选需要引用原文的分段（格式 "文档ID#编号"；确实不需要的章节给空数组）：

{"mapping": {"<node_id>": ["<文档ID>#<编号>"]}}"""

_WIZARD_SECTION_SYSTEM_PROMPT_BASE = (
    "你是资深投标文件编写专家。撰写指定章节的正文，严格遵循本章摘要与图表计划，"
    "内容专业、具体、结构清晰、可直接用于投标文件。"
    "只输出 Markdown 正文：不要输出本节标题（系统会自动添加），不要输出解释或前言，"
    "不要把整节内容包进代码块围栏（mermaid 图表除外）。"
    "公司资质、业绩、项目、人员与数据必须来自「素材摘录」，不得虚构；"
    "素材与需求都未覆盖的事实性内容用“（请补充）”占位，由投标人自行补齐。"
)
# 措辞铁律（22 号 SOP §六反向移植；2026-10-24 用户反馈成稿"AI 味浓厚"）：
# 去 AI 味的关键在生成侧——起草与修订共用同一份规则（模式 A：不让分节代理各说各话）
_WIZARD_WORDING_RULES = (
    "措辞铁律（投标正式文体，硬约束）："
    "①用具体做法、指标、依据、时间安排说话，每个自然段都要有信息量；"
    "严禁无事实支撑的自夸句与形容词堆砌"
    "（如「全方位、多维度、一站式、赋能、助力、打造、强大的、优秀的、完善的」）；"
    "②不写模板腔过渡与套话：段首不用「首先/其次/最后」串联成文，"
    "结尾不写「综上所述/总而言之」式升华，不用口号式排比与空泛展望收尾，段落直接点题；"
    "③语气客观正式，不出现「众所周知、毋庸置疑、我们相信」等口语化或煽情表达；"
    "④对招标要求的直接响应优先于泛泛的公司能力介绍；"
    "⑤正文只是投标文件本体，不是写作说明：严禁输出思考/推理过程，"
    "严禁解释「为什么这样写」的写作说明（如「本章将介绍」「下面从几个方面展开」「为了让评标专家了解」），"
    "严禁与读者对话（「好的，」「以下是」「接下来我们」「希望」等表述）与任何 AI 身份表述"
    "（「作为AI」）；严禁把标书编制过程的内部机制写进正文"
    "（如「需求台账」「判定点清单」「内部核查留档」「母本/模板口径」等编制方法论表述），"
    "正文只描述交付给采购人的系统、方案与承诺本身；方案自身的依据与优势用陈述句直接给出，不属于此列。"
    "⑥业绩与产能事实只能出自素材摘录：严禁引用无素材出处的内部案例/产能数据"
    "（如「N 个工作日内形成 N 页正文、N 张表格、N 万字成稿」类自证数字——无法举证又易被质疑夸大），"
    "素材未覆盖的产能事实一律不写。"
    "⑦素材或内部资料里我方的实现细节不得原样写入正文：配置项/参数名、系统错误码、"
    "内部测试环境的运行数据与调优过程、计费与运营机制等，对外只转化为采购人可感知的"
    "能力、指标与承诺表述（需量化时给可兑现的建议值）；正文出现代码风格标识符即视为缺陷。"
    "⑧全稿体例统一：图表按章编号（表X-Y／图X-Y，X=一级章号）且编号与图题一致；"
    "交付时间锚点全稿统一用「合同签订（T0）后 X 日内」表述，引用招标文件的绝对日期节点时"
    "须同时写明与相对周期不一致时以对采购人更严格者为准；同一技术机制跨章涉及时一处主述、"
    "他处简述并以章节号引用主述处，不得各写一套。"
    "⑨「（请补充）」占位只写在正文段落句内：表格单元格、列名、图注与图内节点标签一律不写占位，"
    "该处的待定信息改为在邻近正文段落说明「于需求确认阶段与采购人商定」或直接给出可兑现的建议值。"
)
_WIZARD_SECTION_CHART_RULES = (
    "图表要求："
    "①结构化内容（对比、参数、人员配置、职责分工、进度安排）优先用 Markdown 表格；"
    "②「本章图表计划」指定了 mermaid 图的，按计划的类型与标题输出 ```mermaid 代码块，"
    "语法必须严格合法，节点与标签使用中文，整段代码块独占成块、前后留空行；"
    "③图表涉及的名称、日期、数值必须与正文和素材一致，严禁虚构；"
    "④纯论述性内容保持文本段落，不要为凑图表而强行图示化。"
)
# 生成要求「不配图」（决策 41）：章节正文不得出现任何表格/图示，结构化内容改文字或列表
_WIZARD_SECTION_NO_CHART_RULES = (
    "图表要求：用户在生成要求中选择了不配图——本章不得输出任何 Markdown 表格、mermaid 代码块"
    "或其他图示；对比、参数、人员配置、职责分工、进度安排等结构化内容一律用文字段落或有序/无序列表表达。"
)
WIZARD_SECTION_SYSTEM_PROMPT = _WIZARD_SECTION_SYSTEM_PROMPT_BASE + _WIZARD_SECTION_CHART_RULES


def section_system_prompt(*, charts_enabled: bool = True, fig_mode: str = "mermaid") -> str:
    # fig_mode=bidfig（23 号 O8）：切 V1 bidfig 系统 prompt（LLM 输出结构化 JSON 围栏，
    # 服务端原语库确定性渲染）；不配图时图表规则以 charts_enabled 为准（图都不要就更无引擎可言）
    # 措辞铁律（2026-10-24）两种模式都注入——bidfig 版复自旧 draft prompt，本身没有措辞约束
    if charts_enabled and fig_mode == "bidfig":
        return SECTION_SYSTEM_PROMPT_BIDFIG + _WIZARD_WORDING_RULES
    rules = _WIZARD_SECTION_CHART_RULES if charts_enabled else _WIZARD_SECTION_NO_CHART_RULES
    return _WIZARD_SECTION_SYSTEM_PROMPT_BASE + _WIZARD_WORDING_RULES + rules

WIZARD_SECTION_USER_TEMPLATE = """## 项目招标要素（摘要）
__ANALYSIS_JSON__

## 编写需求（用户确认）
__REQUIREMENTS_TEXT__

## 投标文件大纲（整体结构）
__OUTLINE_TEXT__

## 本次撰写章节
标题：__TITLE__
本章摘要：__SUMMARY__
本章响应的评分项
__SCORE_ITEMS_TEXT__
本章图表计划：
__CHART_PLAN_TEXT__
篇幅（硬约束）：全章正文约 __ARTICLE_COUNT__ 段、每段约 __TEXT_COUNT__ 字，总字数目标约 __WORD_BUDGET__ 字（表格与图注文字一并计入）。写完自查：超出目标 130% 必须精简——删重复展开与空泛修饰、合并同类表格，优先保留评分项响应、关键指标与承诺；不足目标 70% 才补充展开；严禁为凑篇幅灌水。

## 素材摘录（公司真实资料，事实性内容只能出自这里）
__MATERIAL_CHUNKS__

## 已完成章节（保持前后呼应，不要重复）
__PREV_SECTIONS__

请撰写该章节正文（Markdown，不含本节标题）。"""

# 父章节与子节同批生成时，父节点只写章首导语（2026-10-22 生产发现：章级节点按全量正文
# 撰写会自带一套编号小节，与随后单独生成的子节内容成对重复——同一主题在成稿里出现两遍）。
_WIZARD_CHAPTER_INTRO_SYSTEM_PROMPT = (
    "你是资深投标文件编写专家。本节点是大纲中的父章节，其下的小节将由系统另行单独撰写、"
    "紧接在本导语之后插入投标文件，因此你只负责撰写「章首导语」："
    "概述本章在整份投标文件中的定位、本章覆盖的招标要求与响应思路，"
    "并用一两句话按标题预告本章各小节的安排。"
    "严禁展开任何小节的正文内容；严禁输出任何标题（含编号小节标题）、表格、mermaid 图或代码块围栏；"
    "只输出 1-2 个自然段的导语正文。不要输出本章标题（系统会自动添加），不要输出解释或前言。"
    "导语只作结构性概述，不引用具体证书、业绩、人员与金额，不虚构任何事实。"
    "导语用实在话概括定位与安排，严禁口号式套话与形容词堆砌（措辞铁律同章节正文）。"
    "不与读者对话、不解释写法、不输出思考过程——导语直接是投标文件正文。"
)

WIZARD_CHAPTER_INTRO_USER_TEMPLATE = """## 项目招标要素（摘要）
__ANALYSIS_JSON__

## 编写需求（用户确认）
__REQUIREMENTS_TEXT__

## 投标文件大纲（整体结构）
__OUTLINE_TEXT__

## 本次撰写：章首导语（本节点为父章节）
章节标题：__TITLE__
本章摘要：__SUMMARY__
本章响应的评分项（导语中说明本章如何回应，不展开正文）
__SCORE_ITEMS_TEXT__
本章后续小节（由系统另行单独撰写，导语中只按标题预告，严禁展开其内容）：
__CHILD_TITLES__
篇幅：__ARTICLE_COUNT__ 段，每段约 __TEXT_COUNT__ 字。

## 已完成章节（保持前后呼应，不要重复）
__PREV_SECTIONS__

请撰写本章导语正文（纯文字自然段，不含任何标题、表格与图示）。"""


# 续写（2026-12-09 生产复盘）：真实模型单章产出随预算浮动很大（同一章同一预算四次实测
# 0.80～2.08 万字），提示词里的篇幅约束管不住——初稿不足预算 70% 时把初稿回喂、点名缺口，
# 让模型只补没写到的内容，而不是整章重写（重写长度照样不可控，还会丢掉已写好的部分）。
WIZARD_SECTION_CONTINUE_USER_TEMPLATE = """## 项目招标要素（摘要）
__ANALYSIS_JSON__

## 编写需求（用户确认）
__REQUIREMENTS_TEXT__

## 投标文件大纲（整体结构）
__OUTLINE_TEXT__

## 本次续写章节
标题：__TITLE__
本章摘要：__SUMMARY__
本章响应的评分项
__SCORE_ITEMS_TEXT__
本章图表计划：
__CHART_PLAN_TEXT__

## 本章初稿（已经写好的正文；你续写的内容将直接接在它后面）
__DRAFT__

## 续写要求
初稿约 __DRAFT_WORDS__ 字，本章规划篇幅约 __WORD_BUDGET__ 字，还缺约 __GAP__ 字。请对照本章摘要、响应的评分项和图表计划，找出初稿还没有写到或只一笔带过的内容，接着初稿继续写，补足篇幅：
- 优先展开与评分项直接相关、初稿尚未展开的部分：具体做法与步骤、参数与指标、与招标要求的逐项对应、异常情形与应对、职责分工与时限、验收与交付安排；
- 需要逐项对照或罗列的内容用表格呈现；图表计划里规划了、初稿中还没有的图表，按计划补上；
- 续写的必须是新的实质内容：不复述、不改写初稿已有的段落，不写「下面补充说明」之类的过渡语，不重复初稿已有的小标题和图表；
- 事实性内容只能出自下方素材摘录，素材里没有的数据、业绩、证书不得虚构；
- 如果对照之后确认初稿已经把本章内容写完整、没有实质内容可补，只输出一行「（本章内容已完整，无需续写）」，不要为凑字数写空话。

## 素材摘录（公司真实资料，事实性内容只能出自这里）
__MATERIAL_CHUNKS__

请直接输出续写的正文（Markdown，从第一个新的小标题或段落开始，不要输出本章标题）。"""


class BidWizardCancelled(RuntimeError):
    """Raised when the user cancels a running wizard writing task."""


# ------------------------------------------------------------------ pure helpers


def estimate_tokens(chars: int) -> int:
    """Rough token estimate for the pre-upload confirmation dialog (量级提示)."""
    return max(1, int((chars or 0) * ESTIMATE_TOKENS_PER_CHAR))


def current_llm_for_pricing() -> tuple[str, Optional[str]]:
    """(provider, model) mirroring llm_factory's selection, for pre-billing estimates."""
    from backend.config import get_settings

    settings = get_settings()
    provider = (settings.llm_provider or "minimax").strip().lower()
    model = {
        "volcengine": settings.volcengine_model,
        "deepseek": settings.deepseek_model,
        "tencent": settings.tencent_model,
    }.get(provider, settings.mini_agent_model)
    return provider, model


def estimate_points_for_usage(
    prompt_tokens: int, completion_tokens: int, multiplier: Decimal | float
) -> Optional[int]:
    """(prompt, completion)→点数线性预估（与结算同公式 cost×10×倍率，向上取整）。

    O5 审读轮预估与素材索引预估共用的底层口径；价目缺失返回 None（前端退回 token 提示）。
    """
    from backend.services.billing import sales_points_for
    from backend.services.cost_calculator import estimate_cost

    provider, model = current_llm_for_pricing()
    cost = estimate_cost(
        provider=provider,
        model=model,
        prompt_tokens=max(1, int(prompt_tokens or 0)),
        completion_tokens=max(0, int(completion_tokens or 0)),
        status="success",
    )
    if cost is None:
        return None
    points = sales_points_for(cost, multiplier)
    if points <= 0:
        return None
    return int(points.to_integral_value(rounding=ROUND_CEILING))


def estimate_index_points(estimated_tokens: int, multiplier: Decimal | float) -> Optional[int]:
    """token→点数线性预估（上传前确认弹窗显示「约 X 点」，§4.2/story 7）。

    口径：索引=1 次 LLM 调用/素材——prompt≈全文 tokens，completion≈元数据输出，
    按 prompt 的 8%、下限 200 tokens 粗估（底层换算见 estimate_points_for_usage）。
    """
    completion = max(200, int((estimated_tokens or 0) * 0.08))
    return estimate_points_for_usage(estimated_tokens, completion, multiplier)


def estimate_review_usage(total_words: int) -> tuple[int, int]:
    """O5 审读轮用量预估口径：(prompt_tokens, completion_tokens)。

    审读读全稿（字数×0.7×1.2 含上下文开销、completion≈3%）；修订按 30% 章节重写假设
    （prompt=30% 正文+上下文、completion≈同量正文）。量级提示，实际按真实用量结算。
    """
    words = max(0, int(total_words or 0))
    read_tokens = int(words * ESTIMATE_TOKENS_PER_CHAR * 1.2)
    prompt = read_tokens + int(read_tokens * 0.3 * 1.2)
    completion = max(200, int(read_tokens * 0.03) + int(read_tokens * 0.3))
    return prompt, completion


def estimate_review_points(total_words: int, multiplier: Decimal | float) -> Optional[int]:
    """O5 审读轮点数预估（发起前确认弹窗）；口径见 estimate_review_usage。"""
    prompt, completion = estimate_review_usage(total_words)
    return estimate_points_for_usage(prompt, completion, multiplier)


def estimate_review_continue_usage(pending_words: int) -> tuple[int, int]:
    """继续修订（review_continue）用量预估口径：(prompt_tokens, completion_tokens)。

    不再通读全稿，只按待修订章正文估算：prompt=章内容×1.2+修订上下文固定开销
    （findings+全稿口径基准+系统 prompt）；completion 按整章重写假设（保守上界）。
    """
    body_tokens = int(max(0, int(pending_words or 0)) * ESTIMATE_TOKENS_PER_CHAR)
    prompt = int(body_tokens * 1.2) + 4_000
    completion = body_tokens
    return prompt, completion


def estimate_review_continue_points(
    pending_words: int, multiplier: Decimal | float
) -> Optional[int]:
    """继续修订点数预估（发起前确认弹窗）；口径见 estimate_review_continue_usage。"""
    prompt, completion = estimate_review_continue_usage(pending_words)
    return estimate_points_for_usage(prompt, completion, multiplier)


_HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*$")


@dataclass
class MaterialSplitResult:
    """切块结果 + 覆盖统计（2026-11-28 生产复盘：满上限直接静默丢弃，无日志无状态）。

    truncated=True 表示原文有内容没进索引。

    覆盖口径（两个数字必须同口径，否则未截断的文档也会显示「已索引前 97%」——
    切块器本来就不把标题行/空行放进分块）：covered_chars 是「原文中已被索引到的字符
    位置」＝最后一个已发出分块所属段落在原文中的结束偏移；total_chars=len(markdown)。
    未截断时二者恒等；截断时 covered/total 就是「索引到原文的百分之几」。
    """

    chunks: list[dict[str, Any]]
    truncated: bool
    covered_chars: int
    total_chars: int
    limit_reason: str = ""  # ""=未截断；"chars"=字数预算先到；"chunks"=块数上限先到

    @property
    def covered_ratio(self) -> float:
        return covered_char_ratio(self.covered_chars, self.total_chars)


def covered_char_ratio(covered_chars: int, total_chars: int) -> float:
    """覆盖率（0~1）；total<=covered 或 total 为 0 时按 1 计。"""
    if total_chars <= 0 or covered_chars >= total_chars:
        return 1.0
    return max(0.0, min(1.0, covered_chars / total_chars))


def material_coverage_header(total_chars: int, covered_chars: int) -> str:
    """index.md 头部的边界说明行：让子代理与用户都知道这份素材索引到哪里为止。

    未截断时也写一行（共 N 字、已全部索引）——子代理据此判断「素材里没找到」是否可信。
    「已全部」只看 covered>=total（不看取整后的百分比，99.99% 不得说成全部）。
    """
    if covered_chars >= total_chars:
        return f"<!-- 索引范围：本文档共 {total_chars} 字，已全部索引 -->"
    percent = int(covered_char_ratio(covered_chars, total_chars) * 100)
    return f"<!-- 索引范围：本文档共 {total_chars} 字，已索引前 {percent}%（其后的内容未参与生成） -->"


def material_truncated_error(covered_chars: int, total_chars: int, limit_reason: str = "") -> str:
    """截断时写进 bid_wizard_materials.index_error 的说明（零迁移：status 仍为 indexed）。

    文案以 MATERIAL_TRUNCATED_PREFIX 开头，前端素材卡据此显示「部分索引」徽标。
    """
    percent = int(covered_char_ratio(covered_chars, total_chars) * 100)
    cause = "达到单素材块数上限" if limit_reason == "chunks" else "达到单素材字数上限"
    return f"{MATERIAL_TRUNCATED_PREFIX} {percent}%（{cause}），其余内容未参与生成"


def split_material_chunks_with_stats(
    markdown: str,
    *,
    max_chars: int = MATERIAL_CHUNK_MAX_CHARS,
    max_total_chars: int | None = None,
    max_chunks: int | None = None,
) -> MaterialSplitResult:
    """split_material_chunks 的带统计版本：返回 chunks + 是否截断 + 覆盖率。

    上限语义＝字数预算（MATERIAL_MAX_CHARS，按实际发出去的分块字符数计）与块数上限
    （MATERIAL_MAX_CHUNKS）取先到者。覆盖口径见 MaterialSplitResult。
    """
    budget = MATERIAL_MAX_CHARS if max_total_chars is None else max_total_chars
    chunk_cap = MATERIAL_MAX_CHUNKS if max_chunks is None else max_chunks
    text = markdown or ""
    total_chars = len(text)
    # (heading, location, paragraph, 段落在原文中的结束偏移)
    units: list[tuple[str, str, str, int]] = []
    stack: list[tuple[int, str]] = []  # (heading level, heading) 栈 → 标题路径
    heading = ""
    location = ""
    buffer: list[str] = []
    buffer_end = 0
    offset = 0
    # keepends 只为算偏移；buffer 里存不带行尾的行——分块文本由 "\n".join 还原，
    # 与改动前（splitlines() 不带行尾）逐字节一致，段落之间不会多出空行
    for raw_line in text.splitlines(keepends=True):
        line_end = offset + len(raw_line)
        offset = line_end
        line = raw_line.rstrip("\r\n")
        match = _HEADING_RE.match(line.strip())
        if match:
            if buffer:
                units.append((heading, location, "\n".join(buffer).strip(), buffer_end))
                buffer = []
            level = len(match.group(1))
            heading = match.group(2).strip()[:200]
            while stack and stack[-1][0] >= level:
                stack.pop()
            stack.append((level, heading))
            location = " > ".join(text_ for _, text_ in stack)[:300]
            continue
        buffer.append(line)
        if line.strip():
            buffer_end = line_end  # 只记到最后一行有内容的行，段尾空行不算「已覆盖的内容」
    if buffer:
        units.append((heading, location, "\n".join(buffer).strip(), buffer_end))

    chunks: list[dict[str, Any]] = []
    emitted = 0  # 实际发出去的分块字符数（字数预算按此计）
    covered = 0  # 原文中已被索引到的字符位置（覆盖率按此计）
    limit_reason = ""
    dropped = False  # 有内容被丢弃或削短（无论是否还有后续段落）

    def _room() -> bool:
        return len(chunks) < chunk_cap and emitted < budget

    def _stop_reason() -> str:
        return "chunks" if len(chunks) >= chunk_cap else "chars"

    def _emit(heading: str, location: str, text: str, piece_end: int) -> None:
        """发出一片；piece_end 是这一片内容在原文中的结束偏移（用于覆盖位置）。"""
        nonlocal emitted, covered, limit_reason, dropped
        text = text.strip()
        if not text:
            return
        if not _room():
            limit_reason = limit_reason or _stop_reason()
            dropped = True
            return
        # 字数预算先到：这一片只发预算内剩下的部分（片内再截，不丢整片）
        if emitted + len(text) > budget:
            text = text[: budget - emitted].rstrip()
            limit_reason = limit_reason or "chars"
            dropped = True
            if not text:
                return
        chunks.append(
            {
                "no": len(chunks) + 1,
                "heading": heading,
                "location": location or f"第{len(chunks) + 1}段",
                "text": text,
            }
        )
        emitted += len(text)
        covered = piece_end

    for heading, location, paragraph, unit_end in units:
        if not paragraph:
            continue
        if not _room():
            dropped = True
            limit_reason = limit_reason or _stop_reason()
            break
        if len(paragraph) <= max_chars:
            _emit(heading, location, paragraph, unit_end)
            continue
        # oversized paragraph: hard split on sentence boundaries
        start = 0
        while start < len(paragraph):
            if not _room():
                dropped = True
                limit_reason = limit_reason or _stop_reason()
                break
            window = paragraph[start : start + max_chars]
            cut = max(window.rfind("。"), window.rfind("；"), window.rfind("\n"))
            if cut < max_chars // 2:
                cut = max_chars
            piece_end = min(start + cut, len(paragraph))
            # 片在原文中的结束位置＝段落结束偏移减去段落里尚未发出的字符数。
            # 解析产物是 LF 文本，段落文本与原文区间等长；CRLF 时段落比原文短若干个 \r，
            # 误差仅为 \r 个数（远小于 1%），且结果恒 ≤ unit_end，不影响 covered ≤ total。
            piece_offset = unit_end if piece_end >= len(paragraph) else max(0, unit_end - (len(paragraph) - piece_end))
            _emit(heading, location, paragraph[start:piece_end], piece_offset)
            start += cut
        if dropped and not _room():
            break
    if not dropped and covered < total_chars and not text[covered:].strip():
        covered = total_chars  # 原文尾部只有空白：视为全部覆盖（与「已全部索引」一致）
    return MaterialSplitResult(
        chunks=chunks,
        truncated=dropped,
        covered_chars=covered,
        total_chars=total_chars,
        limit_reason=limit_reason if dropped else "",
    )


def split_material_chunks(
    markdown: str, *, max_chars: int = MATERIAL_CHUNK_MAX_CHARS
) -> list[dict[str, Any]]:
    """Deterministic heading-aware split; LLM only writes per-chunk metadata.

    解析产物是 markdown：按标题分块、按段落打包到 max_chars 附近；单段超长硬切。
    分段文本由代码确定性生成（可回溯原文），LLM 只负责摘要/关键词（见 INDEX_META_*）。
    每段携带 location（标题路径，§5.3 frontmatter 的「原文定位」）。
    上限与截断统计见 split_material_chunks_with_stats（本函数只返回分段列表）。
    """
    return split_material_chunks_with_stats(markdown, max_chars=max_chars).chunks


def render_chunk_file(chunk: dict[str, Any], meta: dict[str, Any]) -> str:
    keywords = "、".join(str(item) for item in (meta.get("keywords") or [])[:5])
    header = (
        f"<!-- bid-wizard-material\n"
        f"no: {chunk['no']}\n"
        f"heading: {str(chunk.get('heading') or '')[:200]}\n"
        f"location: {str(chunk.get('location') or '')[:300]}\n"
        f"summary: {str(meta.get('summary') or '')[:200]}\n"
        f"keywords: {keywords}\n"
        f"-->\n"
    )
    return header + chunk["text"]


def render_index_markdown(chunks: list[dict[str, Any]], metas: dict[int, dict[str, Any]]) -> str:
    lines = ["| 编号 | 标题 | 摘要 | 关键词 |", "| --- | --- | --- | --- |"]
    for chunk in chunks:
        meta = metas.get(int(chunk["no"]), {})
        keywords = "、".join(str(item) for item in (meta.get("keywords") or [])[:5])
        lines.append(
            f"| {chunk['no']} | {chunk.get('heading') or ''} | "
            f"{str(meta.get('summary') or '')[:120]} | {keywords} |"
        )
    return "\n".join(lines)


# ------------------------------------------------------------------ 历史标书目录参照（23 号 O7）

# 历史模板类素材的识别口径：本地上传传分类 id（HistoryDoc），客户端上传传分类名
# （素材-历史模板）——两种形态都可能是历史标书，按包含匹配
HISTORY_TEMPLATE_CATEGORY_MARKERS = ("历史模板", "HistoryDoc")
# 索引文件顶部的目录结构小节标题（generate_spec 侧按此识别并提取参照）
TOC_REFERENCE_HEADING = "## 历史标书目录结构（仅作层级参照）"
_TOC_MAX_HEADINGS = 200
_TOC_MAX_CHARS = 6_000
# spec prompt 注入的历史目录总量上限（多份素材合并后仍要给正题留上下文）
TOC_REFERENCE_MAX_CHARS = 8_000
TOC_REFERENCE_MAX_DOCS = 5


def is_history_template_category(category: str | None) -> bool:
    """素材分类是否属「历史模板」（S7 目录参照的触发条件）。"""
    text = str(category or "").strip()
    return bool(text) and any(marker in text for marker in HISTORY_TEMPLATE_CATEGORY_MARKERS)


def extract_toc_tree(markdown: str, *, max_headings: int = _TOC_MAX_HEADINGS) -> str:
    """从素材解析产物提取标题树（纯代码、零 LLM）：# 层级缩进列表，供大纲生成参照。

    只取 1-4 级标题（投标文件目录深度），剥编号前缀保持与 Spec 标题可比对；
    空标题/超限截断以「…（共 N 级标题，已截断）」收口。
    """
    lines: list[str] = []
    total = 0
    for raw_line in (markdown or "").splitlines():
        match = _HEADING_RE.match(raw_line.strip())
        if not match:
            continue
        level = len(match.group(1))
        if level > 4:
            continue
        total += 1
        if len(lines) >= max_headings:
            continue
        lines.append("%s- %s" % ("  " * (level - 1), match.group(2).strip()[:120]))
    if not lines:
        return ""
    body = "\n".join(lines)[:_TOC_MAX_CHARS]
    if total > max_headings:
        body += "\n…（共 %d 个标题，超出部分已截断）" % total
    return body


def build_toc_reference_block(entries: list[tuple[str, str, str]]) -> str:
    """汇总素材索引里的「历史标书目录结构」小节 → spec prompt 注入块（O7）。

    entries = load_material_index_texts 的产物 (document_id, filename, index_md)；
    只认 TOC_REFERENCE_HEADING 起、到下一个二级标题止的小节；无历史模板素材返回空串
    （SPEC_USER_TEMPLATE 的 __TOC_REFERENCE__ 占位替换为空，模板行为与存量一致）。
    """
    blocks: list[str] = []
    for doc_id, name, index_md in entries:
        if len(blocks) >= TOC_REFERENCE_MAX_DOCS:
            break
        text = index_md or ""
        start = text.find(TOC_REFERENCE_HEADING)
        if start < 0:
            continue
        rest = text[start + len(TOC_REFERENCE_HEADING):]
        end = rest.find("\n## ")
        section = (rest if end < 0 else rest[:end]).strip()
        if section:
            blocks.append("### %s\n%s" % (name or doc_id, section))
    if not blocks:
        return ""
    joined = "\n\n".join(blocks)[:TOC_REFERENCE_MAX_CHARS]
    return (
        "\n## 历史标书目录参照（仅作层级与覆盖面参照，理解同类标书通常包含哪些板块；"
        "严禁照抄其中任何章节名与内容，大纲必须基于本次招标要求与素材规划）\n" + joined + "\n"
    )


def normalize_questionnaire(payload: Any) -> dict[str, Any]:
    """Bound and id-stamp the questionnaire JSON produced by the LLM."""
    raw_questions = []
    if isinstance(payload, dict):
        raw_questions = payload.get("questions") or []
    elif isinstance(payload, list):
        raw_questions = payload
    questions: list[dict[str, Any]] = []
    for index, raw in enumerate(raw_questions[:QUESTIONNAIRE_MAX_QUESTIONS]):
        if not isinstance(raw, dict):
            continue
        question = str(raw.get("question") or "").strip()[:500]
        if not question:
            continue
        questions.append(
            {
                "id": str(raw.get("id") or f"q{len(questions) + 1}")[:100],
                "topic": str(raw.get("topic") or "其他").strip()[:50],
                "question": question,
                "why": str(raw.get("why") or "").strip()[:500],
                "suggested_answer": str(raw.get("suggested_answer") or "").strip()[:2_000],
                "source": str(raw.get("source") or "").strip()[:200],
                "inferred": bool(raw.get("inferred")),
                # 作答区（用户提交后回填）
                "action": None,
                "answer": None,
                "effective_answer": None,
            }
        )
    # 2026-10-23 商务屏蔽第二道防线：模型漏看指令问出商务问题（资质/业绩/报价/商务条款等）直接丢弃
    questions = [item for item in questions if not is_business_question(item)]
    return {"questions": questions}


def merge_questionnaire_answers(
    questionnaire: dict[str, Any] | None, answers: list[dict[str, Any]]
) -> dict[str, Any]:
    """Merge user answers into a stored questionnaire → 编写需求 JSON (pure).

    effective_answer：answered 取用户输入；adopted 取建议答案；skipped 置空
    （skipped 的问题在下游 prompt 中整条省略，不进入编写需求）；
    supplemented 表示用户已为该问题补充新素材（答案待下一轮检查，effective 同样置空，
    但 build_requirements_text 会渲染显式标记供下一轮 prompt 识别）。
    """
    questions = list((questionnaire or {}).get("questions") or [])
    by_id = {str(item.get("id")): item for item in questions if isinstance(item, dict)}
    for answer in answers or []:
        question = by_id.get(str(answer.get("question_id")))
        if question is None:
            continue
        action = answer.get("action")
        if action not in ("answered", "adopted", "skipped", "supplemented"):
            action = "skipped"
        user_answer = str(answer.get("answer") or "").strip()[:4_000] or None
        question["action"] = action
        question["answer"] = user_answer
        if action == "answered":
            question["effective_answer"] = user_answer
        elif action == "adopted":
            question["effective_answer"] = question.get("suggested_answer")
        else:
            question["effective_answer"] = None
    return {"questions": questions}


def build_requirements_text(requirements: dict[str, Any] | None) -> str:
    """Render 编写需求 as readable text for spec/section prompts."""
    lines: list[str] = []
    # 生成要求（决策 38）置顶：下游 prompt（问卷追问轮/追问侧栏/章节撰写）都要知道范围与篇幅
    options = generation_options_of(requirements)
    if options:
        word_count = options.get("word_count")
        lines.append(
            "- [生成要求] 生成内容："
            f"{generation_parts_label(options.get('parts') or [])}；"
            f"目标总字数：{f'{word_count:,} 字' if word_count else '未设置'}；"
            f"配图：{'是' if options.get('charts', True) else '否'}"
        )
    # 口径卡（23 号 O4）：统一称谓/公司名/项目名/禁词——注入问卷追问轮/Spec/章节全部下游 prompt
    style_line = build_style_card_text((requirements or {}).get("style_card"))
    if style_line:
        lines.append(style_line)
    # 应答口径（23 号 O3）：已确认的三态口径按措辞模板注入；未确认（AI 建议草稿）不注入
    # existing 句主语取口径卡统一称谓（2026-11-28：不再写死「本系统已实现」）
    style_card = normalize_style_card((requirements or {}).get("style_card")) or {}
    lines.extend(
        build_capability_lines(
            (requirements or {}).get("capability_map"),
            self_reference=str(style_card.get("self_reference") or ""),
        )
    )
    for question in (requirements or {}).get("questions") or []:
        if not isinstance(question, dict):
            continue
        # 2026-10-23 商务屏蔽：存量 requirements 里已答的商务问答不再进入下游 prompt
        if is_business_question(question):
            continue
        label = str(question.get("question") or "")[:200]
        if question.get("action") == "supplemented":
            # 已补充素材的问题：答案还没有（待下一轮检查），但要让下游 prompt 知道用户补了素材
            lines.append(f"- [已补充素材] {label}：用户已为该问题补充新素材，答案待下一轮检查确认")
            continue
        effective = str(question.get("effective_answer") or "").strip()
        if not effective:
            continue  # skipped / 未回答的不进入下游
        topic = str(question.get("topic") or "其他")
        flag = "（AI 推断，请确认）" if question.get("inferred") and question.get("action") == "adopted" else ""
        lines.append(f"- [{topic}] {label}：{effective[:500]}{flag}")
    # 补充说明（决策 32：追问侧栏采纳对 + AI 主动反问的补答），与问卷答案同权重进上下文
    for item in (requirements or {}).get("supplementals") or []:
        if not isinstance(item, dict):
            continue
        supplemental_q = str(item.get("question") or "").strip()
        supplemental_a = str(item.get("answer") or "").strip()
        if supplemental_q and supplemental_a:
            lines.append(f"- [补充说明] {supplemental_q[:200]}：{supplemental_a[:500]}")
    if not lines:
        return "无"
    return "\n".join(lines)[:SPEC_CONTEXT_MAX_CHARS]


# ------------------------------------------------------------------ 应答口径（23 号 O3）+ 口径卡（O4）

# 三态口径：existing=现有已实现（须有素材依据）/ build=本项目建设内容 / confirm=待用户确认
CAPABILITY_STANCES = ("existing", "build", "confirm")
# 口径建议置信度（2026-11-19 口径确认项）：high=素材可明确对应 / medium=需推断 / low=基本靠猜
CAPABILITY_CONFIDENCES = ("high", "medium", "low")
CAPABILITY_MAX_ITEMS = 30
# 口径卡统一称谓候选（与 bid_doc_checks._SELF_REFERENCE_VARIANTS 对齐）
SELF_REFERENCE_CHOICES = ("我司", "我公司", "我方", "本公司")
_STYLE_CARD_FORBIDDEN_MAX = 12


def normalize_style_card(raw: Any) -> dict[str, Any] | None:
    """口径卡归一（O4）：{company_name, project_short_name, self_reference, forbidden_words, notes}。

    非 dict/全空返回 None（存量无口径卡语义）；self_reference 不在候选池时回退「我司」；
    forbidden_words 去重限长（脱敏词表只放短词，防把整句塞进机检 count）。
    notes 与统一称谓对齐（2026-11-28 生产复盘：self_reference=「我公司」而 notes 写
    「统一以『我方』指代」——同一张卡两种说法，下游 prompt 自相矛盾）：notes 里「以『X』指代」
    句式的 X 若是候选池里的另一种称谓，以 self_reference 为准改写。
    """
    if not isinstance(raw, dict):
        return None
    self_reference = str(raw.get("self_reference") or "").strip()
    if self_reference not in SELF_REFERENCE_CHOICES:
        self_reference = "我司"
    words: list[str] = []
    for item in raw.get("forbidden_words") or []:
        word = str(item or "").strip()[:50]
        if word and word not in words and len(words) < _STYLE_CARD_FORBIDDEN_MAX:
            words.append(word)
    card = {
        "company_name": str(raw.get("company_name") or "").strip()[:200],
        "project_short_name": str(raw.get("project_short_name") or "").strip()[:200],
        "self_reference": self_reference,
        "forbidden_words": words,
        "notes": align_notes_with_self_reference(str(raw.get("notes") or "").strip()[:500], self_reference),
    }
    if not any((card["company_name"], card["project_short_name"], card["notes"], words)):
        # 只有默认称谓也算有效口径卡（统一称谓是 O4 机检的驱动项）
        return card if raw.get("self_reference") else None
    return card


# notes 里「以『X』指代/自称/称呼」句式：X 被「」『』"" 或裸文字包着，后跟「指代/自称/称呼/简称」
_NOTES_REFERENCE_RE = re.compile(
    r"(以|用|使用)\s*[『「“\"']?\s*(我司|我公司|我方|本公司)\s*[』」”\"']?\s*(?:来)?\s*(指代|自称|称呼|简称)"
)


def align_notes_with_self_reference(notes: str, self_reference: str) -> str:
    """把 notes 里的「以『另一种称谓』指代」改写成所选称谓；其余文字不动。

    只在 notes 明确点名的称谓 ≠ self_reference 时改写（用户手写的其它内容一律不碰）。
    """
    if not notes or self_reference not in SELF_REFERENCE_CHOICES:
        return notes

    def _replace(match: re.Match) -> str:
        return match.group(0).replace(match.group(2), self_reference)

    aligned, count = _NOTES_REFERENCE_RE.subn(_replace, notes)
    return aligned if count else notes


def build_style_card_text(style_card: Any) -> str:
    """口径卡 → 注入 prompt 的单行文本（O4：问卷追问轮/Spec/章节 prompt 共用）。"""
    card = normalize_style_card(style_card)
    if card is None:
        return ""
    parts = [f"我方称谓全稿统一用「{card['self_reference']}」，不得混用其他自称"]
    if card["company_name"]:
        parts.append(f"公司名统一为「{card['company_name']}」")
    if card["project_short_name"]:
        parts.append(f"项目名统一用「{card['project_short_name']}」")
    if card["forbidden_words"]:
        parts.append("禁用词（出现即扣分，一律改写）：" + "、".join(card["forbidden_words"]))
    if card["notes"]:
        parts.append(card["notes"])
    return "- [口径卡] " + "；".join(parts)


def build_capability_lines(capability_map: Any, self_reference: str = "") -> list[str]:
    """已确认口径 → 章节措辞规则行（O3 措辞模板注入；未确认条目不注入）。

    existing→「{称谓}已具备/已有成果」+引用素材依据；build→「本项目建设内容」+实施交付安排；
    confirm→不得写具体能力参数，用（请补充）占位（不虚构）。

    self_reference＝口径卡的统一称谓（我公司/我方/我司/本公司），作 existing 句的主语；
    2026-11-28 生产复盘（32 号 §5.2）：模板曾写死「本系统已实现」——母本是软件标，套到
    施工图设计标上产出 21 章 30 处病句，其中两处把指令原文写进标书。现在不得用「本系统」
    指代投标人；无口径卡/非法值时回退中性的「我方」（不替用户挑公司称谓）。
    """
    if not isinstance(capability_map, list):
        return []
    subject = resolve_self_reference(self_reference)
    lines: list[str] = []
    for raw in capability_map[:CAPABILITY_MAX_ITEMS]:
        if not isinstance(raw, dict) or raw.get("confirmed") is not True:
            continue
        stance = str(raw.get("stance") or "")
        if stance not in CAPABILITY_STANCES:
            continue
        title = str(raw.get("title") or "").strip()
        if not title:
            continue
        requirement = str(raw.get("requirement") or "").strip()
        label = "%s（%s）" % (title[:120], requirement[:120]) if requirement else title[:120]
        if stance == "existing":
            evidence = str(raw.get("evidence") or "").strip()
            basis = f"，依据素材「{evidence[:100]}」中的能力事实" if evidence else "，须引用素材池中的真实能力事实"
            lines.append(
                f"- [口径-现有已实现] {label}：表述为「{subject}已具备该项能力/已有相应成果」{basis}；"
                f"不得用「本系统」指代投标人"
            )
        elif stance == "build":
            lines.append(f"- [口径-本项目建设] {label}：表述为「本项目建设内容」，并给出实施与交付阶段安排")
        else:
            lines.append(f"- [口径-待确认] {label}：未确认前不得写具体能力参数与指标，用（请补充）占位，严禁虚构")
    return lines[:12]


# 无口径卡时 existing 句主语的中性回退（SELF_REFERENCE_CHOICES 里不带「公司」字样的那个）
_DEFAULT_SELF_REFERENCE = "我方"


def resolve_self_reference(raw: Any) -> str:
    """口径卡统一称谓归一：候选池内原样返回，否则回退中性「我方」。"""
    value = str(raw or "").strip()
    return value if value in SELF_REFERENCE_CHOICES else _DEFAULT_SELF_REFERENCE


def normalize_capability_map(raw: Any) -> list[dict[str, Any]]:
    """能力口径映射归一（O3 + 2026-11-19 口径确认项）。

    [{title, requirement, stance, evidence, confidence, confirm_question, confirm_owner,
      evidence_needed, risk_note, note, confirmed}]。
    stance 非法回退 confirm（宁待确认不虚构）；confidence 非法按 stance 推断回退
    （confirm→low，其余→medium——待确认项按低置信对待，前端进「需拍板」区）；
    商务/报价类条目直接丢弃（产品口径仅技术标，复用评分项商务判定词表）；
    confirmed 保持入参值（生成建议=False，保存确认=True）。
    """
    if not isinstance(raw, list):
        return []
    items: list[dict[str, Any]] = []
    for entry in raw[:CAPABILITY_MAX_ITEMS]:
        if not isinstance(entry, dict):
            continue
        title = str(entry.get("title") or "").strip()
        if not title:
            continue
        requirement = str(entry.get("requirement") or "").strip()
        if is_business_scoring_item(title, requirement):
            continue
        stance = str(entry.get("stance") or "").strip()
        if stance not in CAPABILITY_STANCES:
            stance = "confirm"
        confidence = str(entry.get("confidence") or "").strip()
        if confidence not in CAPABILITY_CONFIDENCES:
            confidence = "low" if stance == "confirm" else "medium"
        items.append(
            {
                "title": title[:200],
                "requirement": requirement[:500],
                "stance": stance,
                "evidence": str(entry.get("evidence") or "").strip()[:200],
                "confidence": confidence,
                "confirm_question": str(entry.get("confirm_question") or "").strip()[:200],
                "confirm_owner": str(entry.get("confirm_owner") or "").strip()[:50],
                "evidence_needed": str(entry.get("evidence_needed") or "").strip()[:200],
                "risk_note": str(entry.get("risk_note") or "").strip()[:300],
                "note": str(entry.get("note") or "").strip()[:500],
                "confirmed": bool(entry.get("confirmed")),
            }
        )
    return items


CAPABILITY_SYSTEM_PROMPT = (
    "你是资深投标文件专家。基于招标要求与公司素材索引，逐项给出「应答口径」建议——"
    "对每条技术类招标要求判断我方应答姿态：existing（我方现有系统已实现，须给出素材依据）、"
    "build（作为本项目建设内容交付）或 confirm（素材不足、需投标人确认后再定）。"
    "同时顺带产出「口径卡」：我方统一称谓/公司名/项目名/禁用词。"
    "只输出一个合法 JSON 对象，不要输出任何其他文字或代码块标记。"
)

CAPABILITY_USER_TEMPLATE = """## 招标要求（逐项）
__REQUIREMENT_LIST__

## 技术类评分项（如有）
__SCORING_ITEMS__

## 公司素材索引（每行一段：编号｜标题｜摘要｜关键词）
__MATERIAL_INDEX__

请输出 JSON：

{"capability_map": [
  {"title": "招标要求短语", "requirement": "该要求的具体内容，一句话",
   "stance": "existing|build|confirm",
   "evidence": "素材依据（如 '素材名#3'，existing 必填且必须是素材索引里真实存在的条目；其余留空）",
   "confidence": "high|medium|low（对建议口径的置信度：素材可明确对应=high，需推断=medium，基本靠猜=low）",
   "confirm_question": "需人工确认时的具体问题（一句话，用户可直接复制转发研发/售前；把握充足无疑问留空）",
   "confirm_owner": "建议找谁确认：研发|产品|售前|商务|法务（不确定留空）",
   "evidence_needed": "补什么证据可升级为「现有已实现」（检测报告/项目案例/功能截图等；不适用留空）",
   "risk_note": "口径错判或拖延确认的实质后果（★条款废标风险/高分项失分/履约成本）；无实质风险留空，别每条都写",
   "note": "口径说明（一句话，如按 existing 写时的能力事实概要）"}
],
 "style_card": {
  "self_reference": "我司|我公司|我方|本公司（全稿统一称谓，从素材/需求里出现的自称里选最常用的）",
  "company_name": "公司名（素材/招标文件可查则填，查不到留空）",
  "project_short_name": "项目简称（招标文件可查则填，查不到留空）",
  "forbidden_words": ["禁用词（如招标文件明令或评标忌讳的表述，最多几个；没有给空数组）"],
  "notes": "其他统一口径说明，没有留空"}}

规则：
1. capability_map 只覆盖技术类要求（技术方案/实施/人员/培训/售后/检测/标准规范等）——资质、业绩、财务、报价、商务条款类一律不出（商务标不在生成范围）；
2. stance 判定必须诚实：素材索引里有能对应上的能力事实才给 existing 并如实填 evidence，否则给 build 或 confirm——严禁把没有素材依据的能力标成 existing；
3. 素材覆盖不了的给 confirm，confirm_question 写清要去确认什么（缺什么信息/卡在哪个事实），note 写口径说明；
4. confidence 与 stance 分开评：stance 是建议，confidence 是你对这条建议的把握——把握不足必须如实标 low 并给 confirm_question，交给投标人拍板；
5. risk_note 只写有实质后果的（★/废标条款/高分值评分项/明显履约成本），其余留空；
6. 最多 __MAX_ITEMS__ 项，按招标要求重要度排序；严禁虚构素材里不存在的内容。"""


async def generate_capability_map(
    llm: WizardLLM,
    *,
    analysis: dict[str, Any],
    material_index_text: str,
) -> dict[str, Any]:
    """能力口径建议 + 口径卡（O3/O4 同一次 LLM 调用顺带产出，零额外成本）。"""
    requirements = [
        str(item or "").strip() for item in (analysis or {}).get("tender_requirements") or [] if str(item or "").strip()
    ]
    scoring_items = [
        item for item in scoring_items_of(analysis) if not item.get("is_business")
    ]
    scoring_text = (
        "\n".join(f"- {item['title']}（{item['weight']}）：{item['criteria']}" for item in scoring_items)
        or "（无）"
    )
    user_prompt = (
        CAPABILITY_USER_TEMPLATE.replace(
            "__REQUIREMENT_LIST__",
            "\n".join(f"- {text[:300]}" for text in requirements[:30]) or "（无）",
        )
        .replace("__SCORING_ITEMS__", scoring_text)
        .replace("__MATERIAL_INDEX__", material_index_text or "（无素材）")
        .replace("__MAX_ITEMS__", str(CAPABILITY_MAX_ITEMS))
    )
    payload = await llm.generate_json(CAPABILITY_SYSTEM_PROMPT, user_prompt)
    if not isinstance(payload, dict):
        raise RuntimeError("口径建议生成结果不是 JSON 对象，请重试")
    result = normalize_capability_map(payload.get("capability_map"))
    if not result:
        raise RuntimeError("口径建议生成结果为空，请重试")
    return {"capability_map": result, "style_card": normalize_style_card(payload.get("style_card"))}


def capability_stance_issues(
    spec: list[dict[str, Any]],
    done: list[dict[str, Any]],
    capability_map: Any,
) -> list[dict[str, str]]:
    """口径红线联动（O3 机检扩展 + 2026-11-19 口径确认项）。

    只查已确认（confirmed）条目——AI 建议草稿尚未拍板，不进机检：
    ①existing 无素材依据 → warning（原有）；
    ②confirm 态且带 risk_note → warning「开标前必须拍板」（口径确认项联动：
      正文按"本项目建设内容（确认阶段固化）"兜底能交稿，但风险项拖到开标即失分/废标）。
    命中章节（标题匹配口径条目标题，口径含祖先链）逐章报，无命中章节时报全稿级一条。
    """
    if not isinstance(capability_map, list):
        return []
    issues: list[dict[str, str]] = []
    for entry in capability_map:
        if not isinstance(entry, dict) or entry.get("confirmed") is not True:
            continue
        stance = entry.get("stance")
        if stance == "existing" and str(entry.get("evidence") or "").strip():
            continue
        if stance == "confirm" and not str(entry.get("risk_note") or "").strip():
            continue
        if stance not in ("existing", "confirm"):
            continue
        title = str(entry.get("title") or "").strip()
        key = _norm_match_key(title)
        if not key:
            continue
        matched: list[str] = []
        for item in done:
            chain_text = "".join(
                _norm_match_key(f"{node.get('title') or ''}{node.get('summary') or ''}")
                for node in _ancestors_of(spec, str(item.get("node_id") or ""))
            )
            if key in chain_text:
                matched.append(str(item.get("node_id") or ""))
        if stance == "existing":
            detail = (
                "「%s」口径为「现有已实现」但未给出素材依据——existing 口径必须有素材支撑，"
                "请补充素材证据或把口径改判为「本项目建设」/「待确认」" % title[:60]
            )
            issue_type = "capability_no_evidence"
        else:
            risk = str(entry.get("risk_note") or "").strip()[:80]
            detail = (
                "「%s」口径仍为「待确认」且标注有风险（%s）——开标前必须拍板："
                "改为「现有已实现」需补素材依据，或明确为「本项目建设」并落实交付安排" % (title[:60], risk)
            )
            issue_type = "capability_confirm_risk"
        for node_id in matched[:5]:
            issues.append({"severity": "warning", "node_id": node_id, "type": issue_type, "detail": detail})
        if not matched:
            issues.append({"severity": "warning", "node_id": "", "type": issue_type, "detail": detail})
        if len(issues) >= 10:
            break
    return issues


# ------------------------------------------------------------------ 评分台账（23 号 O2：S1 提取/S9 覆盖核查）


def is_business_scoring_item(title: str, criteria: str = "") -> bool:
    """评分项是否属商务/报价范畴（23 号批次五 E3）——词表口径复用问卷侧
    is_business_question（硬词命中即商务；资质/业绩等宽泛词需无技术语境）。
    商务项由投标人线下准备，技术章不认领商务分（E2E 实测"报价 60 分"
    被产品商务标模块设计章误认领为已覆盖）。"""
    text = "%s %s" % (title or "", criteria or "")
    if any(keyword in text for keyword in _BUSINESS_QUESTION_HARD_KEYWORDS):
        return True
    return any(keyword in text for keyword in _BUSINESS_QUESTION_BROAD_KEYWORDS) and not _TECHNICAL_CONTEXT_RE.search(
        text
    )


# 「得分依据是否为投标人既有事实」（2026-11-28 生产复盘 32 号 §5.1/§5.3，33 号 §5.1/§5.2）。
# 这类评分项靠的是投标人已经拥有、无法靠写技术标正文产生的东西——持证人数、车辆行驶证、
# 过往经验/业绩、资质证书、获奖、研发团队规模、认证、软件 license、设备产权。
# 技术标正文只能写「（请补充）」指向商务附件，所以：
#   ① confirm 硬门禁不阻断（d90043a0 的 7 项阻断全是企业资质/历史类，用户点 39 次全 422 后流失）；
#   ② 覆盖矩阵不算「已覆盖」（87 个已覆盖里 12 项实为自有事实类，矩阵给了虚假安心）。
# 与 is_business_scoring_item 的区别：商务项是「商务分」；这里是「技术分但只能靠附件得」。
# 判据取自复盘 s29_overclaim.py 的强信号（已在生产 12 项上验证）+ d90043a0 的 7 项原文。
# 宁漏勿误：只收「一眼就是既有事实」的给分句式；拿不准按普通技术项处理。
_BIDDER_FACT_STRONG_RE = re.compile(
    r"(?:承担过|承揽过|完成过|近\s*\d+\s*年(?:内|以来)?|自\s*\d{4}\s*年以来|累计(?:金额|合同额)|合同额|"
    r"每(?:有|提供|多提供|增加)\s*\d*\s*(?:名|人|辆|套|台|个)|每有\s*1\s*人持证|"
    r"需提供|须提供|(?:提供|出示|提交)[^，。；]{0,16}(?:行驶证|产权证|发票|执照|license|许可|证明材料|证明)|"
    r"行驶证|产权|自有(?:设备|车辆|仪器|工具|软件)|软件\s*license|license|许可(?:证)?|"
    r"(?:具有|具备|拥有|取得)[^，。；]{0,12}(?:资质|认证|证书|执照|许可)|"
    r"(?:证书|证照|认证)[^，。；]{0,8}得\s*\d+(?:\.\d+)?\s*分)"
)
# 标题本身即既有事实（无需再看评审标准是否要求出示证明）：这些对象只能靠投标人已有的材料得分
_BIDDER_FACT_TITLE_ONLY_RE = re.compile(
    r"(?:获奖|奖项|荣誉|凭证|研发团队(?:规模)?|科研经费|创新(?:成果|激励机制)|绩效评价|履约评价|"
    r"优质工程|公正性|企业信用|信用(?:评价|等级|记录)|纳税|绿色认证|不良行为|通报|"
    r"服务团队作业人员|专用车辆|仪表工具)"
)
# 既有事实类信号词（弱）：标题点名 + 评审标准要求出示证明材料，两个条件同时成立才算
# （「项目经验」「业绩」这类词单独出现可能是技术内容，防误伤）
_BIDDER_FACT_WEAK_TITLE_RE = re.compile(r"(?:业绩|经验|资质|证书|认证)")
_BIDDER_FACT_EVIDENCE_RE = re.compile(r"(?:提供|出示|附|提交)[^，。；]{0,10}(?:证明|证书|证件|扫描件|复印件|照片|发票|材料)")


def is_bidder_fact_scoring_item(title: str, criteria: str = "") -> bool:
    """评分项的得分依据是否为投标人既有事实（见上方注释；True 的项不阻断确认、不算已覆盖）。"""
    title = str(title or "")
    criteria = str(criteria or "")
    if not title.strip() and not criteria.strip():
        return False
    if _BIDDER_FACT_STRONG_RE.search(criteria) or _BIDDER_FACT_STRONG_RE.search(title):
        return True
    if _BIDDER_FACT_TITLE_ONLY_RE.search(title):
        return True
    # 弱信号词 + 评审标准明确要求出示证明材料（两个条件同时成立）
    if _BIDDER_FACT_WEAK_TITLE_RE.search(title) and _BIDDER_FACT_EVIDENCE_RE.search(criteria):
        return True
    return False


def scoring_items_of(analysis: dict[str, Any] | None) -> list[dict[str, str]]:
    """从招标要素里取结构化评分台账；旧向导/无评分办法时为空列表（全链路判空跳过，决策 42 口径）。"""
    if not isinstance(analysis, dict):
        return []
    items = analysis.get("scoring_items")
    if not isinstance(items, list):
        return []
    result: list[dict[str, Any]] = []
    for item in items[:30]:
        if not isinstance(item, dict):
            continue
        title = str(item.get("title") or "").strip()
        if not title:
            continue
        criteria = str(item.get("criteria") or "").strip()
        result.append(
            {
                "title": title,
                "weight": str(item.get("weight") or "").strip(),
                "criteria": criteria,
                # 商务/报价类评分项（E3）：不注入章节 prompt、覆盖矩阵不认领
                "is_business": is_business_scoring_item(title, criteria),
                # 得分依据是投标人既有事实（持证人数/行驶证/过往经验/资质/获奖…）：
                # 技术标正文只能写「（请补充）」——不阻断确认、覆盖矩阵不算已覆盖（2026-11-28）
                "needs_bidder_facts": is_bidder_fact_scoring_item(title, criteria),
            }
        )
    return result


def _ancestors_of(spec: list[dict[str, Any]], node_id: str) -> list[dict[str, Any]]:
    """按 node_id 前缀取自身+全部祖先节点（"5.3.1" → ["5", "5.3", "5.3.1"]）。"""
    result: list[dict[str, Any]] = []
    for node in spec:
        other = str(node.get("node_id") or "")
        if other and (node_id == other or node_id.startswith(other + ".")):
            result.append(node)
    return result


def _norm_match_key(text: str) -> str:
    return re.sub(r"[\s，。、:：;；()（）\-—]+", "", text or "")


def score_items_for_node(
    spec: list[dict[str, Any]], node: dict[str, Any], scoring_items: list[dict[str, str]]
) -> list[dict[str, str]]:
    """该节点命中的评分项：评分项标题出现在本节点或任一祖先的标题/摘要里（spec 生成规则 7 的回查）。"""
    if not scoring_items:
        return []
    chain_text = "".join(
        _norm_match_key(f"{n.get('title') or ''}{n.get('summary') or ''}")
        for n in _ancestors_of(spec, str(node.get("node_id") or ""))
    )
    hits: list[dict[str, str]] = []
    for item in scoring_items:
        if item.get("is_business"):
            continue  # 商务得分点不注入技术章 prompt（E3）：商务标内容由投标人线下准备
        key = _norm_match_key(item["title"])
        if key and key in chain_text:
            hits.append(item)
    return hits


def render_score_items_text(items: list[dict[str, str]]) -> str:
    if not items:
        return "（无直接对应的评分项——按大纲摘要与编写需求撰写即可，不要虚构评分要求）"
    lines = []
    for item in items:
        weight = f"（{item['weight']}）" if item["weight"] else ""
        criteria = f"：{item['criteria']}" if item["criteria"] else ""
        lines.append(f"- {item['title']}{weight}{criteria}")
    return (
        "本章必须实质回应下列评分项的评审标准（评标专家会按这些条目打分）：\n"
        + "\n".join(lines)
    )


def rejection_items_text(analysis: dict[str, Any] | None) -> str:
    """★废标/否决条款清单 → 注入审读/修订 prompt（★响应表条款编号列的映射来源，
    第 2 轮质量轮：条款编号裸（请补充）导致评委无法逐条对照）。旧向导无该字段时为空。
    """
    items = analysis.get("rejection_items") if isinstance(analysis, dict) else None
    if not isinstance(items, list):
        return ""
    lines: list[str] = []
    for raw in items[:30]:
        if not isinstance(raw, dict):
            continue
        title = str(raw.get("title") or "").strip()
        requirement = str(raw.get("requirement") or "").strip()
        if not title and not requirement:
            continue
        lines.append(f"- {title[:120]}：{requirement[:160]}" if requirement else f"- {title[:120]}")
    return "\n".join(lines)[:2_000]


def tender_requirements_text(analysis: dict[str, Any] | None) -> str:
    """招标要求区 → 注入审读/修订 prompt（第 3 轮质量轮：审读意见凭臆断「招标文件只明确
    2026-12-10 一个锚点」把招标明文工期 150 天降格为我方建议工期——Reader/Revise 必须能
    对照招标原文核验数值类意见，审读事实断言须可核验）。旧向导无该字段时为空。

    2026-12-21 起内容与标注都改了（复盘 50 号 §六）：此前这段叫「招标要求原文」却只是解读要点的前
    20 条、合计 3,000 字——最高限价表里的成品尺寸、评分表的分值构成、第 21 条之后的续签条款都不在
    里面，ec41cf6e 据此把招标明文判成「未给出/无依据」并自动删了。现在给项目概况 + 评分标准 +
    全部需求要点，并写明是系统归纳、不是原文（原文片段另由 TenderEvidence 按章节检索）。
    """
    return tender_context_text(analysis)


def score_coverage_matrix(
    spec: list[dict[str, Any]],
    generated_node_ids: list[str],
    scoring_items: list[dict[str, str]],
) -> list[dict[str, Any]]:
    """得分点覆盖矩阵（S9 判定点核查）：每个评分项被哪些已生成章节响应（自身或祖先命中）。

    两类不认领（covered_by 恒空）：商务项（E3，标"商务人工准备"）；得分依据为投标人既有事实的项
    （2026-11-28：持证人数/行驶证/过往经验等，技术章正文只写得出「（请补充）」，标
    "需商务附件支撑"——生产 87 个已覆盖里 12 项是这种，矩阵给了虚假安心）。
    needs_bidder_facts 未随 item 传入时（存量调用方）在此现算，行为一致。
    """
    matrix: list[dict[str, Any]] = []
    generated = [str(node_id) for node_id in generated_node_ids or []]
    for item in scoring_items:
        is_business = bool(item.get("is_business"))
        needs_facts = (
            bool(item.get("needs_bidder_facts"))
            if "needs_bidder_facts" in item
            else is_bidder_fact_scoring_item(str(item.get("title") or ""), str(item.get("criteria") or ""))
        )
        key = _norm_match_key(item["title"])
        covered_by: list[str] = []
        # 商务项不认领（E3）：covered_by 恒空、前端覆盖卡标"商务人工准备"——
        # 技术章写的是产品/方案实现，不等于响应了本标书的商务得分点
        # 既有事实项同理不认领：技术章即使点了名，也只是写了「（请补充）」指向商务附件
        if key and not is_business and not needs_facts:
            for node_id in generated:
                chain_text = "".join(
                    _norm_match_key(f"{n.get('title') or ''}{n.get('summary') or ''}")
                    for n in _ancestors_of(spec, node_id)
                )
                if key in chain_text:
                    covered_by.append(node_id)
        matrix.append(
            {
                "title": item["title"],
                "weight": item["weight"],
                "criteria": item["criteria"],
                "is_business": is_business,
                "needs_bidder_facts": needs_facts,
                "covered_by": covered_by,
            }
        )
    return matrix


# 评分覆盖硬门禁（2026-10-25 真实成稿复盘：技术类最高分项「技术规范书应答 12分」
# covered_by 为空，系统自己知道却无任何拦截——12 分裸奔）。两层防线：
# ① generate_spec 覆盖重试（见 _SPEC_COVERAGE_RETRY_ADDENDUM）；② spec confirm 接口
# 对未覆盖的技术类评分项 422 阻断（用户在正确阶段补章节，写作前拦截=费用止损）。
# 证书/资质/业绩类评分项即使被误判为技术类也不阻断（正文给不了扫描件，阻断只会卡死流程）。
# 2026-11-28 扩词表（生产复盘：d90043a0 的 7 项阻断全是企业资质/历史类——获奖/评价/研发/创新/
# 凭证不在旧词表里，用户 19 分钟点 39 次确认全部 422 后流失）。这是第二道防线；
# 第一道是 is_bidder_fact_scoring_item 的「得分依据是否既有事实」判据。
# 扩词里「评价/研发/创新/履约」有歧义：「绩效评价/履约评价/研发团队规模/创新成果」是既有事实，
# 但「环境影响评价/安全评价/研发项目管理方案/技术创新方案/履约保障措施」是技术标正文要写的内容——
# 这些复合词出现在评分项里说明它是技术项，不能被豁免（否则重演 10-25 的 12 分裸奔）。
# 所以：歧义词只在「既有事实复合词」形态下豁免（_CERTIFICATE_LIKE_CONTEXT_RE）；
# 名称里带技术内容复合词的（_CERTIFICATE_LIKE_TECH_RE）一律不豁免、按技术项阻断。
_CERTIFICATE_LIKE_SCORING_RE = re.compile(
    r"证书|资质|业绩|扫描件|发票|合同|审计|财务|营业执照|获奖|奖项|凭证|纳税|信用|荣誉"
)
_CERTIFICATE_LIKE_CONTEXT_RE = re.compile(
    r"(?:绩效|履约|信用|供应商|客户|业主|承包商|年度|考核)(?:评价|评估)|评价(?:等级|结果|记录|证明)|"
    r"研发(?:团队|人员|投入|经费|规模|能力)|科研(?:经费|项目|投入)|"
    r"创新(?:成果|奖|激励|机制|能力)|成果(?:转化|奖励)|"
    r"履约(?:评价|评价证明|记录|情况|历史)"
)
_CERTIFICATE_LIKE_TECH_RE = re.compile(
    r"环境影响(?:评价|评估)|安全评价|研发(?:项目|流程|管理|方案|计划)|技术创新|创新(?:方案|措施|设计|规划)|"
    r"履约(?:保障|承诺|措施|方案|能力|计划)"
)


def _is_certificate_like_scoring_item(title: str, criteria: str) -> bool:
    """门禁豁免判据（第二道防线）：无歧义词直接豁免；歧义词仅以既有事实复合词形态豁免。"""
    text = "%s %s" % (title or "", criteria or "")
    if _CERTIFICATE_LIKE_TECH_RE.search(text):
        return False  # 名称是技术内容（环境影响评价方案/履约保障措施…），按技术项阻断
    return bool(_CERTIFICATE_LIKE_SCORING_RE.search(text) or _CERTIFICATE_LIKE_CONTEXT_RE.search(text))


def uncovered_scoring_items(
    spec: list[dict[str, Any]], scoring_items: list[dict[str, str]]
) -> list[dict[str, str]]:
    """技术类（非商务）评分项中没有任何章节响应的清单（覆盖判定与覆盖矩阵同口径）。"""
    uncovered: list[dict[str, str]] = []
    for item in scoring_items or []:
        if item.get("is_business"):
            continue
        key = _norm_match_key(item["title"])
        if not key:
            continue
        covered = any(
            key
            in "".join(
                _norm_match_key(f"{n.get('title') or ''}{n.get('summary') or ''}")
                for n in _ancestors_of(spec, str(node.get("node_id") or ""))
            )
            for node in spec
            if str(node.get("node_id") or "")
        )
        if not covered:
            uncovered.append(item)
    return uncovered


def gate_blocking_scoring_items(
    spec: list[dict[str, Any]] | None, analysis: dict[str, Any] | None
) -> list[dict[str, str]]:
    """confirm 硬门禁的阻断清单＝未覆盖、且得分可由技术标正文争取的技术评分项。

    两类不阻断（2026-11-28 生产复盘）：证书/资质类（词表，第二道防线）；得分依据为投标人既有事实类
    （is_bidder_fact_scoring_item，第一道防线——d90043a0 的 7 项阻断全是「获奖/研发团队规模/
    绩效评价」这类，技术标正文写不出来，阻断只会卡死流程）。
    """
    if not isinstance(spec, list) or not spec:
        return []
    uncovered = uncovered_scoring_items(spec, scoring_items_of(analysis))
    return [
        item
        for item in uncovered
        if not item.get("needs_bidder_facts")
        and not _is_certificate_like_scoring_item(
            "%s" % (item.get("title") or ""), "%s" % (item.get("criteria") or "")
        )
    ]


def spec_coverage_gate_message(blocking: list[dict[str, str]], spec_size: int) -> str:
    """confirm 硬门禁的 422 文案：点名漏项 + 讲清怎样才算「响应」+ 大纲满额时给出可行路径。

    2026-11-25 生产工单：原文案只说「手动添加对应章节」，大纲已满额的用户照做即撞保存 422；
    且没说明判定口径是章节标题/摘要里出现评分项名称（字面匹配），用户补了语义等价的章节
    照样被拦。
    """
    names = "、".join(
        "「%s」%s" % (item.get("title") or "?", item.get("weight") or "") for item in blocking[:5]
    )
    more = " 等 %d 项" % len(blocking) if len(blocking) > 5 else ""
    example = str(blocking[0].get("title") or "") if blocking else ""
    if spec_size >= OUTLINE_MAX_NODES:
        way = "大纲已达 %d 个章节上限，添加前请先删除或合并同等数量的章节" % OUTLINE_MAX_NODES
    else:
        way = "可点「AI 修改」（如：为上述评分项各增设专门章节），或手动添加章节后再确认"
    return (
        "大纲还没有任何章节响应技术类评分项 %s%s——请为它们各安排一个章节，并在章节标题或摘要里"
        "原样写出评分项名称（如「响应得分点：%s」）；%s" % (names, more, example, way)
    )


def outline_limit_message(count: int) -> str:
    """手工保存超上限的 422 文案（Pydantic 默认报错会把整份大纲回显成 30KB 数组，
    页面只能显示「请求失败（422）」）。"""
    return (
        "大纲最多 %d 个章节（含子章节），当前 %d 个——请先删除或合并 %d 个章节再保存"
        % (OUTLINE_MAX_NODES, count, count - OUTLINE_MAX_NODES)
    )


def revise_spec_too_large_message() -> str:
    return (
        "当前大纲篇幅过长，AI 修改无法一次处理；请先删除或合并部分章节，或直接手动编辑大纲"
    )


# ------------------------------------------------------------------ 图表加固（23 号批次五 E1/E2）


def fig_stats_of(done: list[dict[str, Any]], fig_mode: str) -> dict[str, Any]:
    """全稿图表统计（E1 观察）：mermaid/bidfig/降级块计数进 summary.fig_stats，
    前端质检区展示；bidfig 模式下 mermaid 占比是批次五验收指标（E2E 实测基线 29%）。"""
    stats: dict[str, Any] = {"fig_mode": fig_mode, "mermaid": 0, "bidfig": 0, "degraded": 0}
    nodes: dict[str, dict[str, int]] = {}
    for item in done:
        content = str(item.get("content") or "")
        mermaid = len(extract_mermaid_fences(content))
        bidfig = len(extract_bidfig_fences(content))
        degraded = content.count(INVALID_PLACEHOLDER)
        stats["mermaid"] += mermaid
        stats["bidfig"] += bidfig
        stats["degraded"] += degraded
        if mermaid or bidfig or degraded:
            nodes[str(item.get("node_id") or "")] = {"mermaid": mermaid, "bidfig": bidfig, "degraded": degraded}
    stats["nodes"] = nodes
    return stats


_BIDFIG_REPAIR_SYSTEM_PROMPT = (
    "你是图表数据修正器。给你若干不合法的 bidfig 图表 JSON 与具体报错，"
    "只输出修正后的 ```bidfig 围栏（围栏块数与输入一致、顺序一致），不要输出任何解释。"
    "修正时只改报错指出的字段，其余数据原样保留，严禁虚构新的任务、日期与数值。"
)

_BIDFIG_REPAIR_USER_TEMPLATE = """以下 __COUNT__ 块 bidfig 图表数据不合法：

__BLOCKS__

请输出修正后的 __COUNT__ 块 ```bidfig 围栏（每块格式：```bidfig 换行、一行修正后的 JSON、换行 ```），
顺序与上面一致，除围栏外不要输出任何文字。"""


async def tighten_bidfig_fences(llm, body: str) -> tuple[str, dict[str, int]]:
    """生成期收紧重渲（E2）：落盘前试渲染全部 bidfig 围栏，失败块带具体报错
    （如「phases 最多 5 个阶段列」）回炉一次 LLM 修正，仍不合法才降级为占位说明。

    必须在 generation worker 落盘前做——API 出口的 render_bidfig_fences 无法回炉。
    返回 (正文, {"repaired": n, "degraded": m})；无失败块原样返回（零额外 LLM 调用）。
    回炉输出围栏数对不上时按整体降级处理（宁降级不误替）。
    """
    stats = {"repaired": 0, "degraded": 0}
    failed = [fence for fence in bidfig_fence_payloads(body) if fence["error"]]
    if not failed:
        return body, stats
    blocks = "\n\n".join(
        "第 %d 块（```bidfig 围栏内 JSON 原文）：\n%s\n报错：%s" % (index + 1, fence["payload"], fence["error"])
        for index, fence in enumerate(failed)
    )
    repaired_payloads: list[Optional[str]] = [None] * len(failed)
    try:
        answer = strip_code_fence(
            await llm.generate(
                _BIDFIG_REPAIR_SYSTEM_PROMPT,
                _BIDFIG_REPAIR_USER_TEMPLATE.replace("__COUNT__", str(len(failed))).replace("__BLOCKS__", blocks),
            )
        )
        fixed_blocks = bidfig_fence_payloads(close_unterminated_bidfig_fence(answer))
        if len(fixed_blocks) == len(failed):
            for index, block in enumerate(fixed_blocks):
                if not block["error"]:
                    repaired_payloads[index] = block["payload"]
    except Exception:
        logger.warning("bidfig tighten repair llm call failed", exc_info=True)

    lines = body.split("\n")
    # 倒序替换防行号位移：修好的只换围栏内 JSON 行，仍坏的整块换占位说明
    for index in range(len(failed) - 1, -1, -1):
        fence = failed[index]
        payload = repaired_payloads[index]
        if payload is not None:
            lines[fence["start"] + 1: fence["end"]] = payload.split("\n")
            stats["repaired"] += 1
        else:
            lines[fence["start"]: fence["end"] + 1] = [INVALID_PLACEHOLDER]
            stats["degraded"] += 1
    return "\n".join(lines), stats


# ------------------------------------------------------------------ 生成要求（决策 38-41）


def _outline_depth_of(options: dict[str, Any] | None) -> int:
    """读取用户设定的目录层数；未设置/非法/越界一律回默认 4（存量行为不变）。"""
    if not isinstance(options, dict):
        return OUTLINE_DEPTH_DEFAULT
    raw = options.get("outline_depth")
    if raw is None or isinstance(raw, bool):
        return OUTLINE_DEPTH_DEFAULT
    try:
        depth = int(raw)
    except (TypeError, ValueError):
        return OUTLINE_DEPTH_DEFAULT
    return depth if OUTLINE_DEPTH_MIN <= depth <= OUTLINE_DEPTH_MAX else OUTLINE_DEPTH_DEFAULT


def normalize_generation_options(raw: Any) -> dict[str, Any] | None:
    """生成要求规范化：parts 去重保序且非空（空→仅技术）、word_count 越界回 None、charts 布尔、
    fig_mode 透传、outline_depth 越界回默认 4（2026-11-19 目录层数用户可选）。

    返回 None 表示"未设置"（存量向导 / 老客户端载荷），下游一律按无约束处理（决策 42）。
    word_count=None 是允许的草稿态——必填校验在进入编写大纲时做（决策 40）。
    2026-10-23：产品要求只提供技术应标编写——parts 强制收敛为 ["technical"]
    （存量数据里已保存的 business 在读取/消费时一律被过滤；schema 侧同步收敛老客户端载荷）。
    """
    if not isinstance(raw, dict):
        return None
    parts: list[str] = []
    for item in raw.get("parts") or []:
        key = str(item or "").strip().lower()
        if key in GENERATION_PARTS and key in GENERATION_PARTS_ENABLED and key not in parts:
            parts.append(key)
    if not parts:
        parts = ["technical"]
    word_count: int | None = None
    raw_count = raw.get("word_count")
    if raw_count is not None and not isinstance(raw_count, bool):
        try:
            word_count = int(raw_count)
        except (TypeError, ValueError):
            word_count = None
    if word_count is not None and not (
        GENERATION_WORD_COUNT_MIN <= word_count <= GENERATION_WORD_COUNT_MAX
    ):
        word_count = None
    charts = raw.get("charts")
    fig_mode = str(raw.get("fig_mode") or "").strip().lower()
    if fig_mode not in GENERATION_FIG_MODES:
        fig_mode = "bidfig"
    return {
        "parts": parts,
        "word_count": word_count,
        "charts": True if charts is None else bool(charts),
        "fig_mode": fig_mode,
        "outline_depth": _outline_depth_of(raw),
    }


def generation_options_of(requirements: dict[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(requirements, dict):
        return None
    return normalize_generation_options(requirements.get("generation_options"))


def generation_parts_label(parts: list[str]) -> str:
    labels = [GENERATION_PART_LABELS.get(str(part), str(part)) for part in parts or []]
    return "+".join(labels) if labels else GENERATION_PART_LABELS["technical"]


def build_generation_constraints_text(options: dict[str, Any] | None) -> str:
    """Spec 生成/AI 修订 prompt 的「生成要求」块；未设置时明示无约束。"""
    if not options:
        return "无（按招标要素与编写需求自行规划）"
    lines: list[str] = []
    parts = [str(part) for part in options.get("parts") or ["technical"]]
    scope = generation_parts_label(parts)
    if len(parts) == 1 and parts[0] in _GENERATION_PART_EXCLUSIONS:
        lines.append(
            f"- 生成内容：仅{scope}——大纲只包含{scope}的章节，不得出现{_GENERATION_PART_EXCLUSIONS[parts[0]]}"
        )
    else:
        lines.append(f"- 生成内容：{scope}——大纲需分别覆盖商务与技术两部分的章节")
    word_count = options.get("word_count")
    if word_count:
        low = int(word_count * (1 - GENERATION_WORD_COUNT_TOLERANCE))
        high = int(word_count * (1 + GENERATION_WORD_COUNT_TOLERANCE))
        lines.append(
            f"- 目标总字数：约 {word_count:,} 字（允许 ±20%，即 {low:,}–{high:,} 字）——"
            "正文小节（其下不再分小节的章节）的 article_count×text_count 之和必须落在该区间；"
            "含子节的父章节只写一段章首导语，不计入总字数。据此规划正文小节的数量与篇幅，"
            "总字数大时优先增加正文小节数量，不要只靠加大每个小节的篇幅；"
            "字数约束不改变多级目录要求，不得为凑字数把大纲压成只有一级章节"
        )
    if options.get("charts", True):
        lines.append("- 图表：需要配图——charts 按内容需要规划（每章 0-3 项）")
    else:
        lines.append("- 图表：不配图——每个章节的 charts 必须为空数组 []，不要规划任何表格或 mermaid 图")
    depth = _outline_depth_of(options)
    lines.append(
        f"- 目录层数：{depth} 级（{_outline_chain_text(depth)}，level 1-{depth}）——这是目标深度而非上限："
        f"各一级大章之下的主要内容分支应逐级细分到第 {depth} 级，仅当某小节内容确实单一、"
        f"无实质条目可分时才允许提前收叶；同时任何章节的 level 不得超过 {depth}"
    )
    return "\n".join(lines)


# 问卷/追问轮的检查范围（2026-10-07 需求：生成内容未含商务部分时，检查材料不检查商务材料）。
# 措辞面向"提问与素材检查"，与 Spec 侧 _GENERATION_PART_EXCLUSIONS 的"章节"措辞区分。
_QUESTIONNAIRE_PART_EXCLUSIONS = {
    "technical": "商务部分相关内容（如资质证明、业绩证明、财务报表、报价策略、商务条款响应/偏离）",
    "business": "技术部分相关内容（如技术方案、实施方案、质量保障、售后服务、技术人员配置）",
}


def build_questionnaire_scope_text(options: dict[str, Any] | None) -> str:
    """问卷首轮/追问轮 prompt 的「检查范围」块：生成内容只勾某部分时，检查只针对该部分。

    2026-10-23 商务屏蔽后 parts 恒为 ["technical"]（normalize_generation_options 收口），
    未保存生成选项时同样按仅技术标检查——否则首轮问卷仍会问商务问题、建议商务素材。
    """
    if options:
        parts = [str(part) for part in options.get("parts") or ["technical"]]
    else:
        parts = ["technical"]
    scope = generation_parts_label(parts)
    if len(parts) == 1 and parts[0] in _QUESTIONNAIRE_PART_EXCLUSIONS:
        excluded = _QUESTIONNAIRE_PART_EXCLUSIONS[parts[0]]
        return (
            f"- 检查范围：仅{scope}——只针对{scope}编写所需的信息提问与检查素材，"
            f"严禁提出或追问{excluded}的问题，也不要建议用户补充该类素材"
        )
    return f"- 检查范围：{scope}——按商务与技术两部分各自编写所需的信息提问与检查素材"


def apply_generation_options_to_spec(
    spec: list[dict[str, Any]], options: dict[str, Any] | None
) -> list[dict[str, Any]]:
    """生成选项落地收口：配图=否时强制清空 charts（决策 41）；目录层数收口（2026-11-19）
    ——AI 生成/修订输出经此处把超深节点夹回用户设定深度（prompt 是主控，这里是防线；
    超深节点并为其父辈层级，不再往下分层）。"""
    if not options:
        return spec
    if not options.get("charts", True):
        spec = [{**node, "charts": None} for node in spec]
    depth = _outline_depth_of(options)
    result: list[dict[str, Any]] = []
    for node in spec:
        try:
            level = int(node.get("level") or 1)
        except (TypeError, ValueError):
            level = 1
        result.append({**node, "level": min(level, depth)} if level > depth else node)
    return result


def _bound_charts(raw: Any) -> list[dict[str, Any]] | None:
    if not isinstance(raw, list):
        return None
    charts: list[dict[str, Any]] = []
    for item in raw[:6]:
        if not isinstance(item, dict):
            continue
        chart_type = str(item.get("type") or "table").strip().lower()
        # 2026-10-24 图表词汇与 bidfig 原语对齐（mermaid 仅存量数据保留）
        if chart_type not in ("table", "mermaid", "pie", "bar", "arch", "flow", "seq", "gantt"):
            chart_type = "table"
        title = str(item.get("title") or "").strip()[:200]
        if not title:
            continue
        charts.append(
            {"type": chart_type, "title": title, "points": str(item.get("points") or "").strip()[:1_000] or None}
        )
    return charts or None


_NUMERIC_TITLE_PREFIX_RE = re.compile(r"^\d+(?:\.\d+)*(?:[\s、:：\-—]+|\.\s+)")


def _strip_numeric_title_prefix(title: str) -> str:
    stripped = _NUMERIC_TITLE_PREFIX_RE.sub("", title or "").strip()
    return stripped or title


def _smooth_levels(nodes: list[Any]) -> list[dict[str, Any]]:
    """层级平滑：首节点强制 level=1、后续不跳级（防 "0.1"/"1.0.1" 这类编号）。

    V1 normalize_outline 对"首个节点 level>1 / 中途跳级"会产出前导 0 编号；
    向导的 Spec 来源含用户手工编辑，必须在入口先平滑（仅新模块行为，不动 V1）。
    """
    smoothed: list[dict[str, Any]] = []
    prev_level = 0
    for raw in nodes or []:
        if not isinstance(raw, dict):
            continue
        try:
            level = max(1, min(6, int(raw.get("level") or 1)))
        except (TypeError, ValueError):
            level = 1
        if not smoothed:
            level = 1
        else:
            level = min(level, prev_level + 1)
        smoothed.append({**raw, "level": level})
        prev_level = level
    return smoothed


def normalize_spec(nodes: list[Any]) -> list[dict[str, Any]]:
    """Normalize a spec (V1 outline superset): V1 numbering kernel + summary/charts."""
    nodes = _smooth_levels(nodes)
    base = normalize_outline(nodes)  # node_id/title/level/requirement/article_count/text_count
    # 按位置配对回原节点（normalize_outline 只跳过非字典 / 空标题的项，顺序不变）。此前按标题配对：
    # 章节一多同名小节很常见（不同大章下都有「职责分工」「保障措施」），同名的几节会全部拿到
    # 最后一节的摘要与图表规划——2026-12-09 章节上限扩到 500 时改为按位置。
    originals = [raw for raw in nodes if isinstance(raw, dict) and str(raw.get("title") or "").strip()]
    spec: list[dict[str, Any]] = []
    for node, raw in zip(base, originals):
        summary = str(raw.get("summary") or "").strip()[:2_000] or None
        charts = _bound_charts(raw.get("charts"))
        spec.append(
            {
                "node_id": node["node_id"],
                "title": node["title"],
                "level": node["level"],
                "summary": summary,
                "article_count": node["article_count"],
                "text_count": node["text_count"],
                "charts": charts,
            }
        )
    return spec


def is_flat_degraded_spec(spec: list[dict[str, Any]]) -> bool:
    """全部节点 level=1 且数量超过阈值 → 平级劣化；节点少的小纲要只有一级章节属正常。"""
    if len(spec) <= SPEC_FLAT_DEGRADATION_MIN_NODES:
        return False
    return all(int(node.get("level") or 1) == 1 for node in spec)


def spec_max_level(spec: list[dict[str, Any]]) -> int:
    """大纲实际到达的最深层级（2026-11-19 目录深度纠偏用）。"""
    result = 0
    for node in spec:
        try:
            result = max(result, int(node.get("level") or 1))
        except (TypeError, ValueError):
            continue
    return result


def _spec_to_tree(nodes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """平铺 spec → 树（临时 _children 字段）；level 异常值按 1 处理。"""
    roots: list[dict[str, Any]] = []
    stack: list[tuple[int, dict[str, Any]]] = []
    for raw in nodes:
        node = dict(raw)
        node["_children"] = []
        try:
            level = max(1, int(raw.get("level") or 1))
        except (TypeError, ValueError):
            level = 1
        while stack and stack[-1][0] >= level:
            stack.pop()
        (stack[-1][1]["_children"] if stack else roots).append(node)
        stack.append((level, node))
    return roots


def _merge_single_child_pass(nodes: list[dict[str, Any]]) -> bool:
    """后序遍历消一层「独生章节」；返回是否发生合并（供外层迭代收敛链式独生）。

    父下仅一个子节点时：子为叶子 → 并入父级（父吸收其摘要要点/篇幅/charts，成为撰写叶）；
    子有后代 → 删掉该子、其后代整体上提挂到父下。后序保证自底向上，链式独生一遍即收敛。
    """
    changed = False
    for node in nodes:
        changed = _merge_single_child_pass(node["_children"]) or changed
    for node in nodes:
        children = node["_children"]
        if len(children) != 1:
            continue
        only = children[0]
        if only["_children"]:
            node["_children"] = only["_children"]
        else:
            node["_children"] = []
            if only.get("article_count"):
                node["article_count"] = only["article_count"]
            if only.get("text_count"):
                node["text_count"] = only["text_count"]
            extra = str(only.get("summary") or "").strip()
            base = str(node.get("summary") or "").strip()
            if extra and extra not in base:
                node["summary"] = (f"{base}；{extra}" if base else extra)[:2_000]
            if only.get("charts"):
                kept = list(node.get("charts") or [])
                node["charts"] = (kept + [c for c in only["charts"] if c not in kept])[:6] or None
        changed = True
    return changed


def merge_single_child_spec(spec: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """脱「独生章节」（2026-11-19 用户反馈：某层级只有一个节点不符合标书目录要求）。

    AI 生成/修订的大纲经此归一：任何父级下不再只挂一个子级（叶子并入父级、
    中间独生节点删除后其子树上提一级）；层级按树深重算并重新编号（normalize_spec）。
    无独生结构时原样返回（含 node_id，不触发重编号）。
    """
    if not isinstance(spec, list) or len(spec) < 2:
        return spec
    current: list[dict[str, Any]] = [dict(node) for node in spec]
    for _ in range(len(spec) + 1):
        roots = _spec_to_tree(current)
        changed = _merge_single_child_pass(roots)
        flat: list[dict[str, Any]] = []

        def _flatten(nodes: list[dict[str, Any]], level: int) -> None:
            for node in nodes:
                children = node.pop("_children", [])
                node["level"] = level
                flat.append(node)
                _flatten(children, level + 1)

        _flatten(roots, 1)
        current = flat
        if not changed:
            break
    if len(current) == len(spec):
        return spec
    return normalize_spec(current)


# ------------------------------------------------------------------ 章节上限取舍（2026-11-25 生产工单）


@dataclass
class SpecFitReport:
    """大纲节点超上限时的取舍记录（generate_spec / revise_spec 的 report 出参）。

    系统去掉过章节就必须让用户知道去掉了哪些——notice 是给用户看的说明，空串=未发生取舍。
    """

    overflow: int = 0  # 超出上限的节点数
    dropped_titles: list[str] = field(default_factory=list)  # 被去掉的章节标题（去掉顺序）
    tail_cut: bool = False  # True=已无可去掉的小节、退回按位置截尾（极端情况）
    dropped_added: int = 0  # 其中属于 AI 修改本次新增的展开小节的个数
    # AI 修改专用：修订输出里不再独立成章的原有章节（多半被模型并入了上级章节）
    merged_titles: list[str] = field(default_factory=list)
    # 字数对账说明（generate_spec / revise_spec 共用）：大纲可写篇幅不足要求时的调整与告知，空串=无需说明
    word_notice: str = ""
    # 字数对账的完整记录（可写篇幅、上调的小节数、是否仍不足），供接口层与排查使用
    word: SpecWordReport | None = None

    def adopt(self, other: "SpecFitReport") -> None:
        """采纳某一轮的取舍记录（重试轮替换首轮时，记录跟着换）。"""
        self.overflow = other.overflow
        self.dropped_titles = list(other.dropped_titles)
        self.tail_cut = other.tail_cut
        self.dropped_added = other.dropped_added
        self.merged_titles = list(other.merged_titles)
        self.word_notice = other.word_notice
        self.word = other.word

    @property
    def notice(self) -> str:
        if not self.dropped_titles:
            return ""
        titles = "、".join("「%s」" % title for title in self.dropped_titles[:6])
        more = " 等 %d 个" % len(self.dropped_titles) if len(self.dropped_titles) > 6 else ""
        kept_existing = self.dropped_added == len(self.dropped_titles)
        if self.tail_cut:
            how = "已去掉排在最后的小节"
        elif self.dropped_added and not kept_existing:
            how = (
                "已优先保留原有章节和响应评分项的章节，先去掉 AI 本次新增的 %d 个小节，"
                "再去掉层级最深的 %d 个原有小节"
                % (self.dropped_added, len(self.dropped_titles) - self.dropped_added)
            )
        elif self.dropped_added:
            how = "去掉的是 AI 本次新增的小节"
        else:
            how = "已优先保留响应评分项的章节，去掉层级最深的小节"
        return (
            "AI 输出的章节比上限多 %d 个。大纲最多 %d 个章节（含子章节），%s：%s%s。"
            "如需这些内容，请先删除或合并其他章节，再用「AI 修改」补充。"
            % (self.overflow, OUTLINE_MAX_NODES, how, titles, more)
        )

    @property
    def merged_notice(self) -> str:
        """AI 修改把原有章节并进了上级章节时的说明；空串=原有章节都还在。

        整份重写协议下，大纲接近上限时模型会靠合并原有小节来腾名额（真实模型三轮实测，
        每轮 6~10 个，提示词只能减轻）。合并本身合理，但必须是用户看得见的——否则他要到
        撰写时才发现某些小节没了。
        """
        if not self.merged_titles:
            return ""
        titles = "、".join("「%s」" % title for title in self.merged_titles[:6])
        more = " 等 %d 个" % len(self.merged_titles) if len(self.merged_titles) > 6 else ""
        return (
            "AI 修改把原有 %d 个小节并入了各自的上级章节（要点已并入上级章节的摘要）：%s%s。"
            "如需保留它们独立成章，请点「回退 AI 修订」后手动编辑。" % (len(self.merged_titles), titles, more)
        )


def revise_merged_titles(
    current_spec: list[dict[str, Any]], revised_spec: list[dict[str, Any]]
) -> list[str]:
    """修订输出里不再独立成章的原有章节标题（按原大纲顺序）。

    按去编号/空白后的标题比对；被系统取舍去掉的也在其中——调用方负责与取舍记录去重。
    """
    revised_keys = {_spec_node_title_key(node) for node in revised_spec}
    return [
        str(node.get("title") or "").strip()[:50]
        for node in current_spec
        if _spec_node_title_key(node) and _spec_node_title_key(node) not in revised_keys
    ]


def scoring_protection_keys(analysis: dict[str, Any] | None) -> tuple[str, ...]:
    """确认门禁会拦的技术评分项标题（归一化）——取舍时保护点名了它们的章节。"""
    keys: list[str] = []
    for item in scoring_items_of(analysis):
        key = _norm_match_key(item["title"])
        if key and not item.get("is_business"):
            keys.append(key)
    return tuple(keys)


def _clamp_level(raw: dict[str, Any]) -> int:
    try:
        return max(1, min(6, int(raw.get("level") or 1)))
    except (TypeError, ValueError):
        return 1


def _spec_node_title(raw: dict[str, Any]) -> str:
    return str(raw.get("title") or "").strip()[:50]


def fit_spec_nodes_to_limit(
    nodes: list[Any],
    *,
    protected_keys: Sequence[str] = (),
    is_added: Callable[[dict[str, Any]], bool] | None = None,
    report: SpecFitReport | None = None,
    limit: int = OUTLINE_MAX_NODES,
) -> list[Any]:
    """节点数超上限时的取舍——替代 V1 normalize_outline 的按位置截尾。

    2026-11-25 生产工单：AI 生成 63 个节点，截尾把排在最后的「维保期承诺／供应商后评估／
    响应文件制作」三个评分项的响应章整章丢掉，确认大纲的门禁于是永远 422，而提示还在让
    用户「手动添加对应章节」。这里改为反复去掉「层级最深的非保护叶子」（同级从后往前，
    开篇结构优先保留），直到装得下；保护叶子=标题/摘要里点名了技术评分项的章节。
    全是保护节点仍装不下时才退回截尾。必须在 normalize_spec 之前调用（它内部会截断）。

    is_added（AI 修改传入）：判定节点是否为本次修订新增。新增子树（新增节点及其全部后代）
    的叶子最先让位——真实模型实测：满额大纲上让它「补三个评分项的章节」，它铺开 22 个新节点，
    若一律按层级取舍，挤掉的全是用户原有的小节。原有章节要么不动，动则不制造独生
    （去掉兄弟之一会让另一个被下游脱独生逻辑并入父级）。
    """
    entries = [
        raw for raw in (nodes or []) if isinstance(raw, dict) and str(raw.get("title") or "").strip()
    ]
    if report is not None:
        report.overflow, report.dropped_titles, report.tail_cut, report.dropped_added = 0, [], False, 0
        report.merged_titles = []
    if len(entries) <= limit:
        return nodes or []

    levels = [_clamp_level(raw) for raw in entries]
    parents = [-1] * len(entries)
    child_count = [0] * len(entries)
    for index, level in enumerate(levels):
        parent = -1
        for candidate in range(index - 1, -1, -1):
            if levels[candidate] < level:
                parent = candidate
                break
        parents[index] = parent
        if parent >= 0:
            child_count[parent] += 1
    node_keys = [
        {
            key
            for key in protected_keys
            if key in _norm_match_key("%s%s" % (raw.get("title") or "", raw.get("summary") or ""))
        }
        for raw in entries
    ]
    added = [bool(is_added(raw)) for raw in entries] if is_added else [False] * len(entries)
    # 让位候选=「新增子树里的叶子」：节点是本次修订新增的，或挂在某个新增节点之下。
    # 新增子树整体是模型新造的，里面逐个去掉叶子不涉及用户原有结构。
    in_added_tree = [False] * len(entries)
    for index in range(len(entries)):
        if added[index]:
            in_added_tree[index] = True
        elif parents[index] >= 0:
            in_added_tree[index] = in_added_tree[parents[index]]
    # 保护=「每个评分项留一个章节响应它」，每个评分项只指定一个持有者，优先级：
    #   ① 原有章节里最靠近根部的一个（原有章节的点名才算数）
    #   ② 没有任何原有章节点名时，新增章节里最靠近根部的一个——那是模型为漏掉的评分项
    #      专门补的章节，正是用户最需要的（2026-11-25 工单），优先级高于「新增的先让位」
    # 其余只是顺带提到评分项的章节不保护：否则模型给新增小节起名带上评分项，整个新增
    # 子树都动不得，只能去删用户原有章节（实测踩到）。
    holder_of: dict[str, int] = {}
    for prefer_existing in (True, False):
        for index in range(len(entries)):
            if in_added_tree[index] == prefer_existing:
                continue
            for key in node_keys[index]:
                holder_of.setdefault(key, index)
    protected = [False] * len(entries)
    for key, index in holder_of.items():
        protected[index] = True
    kept = [True] * len(entries)
    dropped: list[str] = []
    dropped_added = 0

    def free_leaves(only_added: bool) -> list[int]:
        """可去掉的单个候选（未做安全校验）：未被保护、（按需）属于新增子树。

        原有章节只取叶子（去掉带子节点的原有章节等于一次删掉一整块用户内容）。
        新增子树里的中间节点也算候选：去掉它之后代由下游归一上提、仍独立成章——
        否则「受保护的新增章节 + 它上面的单链祖先」会让整片新增子树没有候选可让，
        只能转头去删用户原有章节（随机形状实测）。
        """
        return [
            index for index in range(len(entries))
            if kept[index] and not protected[index]
            and (not only_added or in_added_tree[index])
            and (child_count[index] == 0 or (only_added and in_added_tree[index]))
        ]

    def survivors_after(victims: list[int]) -> list[dict[str, Any]]:
        """假设去掉 victims 后保留下来的节点（按原顺序，只保留脱独生关心的 title/level）。"""
        dropped_set = set(victims)
        return [
            {"title": entries[index].get("title") or "", "level": levels[index]}
            for index in range(len(entries))
            if kept[index] and index not in dropped_set
        ]

    def existing_lost(survivors: list[dict[str, Any]]) -> set[str]:
        """保留下来的「原有章节」里，过了下游归一管线后不再独立成章的标题键。

        必须走与 revise_spec / _generate_spec_once 相同的管线：normalize_spec（层级平滑+
        编号归一；去掉中间节点后子节点的层级会悬空，不做平滑 merge_single_child_spec 会
        直接抛错或算错）→ merge_single_child_spec（脱独生）。
        """
        if not survivors:
            return set()
        merged = merge_single_child_spec(normalize_spec([dict(node) for node in survivors]))
        merged_keys = {_spec_node_title_key(node) for node in merged}
        return {
            key for key in (_spec_node_title_key(node) for node in survivors)
            if key in existing_keys and key not in merged_keys
        }

    existing_keys = {
        _spec_node_title_key(raw) for index, raw in enumerate(entries) if not in_added_tree[index]
    }
    protected_keys_set = {
        _spec_node_title_key(entries[index]) for index in range(len(entries)) if protected[index]
    }
    # 基线=「模型动手之前的原有大纲」过脱独生后哪些原有章节本来就不独立成章（输入自带的
    # 独生结构，与取舍无关）。不能拿「保留全部节点」当基线：模型常往原有叶子旁边加兄弟，
    # 那会把一个原本合规的原有结构搅成另一种形态，以它为参照会算错谁因取舍而受损。
    baseline_lost = existing_lost(survivors_after([index for index in range(len(entries)) if in_added_tree[index]]))

    def extra_loss(victims: list[int]) -> set[str]:
        """去掉 victims 后，原有章节里额外不再独立成章的（超出输入自带的部分）。"""
        return existing_lost(survivors_after(victims)) - baseline_lost

    def safe_to_drop(victims: list[int]) -> bool:
        """去掉 victims 后，没有保留下来的原有章节会额外被脱独生合并。"""
        return not extra_loss(victims)

    def tolerable(victims: list[int]) -> bool:
        """名额不够、不得不接受连锁时的底线：不能让「响应评分项的章节」不再独立成章。

        评分项保护高于「新增的先让位」——去掉一个新增叶子若会让受保护章节被并入上级，
        确认门禁就又会拦住用户（2026-11-25 工单正是这样卡死的）。"""
        return not (extra_loss(victims) & protected_keys_set)

    def take(victims: list[int]) -> None:
        nonlocal dropped_added
        for victim in victims:
            kept[victim] = False
            dropped.append(_spec_node_title(entries[victim]))
            # 实时判断：新增子树是逐层让位的，外层叶子去掉后内层节点才成为叶子，
            # 不能用取舍开始前的快照（会把后让位的新增节点漏计）
            dropped_added += int(in_added_tree[victim])
            if parents[victim] >= 0:
                child_count[parents[victim]] -= 1

    def ordered(pool: list[int]) -> list[int]:
        """让位顺序：层级深的先让，同级靠后的先让（开篇结构优先保留）。"""
        return sorted(pool, key=lambda index: (levels[index], index), reverse=True)

    def children_of(parent: int) -> list[int]:
        return [index for index in range(len(entries)) if kept[index] and parents[index] == parent]

    def removable_pair(only_added: bool) -> list[list[int]]:
        """「仅剩两个子节点且都是可去掉叶子」的兄弟对，深的先让、靠后的先让。"""
        pairs = [
            children for parent in range(len(entries))
            if len(children := children_of(parent)) == 2
            and all(
                child_count[index] == 0 and not protected[index]
                and (not only_added or in_added_tree[index])
                for index in children
            )
        ]
        return sorted(pairs, key=lambda group: (max(levels[i] for i in group), max(group)), reverse=True)

    def pick_victims(only_added: bool, require_safe: bool, acceptable: Callable[[list[int]], bool] | None = None) -> list[int] | None:
        """在一类候选里挑一组可去掉的节点，没有返回 None。

        候选=单个可去掉的叶子 + 「仅剩两个可去掉叶子」的兄弟对，统一按层级深浅排序：
        层级深的先让、同级靠后的先让（开篇结构优先保留）。不能先扫完单个叶子再看兄弟对——
        那会让层级很浅的单个叶子（如根级章节）排到很深的成对小节前面。

        require_safe：只接受通过 safe_to_drop 的候选——去掉它不能让保留下来的原有章节
        被下游脱独生逻辑合并（否则一次取舍实际拿掉两个原有小节，还会被错报成
        「AI 修改并入」）。名额实在不够时（require_safe=False）用 acceptable 作底线。
        """

        def allowed(group: list[int]) -> bool:
            if require_safe:
                return safe_to_drop(group)
            return acceptable is None or acceptable(group)

        singles = [[leaf] for leaf in free_leaves(only_added)]
        pairs = removable_pair(only_added)

        def first_ok(groups) -> list[int] | None:
            return next((group for group in sorted(
                groups,
                # 层级深的先让；同级里靠后的先让
                key=lambda group: (min(levels[index] for index in group), max(group)),
                reverse=True,
            ) if allowed(group)), None)

        # 只差 1 个名额时优先找单个叶子：成对去掉会一步腾出 2 个、超删一个本可保留的章节。
        # 没有单个可选（或名额还差 ≥2 个）时，单个与成对同台按层级深浅排序。
        if overflow == 1:
            return first_ok(singles) or first_ok(pairs)
        return first_ok(singles + pairs) or first_ok(pairs)

    overflow = len(entries) - limit
    while overflow > 0:
        # 三档：安全的新增 → 安全的原有 → 不安全但动不到评分项章节的新增。
        # 「不安全的原有」不设档——宁可走下面的兜底并如实说明，也不主动制造连锁。
        victims = (
            pick_victims(True, True) or pick_victims(False, True)
            or pick_victims(True, False, acceptable=tolerable)
        )
        if victims is None:
            break
        take(victims)
        overflow -= len(victims)
    tail_cut = False
    remaining = [index for index, keep in enumerate(kept) if keep]
    if len(remaining) > limit:
        # 剩下的候选都会伤及原有章节（名额实在不够）：退回去掉排在最后的非保护章节。
        # 这时「少一个原有小节」已是不可避免的代价，如实记进取舍清单并说明。
        tail_cut = True
        for index in [index for index in reversed(remaining) if not protected[index]][: len(remaining) - limit]:
            kept[index] = False
            dropped.append(_spec_node_title(entries[index]))
    if report is not None:
        report.overflow = len(entries) - limit
        report.dropped_titles = dropped
        report.tail_cut = tail_cut
        report.dropped_added = dropped_added
    return [raw for index, raw in enumerate(entries) if kept[index]]


_CHART_PLAN_LABELS = {
    "table": "表格",
    "pie": "占比图（bidfig pie）",
    "bar": "柱状对比图（bidfig bar）",
    "arch": "架构图（bidfig arch）",
    "flow": "流程图（bidfig flow）",
    "seq": "时序图（bidfig seq）",
    "gantt": "横道图（bidfig gantt）",
    "mermaid": "mermaid 图（存量）",
}


def build_chart_plan_text(node: dict[str, Any], *, charts_enabled: bool = True) -> str:
    if not charts_enabled:
        return "- 不配图（用户生成要求）：本章不要输出任何表格或图示，全部用文字段落或列表表达"
    charts = node.get("charts") or []
    if not charts:
        return "- 无（本章按内容需要自行把握，结构化内容优先表格）"
    lines = []
    for chart in charts:
        chart_type = _CHART_PLAN_LABELS.get(
            str(chart.get("type") or "").strip().lower(), "图")
        points = f"：{chart['points']}" if chart.get("points") else ""
        lines.append(f"- [{chart_type}] {chart.get('title')}{points}")
    return "\n".join(lines)


def _outline_text(spec: list[dict[str, Any]]) -> str:
    lines = []
    for node in spec:
        indent = "  " * (max(1, int(node.get("level") or 1)) - 1)
        lines.append(f"{indent}- {node.get('title')}")
    return "\n".join(lines)[:OUTLINE_CONTEXT_MAX_CHARS]


def chapter_intro_plan(spec_scope: list[dict[str, Any]]) -> dict[str, list[str]]:
    """父节点同批含子节时只写导语：返回 {node_id: 同批直属子节标题列表}。

    node_id 由 normalize_outline 按层级分配（"2" / "2.1" / "10.4.1"），
    前缀即结构父子；key 命中的节点本轮改为章首导语，value 用于导语中预告结构。
    仅选中子节（未选父节）或仅选父节（无子节同批）都不受影响，仍走全量正文。
    """
    plan: dict[str, list[str]] = {}
    for node in spec_scope:
        node_id = str(node.get("node_id") or "")
        if not node_id:
            continue
        prefix = node_id + "."
        children = [
            str(other.get("title") or "")
            for other in spec_scope
            if str(other.get("node_id") or "").startswith(prefix)
            and "." not in str(other.get("node_id"))[len(prefix):]
        ]
        if children:
            plan[node_id] = children
    return plan


# ---- 篇幅口径（2026-12-09 生产复盘：要求 50 万字只写出 62%，要求 100 万字的大纲只规划出 32%）----
# 此前「规划篇幅」= 全部节点 article_count×text_count 之和，但含子节的父章节只写章首导语
# （篇幅封顶 INTRO_ARTICLE_MAX×INTRO_TEXT_MAX），预算却照计——纸面规划比能写出来的多两到四成。
# 可写篇幅 = 正文小节（叶子）预算之和 + 父章节导语上限之和；大纲对账、工具栏提示、
# 续写判断统一用这个口径。前端 specWritableWords 是同一规则的实现，改这里必须同步改前端。
INTRO_ARTICLE_MAX = 2
INTRO_TEXT_MAX = 400
# 对账时单个正文小节预算的上调上限。真实模型单次调用的产出在 1 万字上下、随预算大幅浮动，预算超过
# 这个数要靠撰写阶段的续写补——16,000 字预算的章节实测续写后能稳定到 96%～105%，再高则续写一轮也补不满。
LEAF_BUDGET_MAX = 16_000
# 叶子小节初稿不足预算的这个比例时追加一次续写（与章节提示词的「不足 70% 才补充」自查线一致）
SECTION_CONTINUE_RATIO = 0.7
# 预算太小的章节不续写：模型单章产出的自然浮动比缺口还大，续写只会灌水
SECTION_CONTINUE_MIN_BUDGET = 2_000
# 续写正文不足这个字数（或模型回答无需续写）视为没有实质内容可补，不并入
SECTION_CONTINUE_MIN_ADDITION = 200
# 回喂给模型的初稿长度上限（字符）：超长时保留开头与结尾，中间从略
SECTION_CONTINUE_DRAFT_MAX_CHARS = 16_000
# 模型判定初稿已完整时的答复（只看输出开头，避免正文里提到这句话被误判）
_CONTINUE_DONE_RE = re.compile(r"无需续写|内容已完整")
# 质检修订后的篇幅回补拿不到当初挑选的素材摘录（修订环节本身不读素材）：说明清楚可以引用什么
_REVISION_RESTORE_MATERIAL_NOTE = (
    "（本次续写不提供新的素材摘录：初稿中已引用的素材事实可以继续引用，"
    "不得新增初稿中没有的数据、业绩、证书与人员信息）"
)
# 各目录层数下正文小节占大纲节点数的比例（2026-11 起生产 30 份大纲实测：2 级 81%、3 级 66%、
# 4 级 63%、5 级 62%），只用于「这个字数要求单次生成能不能写足」的事前估算
_LEAF_SHARE_BY_DEPTH = {2: 0.80, 3: 0.65, 4: 0.60, 5: 0.58, 6: 0.55}
_FENCE_LINE_RE = re.compile(r"^\s*```")


def visible_word_count(content: str) -> int:
    """篇幅口径：去掉围栏代码块（bidfig / mermaid 图表的数据源，渲染成图、不进正文）后的非空白字符数。"""
    visible: list[str] = []
    in_fence = False
    for line in str(content or "").splitlines():
        if _FENCE_LINE_RE.match(line):
            in_fence = not in_fence
            continue
        if not in_fence:
            visible.append(line)
    return len(re.sub(r"\s", "", "\n".join(visible)))


def _section_continue_ratio() -> float:
    """续写触发比例（初稿 / 预算 低于它才续写）；环境变量设 0 关闭续写。"""
    raw = os.environ.get("BID_WIZARD_SECTION_CONTINUE_RATIO", "").strip()
    if not raw:
        return SECTION_CONTINUE_RATIO
    try:
        return max(0.0, float(raw))
    except ValueError:
        return SECTION_CONTINUE_RATIO


def should_continue_section(draft_words: int, budget: int) -> bool:
    """正文小节初稿是否需要续写：预算够大（小节的自然浮动比缺口还大）、且初稿明显不足。"""
    ratio = _section_continue_ratio()
    return (
        ratio > 0 and budget >= SECTION_CONTINUE_MIN_BUDGET and draft_words < budget * ratio
    )


def append_continuation(body: str, addition: str, *, limit: int = SECTION_RESULT_MAX_CHARS) -> str:
    """把续写正文接在初稿后面，并保证拼上标题行后仍不超过单章长度上限。

    放不下时从续写部分末尾按空行整段裁掉（不截断半句话）；裁完会留下半截围栏代码块、
    或一段都放不下时，放弃续写、原样返回初稿。
    """
    room = limit - 260 - len(body) - 2  # 260 = 标题行（最多 6 个 # + 200 字标题）及空行的余量
    addition = (addition or "").strip()
    if room <= 0 or not addition:
        return body
    if len(addition) > room:
        cut = addition.rfind("\n\n", 0, room)
        if cut <= 0:
            return body
        addition = addition[:cut].rstrip()
        # 裁完只剩几个字，或会留下半截围栏代码块：都不值得接
        if visible_word_count(addition) < SECTION_CONTINUE_MIN_ADDITION:
            return body
        if len(re.findall(r"(?m)^\s*```", addition)) % 2:
            return body
    return f"{body.rstrip()}\n\n{addition}"


async def continue_section(
    llm: Any,
    node: dict[str, Any],
    *,
    draft: str,
    analysis_json: str,
    requirements_text: str,
    spec: list[dict[str, Any]],
    material_chunks: str,
    charts_enabled: bool,
    fig_mode: str,
    score_items_text: str,
) -> str:
    """给篇幅不足的正文小节续写：返回可直接接在初稿后面的正文，无可续写内容时返回空串。

    撰写阶段（初稿不足预算 70%）与质检修订后的篇幅回补共用。
    """
    draft_words = visible_word_count(draft)
    budget = node_budget_words(node)
    draft_text = draft
    if len(draft) > SECTION_CONTINUE_DRAFT_MAX_CHARS:
        keep_head = SECTION_CONTINUE_DRAFT_MAX_CHARS - 2_200
        draft_text = (
            draft[:keep_head].rstrip() + "\n\n……（中间部分从略）……\n\n" + draft[-2_000:].lstrip()
        )
    user_prompt = (
        WIZARD_SECTION_CONTINUE_USER_TEMPLATE.replace("__ANALYSIS_JSON__", analysis_json)
        .replace("__REQUIREMENTS_TEXT__", requirements_text or "无")
        .replace("__OUTLINE_TEXT__", _outline_text(spec))
        .replace("__TITLE__", node["title"])
        .replace("__SUMMARY__", str(node.get("summary") or "（无摘要，按标题与大纲撰写）"))
        .replace("__SCORE_ITEMS_TEXT__", score_items_text or "（无直接对应的评分项）")
        .replace("__CHART_PLAN_TEXT__", build_chart_plan_text(node, charts_enabled=charts_enabled))
        .replace("__DRAFT__", draft_text)
        .replace("__DRAFT_WORDS__", str(draft_words))
        .replace("__WORD_BUDGET__", str(budget))
        .replace("__GAP__", str(max(0, budget - draft_words)))
        .replace("__MATERIAL_CHUNKS__", material_chunks)
    )
    raw = strip_code_fence(
        await llm.generate(
            section_system_prompt(charts_enabled=charts_enabled, fig_mode=fig_mode), user_prompt
        )
    )
    if _CONTINUE_DONE_RE.search(raw[:200]):
        return ""
    addition = clamp_mermaid_blocks(close_unterminated_mermaid_fence(raw))
    if fig_mode == "bidfig":
        addition, _ = await tighten_bidfig_fences(llm, addition)
    addition = strip_leading_title_headings(addition, str(node.get("title") or ""))
    if visible_word_count(addition) < SECTION_CONTINUE_MIN_ADDITION:
        return ""
    return addition


def spec_leaf_ids(spec: list[dict[str, Any]]) -> set[str]:
    """正文小节（其下不再有章节的节点）；父子按 node_id 前缀判定，同 chapter_intro_plan。"""
    ids = [str(node.get("node_id") or "") for node in spec]
    return {
        node_id
        for node_id in ids
        if node_id and not any(other != node_id and other.startswith(node_id + ".") for other in ids)
    }


def node_budget_words(node: dict[str, Any]) -> int:
    return max(1, int(node.get("article_count") or 2)) * max(1, int(node.get("text_count") or 400))


def chapter_intro_budget(node: dict[str, Any]) -> int:
    """父章节实际能写出的篇幅上限（导语提示词按这两个上限下达篇幅）。"""
    return (
        min(int(node.get("article_count") or 2), INTRO_ARTICLE_MAX)
        * min(int(node.get("text_count") or 400), INTRO_TEXT_MAX)
    )


def writable_plan_words(spec: list[dict[str, Any]]) -> dict[str, int]:
    """大纲的可写篇幅：正文小节按预算计，父章节按导语上限计。"""
    leaves = spec_leaf_ids(spec)
    leaf_words = intro_words = 0
    for node in spec:
        if str(node.get("node_id") or "") in leaves:
            leaf_words += node_budget_words(node)
        else:
            intro_words += chapter_intro_budget(node)
    return {
        "leaf_words": leaf_words,
        "intro_words": intro_words,
        "total": leaf_words + intro_words,
        "leaf_count": len(leaves),
        "parent_count": max(0, len(spec) - len(leaves)),
    }


def word_target_bounds(options: dict[str, Any] | None) -> tuple[int, int] | None:
    """用户字数要求对应的允许区间（±20%）；未设置字数要求时为 None。"""
    word_count = int(((options or {}).get("word_count") or 0) or 0)
    if not word_count:
        return None
    low = int(word_count * (1 - GENERATION_WORD_COUNT_TOLERANCE))
    high = int(word_count * (1 + GENERATION_WORD_COUNT_TOLERANCE))
    return low, high


def word_target_check(
    target: int, actual: int, *, unwritten: int = 0, continued: int = 0
) -> dict[str, str] | None:
    """全稿字数核对条目：成稿不足用户字数要求 80%（允许区间下限）时给一条全稿级提示，否则为 None。

    unwritten=大纲里还没有成稿的章数（整份撰写有章节失败时才不为 0），continued=本次撰写
    自动续写过的正文小节数——为 0 时不提续写（旧稿、或各章都写够了自己的预算）。
    """
    target, actual = int(target or 0), int(actual or 0)
    if target <= 0 or actual >= target * (1 - GENERATION_WORD_COUNT_TOLERANCE):
        return None
    unwritten = max(0, int(unwritten or 0))
    detail = "全稿约 %s%s，为字数要求（约 %s）的 %d%%。" % (
        _format_words(actual),
        "（其中 %d 章未生成）" % unwritten if unwritten else "",
        _format_words(target),
        round(actual * 100 / target),
    )
    if continued:
        detail += "篇幅不足的正文小节撰写时已自动续写；"
    return {
        "severity": "warning",
        "node_id": "",
        "type": "word_target_short",
        "detail": detail + "仍需补充可在目录中对相关章节单章重生成，或调低字数要求后重新生成大纲",
    }


def whole_draft_length(
    *,
    target: int,
    spec: list[dict[str, Any]],
    done: list[dict[str, Any]],
    earlier_words: dict[str, int] | None,
    whole_scope: bool,
) -> tuple[dict[str, Any], dict[str, str] | None]:
    """全稿篇幅（跨任务口径）与全稿字数核对条目，返回 (summary["length"], 条目或 None)。

    全稿 = 大纲每个章节的最新一版：本次写成的章节用成稿字数（续写、自动修复之后的数），
    其余章节用此前任务最新一版的字数，没有成稿的章节按 0 计。此前任务的字数读不到
    （earlier_words=None）时只认本次写成的章节。

    核对条目只在「全稿写齐」或「本次就是整份撰写」时给。只写了几章、其余章节还没写
    （分批撰写）时全稿字数不是定局，等写齐的那次任务再核对——不能拿这一次的字数去比
    全稿的字数要求（2026-12-10 上线后首个单章重生成任务实发：全稿 19.5 万字，只重写了
    其中 1 章 1461 字，报「全稿约 1461 字，为要求的 0%」）。
    """
    target = int(target or 0)
    fresh = {str(item.get("node_id") or ""): int(item.get("word_count") or 0) for item in done}
    earlier = earlier_words or {}
    total = covered = 0
    for node in spec:
        node_id = str(node.get("node_id") or "")
        if node_id in fresh:
            words = fresh[node_id]
        elif node_id in earlier:
            words = earlier[node_id]
        else:
            continue
        total += max(0, words)
        covered += 1
    continued = [item for item in done if item.get("continued")]
    length: dict[str, Any] = {
        "word_target": target,
        "word_count": total,
        "task_word_count": sum(max(0, words) for words in fresh.values()),
        "ratio": round(total / target, 3) if target else None,
        "covered_nodes": covered,
        "outline_nodes": len(spec),
        "continued_nodes": [str(item.get("node_id")) for item in continued],
        "continued_from_words": sum(int(item.get("first_draft_words") or 0) for item in continued),
    }
    unwritten = max(0, len(spec) - covered)
    check = None
    if not unwritten or whole_scope:
        check = word_target_check(target, total, unwritten=unwritten, continued=len(continued))
    return length, check


def _format_words(value: int) -> str:
    """给用户看的字数：万以上保留一位小数，其余按字计。"""
    value = int(value or 0)
    if value < 10_000:
        return "%d 字" % value
    text = ("%.1f" % (value / 10_000)).rstrip("0").rstrip(".")
    return "%s 万字" % text


def max_writable_words(depth: int) -> int:
    """按目录层数估算单次生成最多能写出的字数：规划章数上限 × 正文小节占比 × 单节预算上限。"""
    share = _LEAF_SHARE_BY_DEPTH.get(_outline_depth_of({"outline_depth": depth}), 0.6)
    return int(SPEC_PLAN_MAX_NODES * share * LEAF_BUDGET_MAX)


def spec_pass_node_cap(generation_options: dict[str, Any] | None) -> int:
    """单次生成（首轮与整份重排）的章数上限：达到字数要求区间下限所需的节点数，下限 60、上限 200。

    与 max_writable_words 同一套口径：每个节点平均承载「单节预算上限 × 该目录层数下的正文小节占比」。
    没有字数要求时取下限。
    """
    bounds = word_target_bounds(generation_options)
    if not bounds:
        return SPEC_PASS_MAX_NODES
    share = _LEAF_SHARE_BY_DEPTH.get(_outline_depth_of(generation_options), 0.6)
    needed = -(-int(bounds[0]) // max(1, int(LEAF_BUDGET_MAX * share)))
    return max(SPEC_PASS_MAX_NODES, min(SPEC_PASS_NODES_CEILING, needed))


def _set_node_budget(node: dict[str, Any], words: int) -> dict[str, Any]:
    """把节点预算调到不超过 words 的最接近值，落在大纲字段允许的范围内（段数 1-8、每段 100-3000 字）。

    范围与 schemas.SpecNode、前端大纲编辑器一致——越界的值会让用户之后手动保存大纲时被校验拒绝。
    段数从原值起逐个试到 8：预算要落成「段数 × 每段字数」的整数，单一固定的段数不一定凑得出
    目标值（如 7 段最多 7×1714=11,998，到不了 12,000）。目标很小时减段数。
    """
    words = max(100, min(int(words), 8 * 3_000))
    base_article = max(1, min(8, int(node.get("article_count") or 2)))
    best: tuple[int, int, int] = (base_article, 100, 0)
    for article in range(base_article, 9):
        # 每段字数的上下取整都试：单一取整方向在部分段数下凑不出接近目标的值
        for text in (words // article, -(-words // article)):
            text = max(100, min(3_000, text))
            if article * text <= words and article * text > best[2]:
                best = (article, text, article * text)
    if not best[2]:
        # 目标很小时按原段数凑不出不超过它的预算：减段数
        for article in range(base_article, 0, -1):
            text = max(100, min(3_000, words // article))
            if article * text <= words:
                best = (article, text, article * text)
                break
    return {**node, "article_count": best[0], "text_count": best[1]}


def scale_leaf_budgets(
    spec: list[dict[str, Any]], floor_total: int, *, cap: int = LEAF_BUDGET_MAX
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """正文小节的预算按同一倍数上调，直到可写篇幅达到 floor_total 或每个小节都到 cap。

    只动正文小节，父章节（只写导语）与其他字段原样保留；倍数对全稿统一，各小节的相对篇幅
    关系不变。返回 (新大纲, 统计)，统计含 scaled（被上调的小节数）与 raised（上调的字数）。
    """
    plan = writable_plan_words(spec)
    deficit = floor_total - plan["total"]
    if deficit <= 0:
        return spec, {"scaled": 0, "raised": 0}
    leaves = spec_leaf_ids(spec)
    budgets = sorted(
        node_budget_words(node) for node in spec if str(node.get("node_id") or "") in leaves
    )
    adjustable = [budget for budget in budgets if budget < cap]
    if not adjustable:
        return spec, {"scaled": 0, "raised": 0}
    base = sum(adjustable)

    def _total(factor: float) -> int:
        return sum(min(int(budget * factor), cap) for budget in adjustable)

    if _total(cap / min(adjustable)) - base < deficit:
        factor = cap / min(adjustable)  # 全部到顶仍不够：都调到上限
    else:
        low, high = 1.0, cap / min(adjustable)
        for _ in range(60):
            mid = (low + high) / 2
            if _total(mid) - base >= deficit:
                high = mid
            else:
                low = mid
        factor = high

    scaled = 0
    result: list[dict[str, Any]] = []
    for node in spec:
        if str(node.get("node_id") or "") in leaves and node_budget_words(node) < cap:
            target = min(cap, int(node_budget_words(node) * factor))
            if target > node_budget_words(node):
                node = _set_node_budget(node, target)
                scaled += 1
        result.append(node)
    after = writable_plan_words(result)
    # 预算要落成「段数 × 每段字数」的整数，取整后合计可能比目标少几个字；还有余量的小节各加一段补齐
    shortfall = floor_total - after["total"]
    if shortfall > 0:
        for index, node in enumerate(result):
            if shortfall <= 0:
                break
            if str(node.get("node_id") or "") not in leaves:
                continue
            budget = node_budget_words(node)
            if budget >= cap:
                continue
            bumped = _set_node_budget(node, min(cap, budget + int(node.get("article_count") or 1)))
            if node_budget_words(bumped) <= budget:
                bumped = _set_node_budget(node, cap)  # 加一段凑不出更大的值时直接调到上限
            if node_budget_words(bumped) > budget:
                shortfall -= node_budget_words(bumped) - budget
                result[index] = bumped
        after = writable_plan_words(result)
    return result, {"scaled": scaled, "raised": max(0, after["total"] - plan["total"])}


@dataclass
class SpecWordReport:
    """大纲字数对账记录（generate_spec / revise_spec 的 word_report 出参）。

    notice 是给用户看的说明，空串=大纲可写篇幅落在要求区间内、且未做调整。
    """

    target: int = 0
    low: int = 0
    high: int = 0
    before: dict[str, int] = field(default_factory=dict)
    after: dict[str, int] = field(default_factory=dict)
    scaled: int = 0  # 被上调预算的正文小节数
    raised: int = 0  # 上调的字数
    llm_retried: bool = False  # 是否带篇幅要求让模型重排过大纲
    short: bool = False  # 对账后可写篇幅仍低于要求区间下限
    expanded: int = 0  # 分段扩写时被细分为子小节的正文小节数

    def adopt(self, other: "SpecWordReport") -> None:
        for name in (
            "target", "low", "high", "before", "after", "scaled", "raised", "llm_retried", "short", "expanded",
        ):
            setattr(self, name, getattr(other, name))

    @property
    def notice(self) -> str:
        if not self.target:
            return ""
        after = self.after or {}
        planned = int(after.get("total") or 0)
        nodes = int(after.get("leaf_count") or 0) + int(after.get("parent_count") or 0)
        # 分段扩写发生过时，在原因里说明（未发生时各句与扩写上线前逐字一致）
        expanded = "已把 %d 个正文小节细分为子小节，" % self.expanded if self.expanded else ""
        if self.short:
            if nodes >= SPEC_PLAN_MAX_NODES:
                reason = (
                    "大纲已到 %d 个章节的规划上限，%s正文小节的规划篇幅也已上调到上限" % (nodes, expanded)
                    if self.scaled
                    else "大纲已到 %d 个章节的规划上限，%s每个正文小节的篇幅也有限" % (nodes, expanded)
                )
            elif self.scaled:
                reason = "正文小节的规划篇幅已上调到上限，%s仍不足以达到要求" % expanded
            elif self.expanded:
                reason = "%s仍不足以达到要求" % expanded
            else:
                reason = "每个正文小节的篇幅有限"
            return (
                "当前大纲共 %d 个章节，其中正文小节 %d 个，写满后全稿约 %s，达不到 %s的字数要求"
                "（允许 %s～%s）：%s。可以调低字数要求，或减少目录层数以增加正文小节。"
                % (
                    nodes,
                    int(after.get("leaf_count") or 0),
                    _format_words(planned),
                    _format_words(self.target),
                    _format_words(self.low),
                    _format_words(self.high),
                    reason,
                )
            )
        if self.scaled and self.expanded:
            return (
                "大纲篇幅偏短：系统已把 %d 个正文小节细分为子小节，并上调了 %d 个正文小节的规划篇幅，"
                "预计全稿约 %s（字数要求 %s）。"
                % (self.expanded, self.scaled, _format_words(planned), _format_words(self.target))
            )
        if self.scaled:
            return (
                "大纲篇幅偏短：系统已上调 %d 个正文小节的规划篇幅，预计全稿约 %s"
                "（字数要求 %s）。" % (self.scaled, _format_words(planned), _format_words(self.target))
            )
        if self.expanded:
            return (
                "为达到字数要求，系统已把 %d 个正文小节细分为子小节（大纲现共 %d 个章节），预计全稿约 %s"
                "（字数要求 %s）。"
                % (self.expanded, nodes, _format_words(planned), _format_words(self.target))
            )
        return ""


def reconcile_spec_word_target(
    spec: list[dict[str, Any]], generation_options: dict[str, Any] | None
) -> tuple[list[dict[str, Any]], SpecWordReport]:
    """大纲字数对账：可写篇幅低于要求区间下限时，由代码把正文小节的预算按同一倍数上调。

    不调模型、不改变章节结构；上调后仍不足的记为 short，由调用方决定是否让模型重排、
    以及如何告知用户。可写篇幅不低于下限时原样返回（超出上限的大纲不动：写多了只影响费用，
    不动用户明确要求的内容范围）。
    """
    report = SpecWordReport(before=writable_plan_words(spec))
    bounds = word_target_bounds(generation_options)
    if not spec or bounds is None:
        report.after = dict(report.before)
        return spec, report
    report.target = int(generation_options.get("word_count") or 0)
    report.low, report.high = bounds
    if report.before["total"] >= report.low:
        report.after = dict(report.before)
        return spec, report
    spec, stats = scale_leaf_budgets(spec, report.low)
    report.scaled, report.raised = stats["scaled"], stats["raised"]
    report.after = writable_plan_words(spec)
    report.short = report.after["total"] < report.low
    return spec, report


# ------------------------------------------------------------------ 分段扩写（2026-12-09 章节上限扩到 500）

# 模型给出的子小节数允许在 2–4 之间浮动：只挂一个子小节的父章节会被脱独生逻辑并回去，等于白拆
SPEC_EXPAND_MIN_CHILDREN = 2
SPEC_EXPAND_MAX_CHILDREN = 4
# 扩写调用里招标要素与编写要求各取前一段：只用于让子小节贴合项目，不必全文
SPEC_EXPAND_CONTEXT_MAX_CHARS = 4_000

SPEC_EXPAND_SYSTEM_PROMPT = (
    "你是资深投标文件编写专家。负责把编写大纲中指定的正文小节细分为下一级子小节，"
    "只输出一个合法 JSON 数组，不要输出任何其他文字或代码块标记。"
)

SPEC_EXPAND_USER_TEMPLATE = """## 项目招标要素（摘要）
__ANALYSIS_JSON__

## 编写要求
__REQUIREMENTS_TEXT__

## 待细分的正文小节
__SECTION_LIST__

请把上面每一个正文小节细分为 __CHILDREN__ 个可独立成文的子小节，要求：
1. 各子小节合起来完整覆盖该小节的全部内容与图表规划，彼此不重复、不遗漏；
2. 按该小节内容本来的逻辑顺序排列，写作范围相对独立、篇幅体量相近；
3. 标题具体点明该子小节写什么（8-25 个字），不带编号，不照抄上级小节的标题；
4. 摘要用 1-2 句话写清该子小节要回应的招标要求、采用的做法与引用的素材出处；
5. 不虚构素材里没有的业绩、资质与数据，不新增上级小节范围之外的内容。

输出格式（JSON 数组，顺序与输入一致）：
[{"node_id": "小节编号", "children": [{"title": "子小节标题", "summary": "子小节摘要"}]}]"""


def splittable_leaf_ids(spec: list[dict[str, Any]], depth: int) -> list[str]:
    """还能再细分的正文小节：本身没有子章节，且层级低于目录深度（子小节的层级 +1，不超出所选深度）。"""
    leaves = spec_leaf_ids(spec)
    max_level = min(max(1, int(depth or OUTLINE_DEPTH_DEFAULT)), OUTLINE_DEPTH_MAX)
    return [
        str(node.get("node_id") or "")
        for node in spec
        if str(node.get("node_id") or "") in leaves and _clamp_level(node) < max_level
    ]


def plan_spec_expansion(
    spec: list[dict[str, Any]], *, low: int, depth: int, limit: int = SPEC_PLAN_MAX_NODES
) -> list[list[str]]:
    """规划分段扩写：返回各批要细分的正文小节编号（空列表＝无需或无法扩写）。纯函数。

    每细分一个小节多出「子小节数 − 1」个正文小节，对账后每个最多承载 LEAF_BUDGET_MAX 字，由此
    算出要细分多少个；章节数余量按模型最多可能给出的子小节数留足，扩写后的总章数不会超过 limit。
    先拆规划篇幅最大的小节（预算已到单节上限、靠上调预算已经加不动），并在不同上级章节之间
    轮流取，避免只把某个章节拆得很细。
    """
    if not spec or low <= 0:
        return []
    room = limit - len(spec)
    missing = low - writable_plan_words(spec)["total"]
    if missing <= 0 or room < SPEC_EXPAND_CHILDREN:
        return []
    # 新增正文小节的承载量按单节预算上限的九成估：预算要落成「段数 × 每段字数」的整数，按满额估会
    # 差一点点——真实模型实测估 7 个小节时，对账后离下限只差 0.7%，白跑一趟
    per_leaf = int(LEAF_BUDGET_MAX * 0.9)
    splits = min(
        -(-missing // (per_leaf * (SPEC_EXPAND_CHILDREN - 1))),
        room // SPEC_EXPAND_MAX_CHILDREN,
    )
    candidates = splittable_leaf_ids(spec, depth)
    if len(candidates) <= splits:
        targets = candidates
    else:
        by_id = {str(node.get("node_id") or ""): node for node in spec}
        groups: dict[str, list[str]] = {}
        for node_id in candidates:
            groups.setdefault(node_id.rpartition(".")[0], []).append(node_id)
        for group in groups.values():
            group.sort(key=lambda item: (-node_budget_words(by_id[item]), item))
        targets = []
        # 各上级章节轮流取：每一轮每个上级章节各出一个，直到取够
        for round_index in range(max(len(group) for group in groups.values())):
            for key in sorted(groups):
                if round_index < len(groups[key]) and len(targets) < splits:
                    targets.append(groups[key][round_index])
            if len(targets) >= splits:
                break
    return [
        targets[index : index + SPEC_EXPAND_BATCH_NODES]
        for index in range(0, len(targets), SPEC_EXPAND_BATCH_NODES)
    ]


def parse_spec_expansion(payload: Any, valid_ids: set[str]) -> dict[str, list[dict[str, str]]]:
    """扩写结果归一：只认本次要求细分的小节；每个小节保留 2–4 个标题互不相同的子小节。

    不足两个子小节的小节不用（独生子小节会被下游脱独生逻辑并回去）；返回 {小节编号: [{title, summary}]}。
    """
    if isinstance(payload, dict):
        listed = (
            payload.get("expansion")
            or payload.get("items")
            or payload.get("sections")
            or payload.get("outline")
        )
        if isinstance(listed, list):
            payload = listed
        else:
            # 另一种常见写法：{小节编号: [子小节, …]}
            payload = [
                {"node_id": node_id, "children": children}
                for node_id, children in payload.items()
                if isinstance(children, list)
            ]
    if not isinstance(payload, list):
        return {}
    result: dict[str, list[dict[str, str]]] = {}
    for item in payload:
        if not isinstance(item, dict):
            continue
        node_id = str(item.get("node_id") or item.get("id") or "").strip()
        children_raw = item.get("children") or item.get("subsections") or item.get("subs")
        if node_id not in valid_ids or not isinstance(children_raw, list):
            continue
        children: list[dict[str, str]] = []
        seen: set[str] = set()
        for child in children_raw:
            if isinstance(child, str):
                child = {"title": child}
            if not isinstance(child, dict):
                continue
            title = _strip_numeric_title_prefix(str(child.get("title") or "").strip())[:200]
            key = _norm_match_key(title)
            if not key or key in seen:
                continue
            seen.add(key)
            children.append(
                {"title": title, "summary": str(child.get("summary") or "").strip()[:2_000]}
            )
            if len(children) >= SPEC_EXPAND_MAX_CHILDREN:
                break
        if len(children) >= SPEC_EXPAND_MIN_CHILDREN:
            result[node_id] = children
    return result


def _relabel_spec_ids(nodes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """按文档顺序与层级重新编号（与 normalize_outline 同一套计数规则），其余字段原样保留。"""
    result: list[dict[str, Any]] = []
    counts: list[int] = []
    for node in nodes:
        level = _clamp_level(node)
        counts = counts[:level]
        counts += [0] * (level - len(counts))
        counts[level - 1] += 1
        result.append(
            {**node, "level": level, "node_id": ".".join(str(item) for item in counts)}
        )
    return result


def merge_spec_expansion(
    spec: list[dict[str, Any]],
    expansions: dict[str, list[dict[str, str]]],
    *,
    limit: int = SPEC_PLAN_MAX_NODES,
) -> list[dict[str, Any]]:
    """把各小节的子小节插到该小节之后（层级 +1），重新编号；图表规划下移给子小节。

    被拆的小节从此是父章节，正文只是章首导语、不承载图，图表规划留在它身上会被机检提示
    「规划图落在了父章节」；按顺序分给各子小节。子小节的初始预算取原小节预算的平均值
    （随后由字数对账统一上调）。总章数以 limit 为界，放不下的扩写不并入。
    """
    nodes: list[dict[str, Any]] = []
    room = limit - len(spec)
    for node in spec:
        children = expansions.get(str(node.get("node_id") or "")) or []
        if not children or room < len(children):
            nodes.append(dict(node))
            continue
        charts = list(node.get("charts") or [])
        budget = node_budget_words(node) // len(children)
        level = _clamp_level(node) + 1
        nodes.append({**node, "charts": None})
        for index, child in enumerate(children):
            nodes.append(
                _set_node_budget(
                    {
                        "title": child["title"],
                        "level": level,
                        "summary": child.get("summary") or None,
                        "article_count": 2,
                        "text_count": 400,
                        "charts": [
                            chart for position, chart in enumerate(charts)
                            if position % len(children) == index
                        ] or None,
                    },
                    budget,
                )
            )
        room -= len(children)
    return _relabel_spec_ids(nodes)


def spec_expansion_user_prompt(
    batch: list[dict[str, Any]], *, spec: list[dict[str, Any]], analysis_json: str, requirements_text: str
) -> str:
    spec_by_id = {str(node.get("node_id") or ""): node for node in spec}
    lines: list[str] = []
    for node in batch:
        node_id = str(node.get("node_id") or "")
        pieces = node_id.split(".")
        ancestors = [
            str(spec_by_id.get(".".join(pieces[:size]), {}).get("title") or "")
            for size in range(1, len(pieces))
        ]
        lines.append(
            "- %s「%s」（规划约 %s）；所属：%s\n  内容要点：%s"
            % (
                node_id,
                node.get("title"),
                _format_words(node_budget_words(node)),
                " > ".join(item for item in ancestors if item) or "一级章节",
                str(node.get("summary") or "").strip()[:300] or "（无）",
            )
        )
    return (
        SPEC_EXPAND_USER_TEMPLATE.replace("__ANALYSIS_JSON__", analysis_json)
        .replace("__REQUIREMENTS_TEXT__", (requirements_text or "无")[:SPEC_EXPAND_CONTEXT_MAX_CHARS])
        .replace("__SECTION_LIST__", "\n".join(lines))
        .replace("__CHILDREN__", str(SPEC_EXPAND_CHILDREN))
    )


async def expand_spec_for_word_target(
    llm: "WizardLLM",
    spec: list[dict[str, Any]],
    *,
    analysis: dict[str, Any],
    requirements_text: str,
    generation_options: dict[str, Any] | None,
    report: SpecWordReport,
    seconds_left: float | None = None,
) -> tuple[list[dict[str, Any]], SpecWordReport]:
    """分段扩写：可写篇幅仍不足时，把正文小节分批细分（各批并行），再对账一次。

    只有「可写篇幅更大、评分项覆盖不变差」才替换；剩余时间不够、调用失败或超时都保留传入的大纲。
    seconds_left 是整体时间预算的剩余秒数（None＝不限时）。
    """
    bounds = word_target_bounds(generation_options)
    if not spec or bounds is None:
        return spec, report
    batches = plan_spec_expansion(
        spec, low=bounds[0], depth=_outline_depth_of(generation_options)
    )
    if not batches:
        return spec, report
    if seconds_left is not None and seconds_left < SPEC_EXPAND_TIME_RESERVE_SECONDS:
        logger.warning(
            "bid-wizard spec expansion skipped: %.0fs left of budget (needs %d)",
            seconds_left, SPEC_EXPAND_TIME_RESERVE_SECONDS,
        )
        return spec, report
    analysis_json = (
        json.dumps(analysis or {}, ensure_ascii=False)[:SPEC_EXPAND_CONTEXT_MAX_CHARS]
    )
    by_id = {str(node.get("node_id") or ""): node for node in spec}

    async def run_batch(batch: list[str]) -> dict[str, list[dict[str, str]]]:
        payload = await llm.generate_json(
            SPEC_EXPAND_SYSTEM_PROMPT,
            spec_expansion_user_prompt(
                [by_id[node_id] for node_id in batch if node_id in by_id],
                spec=spec,
                analysis_json=analysis_json,
                requirements_text=requirements_text,
            ),
        )
        return parse_spec_expansion(payload, set(batch))

    async def run_all() -> list[Any]:
        return await asyncio.gather(*(run_batch(batch) for batch in batches), return_exceptions=True)

    timeout = SPEC_EXPAND_MAX_SECONDS
    if seconds_left is not None:
        # 给调用方留出收尾时间：扩写超时后整体时间预算也已所剩无几，不能把已有的大纲一起拖超时
        timeout = min(timeout, seconds_left - 25)
    try:
        results = await asyncio.wait_for(run_all(), timeout=max(timeout, 1.0))
    except asyncio.TimeoutError:
        logger.warning(
            "bid-wizard spec expansion timed out after %.0fs (%d batches); keeping current", timeout, len(batches),
        )
        return spec, report
    expansions: dict[str, list[dict[str, str]]] = {}
    for batch, result in zip(batches, results):
        if isinstance(result, BaseException):
            logger.warning("bid-wizard spec expansion batch failed (%s): %s", ",".join(batch), result)
            continue
        expansions.update(result)
    if not expansions:
        return spec, report
    merged = merge_spec_expansion(spec, expansions)
    merged, merged_report = reconcile_spec_word_target(merged, generation_options)
    # 「调整前」仍记最初的可写篇幅，说明文字里的上调字数才是对用户有意义的数
    merged_report.before = dict(report.before)
    merged_report.llm_retried = report.llm_retried
    merged_report.expanded = len(expansions)
    current_uncovered = len(gate_blocking_scoring_items(spec, analysis))
    merged_uncovered = len(gate_blocking_scoring_items(merged, analysis))
    if (
        merged_report.after.get("total", 0) <= report.after.get("total", 0)
        or merged_uncovered > current_uncovered
    ):
        logger.warning(
            "bid-wizard spec expansion not better (plan %d -> %d, uncovered %d -> %d); keeping current",
            report.after.get("total", 0), merged_report.after.get("total", 0),
            current_uncovered, merged_uncovered,
        )
        return spec, report
    logger.info(
        "bid-wizard spec expansion adopted: %d sections split, nodes %d -> %d, plan %d -> %d",
        len(expansions), len(spec), len(merged),
        report.after.get("total", 0), merged_report.after.get("total", 0),
    )
    return merged, merged_report


_HEADING_LINE_RE = re.compile(r"^\s*#{1,6}\s+\S")


def sanitize_chapter_intro(body: str) -> str:
    """导语兜底：模型越界输出小节标题时，截断到首个标题行之前。

    成稿的重复来自"章级正文自带编号小节"；导语被截断后最多损失越界部分，
    保底不空——开篇即标题时剥标题行取首个非空自然段，仍空则原样返回交由
    上层空结果校验兜错。
    """
    lines = (body or "").splitlines()
    cut = next((i for i, line in enumerate(lines) if _HEADING_LINE_RE.match(line)), None)
    if cut is None:
        return (body or "").strip()
    kept = "\n".join(lines[:cut]).strip()
    if kept:
        return kept
    first_para: list[str] = []
    for line in lines:
        if _HEADING_LINE_RE.match(line):
            continue
        if line.strip():
            first_para.append(line)
        elif first_para:
            break
    return "\n".join(first_para).strip() or (body or "").strip()


def parse_chunk_refs(payload: Any, valid_doc_ids: set[str]) -> list[str]:
    """Validate "docId#no" refs from the selection LLM call."""
    refs: list[str] = []
    if isinstance(payload, dict):
        refs = [str(item) for item in (payload.get("chunks") or [])]
    elif isinstance(payload, list):
        refs = [str(item) for item in payload]
    result: list[str] = []
    seen: set[str] = set()
    for ref in refs:
        if "#" not in ref:
            continue
        doc_id, _, no = ref.partition("#")
        doc_id, no = doc_id.strip(), no.strip()
        if not doc_id or not no or doc_id not in valid_doc_ids:
            continue
        if not re.fullmatch(r"\d{1,3}", no):
            continue
        key = f"{doc_id}#{int(no)}"
        if key not in seen:
            seen.add(key)
            result.append(key)
    return result[:60]


def parse_chunk_ref_mapping(
    payload: Any, valid_doc_ids: set[str], node_ids: list[str]
) -> dict[str, list[str]]:
    mapping: dict[str, list[str]] = {node_id: [] for node_id in node_ids}
    raw = payload.get("mapping") if isinstance(payload, dict) else None
    if not isinstance(raw, dict):
        return mapping
    for node_id, refs in raw.items():
        key = str(node_id).strip()
        if key not in mapping or not isinstance(refs, list):
            continue
        mapping[key] = parse_chunk_refs({"chunks": refs}, valid_doc_ids)
    return mapping


# ------------------------------------------------------------------ llm helpers

# 2026-10-23 商务应标已屏蔽（GENERATION_PARTS_ENABLED 只放行 technical）：
# 素材补充建议同样只面向技术标，禁止把商务证明类材料建议回来。
WIZARD_ANALYSIS_EXTRA_INSTRUCTION = (
    "\n\n另外，请在输出的 JSON 对象中增加 suggested_materials 字段："
    '[{"name": "建议投标人补充上传的素材名称", "reason": "对应哪条招标要求/评分标准"}]，'
    "最多 8 项。编写内容固定为技术应标部分（商务应标已关闭），"
    "只建议编写技术标真正需要、且投标公司通常需要另行准备的材料"
    "（如技术方案与实施方案素材、交付与验收计划、项目班子人员的技术职称/证书、"
    "检测报告、厂家技术资料或技术授权、拟引用的技术标准规范等）；"
    "严禁建议任何商务标材料——营业执照、资质荣誉证书、财务报表/审计报告、"
    "纳税与社保证明、业绩合同/业绩证明、报价与商务条款响应/偏离类材料一律不得出现。"
)

# prompt 之外的第二道防线（2026-09-12 暗标假阳性同款教训：指令约束不能是唯一防线）：
# 名称命中商务关键词的建议项直接丢弃，防止模型漏看指令把商务材料又建议回来。
_BUSINESS_MATERIAL_KEYWORDS = (
    "营业执照",
    "资质",
    "财务",
    "审计",
    "纳税",
    "社保",
    "业绩",
    "报价",
    "商务",
    "开户",
    "征信",
    "荣誉",
    "信用证明",
    "保函",
    "保证金",
)


def _bound_suggested_materials(raw: Any) -> list[dict[str, str]]:
    if not isinstance(raw, list):
        return []
    items: list[dict[str, str]] = []
    for entry in raw:
        if len(items) >= 8:
            break
        if not isinstance(entry, dict):
            continue
        name = str(entry.get("name") or "").strip()[:100]
        if not name:
            continue
        if any(keyword in name for keyword in _BUSINESS_MATERIAL_KEYWORDS):
            continue
        items.append({"name": name, "reason": str(entry.get("reason") or "").strip()[:200]})
    return items


# 问卷侧的商务问题硬过滤（2026-10-23 需求问答仍问出商务问题：prompt 排除不是唯一防线，
# 与素材建议侧同款教训）。只看 question/why 正文，不看 topic——topic 是粗标签，
# 「资质」话题下的 ISO9001 质量体系证书属技术标内容，误杀面太大。
# 宽泛词（资质/业绩/偏离/荣誉）带技术语境豁免：「项目班子人员的技术资质/业绩」属技术标信息；
# 素材侧无此豁免（素材名即商务材料名）。
_BUSINESS_QUESTION_HARD_KEYWORDS = (
    "营业执照",
    "财务",
    "审计",
    "纳税",
    "社保",
    "报价",
    "价格",
    "商务",
    "开户",
    "征信",
    "保函",
    "保证金",
    "信用证明",
)
_BUSINESS_QUESTION_BROAD_KEYWORDS = ("资质", "业绩", "偏离", "荣誉")
_TECHNICAL_CONTEXT_RE = re.compile(
    "技术|人员|班子|项目经理|实施|方案|售后|培训|检测|授权|标准|规范|工期|验收|职称|体系|认证"
)


def is_business_question(question: dict[str, Any]) -> bool:
    """问卷问题是否属商务标范畴：question/why 正文命中即判商务（topic 粗标签不参与）。"""
    for field in ("question", "why"):
        text = str(question.get(field) or "")
        if any(keyword in text for keyword in _BUSINESS_QUESTION_HARD_KEYWORDS):
            return True
        if any(keyword in text for keyword in _BUSINESS_QUESTION_BROAD_KEYWORDS) and not _TECHNICAL_CONTEXT_RE.search(
            text
        ):
            return True
    return False


def filter_business_questions(questionnaire: dict[str, Any] | None) -> dict[str, Any] | None:
    """剔除问卷里的商务问题（纯函数）：新问卷在 normalize 收口，存量问卷在出参/下游渲染处兜底。"""
    if not isinstance(questionnaire, dict) or not isinstance(questionnaire.get("questions"), list):
        return questionnaire
    kept = [q for q in questionnaire["questions"] if not (isinstance(q, dict) and is_business_question(q))]
    return {**questionnaire, "questions": kept}


# ---- JSON 交互容错（2026-09-15 首轮问卷「模型输出不是合法 JSON」事故） ----

# 与 Spec 平级重试同口径：首次耗时 × 系数 ≥ 超时预算即跳过重试，防同步微任务超时把首轮一起丢掉
JSON_RETRY_TIME_FACTOR = 2.2
JSON_RETRY_ADDENDUM = (
    "\n\n【重要】你上一次的输出不是合法 JSON，已被丢弃。请严格只输出一个合法 JSON："
    "不要任何前后说明文字、不要代码块标记；字符串内的英文双引号必须写成 \\\"；"
    "不要尾逗号；确保所有括号闭合；控制总长度，宁可少几项也不要输出到一半被截断。"
)
_UNPARSEABLE_LOG_SNIPPET = 400


def _json_start_candidates(value: str) -> list[int]:
    """首个 '{' 与首个 '[' 的位置（存在者）。两种起点都要试：模型在 JSON 前写了带方括号的
    说明（"参考[1]…"）时先出现的是垃圾 '['，Spec 顶层是数组时先出现的 '{' 只是首个元素。"""
    return [index for index in (value.find("{"), value.find("[")) if index >= 0]


def parse_json_payload_tolerant(text: str) -> Any | None:
    """V1 parse_json_payload 之上再补一层 raw_decode：忽略首个完整 JSON 值之后的尾随文字。

    V1 的括号切片取全文最后一个 '}'，模型在 JSON 后追加说明（含花括号/方括号）时会切进垃圾；
    raw_decode 只取从起点开始的第一个完整值。两种起点都试、取覆盖最长者（见 _json_start_candidates）。
    V1 文件保持零改动，这里包一层。
    """
    parsed = parse_json_payload(text)
    if parsed is not None:
        return parsed
    value = strip_code_fence((text or "").strip())
    decoder = json.JSONDecoder()
    best: tuple[int, Any] | None = None
    for start in _json_start_candidates(value):
        try:
            candidate, end = decoder.raw_decode(value, start)
        except ValueError:
            continue
        if isinstance(candidate, (dict, list)) and (best is None or end - start > best[0]):
            best = (end - start, candidate)
    return best[1] if best else None


def _salvage_from(value: str) -> str | None:
    """从 value[0]（须为 '{' 或 '['）起扫描，返回可被 json.loads 的最长完整前缀文本。"""
    pairs = {"{": "}", "[": "]"}
    stack: list[str] = []
    cut_points: list[tuple[int, list[str]]] = []
    in_string = False
    escaped = False
    for index, char in enumerate(value):
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
        elif char in pairs:
            stack.append(char)
        elif char in ("}", "]"):
            if not stack or pairs[stack[-1]] != char:
                break  # 结构已乱，后面不可信；仍可用此前记下的切点
            stack.pop()
            # 只在「根闭合」或「元素直接在数组里闭合」处记切点（数组栈深 ≤2：顶层数组 /
            # 顶层对象内的数组）；节点内部子容器（如 charts 数组）闭合不算，免得救出残缺节点
            if not stack or (len(stack) <= 2 and stack[-1] == "["):
                cut_points.append((index + 1, list(stack)))
    for end, snapshot in reversed(cut_points):
        candidate = value[:end].rstrip()
        if candidate.endswith(","):
            candidate = candidate[:-1]
        candidate += "".join(pairs[opener] for opener in reversed(snapshot))
        try:
            json.loads(candidate)
        except ValueError:
            continue
        return candidate
    return None


def salvage_truncated_json(text: str) -> Any | None:
    """救援被截断的 JSON：保留已完整闭合的元素、补齐未闭合括号。

    面向本模块的顶层形态——`{"questions": [ {…}, {…}, {"topic": "…`、`[ {…}, {…}, {"title": "…`
    与 `{"basic": {…}, "scoring": [ {…}, {…`（招标要素）。按字符扫描跟踪字符串/转义与括号栈，
    元素在栈深 ≤2 处闭合即记可切点；从最后一个可切点往前试：切掉未完成尾巴、去尾逗号、
    按栈补闭合。两种起点都试、取救出文本最长者；首个元素都没完整时返回 None。有损但优于整轮报错。
    """
    value = strip_code_fence((text or "").strip())
    best: str | None = None
    for start in _json_start_candidates(value):
        candidate = _salvage_from(value[start:])
        if candidate is not None and (best is None or len(candidate) > len(best)):
            best = candidate
    if best is None:
        return None
    parsed = json.loads(best)
    return parsed if isinstance(parsed, (dict, list)) else None


def _log_unparseable_llm_output(label: str, text: str, response: Any, elapsed: float) -> None:
    usage = getattr(response, "usage", None)
    completion_tokens = getattr(usage, "completion_tokens", None) if usage is not None else None
    thinking = getattr(response, "thinking", None)
    stripped = strip_code_fence((text or "").strip())
    try:
        json.loads(stripped)
        decode_hint = "loads ok?!"
    except json.JSONDecodeError as exc:
        lo, hi = max(0, exc.pos - 120), min(len(stripped), exc.pos + 60)
        decode_hint = f"{exc.msg} at {exc.pos}/{len(stripped)} …{stripped[lo:hi]!r}…"
    except ValueError as exc:
        decode_hint = str(exc)
    logger.warning(
        "bid_wizard llm output not JSON (%s): %.1fs len=%d completion_tokens=%s thinking_len=%s "
        "fence=%s decode=%s HEAD=%r TAIL=%r",
        label,
        elapsed,
        len(text),
        completion_tokens,
        len(thinking) if isinstance(thinking, str) else None,
        text.lstrip().startswith("```"),
        decode_hint,
        text[:_UNPARSEABLE_LOG_SNIPPET],
        text[-_UNPARSEABLE_LOG_SNIPPET:],
    )


class WizardLLM:
    """Thin instrumented client wrapper shared by sync and celery flows."""

    def __init__(self, *, timeout: float = 180.0) -> None:
        self.timeout = timeout
        self.client = instrument_llm_client(create_llm_client(timeout=timeout))

    async def _generate_response(self, system_prompt: str, user_prompt: str) -> Any:
        from mini_agent.schema import Message

        messages = [
            Message(role="system", content=system_prompt),
            Message(role="user", content=user_prompt),
        ]
        return await self.client.generate(messages=messages)

    async def generate(self, system_prompt: str, user_prompt: str) -> str:
        response = await self._generate_response(system_prompt, user_prompt)
        return str(getattr(response, "content", "") or "").strip()

    async def generate_json(self, system_prompt: str, user_prompt: str) -> Any:
        """JSON 交互：解析失败先重试一次，再救援截断片段，最后才向用户报错。

        模型输出偶发不可解析（同一输入复跑通常正常，2026-09-15 首轮问卷实证），
        以前这里直接 RuntimeError 且原文不留痕，用户只能手动重试。现在：
        ① 首次不可解析 → WARNING 记录长度/首尾/usage（下次事故可定因）；
        ② 时间预算允许（首次耗时 × JSON_RETRY_TIME_FACTOR < timeout）→ 带纠正语重试一次；
        ③ 仍不可解析 → salvage_truncated_json 救援截断输出（保留已完整的元素）；
        ④ 都不行才抛「模型输出不是合法 JSON，请重试」。
        """
        started = time.monotonic()
        first = await self._generate_response(system_prompt, user_prompt)
        first_text = str(getattr(first, "content", "") or "").strip()
        parsed = parse_json_payload_tolerant(first_text)
        if parsed is not None:
            return parsed
        elapsed = time.monotonic() - started
        _log_unparseable_llm_output("first", first_text, first, elapsed)

        retry_text = ""
        if elapsed * JSON_RETRY_TIME_FACTOR < self.timeout:
            retry_started = time.monotonic()
            retry = await self._generate_response(system_prompt, user_prompt + JSON_RETRY_ADDENDUM)
            retry_text = str(getattr(retry, "content", "") or "").strip()
            parsed = parse_json_payload_tolerant(retry_text)
            if parsed is not None:
                logger.info(
                    "bid_wizard llm json retry succeeded: retry=%.1fs first_len=%d retry_len=%d",
                    time.monotonic() - retry_started, len(first_text), len(retry_text),
                )
                return parsed
            _log_unparseable_llm_output("retry", retry_text, retry, time.monotonic() - retry_started)
        else:
            logger.warning(
                "bid_wizard llm json retry skipped: first call %.1fs × %.1f ≥ timeout %.0fs",
                elapsed, JSON_RETRY_TIME_FACTOR, self.timeout,
            )

        for label, text in (("retry", retry_text), ("first", first_text)):
            salvaged = salvage_truncated_json(text)
            if salvaged is not None:
                logger.warning(
                    "bid_wizard llm json salvaged from %s output (len=%d): kept a complete prefix",
                    label, len(text),
                )
                return salvaged
        raise RuntimeError("模型输出不是合法 JSON，请重试")


async def analyze_tender(llm: WizardLLM, tender_markdown: str) -> dict[str, Any]:
    """招标要素提取（复用 V1 tender_analysis 的 prompt 与口径）。

    向导侧在 user prompt 末尾追加 instructed 字段 suggested_materials
    （§4.2：AI 解读招标文件后建议补充哪些素材），V1 内核 prompt 保持零改动；
    _bound_analysis 是字段白名单，该字段从原始输出单独提取归一。
    """
    tender_text = (tender_markdown or "")[:ANALYSIS_CONTEXT_MAX_CHARS]
    if len(tender_markdown or "") > ANALYSIS_CONTEXT_MAX_CHARS:
        tender_text += "\n…（后文已截断）"
    user_prompt = (ANALYSIS_USER_TEMPLATE + WIZARD_ANALYSIS_EXTRA_INSTRUCTION).replace(
        "__TENDER_TEXT__", tender_text
    )
    raw = await llm.generate_json(ANALYSIS_SYSTEM_PROMPT, user_prompt)
    if not isinstance(raw, dict):
        raise RuntimeError("招标要素提取结果不是 JSON 对象")
    analysis = _bound_analysis(raw)
    analysis["suggested_materials"] = _bound_suggested_materials(raw.get("suggested_materials"))
    return analysis


async def generate_questionnaire(
    llm: WizardLLM,
    *,
    analysis: dict[str, Any],
    material_index_text: str,
    generation_options: dict[str, Any] | None = None,
) -> dict[str, Any]:
    user_prompt = (
        QUESTIONNAIRE_USER_TEMPLATE.replace(
            "__ANALYSIS_JSON__", json.dumps(analysis, ensure_ascii=False)[:ANALYSIS_JSON_MAX_CHARS]
        )
        .replace("__MATERIAL_INDEX__", material_index_text or "（无素材）")
        .replace("__SCOPE_CONSTRAINTS__", build_questionnaire_scope_text(generation_options))
    )
    payload = await llm.generate_json(QUESTIONNAIRE_SYSTEM_PROMPT, user_prompt)
    questionnaire = normalize_questionnaire(payload)
    if not questionnaire["questions"]:
        raise RuntimeError("问卷生成结果为空，请重试")
    return questionnaire


ROUND_SYSTEM_PROMPT = (
    "你是资深投标文件专家，正在主持一场针对投标编写需求的多轮追问（grill-me 式）："
    "用户刚补充了新素材或完成了作答。由你判断是否需要新一轮提问："
    "只问当前仍缺失或会实质影响标书质量、必须确认的信息；若已确认的需求加上素材足以支撑编写，"
    "就返回空列表表示追问可以结束。"
    "本次投标编写仅面向技术应标部分（商务应标已关闭）：严禁追问资质证书、业绩证明、"
    "财务报表、纳税社保证明、报价与商务条款等商务内容。"
    "只输出一个合法 JSON 对象，不要输出任何其他文字或代码块标记。"
)

ROUND_USER_TEMPLATE = """## 招标要素
__ANALYSIS_JSON__

## 当前编写需求（已确认问答；[已补充素材] 表示用户刚为此问题补充了新素材）
__REQUIREMENTS_TEXT__

## 检查范围（用户设定的生成内容，优先级高于下方通用规则）
__SCOPE_CONSTRAINTS__

## 公司素材索引（编号｜标题｜摘要｜关键词；已包含新补充素材）
__MATERIAL_INDEX__

## 已问过的问题（不要重复提问）
__EXISTING_QUESTIONS__

请输出新一轮问题 JSON（若判断无需追问，输出 {"questions": []}）：

{"questions": [
  {"topic": "主题（技术/人员/交付/其他）",
   "question": "向投标人提出的问题，一句话",
   "why": "为什么需要这个信息（与招标要求的关联）",
   "suggested_answer": "建议答案：优先采用素材索引中的真实事实（特别是新补充的素材），注明来源；素材中没有则留空字符串",
   "source": "素材依据（如 '素材名#3'），推断时填 '推断'",
   "inferred": false}
]}

规则：
1. 是否追问由你判断：已确认的需求加上素材足以支撑标书编写时，返回空列表，不要为了凑数提问；
2. 需要追问时输出 1-8 题，且都必须落在「检查范围」内，聚焦两类：标记[已补充素材]的问题若新素材已能回答，改问确认式问题（如「证书编号是否为 XX、有效期至 XX？」）并把素材中提取的具体事实写入 suggested_answer 与 source；
3. 新素材仍回答不了的，换更具体的角度继续追问，不要原样重复已问过的问题；
4. 已回答、已采纳、与素材无关或超出「检查范围」的问题不再问；
5. 素材没有依据的建议答案必须 inferred=true；严禁在答案里虚构公司资质、业绩、人员与数据。"""


def render_existing_questions_text(questionnaire: dict[str, Any] | None) -> str:
    """Render 已有问题清单（含作答状态）供新一轮 prompt 去重。"""
    action_labels = {
        "answered": "已自定义回答",
        "adopted": "已采纳建议",
        "skipped": "已跳过",
        "supplemented": "已补充素材",
    }
    lines: list[str] = []
    for question in (questionnaire or {}).get("questions") or []:
        if not isinstance(question, dict):
            continue
        label = action_labels.get(str(question.get("action") or ""), "未回答")
        text = str(question.get("question") or "")[:200]
        lines.append(f"- [{question.get('topic') or '其他'}] {text}（{label}）")
    return "\n".join(lines)[:SPEC_CONTEXT_MAX_CHARS]


async def generate_questionnaire_round(
    llm: WizardLLM,
    *,
    analysis: dict[str, Any],
    requirements_text: str,
    material_index_text: str,
    existing_questions_text: str,
    generation_options: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """再次检查/自动追问（多轮）：AI 判断是否需要新一轮；空列表=需求已充分、追问结束。"""
    user_prompt = (
        ROUND_USER_TEMPLATE.replace(
            "__ANALYSIS_JSON__", json.dumps(analysis, ensure_ascii=False)[:ANALYSIS_JSON_MAX_CHARS]
        )
        .replace("__REQUIREMENTS_TEXT__", (requirements_text or "无")[:SPEC_CONTEXT_MAX_CHARS])
        .replace("__SCOPE_CONSTRAINTS__", build_questionnaire_scope_text(generation_options))
        .replace("__MATERIAL_INDEX__", material_index_text or "（无素材）")
        .replace("__EXISTING_QUESTIONS__", existing_questions_text or "（无）")
    )
    payload = await llm.generate_json(ROUND_SYSTEM_PROMPT, user_prompt)
    return normalize_questionnaire(payload)


async def _generate_spec_once(
    llm: WizardLLM,
    user_prompt: str,
    *,
    protected_keys: Sequence[str] = (),
    report: SpecFitReport | None = None,
) -> list[dict[str, Any]]:
    payload = await llm.generate_json(SPEC_SYSTEM_PROMPT, user_prompt)
    nodes = payload if isinstance(payload, list) else payload.get("outline") if isinstance(payload, dict) else None
    # 超上限先取舍再归一——normalize_spec 内部的 V1 内核会按位置截尾（fit_spec_nodes_to_limit）
    fitted = fit_spec_nodes_to_limit(
        nodes if isinstance(nodes, list) else [], protected_keys=protected_keys, report=report
    )
    return normalize_spec(fitted)


async def generate_spec(
    llm: WizardLLM,
    *,
    analysis: dict[str, Any],
    requirements_text: str,
    material_index_text: str,
    generation_options: dict[str, Any] | None = None,
    time_budget_seconds: float | None = None,
    toc_reference_text: str = "",
    report: SpecFitReport | None = None,
) -> list[dict[str, Any]]:
    """Spec 生成；首轮平级劣化（见 is_flat_degraded_spec）且时间预算够时带纠正指令重试一次。

    重试结果只有真正多级时才替换首轮；重试仍平级或抛错都保留首轮可用结果（用户可手工/AI 修订）。
    toc_reference_text（23 号 O7）：历史标书目录参照块（build_toc_reference_block 产物），
    为空时占位替换为空串、模板行为与存量一致；注入后 is_flat_degraded_spec 劣化判据照常生效。
    report（出参，可选）：最终采纳那一轮的超上限取舍记录（被去掉的章节），供接口层告知用户。
    """
    pass_cap = spec_pass_node_cap(generation_options)
    user_prompt = (
        SPEC_USER_TEMPLATE.replace(
            "__ANALYSIS_JSON__", json.dumps(analysis, ensure_ascii=False)[:ANALYSIS_JSON_MAX_CHARS]
        )
        .replace("__REQUIREMENTS_TEXT__", (requirements_text or "无")[:SPEC_CONTEXT_MAX_CHARS])
        .replace("__GENERATION_CONSTRAINTS__", build_generation_constraints_text(generation_options))
        .replace("__MATERIAL_INDEX__", material_index_text or "（无素材）")
        .replace("__TOC_REFERENCE__", toc_reference_text or "")
        .replace("__MAX_NODES__", str(pass_cap))
        .replace("__OUTLINE_DEPTH__", str(_outline_depth_of(generation_options)))
    )
    started = time.monotonic()
    # 每一轮各自记取舍，最终采纳哪一轮就用哪一轮的记录
    protected_keys = scoring_protection_keys(analysis)

    async def run_pass(prompt: str) -> tuple[list[dict[str, Any]], SpecFitReport]:
        pass_report = SpecFitReport()
        spec = await _generate_spec_once(llm, prompt, protected_keys=protected_keys, report=pass_report)
        return spec, pass_report

    spec, fit_report = await run_pass(user_prompt)
    if not spec:
        raise RuntimeError("Spec 生成结果为空，请重试")
    if is_flat_degraded_spec(spec):
        elapsed = time.monotonic() - started
        if time_budget_seconds is not None and elapsed * _SPEC_RETRY_BUDGET_FACTOR >= time_budget_seconds:
            logger.warning(
                "bid-wizard spec is flat (%d nodes, all level=1) but first pass used %.0fs of %.0fs budget; skip retry",
                len(spec), elapsed, time_budget_seconds,
            )
        else:
            logger.warning("bid-wizard spec is flat (%d nodes, all level=1); retrying once with correction", len(spec))
            try:
                retried, retried_report = await run_pass(
                    user_prompt + SPEC_FLAT_RETRY_ADDENDUM.replace("__FLAT_COUNT__", str(len(spec)))
                )
            except Exception as exc:  # 重试失败不能丢掉首轮可用结果
                logger.warning("bid-wizard spec flat-retry failed, keeping first pass: %s", exc)
                retried, retried_report = [], fit_report
            if retried and not is_flat_degraded_spec(retried):
                spec, fit_report = retried, retried_report
            elif retried:
                logger.warning("bid-wizard spec flat-retry still flat (%d nodes); keeping first pass", len(retried))
    # 评分覆盖重试（2026-10-25 复盘轮）：技术类评分项零响应时点名漏项重试一次
    # （confirm 侧还有硬门禁兜底；此处先自动补救，多数情况用户无感）。重试更优才替换。
    scoring_items = scoring_items_of(analysis)
    if scoring_items:
        uncovered = gate_blocking_scoring_items(spec, analysis)
        if uncovered:
            elapsed = time.monotonic() - started
            if time_budget_seconds is not None and elapsed * _SPEC_RETRY_BUDGET_FACTOR >= time_budget_seconds:
                logger.warning(
                    "bid-wizard spec uncovered scoring items (%s) but first pass used %.0fs of %.0fs budget; skip retry",
                    "、".join(item["title"] for item in uncovered)[:120], elapsed, time_budget_seconds,
                )
            else:
                logger.warning(
                    "bid-wizard spec misses scoring coverage (%s); retrying once",
                    "、".join(item["title"] for item in uncovered)[:120],
                )
                items_text = "\n".join(
                    "- %s（%s）：%s" % (item["title"], item.get("weight") or "?", (item.get("criteria") or "")[:120])
                    for item in uncovered[:10]
                )
                try:
                    retried, retried_report = await run_pass(
                        user_prompt + _SPEC_COVERAGE_RETRY_ADDENDUM.replace("__UNCOVERED_ITEMS__", items_text)
                    )
                except Exception as exc:
                    logger.warning("bid-wizard spec coverage-retry failed, keeping first pass: %s", exc)
                    retried, retried_report = [], fit_report
                if retried and len(gate_blocking_scoring_items(retried, analysis)) < len(uncovered):
                    spec, fit_report = retried, retried_report
                elif retried:
                    logger.warning(
                        "bid-wizard spec coverage-retry not better (%d -> %d uncovered); keeping first pass",
                        len(uncovered), len(gate_blocking_scoring_items(retried, analysis)),
                    )
    # 目录深度纠偏（2026-11-19 用户实测：选 5 级仍生成 2-3 级）：用户明确选了比默认更深的
    # 层级（≥5）但首轮差两级以上时，点名层级要求重试一次；默认 4 级沿用历史行为不强制
    # （目标语义措辞已在 prompt 里引导），避免全民双倍 LLM 调用。
    # 先脱「独生章节」（同日用户反馈：某层级只有自己一个节点不符合标书目录要求）再测深度。
    spec = merge_single_child_spec(spec)
    target_depth = _outline_depth_of(generation_options)
    if target_depth >= 5 and spec and spec_max_level(spec) < target_depth - 1:
        first_max = spec_max_level(spec)
        elapsed = time.monotonic() - started
        if time_budget_seconds is not None and elapsed * _SPEC_RETRY_BUDGET_FACTOR >= time_budget_seconds:
            logger.warning(
                "bid-wizard spec shallow (max level %d < target %d) but %.0fs of %.0fs budget used; skip retry",
                first_max, target_depth, elapsed, time_budget_seconds,
            )
        else:
            logger.warning(
                "bid-wizard spec shallow (max level %d < target %d); retrying once with depth correction",
                first_max, target_depth,
            )
            depth_addendum = (
                "\n\n## 上一次输出层级不足，必须修正后重新输出\n"
                f"上一次的大纲最多只组织到第 {first_max} 级，但「生成要求」的目录层数为 {target_depth} 级"
                f"（{_outline_chain_text(target_depth)}）——这是目标深度而非上限：请把各一级大章下的主要"
                f"内容分支逐级细分到第 {target_depth} 级（仅内容确实单一的小节可提前收叶），"
                "章节总数与总字数区间、其余规则不变。"
            )
            try:
                candidate, retried_report = await run_pass(user_prompt + depth_addendum)
                retried = merge_single_child_spec(candidate)
            except Exception as exc:  # 重试失败保留首轮
                logger.warning("bid-wizard spec depth-retry failed, keeping first pass: %s", exc)
                retried, retried_report = [], fit_report
            if retried and spec_max_level(retried) > first_max:
                spec, fit_report = retried, retried_report
            elif retried:
                logger.warning(
                    "bid-wizard spec depth-retry not deeper (%d -> %d); keeping first pass",
                    first_max, spec_max_level(retried),
                )
    # 字数对账（2026-12-09 生产复盘：要求 100 万字的大纲只规划出 32 万字，确认前没有任何提示）：
    # 先由代码把正文小节预算按同一倍数上调到要求区间（零 LLM）；仍不足且章节数还有余量时，
    # 点名可写篇幅与目标让模型重排一次，重排结果只有「篇幅更大且结构不劣」才替换。
    spec, word_report = reconcile_spec_word_target(spec, generation_options)
    # 重排是整份重写，装不下比单次生成的章数上限更多的章节：当前章数已不少于它时重排只会更少，直接跳过
    if word_report.short and len(spec) < pass_cap:
        elapsed = time.monotonic() - started
        if time_budget_seconds is not None and elapsed * _SPEC_RETRY_BUDGET_FACTOR >= time_budget_seconds:
            logger.warning(
                "bid-wizard spec word plan short (%d < %d) but %.0fs of %.0fs budget used; skip retry",
                word_report.after.get("total", 0), word_report.low, elapsed, time_budget_seconds,
            )
        else:
            logger.warning(
                "bid-wizard spec word plan short (%d < %d); retrying once with more leaf sections",
                word_report.after.get("total", 0), word_report.low,
            )
            word_addendum = (
                _SPEC_WORD_RETRY_ADDENDUM.replace(
                    "__LEAF_WORDS__", f"{int(word_report.before.get('leaf_words') or 0):,}"
                )
                .replace("__LOW__", f"{word_report.low:,}")
                .replace("__HIGH__", f"{word_report.high:,}")
                .replace("__MAX_NODES__", str(pass_cap))
            )
            try:
                # 重排不得突破单次生成的章数上限（真实模型实测：只说「增加正文小节」会把 54 章的大纲
                # 膨胀到 119 章，撰写耗时与费用翻倍）——超出部分按既有取舍规则处理，本次新增的
                # 章节先让位。规划上限放宽到 500 章后多出来的篇幅由随后的分段扩写补齐。
                retried_report = SpecFitReport()
                payload = await llm.generate_json(SPEC_SYSTEM_PROMPT, user_prompt + word_addendum)
                nodes = (
                    payload if isinstance(payload, list)
                    else payload.get("outline") if isinstance(payload, dict)
                    else None
                )
                current_keys = {_spec_node_title_key(node) for node in spec}
                retried = normalize_spec(
                    fit_spec_nodes_to_limit(
                        nodes if isinstance(nodes, list) else [],
                        protected_keys=protected_keys,
                        is_added=lambda raw: _spec_node_title_key(raw) not in current_keys,
                        report=retried_report,
                        limit=pass_cap,
                    )
                )
                retried, retried_word = reconcile_spec_word_target(
                    merge_single_child_spec(retried), generation_options
                )
            except Exception as exc:  # 重试失败保留首轮
                logger.warning("bid-wizard spec word-retry failed, keeping current: %s", exc)
            else:
                current_uncovered = len(gate_blocking_scoring_items(spec, analysis))
                retried_uncovered = len(gate_blocking_scoring_items(retried, analysis))
                if (
                    retried
                    and retried_word.after.get("total", 0) > word_report.after.get("total", 0)
                    and not is_flat_degraded_spec(retried)
                    and retried_uncovered <= current_uncovered
                    and spec_max_level(retried) >= spec_max_level(spec)
                ):
                    logger.info(
                        "bid-wizard spec word-retry adopted: leaf words %d -> %d, nodes %d -> %d",
                        word_report.after.get("leaf_words", 0), retried_word.after.get("leaf_words", 0),
                        len(spec), len(retried),
                    )
                    spec, fit_report, word_report = retried, retried_report, retried_word
                    word_report.llm_retried = True
                elif retried:
                    logger.warning(
                        "bid-wizard spec word-retry not better (plan %d -> %d, flat=%s, uncovered %d -> %d, "
                        "max level %d -> %d); keeping current",
                        word_report.after.get("total", 0), retried_word.after.get("total", 0),
                        is_flat_degraded_spec(retried), current_uncovered, retried_uncovered,
                        spec_max_level(spec), spec_max_level(retried),
                    )
    # 分段扩写（2026-12-09 章节上限扩到 500）：重排后仍不足、章节数未到规划上限时，把小节分批
    # 细分（各批并行）。整体时间预算由调用方给出；剩余时间不够就不做，已有的大纲照常返回。
    if word_report.short:
        elapsed = time.monotonic() - started
        try:
            spec, word_report = await expand_spec_for_word_target(
                llm,
                spec,
                analysis=analysis,
                requirements_text=requirements_text,
                generation_options=generation_options,
                report=word_report,
                seconds_left=None if time_budget_seconds is None else time_budget_seconds - elapsed,
            )
        except Exception as exc:  # 扩写是锦上添花，失败不能丢掉已可用的大纲
            logger.warning("bid-wizard spec expansion failed, keeping current: %s", exc)
    if fit_report.dropped_titles:
        logger.warning(
            "bid-wizard spec exceeded %d nodes by %d; dropped %s",
            OUTLINE_MAX_NODES, fit_report.overflow, "、".join(fit_report.dropped_titles)[:300],
        )
    if report is not None:
        report.adopt(fit_report)
        report.word_notice = word_report.notice
        report.word = word_report
    return apply_generation_options_to_spec(spec, generation_options)


def revise_spec_context(current_spec: list[dict[str, Any]]) -> str:
    """AI 修改的「当前大纲」上下文：完整 JSON；超预算抛 ValueError（文案可直接给用户）。

    修订是整份重写协议——模型看不到的章节带不回来，喂半份大纲等于默许它丢章节
    （2026-11-25 生产工单：被截掉的 6 个节点每次修订都被模型凭印象重写）。
    """
    text = json.dumps(current_spec, ensure_ascii=False)
    if len(text) > REVISE_SPEC_CONTEXT_MAX_CHARS:
        raise ValueError(revise_spec_too_large_message())
    return text


def revise_quota_note(current_spec: list[dict[str, Any]]) -> str:
    """大纲离章节上限不远时给模型的配额说明；余量充足时返回空串（prompt 不变）。

    真实模型实测：措辞里写「把相近的现有小节合并」，模型在名额够用的情况下也主动重组了
    6 个原有小节——修订不该动用户没要求动的结构，所以合并只能是名额不够时的最后手段。
    """
    if OUTLINE_MAX_NODES - len(current_spec) > REVISE_QUOTA_NOTE_HEADROOM:
        return ""
    return (
        "\n章节配额（系统限制）：当前大纲共 %d 个章节，上限 %d 个——修订后的章节总数不得超过 %d 个。"
        "现有章节尽量原样保留、保持原有结构；新增内容每个主题只设一个章节，不要为新章节展开子小节。"
        "只有按此仍会超出上限时，才把内容相近的现有同级小节合并成一个章节（合并后的章节摘要须完整"
        "吸收被合并小节的要点，不得丢失内容）；不得直接删除现有章节。\n"
        % (len(current_spec), OUTLINE_MAX_NODES, OUTLINE_MAX_NODES)
    )


def revise_scoring_note(current_spec: list[dict[str, Any]], analysis: dict[str, Any] | None) -> str:
    """评分台账里尚未被大纲响应的技术评分项，提醒模型原样点名。

    覆盖判定是字面匹配（章节标题/摘要里出现评分项原文）。生成提示词的规则 7 早就要求
    「标题照抄台账原文不得改写」，修订提示词里却没有——真实模型实测：让它补「响应文件制作」
    的章节，它起名「响应文件编制…」，章节补上了门禁却照样拦。不设满额条件：任何大纲上
    让模型补评分项章节都可能改写名称。已响应的评分项不提，免得模型重复补章。
    """
    missing = [
        item["title"]
        for item in uncovered_scoring_items(current_spec, scoring_items_of(analysis))
    ]
    if not missing:
        return ""
    return (
        "\n\n尚未被大纲响应的技术评分项（如本次指令涉及，请为它们各安排一个章节，并在章节标题或摘要末尾"
        "原样写出评分项名称——格式「响应得分点：<评分项名称>」，名称须与下例逐字一致，不得改写）：\n"
        + "\n".join("- 响应得分点：%s" % title for title in missing[:15])
    )


def _spec_node_title_key(node: dict[str, Any]) -> str:
    """节点标题的匹配键（去编号前缀、去空白标点）——用于认出修订输出里的原有章节。"""
    return _norm_match_key(_strip_numeric_title_prefix(str(node.get("title") or "").strip()))


async def revise_spec(
    llm: WizardLLM,
    *,
    current_spec: list[dict[str, Any]],
    instruction: str,
    generation_options: dict[str, Any] | None = None,
    analysis: dict[str, Any] | None = None,
    report: SpecFitReport | None = None,
) -> list[dict[str, Any]]:
    """按自然语言指令修订大纲（整份重写）。analysis 用于取舍时保护响应评分项的章节；
    report（出参，可选）记录：修订结果超上限时被去掉的章节、不再独立成章的原有章节。"""
    user_prompt = (
        REVISE_USER_TEMPLATE.replace("__CURRENT_SPEC__", revise_spec_context(current_spec))
        .replace("__GENERATION_CONSTRAINTS__", build_generation_constraints_text(generation_options))
        .replace("__QUOTA_NOTE__", revise_quota_note(current_spec))
        # 评分项提醒紧跟用户指令，文本自带前后的换行；没有时提示词与加入该提醒之前逐字节一致
        .replace(
            "__INSTRUCTION__",
            (instruction or "").strip()[:2_000] + revise_scoring_note(current_spec, analysis),
        )
    )
    payload = await llm.generate_json(REVISE_SYSTEM_PROMPT, user_prompt)
    nodes = payload if isinstance(payload, list) else payload.get("outline") if isinstance(payload, dict) else None
    # 超上限先取舍再归一（同生成）：满额大纲上新增的章节若交给 V1 内核截尾会被整段丢掉
    current_title_keys = {_spec_node_title_key(node) for node in current_spec}
    fitted = fit_spec_nodes_to_limit(
        nodes if isinstance(nodes, list) else [],
        protected_keys=scoring_protection_keys(analysis),
        is_added=lambda raw: _spec_node_title_key(raw) not in current_title_keys,
        report=report,
    )
    spec = normalize_spec(fitted)
    if not spec:
        raise RuntimeError("Spec 修订结果为空，请重试")
    # AI 修订同样脱「独生章节」（2026-11-19）：修订指令容易产生单节点层级
    spec = merge_single_child_spec(spec)
    # 字数对账（代码上调正文小节预算，不追加模型调用）：修订后的大纲仍须满足用户的字数要求
    spec, word_report = reconcile_spec_word_target(spec, generation_options)
    if report is not None:
        # 系统取舍已去掉的不再重复报（取舍说明里已点名）
        dropped_keys = {_norm_match_key(title) for title in report.dropped_titles}
        report.merged_titles = [
            title for title in revise_merged_titles(current_spec, spec)
            if _norm_match_key(title) not in dropped_keys
        ]
        report.word_notice = word_report.notice
        report.word = word_report
    return apply_generation_options_to_spec(spec, generation_options)


async def answer_sidebar_question(
    llm: WizardLLM,
    *,
    question: str,
    analysis: dict[str, Any],
    requirements_text: str,
    material_index_text: str,
) -> str:
    """追问侧栏（决策 32a）：基于招标要素+已确认需求+素材索引回答用户自由提问。"""
    system_prompt = (
        "你是资深投标编写顾问。请基于给定的招标要素、已确认的编写需求与公司素材索引，"
        "回答用户关于本次投标的提问。优先引用素材索引中的真实内容（可注明出处素材名），"
        "素材与需求未覆盖的部分如实说明并给出建议写法。"
        "本工具仅编写技术应标部分（商务应标已关闭）：涉及商务标内容（资质证书、业绩证明、"
        "财务报表、报价、商务条款等）的提问，如实说明该部分不在工具生成范围内、建议用户线下编制，"
        "不要代为展开商务内容。回答用中文，500 字以内，不要编造事实。"
    )
    user_prompt = (
        f"招标要素：\n{json.dumps(analysis or {}, ensure_ascii=False)[:ANALYSIS_JSON_MAX_CHARS]}\n\n"
        f"已确认的编写需求：\n{(requirements_text or '无')[:SPEC_CONTEXT_MAX_CHARS]}\n\n"
        f"素材索引：\n{material_index_text or '（无素材）'}\n\n"
        f"用户提问：{(question or '').strip()[:2_000]}"
    )
    answer = await llm.generate(system_prompt, user_prompt)
    if not answer:
        raise RuntimeError("AI 未能回答该问题，请换个问法重试")
    return answer[:4_000]


# ------------------------------------------------------- material index io


def material_dir(workspace_path: Path, wizard_id: str, document_id: str) -> Path:
    return Path(workspace_path) / "bid-wizard" / wizard_id / "materials" / document_id


def write_material_index(
    workspace_path: Path,
    wizard_id: str,
    document_id: str,
    chunks: list[dict[str, Any]],
    metas: dict[int, dict[str, Any]],
    toc_text: str = "",
    coverage: tuple[int, int] | None = None,
) -> None:
    """索引落盘；toc_text 非空（历史模板素材，O7）时在 index.md 顶部写「目录结构」小节。

    coverage=(total_chars, covered_chars)（2026-11-28）：非空时在文件最前面写一行索引范围
    （「本文档共 N 字，已索引前 M%」），让子代理与用户都知道边界——截断不再静默。
    不传则布局与之前逐字节一致（旧调用方/既有测试）。
    """
    base = material_dir(workspace_path, wizard_id, document_id)
    chunk_dir = base / "chunks"
    chunk_dir.mkdir(parents=True, exist_ok=True)
    for chunk in chunks:
        path = chunk_dir / f"{int(chunk['no']):03d}.md"
        path.write_text(render_chunk_file(chunk, metas.get(int(chunk["no"]), {})), encoding="utf-8")
    index_md = render_index_markdown(chunks, metas)
    if toc_text.strip():
        index_md = f"{TOC_REFERENCE_HEADING}\n{toc_text.strip()}\n\n{index_md}"
    if coverage is not None:
        index_md = f"{material_coverage_header(int(coverage[0]), int(coverage[1]))}\n\n{index_md}"
    (base / "index.md").write_text(index_md, encoding="utf-8")


async def _load_material_index_rows(db, wizard_id: str) -> list[tuple[str, str, str]]:
    rows = (
        await db.execute(
            select(BidWizardMaterial, Document)
            .join(Document, Document.id == BidWizardMaterial.document_id)
            .where(
                BidWizardMaterial.wizard_id == wizard_id,
                BidWizardMaterial.index_status == "indexed",
            )
        )
    ).all()
    from backend.config import get_settings

    entries: list[tuple[str, str, str]] = []
    for material, document in rows:
        index_path = material_dir(get_settings().workspace_path, wizard_id, document.id) / "index.md"
        try:
            entries.append(
                (
                    document.id,
                    document.original_filename or "",
                    index_path.read_text(encoding="utf-8", errors="replace"),
                )
            )
        except Exception:
            logger.exception("bid-wizard index read failed: wizard=%s doc=%s", wizard_id, document.id)
    return entries


async def load_material_index_texts(
    session_factory, wizard_id: str
) -> list[tuple[str, str, str]]:
    """Read index.md of every indexed material: [(document_id, filename, index_md)]."""
    async with session_factory() as db:
        return await _load_material_index_rows(db, wizard_id)


def build_material_index_text(entries: list[tuple[str, str, str]]) -> str:
    blocks = [f"【素材 {doc_id}｜{name}】\n{index_md}" for doc_id, name, index_md in entries]
    return "\n\n".join(blocks)[:SPEC_CONTEXT_MAX_CHARS]


def read_material_chunks_text(workspace_path: Path, wizard_id: str, refs: list[str]) -> str:
    """Second phase of the two-step injection: read selected chunk files."""
    parts: list[str] = []
    total = 0
    for ref in refs:
        doc_id, _, no = ref.partition("#")
        path = material_dir(workspace_path, wizard_id, doc_id) / "chunks" / f"{int(no):03d}.md"
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except Exception:
            continue
        # strip the metadata header comment for prompt use
        if text.startswith("<!--"):
            end = text.find("-->")
            if end >= 0:
                text = text[end + 3 :].strip()
        parts.append(f"〔素材 {doc_id}#{no}〕\n{text.strip()}")
        total += len(text)
        if total >= MATERIAL_CONTEXT_MAX_CHARS:
            break
    return "\n\n".join(parts) if parts else "（无可用素材摘录）"


async def select_chunks_for_sections(
    llm: WizardLLM,
    *,
    material_entries: list[tuple[str, str, str]],
    spec_scope: list[dict[str, Any]],
    batch_nodes: int = SELECT_MAPPING_BATCH_NODES,
) -> dict[str, list[str]]:
    """Two-phase retrieval, phase one: one mapped LLM call per batch of sections (bounded cost).

    章节数不超过 batch_nodes 时仍是一次调用（与分批之前相同）。超出时分批并行（2026-12-09 章节上限
    扩到 500）：一次让模型为几百个章节挑素材，输出体量随章数线性涨、容易撞超时，而匹配一旦失败
    是整份大纲一起没有素材摘录；分批后一批失败只影响那一批的章节。
    """
    node_ids = [node["node_id"] for node in spec_scope]
    mapping: dict[str, list[str]] = {node_id: [] for node_id in node_ids}
    if not material_entries:
        return mapping
    index_text = build_material_index_text(material_entries)
    valid_doc_ids = {doc_id for doc_id, _, _ in material_entries}

    async def select(batch: list[dict[str, Any]]) -> dict[str, list[str]]:
        node_list = "\n".join(
            f"{node['node_id']}: {node['title']} — {str(node.get('summary') or '')[:120]}" for node in batch
        )
        user_prompt = SELECT_MAPPED_USER_TEMPLATE.replace("__MATERIAL_INDEX__", index_text).replace(
            "__NODE_LIST__", node_list
        )
        payload = await llm.generate_json(SELECT_SYSTEM_PROMPT, user_prompt)
        return parse_chunk_ref_mapping(payload, valid_doc_ids, [node["node_id"] for node in batch])

    batches = [
        spec_scope[index : index + batch_nodes]
        for index in range(0, len(spec_scope), max(1, batch_nodes))
    ]
    results = await asyncio.gather(*(select(batch) for batch in batches), return_exceptions=True)
    for batch, result in zip(batches, results):
        if isinstance(result, BaseException):
            logger.warning(
                "bid-wizard chunk selection failed for %d sections (%s…); continuing without materials",
                len(batch), batch[0]["node_id"], exc_info=result,
            )
            continue
        mapping.update(result)
    return mapping


# ------------------------------------------------------------------ writing


class BidWizardWriteAgent:
    """Orchestrates one writing task: per-section generation with wizard context."""

    def __init__(
        self,
        *,
        task_id: str,
        workspace_dir: Path,
        session_factory,
        event_callback: Optional[Callable[[str, dict[str, Any]], None]] = None,
        cancel_event: Optional["asyncio.Event"] = None,
        llm_timeout: float = 180.0,
    ) -> None:
        self.task_id = task_id
        self.workspace_dir = Path(workspace_dir)
        self.session_factory = session_factory
        self.event_callback = event_callback
        self.cancel_event = cancel_event
        self.llm = WizardLLM(timeout=llm_timeout)
        self._wizard_id = ""  # run() 加载上下文后覆写；提前调用生成辅助方法时不至于炸属性

    def _publish(self, event_type: str, data: dict[str, Any]) -> None:
        if self.event_callback is not None:
            try:
                self.event_callback(event_type, data or {})
            except Exception:
                logger.exception("bid-wizard event publish failed: task=%s", self.task_id)

    def _check_cancel(self) -> None:
        if self.cancel_event is not None and self.cancel_event.is_set():
            raise BidWizardCancelled("用户取消了撰写任务")

    async def _load_context(self) -> dict[str, Any]:
        async with self.session_factory() as db:
            task = (
                await db.execute(select(BidWritingTask).where(BidWritingTask.id == self.task_id))
            ).scalar_one()
            from backend.models import BidWizard

            wizard = (
                await db.execute(select(BidWizard).where(BidWizard.id == task.wizard_id))
            ).scalar_one()
        return {
            "task": task,
            "wizard": wizard,
            "selected": set(task.selected_nodes or []),
            "spec": wizard.spec if isinstance(wizard.spec, list) else [],
            "analysis": wizard.analysis if isinstance(wizard.analysis, dict) else {},
            "requirements": wizard.requirements if isinstance(wizard.requirements, dict) else None,
        }

    async def _ensure_section_rows(self, spec_scope: list[dict[str, Any]]) -> None:
        async with self.session_factory() as db:
            existing = set(
                (
                    await db.execute(
                        select(BidWizardSection.node_id).where(BidWizardSection.task_id == self.task_id)
                    )
                ).scalars()
            )
            for node in spec_scope:
                if node["node_id"] not in existing:
                    db.add(
                        BidWizardSection(
                            task_id=self.task_id,
                            node_id=node["node_id"][:200],
                            title=node["title"][:500],
                            summary=str(node.get("summary") or "")[:2_000] or None,
                            chart_plan=node.get("charts"),
                            status="pending",
                        )
                    )
            await db.commit()

    async def _set_section_status(self, node_id: str, **fields: Any) -> None:
        async with self.session_factory() as db:
            row = (
                await db.execute(
                    select(BidWizardSection).where(
                        BidWizardSection.task_id == self.task_id,
                        BidWizardSection.node_id == node_id,
                    )
                )
            ).scalar_one()
            for key, value in fields.items():
                setattr(row, key, value)
            await db.commit()

    async def _load_prev_sections(
        self, wizard_id: str, spec: list[dict[str, Any]]
    ) -> list[tuple[str, str, Optional[str]]]:
        """跨任务 run 的已生成/已写入章节（§5.3：标题+摘要，保持前后章呼应、支撑断点续作）。

        title/summary 建行时拷贝自 spec（撰写中 spec 锁定，跨 run 稳定），
        按大纲顺序输出；同一 node 多个 run 的行取任一版本即可。
        """
        async with self.session_factory() as db:
            rows = (
                await db.execute(
                    select(BidWizardSection.node_id, BidWizardSection.title, BidWizardSection.summary)
                    .join(BidWritingTask, BidWritingTask.id == BidWizardSection.task_id)
                    .where(
                        BidWritingTask.wizard_id == wizard_id,
                        BidWizardSection.status.in_(("written", "generated")),
                    )
                )
            ).all()
        by_node = {str(node_id): (str(title or ""), summary) for node_id, title, summary in rows}
        ordered: list[tuple[str, str, Optional[str]]] = []
        for node in spec:
            entry = by_node.get(str(node.get("node_id")))
            if entry is not None:
                ordered.append(
                    (str(node.get("node_id")), entry[0] or str(node.get("title") or ""), entry[1])
                )
        return ordered

    async def _latest_words_of_earlier_tasks(self, wizard_id: str) -> dict[str, int]:
        """此前任务里每个章节最新一版的字数（全稿字数核对用）。读取口径同 _load_prev_sections：
        同一章节多行取最新任务的已生成行；本任务的行不算——本次写成的章节以 done 的成稿字数为准。"""
        async with self.session_factory() as db:
            rows = (
                await db.execute(
                    select(BidWizardSection.node_id, BidWizardSection.word_count)
                    .join(BidWritingTask, BidWritingTask.id == BidWizardSection.task_id)
                    .where(
                        BidWritingTask.wizard_id == wizard_id,
                        BidWritingTask.id != self.task_id,
                        BidWizardSection.status.in_(("written", "generated")),
                    )
                    .order_by(BidWritingTask.created_at.desc())
                )
            ).all()
        latest: dict[str, int] = {}
        for node_id, word_count in rows:  # 最新任务先到先得
            latest.setdefault(str(node_id), int(word_count or 0))
        return latest

    async def _generate_section(
        self,
        node: dict[str, Any],
        *,
        analysis: dict[str, Any],
        requirements_text: str,
        spec: list[dict[str, Any]],
        material_refs: list[str],
        prev_sections: list[tuple[str, str, Optional[str]]],
        charts_enabled: bool = True,
        intro_children: Optional[list[str]] = None,
        fig_mode: str = "mermaid",
        score_items_text: str = "",
    ) -> dict[str, Any]:
        self._publish("section_started", {"node_id": node["node_id"], "title": node["title"]})
        await self._set_section_status(node["node_id"], status="generating")
        from backend.config import get_settings

        material_chunks = read_material_chunks_text(
            get_settings().workspace_path, self._wizard_id, material_refs
        )
        prev_items = [item for item in prev_sections if item[0] != node["node_id"]][-12:]
        prev_text = (
            "\n".join(
                f"- {node_id} {title}：{str(summary or '').strip()[:80]}"
                if str(summary or "").strip()
                else f"- {node_id} {title}"
                for node_id, title, summary in prev_items
            )
            or "（本章节之前没有已完成的章节）"
        )
        analysis_json = json.dumps(analysis, ensure_ascii=False)[:ANALYSIS_JSON_MAX_CHARS]
        if intro_children is not None:
            # 父节点与子节同批：只写章首导语，子节标题交给导语预告、正文由子节点自己生成
            user_prompt = (
                WIZARD_CHAPTER_INTRO_USER_TEMPLATE.replace("__ANALYSIS_JSON__", analysis_json)
                .replace("__REQUIREMENTS_TEXT__", requirements_text or "无")
                .replace("__OUTLINE_TEXT__", _outline_text(spec))
                .replace("__TITLE__", node["title"])
                .replace("__SUMMARY__", str(node.get("summary") or "（无摘要，按标题与大纲撰写）"))
                .replace("__SCORE_ITEMS_TEXT__", score_items_text or "（无直接对应的评分项）")
                .replace(
                    "__CHILD_TITLES__",
                    "\n".join(f"- {title}" for title in intro_children) or "（无）",
                )
                .replace("__PREV_SECTIONS__", prev_text)
                .replace("__ARTICLE_COUNT__", str(min(int(node.get("article_count") or 2), 2)))
                .replace("__TEXT_COUNT__", str(min(int(node.get("text_count") or 400), 400)))
            )
            body = strip_code_fence(
                await self.llm.generate(_WIZARD_CHAPTER_INTRO_SYSTEM_PROMPT, user_prompt)
            )
            body = sanitize_chapter_intro(body)
        else:
            user_prompt = (
                WIZARD_SECTION_USER_TEMPLATE.replace("__ANALYSIS_JSON__", analysis_json)
                .replace("__REQUIREMENTS_TEXT__", requirements_text or "无")
                .replace("__OUTLINE_TEXT__", _outline_text(spec))
                .replace("__TITLE__", node["title"])
                .replace("__SUMMARY__", str(node.get("summary") or "（无摘要，按标题与大纲撰写）"))
                .replace("__SCORE_ITEMS_TEXT__", score_items_text or "（无直接对应的评分项——按大纲摘要与编写需求撰写）")
                .replace(
                    "__CHART_PLAN_TEXT__", build_chart_plan_text(node, charts_enabled=charts_enabled)
                )
                .replace("__MATERIAL_CHUNKS__", material_chunks)
                .replace("__PREV_SECTIONS__", prev_text)
                .replace("__ARTICLE_COUNT__", str(node.get("article_count") or 2))
                .replace("__TEXT_COUNT__", str(node.get("text_count") or 400))
                .replace(
                    "__WORD_BUDGET__",
                    str((int(node.get("article_count") or 2)) * (int(node.get("text_count") or 400))),
                )
            )
            body = strip_code_fence(
                await self.llm.generate(
                    section_system_prompt(charts_enabled=charts_enabled, fig_mode=fig_mode),
                    user_prompt,
                )
            )
        if not body:
            raise RuntimeError(f"章节「{node['title']}」生成结果为空")
        body = clamp_mermaid_blocks(close_unterminated_mermaid_fence(body))
        fig_repaired = 0
        if fig_mode == "bidfig" and intro_children is None:
            body = clamp_bidfig_blocks(close_unterminated_bidfig_fence(body))
            # 生成期收紧重渲（E2）：落盘前试渲染，失败块带具体报错回炉一次 LLM 修正，仍败降级占位
            body, fig_repair = await tighten_bidfig_fences(self.llm, body)
            fig_repaired = int(fig_repair["repaired"])
            if fig_repair["repaired"] or fig_repair["degraded"]:
                logger.info(
                    "bidfig tighten: task=%s node=%s repaired=%d degraded=%d",
                    self.task_id,
                    node["node_id"],
                    fig_repair["repaired"],
                    fig_repair["degraded"],
                )
        # 拼装时会拼接标题行，剥掉正文开头模型自己重复输出的同名标题（防成稿双标题，
        # 也避免机检 duplicate_heading/empty_section 假信号——2026-10-23 预发布实测 60 节出现 3 处）
        body = strip_leading_title_headings(body, str(node.get("title") or ""))
        # 篇幅续写（2026-12-09 生产复盘）：正文小节初稿不足预算 70% 时补一次。续写失败只记日志、
        # 保留初稿——补篇幅是锦上添花，不能让已经写好的章节因此失败。
        first_draft_words = visible_word_count(body)
        continued = False
        if intro_children is None and should_continue_section(first_draft_words, node_budget_words(node)):
            try:
                addition = await self._continue_section(
                    node,
                    draft=body,
                    analysis_json=analysis_json,
                    requirements_text=requirements_text,
                    spec=spec,
                    material_chunks=material_chunks,
                    charts_enabled=charts_enabled,
                    fig_mode=fig_mode,
                    score_items_text=score_items_text,
                )
            except BidWizardCancelled:
                raise
            except Exception:
                logger.exception(
                    "bid-wizard section continue failed: task=%s node=%s", self.task_id, node["node_id"]
                )
                addition = ""
            if addition:
                added_words = visible_word_count(addition)
                body = append_continuation(body, addition)
                continued = True
                logger.info(
                    "bid-wizard section continue: task=%s node=%s budget=%d draft=%d added=%d",
                    self.task_id, node["node_id"], node_budget_words(node), first_draft_words, added_words,
                )
        level = max(1, min(6, int(node.get("level") or 1)))
        content = f"{'#' * level} {node['title']}\n\n{body}"[:SECTION_RESULT_MAX_CHARS]

        section_path = self.workspace_dir / "sections" / f"{_safe_filename(node['node_id'])}.md"
        section_path.parent.mkdir(parents=True, exist_ok=True)
        section_path.write_text(content, encoding="utf-8")
        word_count = visible_word_count(content)
        await self._set_section_status(
            node["node_id"],
            status="generated",
            content_path=str(section_path),
            word_count=word_count,
            error_message=None,
        )
        self._publish(
            "section_completed",
            {"node_id": node["node_id"], "title": node["title"], "word_count": word_count},
        )
        return {
            "node_id": node["node_id"],
            "title": node["title"],
            "word_count": word_count,
            # 供 run() 末尾全稿机检/覆盖矩阵就地消费（不落库）
            "content": content,
            "article_count": int(node.get("article_count") or 2),
            "text_count": int(node.get("text_count") or 400),
            # 图表质量机制观测面（2026-10-25）：本节回炉修正块数，run() 汇总进 fig_stats.repaired
            "fig_repaired": fig_repaired,
            # 篇幅续写观测面：是否续写过、初稿字数（run() 汇总进 summary.length）
            "continued": continued,
            "first_draft_words": first_draft_words,
        }

    async def _continue_section(
        self,
        node: dict[str, Any],
        *,
        draft: str,
        analysis_json: str,
        requirements_text: str,
        spec: list[dict[str, Any]],
        material_chunks: str,
        charts_enabled: bool,
        fig_mode: str,
        score_items_text: str,
    ) -> str:
        """给篇幅不足的正文小节续写（实现见模块级 continue_section，质检修订后的回补共用）。"""
        return await continue_section(
            self.llm,
            node,
            draft=draft,
            analysis_json=analysis_json,
            requirements_text=requirements_text,
            spec=spec,
            material_chunks=material_chunks,
            charts_enabled=charts_enabled,
            fig_mode=fig_mode,
            score_items_text=score_items_text,
        )

    async def _mark_section_failed(self, node_id: str, message: str) -> None:
        try:
            await self._set_section_status(node_id, status="failed", error_message=message[:2_000])
        except Exception:
            logger.exception("bid-wizard section failure mark failed: task=%s node=%s", self.task_id, node_id)

    async def run(self) -> dict[str, Any]:
        context = await self._load_context()
        task = context["task"]
        wizard = context["wizard"]
        self._wizard_id = wizard.id
        selected = context["selected"]
        spec = context["spec"]
        spec_scope = [node for node in spec if not selected or node["node_id"] in selected]
        if not spec_scope:
            raise RuntimeError("没有需要撰写的章节")

        await self._ensure_section_rows(spec_scope)
        self._publish("phase", {"phase": "generating", "section_total": len(spec_scope)})

        material_entries = await load_material_index_texts(self.session_factory, wizard.id)
        ref_mapping = await select_chunks_for_sections(
            self.llm, material_entries=material_entries, spec_scope=spec_scope
        )
        requirements_text = build_requirements_text(context["requirements"])
        # 生成要求「不配图」（决策 41）贯穿到章节正文：system prompt 与图表计划文本都切无图版
        generation_options = generation_options_of(context["requirements"])
        charts_enabled = bool(generation_options.get("charts", True)) if generation_options else True
        fig_mode = str(generation_options.get("fig_mode") or "bidfig") if generation_options else "bidfig"
        prev_sections = await self._load_prev_sections(wizard.id, spec)
        intro_plan = chapter_intro_plan(spec_scope)
        # 评分台账（23 号 O2）：旧向导无 scoring_items 时全链路自然跳过
        scoring_items = scoring_items_of(context["analysis"])

        done: list[dict[str, Any]] = []
        failed: list[str] = []
        for node in spec_scope:
            self._check_cancel()
            try:
                result = await self._generate_section(
                    node,
                    analysis=context["analysis"],
                    requirements_text=requirements_text,
                    spec=spec,
                    material_refs=ref_mapping.get(node["node_id"], []),
                    prev_sections=prev_sections,
                    charts_enabled=charts_enabled,
                    intro_children=intro_plan.get(node["node_id"]),
                    fig_mode=fig_mode,
                    score_items_text=render_score_items_text(
                        score_items_for_node(spec, node, scoring_items)
                    ),
                )
                done.append(result)
                prev_sections.append((node["node_id"], node["title"], node.get("summary")))
            except BidWizardCancelled:
                raise
            except Exception as exc:
                message = str(exc)[:500]
                await self._mark_section_failed(node["node_id"], message)
                failed.append(node["node_id"])
                self._publish("section_failed", {"node_id": node["node_id"], "error": message})

        self._check_cancel()
        # 质检自动修复闭环（2026-10-25 用户反馈：不合格项直接甩给用户，用户无从下手）：
        # 机检 error 自动修订+复检直至清零（复用审读轮修订机制，计费经 UsageContext 同任务结算），
        # summary.doc_checks 呈现最终合格态、auto_fix 记录修复过程——机检从「只报告」升级为「报告即修复」
        checks: list[dict[str, str]] = []
        auto_fix_info: dict[str, Any] = {}
        try:
            fixer = BidWizardReviewAgent(
                task_id=self.task_id,
                workspace_dir=self.workspace_dir,
                session_factory=self.session_factory,
                event_callback=self.event_callback,
                cancel_event=self.cancel_event,
            )
            done, checks, auto_fix_info = await fixer.auto_fix_machine_errors(
                spec=spec,
                requirements=context["requirements"],
                analysis=context["analysis"],
                sections=done,
            )
        except BidWizardCancelled:
            raise
        except Exception:
            logger.exception("bid-wizard draft_checks/auto-fix failed: task=%s", self.task_id)
        summary: dict[str, Any] = {
            "section_total": len(spec_scope),
            "section_generated": len(done),
            "section_failed": len(failed),
            "word_count": sum(int(item.get("word_count") or 0) for item in done),
            "auto_fix": auto_fix_info,
        }
        summary["doc_checks"] = checks
        # 全稿字数核对（2026-12-09 生产复盘：要求 50 万字的任务只写出 62%，终态机检却是 0 错误、
        # 3 条提示——此前只有逐章「不足规划一半」的提示，没有一条对照用户字数要求的全稿核对）
        bounds = word_target_bounds(generation_options)
        if bounds is not None:
            # 全稿按跨任务口径算：单章重生成 / 继续撰写只写了一部分章节，拿本任务的字数去比
            # 全稿的字数要求会误报（2026-12-10 上线后首个单章重生成任务实发，见 whole_draft_length）
            try:
                earlier_words = await self._latest_words_of_earlier_tasks(wizard.id)
            except Exception:
                logger.exception("bid-wizard earlier section words load failed: task=%s", self.task_id)
                earlier_words = None
            summary["length"], target_check = whole_draft_length(
                target=int(generation_options.get("word_count") or 0),
                spec=spec,
                done=done,
                earlier_words=earlier_words,
                whole_scope=not selected
                or all(str(node.get("node_id")) in selected for node in spec),
            )
            if target_check is not None:
                # 全稿级条目排在 error 之后、其余提示之前，保证不被逐章提示挤掉
                errors = [item for item in checks if str(item.get("severity")) == "error"]
                others = [item for item in checks if str(item.get("severity")) != "error"]
                summary["doc_checks"] = errors + [target_check] + others
        # 得分点覆盖矩阵（23 号 O2，S9 判定点核查）：无评分台账时为空列表（前端隐藏卡片）
        try:
            summary["score_coverage"] = score_coverage_matrix(
                spec, [item["node_id"] for item in done], scoring_items
            )
        except Exception:
            logger.exception("bid-wizard score_coverage failed: task=%s", self.task_id)
        # 全稿图表统计（23 号批次五 E1 观察）：mermaid 混出占比/降级块数供前端与 E2E 复算；
        # repaired＝生成期回炉修正块数（2026-10-25 补记——此前只记日志，summary 无法区分
        # 「全部一次通过」与「回炉后通过」，图片质量机制缺观测面）
        try:
            summary["fig_stats"] = fig_stats_of(done, fig_mode)
            summary["fig_stats"]["repaired"] = sum(
                int(item.get("fig_repaired") or 0) for item in done
            )
        except Exception:
            logger.exception("bid-wizard fig_stats failed: task=%s", self.task_id)
        return summary


def _safe_filename(value: str) -> str:
    return re.sub(r"[^0-9A-Za-z_.\-]", "_", value) or "section"


# ------------------------------------------------------------------ 审读-修订轮（23 号 O5：S5 Reader→Revise 一轮封顶）

# 审读按章分批（控制单次 prompt 体量）；修订只处理 high/medium，low 只进报告
REVIEW_BATCH_CHAPTERS = 4
REVIEW_BATCH_MAX_CHARS = 14_000
REVIEW_CHAPTER_MAX_CHARS = 6_000
REVIEW_REVISE_INPUT_MAX_CHARS = 12_000
REVIEW_MAX_REVISIONS = 20
REVIEW_FINDINGS_MAX = 60

# 质检自动修复闭环（2026-10-25 用户反馈：质检报告把「需处理」项直接甩给用户，用户无从下手）：
# 撰写/审读完成后的机检 error 不再只报告——复用修订机制自动改写涉事章并复检，直至 error
# 清零或轮次用尽；summary.doc_checks 只呈现最终（合格）状态，auto_fix 字段记录修复过程。
# 应急开关 BID_WIZARD_AUTO_FIX_ENABLED=0 回到「只报告」旧行为。
# 2026-10-25 复盘轮扩展：①图表编号重号 → 先跑确定性重编号（零 LLM）再复检；
# ②规划图缺失/禁用词残留升级 error 后一并自动修复；③超稿压缩（软预算收敛）。
AUTO_FIX_MAX_ROUNDS = 3
AUTO_FIX_MAX_NODES_PER_ROUND = 12


def review_findings_limit(chapters: int) -> int:
    """审读问题清单的全稿上限：每个章节按 3 条留，下限取 REVIEW_FINDINGS_MAX。

    清单此前全稿封顶 60 条——按每批 4 章审读，60 条只够前十几批，排在后面的章节有问题也进不了
    清单、不会被修订（2026-12-09 章节上限扩到 500 时改为随章数伸缩；章数不多时与此前相同）。
    """
    return max(REVIEW_FINDINGS_MAX, 3 * max(0, int(chapters or 0)))


def review_revision_limit(chapters: int) -> int:
    """单轮自动修订的章数上限：与审读费用预估同口径（按 30% 的章节重写估），下限取 REVIEW_MAX_REVISIONS。

    上限固定 20 章时，六七十章以上的稿件超出部分都要用户一次次点「继续修订」。
    """
    count = max(0, int(chapters or 0))
    return max(REVIEW_MAX_REVISIONS, min(count, -(-count * 3 // 10)))


def auto_fix_nodes_per_round(sections: int) -> int:
    """质检自动修复每轮最多改写的章节数：按两成章节留，下限取 AUTO_FIX_MAX_NODES_PER_ROUND。"""
    return max(AUTO_FIX_MAX_NODES_PER_ROUND, max(0, int(sections or 0)) // 5)
# 超稿自动压缩阈值：叶子节实际字数 > 规划×该比例 且 超 600 字才压缩（写作 prompt 已
# 硬化预算，这里只兜最差节）。BID_WIZARD_AUTO_FIX_OVERLONG_RATIO=0 关闭压缩。
AUTO_FIX_OVERLONG_RATIO = 1.6
AUTO_FIX_OVERLONG_MIN_EXCESS = 600
# error 类型 → 修订指令补充（detail 已描述问题，hint 告诉修订代理怎么改）
AUTO_FIX_TYPE_HINTS = {
    "missing_content": "本章正文为空——依据本章摘要、大纲与素材摘录完整撰写本章正文",
    "paired_duplication": (
        "删除本章正文中与直属子节同名的标题行及其重复内容：父章正文保持章首导语形态"
        "（1-2 个自然段，只概述本章定位与各小节安排），子节正文由系统另行生成、不得并入本章"
    ),
    "invalid_outline_ref": "把该引用改为大纲中实际存在的章节编号，或删除该引用",
    "chart_placeholder": (
        "删除图表（表格单元格/图内节点标签）中的「（请补充）」占位：能确定建议值的写建议值"
        "（可注明按采购人环境调整），确属待投标人补充的移出图表、在邻近正文段落说明"
    ),
    "caption_duplication": (
        "全稿图表编号必须唯一且按章顺序：把本章与他章冲突的图表题注改为本章未被占用的编号"
        "（章内按出现顺序 X-1、X-2…），并同步更新本章正文对该图表的引用"
    ),
    "planned_chart_missing": (
        "按本章图表计划补出缺失的图（类型与标题按计划执行，图表数据与本章正文一致、"
        "严禁虚构），补图不得删除既有内容"
    ),
    "forbidden_word": (
        "把口径卡禁用词改写为方案交付表述（如「唯一」按语境改「专属/独立承担」，"
        "「绝对」改「刚性/硬性」）；技术术语（唯一键/唯一标识/绝对时间等）不需要改"
    ),
    # 2026-11-28 生产复盘：口径指令原文「本章按照"本系统已实现"的口径」被写进标书 21 章 30 处
    "ai_instruction_leak": (
        "删除正文中复述编写指令的句子（「本章按照…的口径」「表述为「…」」「[口径-…]」等），"
        "改写为直接陈述方案内容的陈述句；用口径卡的统一称谓指代投标人，非软件标不得用「本系统」"
    ),
}


def _auto_fix_enabled() -> bool:
    return os.environ.get("BID_WIZARD_AUTO_FIX_ENABLED", "1").strip().lower() not in (
        "0",
        "false",
        "no",
        "off",
    )


def _auto_fix_overlong_ratio() -> float:
    raw = os.environ.get("BID_WIZARD_AUTO_FIX_OVERLONG_RATIO", "").strip()
    if not raw:
        return AUTO_FIX_OVERLONG_RATIO
    try:
        value = float(raw)
    except ValueError:
        return AUTO_FIX_OVERLONG_RATIO
    return value if value > 0 else 0.0

# confirm 态（口径卡待确认）条目的写法：软件标沿用固定口径词；印刷、施工、货物类标书里
# 「本项目建设内容 / 需求确认阶段固化」是病句（2026-12-21 复盘 50 号 §六：ec41cf6e 修订后
# 9 章 16 行「属本项目建设内容」、19 章 62 行「需求确认阶段」——是审读口径自己要求写的）
_CONFIRM_WORDING_SOFTWARE = (
    "confirm 态条目写「本项目建设内容（具体规则需求确认阶段固化）」并保留交付时限锚点"
)
_CONFIRM_WORDING_NEUTRAL = (
    "口径卡与编写需求里标为待确认的事项保留（请补充）占位与交付时限锚点、用面向采购人的交付性表述"
    "说明确认时点（如「具体参数在合同签订后与采购人书面确认」），不写「本项目建设内容」"
    "「需求确认阶段固化」这类软件项目口径词"
)


def confirm_wording(is_software_bid: bool | None) -> str:
    """Reader 口径里 confirm 态条目的写法：判定为非软件标用中性写法；软件标与拿不准的沿用原口径。"""
    return _CONFIRM_WORDING_NEUTRAL if is_software_bid is False else _CONFIRM_WORDING_SOFTWARE


def tender_evidence_block(
    evidence: TenderEvidence | None, *texts: str, extra: str = ""
) -> str:
    """招标原文检索片段的 prompt 文本：按 texts 里出现的尺寸 / 标准号 / 数值 / 引号短语到招标文件
    解析全文里检索命中的原文行（纯逻辑、不调模型）。没有招标原文时给一句实话。"""
    if evidence is None or not evidence.available:
        return (
            "（未取到招标文件解析文本，无法检索原文片段——下「招标文件未给出」类断言前，"
            "须能在招标要求要点或编写需求里指出出处）"
        )
    tokens = [token for token in extract_tokens("\n".join(texts + (extra,))) if token.kind != "generic"]
    return render_evidence(evidence.excerpts(tokens))


REVIEW_FINDINGS_SYSTEM_PROMPT = (
    "你是资深投标文件审读专家（Reader）。逐章审读投标文件章节，找出影响得分的实质问题。"
    "只输出一个合法 JSON 对象，不要输出任何其他文字或代码块标记。"
)

REVIEW_FINDINGS_USER_TEMPLATE = """## 投标文件大纲（整体结构）
__OUTLINE_TEXT__

## 编写需求（含应答口径与口径卡）
__REQUIREMENTS_TEXT__

## 招标要求要点（系统归纳，不是原文——要点里没有的，不等于招标文件没有）
__TENDER_REQ_TEXT__

## 招标文件原文检索片段（系统按本批章节里的尺寸、标准号、数值、引号短语从招标文件全文检索；片段里出现的规格、数量、时限、分值、名称都是招标明文）
__TENDER_EVIDENCE_TEXT__

## 招标★（废标/否决）条款清单（条款号与要点，★响应表/风险响应引用其编号）
__REJECTION_ITEMS_TEXT__

## 本次审读章节
__CHAPTERS__

请逐章审读，输出问题清单 JSON（没有实质问题就给空数组；不凑数、不提泛泛的润色建议）：

{"findings": [
  {"node_id": "章节号（必须是本次审读章节之一）", "severity": "high|medium|low",
   "where": "问题位置（如「第 2 段」「表格 X」「图 X」）",
   "issue": "问题描述与对得分的影响，一两句话"}
]}

审读口径：
1. high=评标专家会直接扣分甚至废标的硬伤：与招标要求/口径矛盾、承诺冲突、疑似虚构、关键要求漏响应；
   编写需求中的能力三态（口径-现有已实现/本项目建设/待确认）是硬口径——正文与三态矛盾（如 build 态
   写成「均已具备、可现场演示」）按 high 报，修订意见也严禁要求向相反方向改；
2. medium=明显质量问题：与前后章脱节或重复、图表与正文不符、流程图/示意图的节点与流向须与正文机制
   描述一致（如逐阶段进度推送不得画成末端单一环节）、统一称谓混用、（请补充）该确认却未确认
   （含图表内占位：mermaid 节点标签/表格单元格里的「请补充」应改为建议值或移出图表——同主题他章已给
   出的建议值可直接复用）、★响应表/需求对照表的编号与口径列素材无实际条款号时用条款功能名标注
   （如「★（招标文件上传能力）」）替代裸（请补充）、__CONFIRM_WORDING__、把新数据对象/功能划归其他
   模块的扩写与编写需求和大纲的模块边界不一致、自曝内部实现短板或运维细节的表述（如「该节点内存偏紧」
   「任务路由漏配会滞留」「某工具不可靠不作为唯一依赖」「计费口径/计费状态」「插件发版」等内部运营/
   研发用语——私有化交付场景无对外计费与发版概念，应改为面向交付的能力与保障表述）、同一技术机制在
   不同章的主次口径不一致（如同一解析链路两章各认不同主引擎）、
   套话/模板腔成片（「AI 味」浓、整段无实质信息量）或残留思考过程/写作说明/对话语气
   （「好的，」「以下是」「接下来我们」「本章将介绍」类表述）——修订时按措辞铁律重写该类段落；
3. low=可改可不改的建议；
4. 只报章节内能确认的问题，严禁虚构章节里不存在的内容；每章最多 3 条，抓大放小；
5. 父章（其下有直属小节的章节）正文按全稿约定只是章首导语：导语作结构性概述不是内容空洞，
   不要以「本章单薄/应展开」为由给父章提扩写意见；父章若被展开成与小节重复的全章正文，
   反而应报 high（与子节成对重复）；
6. 口径/指标类发现须全局归并：同一主题（同一组验收指标数值、同一部署/算力/数据边界口径、
   同一交付承诺）在多章表述不一致或互相矛盾时，归并为一条 high，node_id 填最先出现该主题的章节，
   issue 中写明全稿应统一成的口径结论与依据；严禁对同一主题在不同章各提一条方向相反的意见
   （如一处要求补承诺、另一处要求删数值）——修订代理将按归并结论跨章对齐。
   对工期/交付/验收等承诺数值提意见前，先比对上方「招标要求要点」与「招标文件原文检索片段」——
   招标文件里有的工期、尺寸、分值、时限、名称是硬要求：严禁建议降格为「我方建议工期/以双方确认
   为准」类弱化表述，更不得以「招标文件未给出/无依据/虚构/擅自」为由要求删除或改写；意见中
   「招标文件只明确/未明确某值」类事实断言必须能在招标文件原文检索片段、招标要求要点或编写需求中
   找到出处（写明出处），找不到出处就不要下该断言——不得以「要点或片段里没有」推断「招标文件没有」
   （系统只归纳了要点、只检索了部分原文）。正文如实标注不确定性的表述（如「★／▲（按原文标注）」
   「以采购人确认为准」）不是缺陷，除非检索片段、要点或编写需求里找得到确定的取值或类别。
   归并意见要求多章同步时，在 issue 中点名关联章节号（如「并见 1.1、1.3」），系统会同步下发。"""

# 修订系统提示词里随标的物类型变化的那一段：能力三态是软件项目口径，非软件标（印刷、施工、货物）
# 不得把「本项目建设内容 / 需求确认阶段固化」写进标书（2026-12-21 复盘 50 号 §六）
_REVISE_STANCE_SOFTWARE = (
    "编写需求中的能力三态是硬口径：build/confirm 态能力严禁改写为「已具备/已实现/可现场演示」等现有能力表述，"
    "删除（请补充）占位说明时必须保留对应三态口径措辞（本项目建设内容/需求确认阶段固化），宁可留占位不可虚构已实现。"
)
_REVISE_STANCE_NEUTRAL = (
    "编写需求/口径卡里标为待确认（confirm）的事项是硬口径：严禁改写为「已具备/已实现/已提供/可现场演示」"
    "等既成事实，宁可保留（请补充）占位；删除占位说明时须保留「待与采购人在合同签订后书面确认」的交付性表述。"
    "本标不是软件项目：审读意见若要求写入「本项目建设内容」「需求确认阶段固化」这类能力三态措辞，"
    "只执行其中「待确认事项不得写成既成事实」的部分，正文一律用面向采购人的交付性表述，"
    "不得出现这类软件项目口径词。"
)
_REVISE_TENDER_FACTS_RULES = (
    "招标要求要点与招标文件原文检索片段里出现的规格、数量、时限、分值、名称是招标明文："
    "不得以「招标文件未规定/无依据/自拟」为由删除、改写或降格——审读意见与它们冲突时以招标原文为准，"
    "该条意见不执行，只修订意见里与招标原文不冲突的部分。"
    "「（请补充）」只在招标要点、原文片段、编写需求或素材里找得到取值时才填成确定值；"
    "正文如实标注不确定性的表述（如「★／▲（按原文标注）」「以采购人确认为准」）不得凭空改成确定取值或类别。"
)


def review_revise_system_prompt(is_software_bid: bool | None = True) -> str:
    """修订系统提示词：三态那一段按标的物类型取（非软件标用中性写法）。"""
    stance = _REVISE_STANCE_NEUTRAL if is_software_bid is False else _REVISE_STANCE_SOFTWARE
    return (
        "你是资深投标文件编写专家（Revise）。按审读意见修订指定章节：保留既有正确内容与结构，"
        "只修审读意见指出的问题处，不做无关扩写；输出修订后的完整章节正文（Markdown，"
        "不含本节标题，系统会自动添加；不要输出解释或前言）。"
        "公司资质、业绩、项目、人员与数据必须与原文/素材一致，不得新增素材之外的事实；"
        "素材与需求都未覆盖的事实性内容用“（请补充）”占位。"
        "涉及验收指标数值、部署/算力/数据边界、交付承诺等全稿性口径时，"
        "须与「全稿口径基准」保持一致，不得本章另立一套说法；基准互相矛盾时以编写需求/招标要求为准并采用一致表述。"
        + stance
        + _REVISE_TENDER_FACTS_RULES
        + "审读意见与招标要求原文或编写需求冲突时，以后者为准：不得执行把招标明文工期/承诺数值"
        "降格为「我方建议值/以双方确认为准」的意见，该类意见按招标原文取值改回正面承诺。"
        # 2026-10-25 复盘：修订（含超稿压缩）会随手重排题注编号——修订章表1-5 与未修订章
        # 表3-3 撞号、表1-2..1-4 凭空消失；编号唯一权威在系统侧确定性重排
        "图表题注编号（图X-Y/表X-Y）与正文「见图/见表」引用保持原样对应：不得自行改排、"
        "重新起号或增删编号（编号由系统统一编排）；压缩篇幅优先删文字，严禁删除图表、题注或其正文引用。"
        + _WIZARD_WORDING_RULES
    )


REVIEW_REVISE_SYSTEM_PROMPT = review_revise_system_prompt(True)

REVIEW_REVISE_USER_TEMPLATE = """## 投标文件大纲（整体结构）
__OUTLINE_TEXT__

## 编写需求（含应答口径与口径卡）
__REQUIREMENTS_TEXT__

## 招标要求要点与招标文件原文检索片段（工期/数值/承诺类口径以此为准，不得凭印象改写；这里出现的规格、数量、时限、分值、名称都是招标明文）
__TENDER_REQ_TEXT__

## 招标★（废标/否决）条款清单（条款号与要点，★响应表/风险响应引用其编号）
__REJECTION_ITEMS_TEXT__

## 全稿口径基准（各章审读结论中涉及指标/口径/承诺的 high 发现，本章涉及同一主题时须与之一致、不得冲突）
__GLOBAL_FINDINGS_TEXT__

## 本章响应的评分项
__SCORE_ITEMS_TEXT__

## 待修订章节（当前正文）
__CURRENT_CONTENT__

## 审读意见（按此修订，改完的问题不要再出现）
__FINDINGS_TEXT__

请输出修订后的完整章节正文（Markdown，不含本节标题）。"""


def batch_review_chapters(
    chapters: list[dict[str, Any]],
    *,
    max_chapters: int = REVIEW_BATCH_CHAPTERS,
    max_chars: int = REVIEW_BATCH_MAX_CHARS,
) -> list[list[dict[str, Any]]]:
    """审读分批（纯函数）：按大纲序每批 ≤max_chapters 章且正文合计 ≤max_chars。

    单章超限也独立成批（章节内截断由调用方做），保证每章都被审到。
    """
    batches: list[list[dict[str, Any]]] = []
    current: list[dict[str, Any]] = []
    size = 0
    for chapter in chapters or []:
        length = len(str(chapter.get("content") or ""))
        if current and (len(current) >= max_chapters or size + length > max_chars):
            batches.append(current)
            current = []
            size = 0
        current.append(chapter)
        size += length
    if current:
        batches.append(current)
    return batches


def prioritize_review_revisions(
    chapters: list[dict[str, Any]],
    findings: list[dict[str, str]],
    limit: int = REVIEW_MAX_REVISIONS,
    candidates: list[str] | None = None,
) -> tuple[list[str], list[dict[str, str]]]:
    """修订选章（2026-11-19 生产工单）：severity 优先——含 high 的章最先进修订集，
    同级按大纲序；超出 limit 的章进入 pending（供「继续修订」与 UI 说明，不再静默丢弃）。

    生产实证（向导 2cc65be3）：按大纲序截断曾把 11 个含 high 问题的章挤出修订集、
    而 medium-only 章占了名额——名额必须先给最严重的问题。
    candidates=None 时从全稿有 high/medium 发现的章中选（首轮审读）；续修轮传入上轮
    pending 清单（保持 severity 优先序）继续取满。返回 (actionable, pending)。
    """
    order_index = {str(chapter["node_id"]): idx for idx, chapter in enumerate(chapters)}
    has_high = {item["node_id"] for item in findings if item.get("severity") == "high"}
    has_medium = {item["node_id"] for item in findings if item.get("severity") == "medium"}
    if candidates is None:
        pool = [node_id for node_id in order_index if node_id in has_high or node_id in has_medium]
    else:
        pool = [node_id for node_id in candidates if node_id in order_index]
    pool.sort(key=lambda node_id: (0 if node_id in has_high else 1, order_index[node_id]))
    actionable = pool[:limit]
    pending = [
        {
            "node_id": node_id,
            "top_severity": "high" if node_id in has_high else "medium",
        }
        for node_id in pool[limit:]
    ]
    return actionable, pending


def dedupe_review_findings(
    findings: list[dict[str, str]], *, limit: int = REVIEW_FINDINGS_MAX
) -> list[dict[str, str]]:
    """审读清单去重+封顶（2026-11-19 预发布实测：continue 轮 carried+机检补录+跨章传播
    无去重无上限，findings 120→314→978 逐轮膨胀，报告明细虚高）——同 (node,severity,
    where,issue) 四元组只留首条，总量封顶 2×limit。"""
    seen: set[tuple] = set()
    result: list[dict[str, str]] = []
    for item in findings:
        key = (item.get("node_id"), item.get("severity"), item.get("where"), item.get("issue"))
        if key in seen:
            continue
        seen.add(key)
        result.append(item)
    return result[: limit * 2]


def normalize_review_findings(payload: Any, valid_node_ids: set[str]) -> list[dict[str, str]]:
    """审读结果归一：node_id 必须在本次章节集内（模型跑偏的丢弃），severity 回退 low。"""
    raw = payload.get("findings") if isinstance(payload, dict) else payload
    if not isinstance(raw, list):
        return []
    findings: list[dict[str, str]] = []
    for item in raw[:REVIEW_FINDINGS_MAX]:
        if not isinstance(item, dict):
            continue
        node_id = str(item.get("node_id") or "").strip()
        if node_id not in valid_node_ids:
            continue
        issue = str(item.get("issue") or "").strip()
        if not issue:
            continue
        severity = str(item.get("severity") or "").strip().lower()
        if severity not in ("high", "medium", "low"):
            severity = "low"
        findings.append(
            {
                "node_id": node_id,
                "severity": severity,
                "where": str(item.get("where") or "").strip()[:120],
                "issue": issue[:500],
            }
        )
    return findings[:REVIEW_FINDINGS_MAX]


class BidWizardReviewAgent:
    """O5 审读-修订轮：撰写完成后的一轮 Reader→Revise（可选、一轮封顶、复用 write 计费）。

    与 BidWizardWriteAgent 同构（celery 包装/取消/SSE/结算零改动）：审读按章分批产出
    findings；仅 high/medium 触发逐章修订（落新 section 版本、SSE 推 revision_completed，
    Word 侧沿用「替换本章」交互）；low 只进报告。修订后全稿机检/覆盖矩阵按最终内容复算。
    """

    def __init__(
        self,
        *,
        task_id: str,
        workspace_dir: Path,
        session_factory,
        event_callback: Optional[Callable[[str, dict[str, Any]], None]] = None,
        cancel_event: Optional["asyncio.Event"] = None,
        llm_timeout: float = 180.0,
    ) -> None:
        self.task_id = task_id
        self.workspace_dir = Path(workspace_dir)
        self.session_factory = session_factory
        self.event_callback = event_callback
        self.cancel_event = cancel_event
        self.llm = WizardLLM(timeout=llm_timeout)
        self._wizard_id = ""

    def _publish(self, event_type: str, data: dict[str, Any]) -> None:
        if self.event_callback is not None:
            try:
                self.event_callback(event_type, data or {})
            except Exception:
                logger.exception("bid-wizard review event publish failed: task=%s", self.task_id)

    def _check_cancel(self) -> None:
        if self.cancel_event is not None and self.cancel_event.is_set():
            raise BidWizardCancelled("用户取消了审读任务")

    async def _load_context(self) -> dict[str, Any]:
        async with self.session_factory() as db:
            task = (
                await db.execute(select(BidWritingTask).where(BidWritingTask.id == self.task_id))
            ).scalar_one()
            from backend.models import BidWizard

            wizard = (
                await db.execute(select(BidWizard).where(BidWizard.id == task.wizard_id))
            ).scalar_one()
        return {
            "task": task,
            "wizard": wizard,
            "selected": set(task.selected_nodes or []),
            "spec": wizard.spec if isinstance(wizard.spec, list) else [],
            "analysis": wizard.analysis if isinstance(wizard.analysis, dict) else {},
            "requirements": wizard.requirements if isinstance(wizard.requirements, dict) else None,
        }

    async def _load_latest_chapters(
        self, wizard_id: str, spec: list[dict[str, Any]], selected: set[str]
    ) -> list[dict[str, Any]]:
        """跨任务取每个 node 的最新已生成章节（与「重新写入 Word」权威清单同口径）。"""
        spec_nodes = [node for node in spec if not selected or node.get("node_id") in selected]
        node_ids = [str(node.get("node_id") or "") for node in spec_nodes]
        if not node_ids:
            return []
        async with self.session_factory() as db:
            rows = (
                await db.execute(
                    select(BidWizardSection, BidWritingTask.created_at)
                    .join(BidWritingTask, BidWritingTask.id == BidWizardSection.task_id)
                    .where(
                        BidWritingTask.wizard_id == wizard_id,
                        BidWizardSection.node_id.in_(node_ids),
                        BidWizardSection.status.in_(("generated", "written")),
                    )
                    .order_by(BidWritingTask.created_at.desc())
                )
            ).all()
        latest_by_node: dict[str, BidWizardSection] = {}
        for section, _created in rows:  # 最新任务先到先得
            latest_by_node.setdefault(str(section.node_id), section)
        from backend.config import get_settings

        workspace = Path(get_settings().workspace_path)
        chapters: list[dict[str, Any]] = []
        for node in spec_nodes:
            section = latest_by_node.get(str(node.get("node_id")))
            if section is None:
                continue
            content = ""
            if section.content_path:
                path = Path(section.content_path)
                if not path.is_absolute():
                    path = workspace / path
                try:
                    content = path.read_text(encoding="utf-8", errors="replace")
                except Exception:
                    logger.exception(
                        "bid-wizard review chapter read failed: task=%s node=%s",
                        self.task_id,
                        section.node_id,
                    )
                    continue
            if not content.strip():
                continue
            chapters.append(
                {
                    "node_id": str(section.node_id),
                    "title": str(section.title or node.get("title") or section.node_id),
                    "content": content,
                    "word_count": int(section.word_count or 0) or visible_word_count(content),
                    # 原位信息（2026-10-25 复盘）：终态编号重排须按章节原任务/原路径回写，
                    # 否则审读任务的合并视角改不到撰写任务文件，机检态≠写入态
                    "content_path": str(section.content_path or ""),
                    "task_id": str(section.task_id or ""),
                }
            )
        return chapters

    async def _ensure_section_row(self, node: dict[str, Any]) -> None:
        async with self.session_factory() as db:
            existing = (
                await db.execute(
                    select(BidWizardSection.id).where(
                        BidWizardSection.task_id == self.task_id,
                        BidWizardSection.node_id == node["node_id"],
                    )
                )
            ).scalar_one_or_none()
            if existing is None:
                db.add(
                    BidWizardSection(
                        task_id=self.task_id,
                        node_id=node["node_id"][:200],
                        title=node["title"][:500],
                        summary=str(node.get("summary") or "")[:2_000] or None,
                        chart_plan=node.get("charts"),
                        status="pending",
                    )
                )
                await db.commit()

    async def _set_section_status(self, node_id: str, **fields: Any) -> None:
        async with self.session_factory() as db:
            row = (
                await db.execute(
                    select(BidWizardSection).where(
                        BidWizardSection.task_id == self.task_id,
                        BidWizardSection.node_id == node_id,
                    )
                )
            ).scalar_one()
            for key, value in fields.items():
                setattr(row, key, value)
            await db.commit()

    async def _mark_section_failed(self, node_id: str, message: str) -> None:
        try:
            await self._set_section_status(node_id, status="failed", error_message=message[:2_000])
        except Exception:
            logger.exception(
                "bid-wizard review revision failure mark failed: task=%s node=%s", self.task_id, node_id
            )

    async def _load_tender_evidence(self, wizard: Any) -> TenderEvidence | None:
        """招标原文索引：项目下全部招标文件的解析全文（与解读步骤的 _merged_tender_markdown 同源）。

        读不到（老项目的招标文件已删 / 解析产物不在）返回 None——回查门禁与原文片段都不做，
        审读退回只看要点的旧行为；任何异常都不能影响审读本身。
        """
        try:
            async with self.session_factory() as db:
                rows = (
                    await db.execute(
                        select(Document)
                        .where(
                            Document.project_id == wizard.project_id,
                            Document.doc_type == "tender",
                        )
                        .order_by(Document.created_at.asc())
                    )
                ).scalars().all()
            from backend.config import get_settings

            workspace = Path(get_settings().workspace_path)
            parts: list[str] = []
            for document in rows:
                if not document.parsed_markdown_path:
                    continue
                path = Path(document.parsed_markdown_path)
                if not path.is_absolute():
                    path = workspace / path
                try:
                    parts.append(
                        await asyncio.to_thread(path.read_text, encoding="utf-8", errors="replace")
                    )
                except OSError:
                    logger.warning(
                        "bid-wizard review tender markdown unreadable: task=%s path=%s",
                        self.task_id,
                        document.parsed_markdown_path,
                    )
            if not parts:
                logger.info("bid-wizard review tender evidence unavailable: task=%s", self.task_id)
                return None
            return await asyncio.to_thread(TenderEvidence, "\n\n".join(parts))
        except Exception:
            logger.exception("bid-wizard review tender evidence load failed: task=%s", self.task_id)
            return None

    async def _revise_section(
        self,
        node: dict[str, Any],
        *,
        current_content: str,
        node_findings: list[dict[str, str]],
        requirements_text: str,
        spec: list[dict[str, Any]],
        score_items_text: str,
        fig_mode: str,
        global_findings_text: str = "",
        rejection_items_text: str = "",
        tender_text: str = "",
        tender_evidence: TenderEvidence | None = None,
        is_software_bid: bool | None = True,
    ) -> dict[str, Any]:
        self._publish("section_started", {"node_id": node["node_id"], "title": node["title"]})
        await self._ensure_section_row(node)
        await self._set_section_status(node["node_id"], status="generating")
        findings_text = "\n".join(
            "- [%s] %s：%s" % (item["severity"], item["where"] or "本章", item["issue"])
            for item in node_findings
        )
        # 父章与子节同批时正文按全稿约定只是章首导语（与 write 路径 chapter_intro_plan 同口径）：
        # 修订同样禁止把父章扩写成全章正文——那会与独立生成的子节成对/三重重复（2026-10-24 质量轮回归）
        intro_children = chapter_intro_plan(spec).get(str(node["node_id"]))
        user_prompt = (
            REVIEW_REVISE_USER_TEMPLATE.replace("__OUTLINE_TEXT__", _outline_text(spec))
            .replace("__REQUIREMENTS_TEXT__", requirements_text or "无")
            .replace("__TENDER_REQ_TEXT__", tender_text or "（无）")
            .replace("__REJECTION_ITEMS_TEXT__", rejection_items_text or "（无）")
            .replace("__GLOBAL_FINDINGS_TEXT__", global_findings_text or "（无）")
            .replace("__SCORE_ITEMS_TEXT__", score_items_text or "（无直接对应的评分项）")
            .replace(
                "__CURRENT_CONTENT__", (current_content or "")[:REVIEW_REVISE_INPUT_MAX_CHARS]
            )
            .replace("__FINDINGS_TEXT__", findings_text or "（无）")
        )
        if intro_children:
            user_prompt += (
                "\n\n注意：本节点是父章节，其正文按全稿约定只是章首导语"
                "（其下小节由系统另行成文，不包含在本正文内）。修订后仍须保持导语形态——"
                "1-2 个自然段、只概述本章定位与各小节安排，严禁展开任何小节正文、"
                "输出小节标题、表格或图示；导语过短不是问题，与子节重复才是问题。"
            )
        body = strip_code_fence(
            await self.llm.generate(review_revise_system_prompt(is_software_bid), user_prompt)
        )
        if not body:
            raise RuntimeError(f"章节「{node['title']}」修订结果为空")
        body = clamp_mermaid_blocks(close_unterminated_mermaid_fence(body))
        if fig_mode == "bidfig":
            body = clamp_bidfig_blocks(close_unterminated_bidfig_fence(body))
            body, fig_repair = await tighten_bidfig_fences(self.llm, body)
            if fig_repair["repaired"] or fig_repair["degraded"]:
                logger.info(
                    "bidfig tighten (review): task=%s node=%s repaired=%d degraded=%d",
                    self.task_id,
                    node["node_id"],
                    fig_repair["repaired"],
                    fig_repair["degraded"],
                )
        if intro_children:
            # 父章导语机械兜底（与 write 路径同款）：修订越界输出小节标题时截断到首个标题行之前
            body = sanitize_chapter_intro(body)
        body = strip_leading_title_headings(body, str(node.get("title") or ""))
        level = max(1, min(6, int(node.get("level") or 1)))
        content = f"{'#' * level} {node['title']}\n\n{body}"[:SECTION_RESULT_MAX_CHARS]

        section_path = self.workspace_dir / "sections" / f"{_safe_filename(node['node_id'])}.md"
        section_path.parent.mkdir(parents=True, exist_ok=True)
        section_path.write_text(content, encoding="utf-8")
        word_count = visible_word_count(content)
        await self._set_section_status(
            node["node_id"],
            status="generated",
            content_path=str(section_path),
            word_count=word_count,
            error_message=None,
        )
        # 修订不自动写入 Word：章节此前多已写入，沿用「替换 Word 中本章」交互（防重复插入）
        self._publish(
            "revision_completed",
            {"node_id": node["node_id"], "title": node["title"], "word_count": word_count},
        )
        return {
            "node_id": node["node_id"],
            "title": node["title"],
            "word_count": word_count,
            "content": content,
            "article_count": int(node.get("article_count") or 2),
            "text_count": int(node.get("text_count") or 400),
            # 原位信息：终态编号重排按此回写（见 _persist_section_content）
            "content_path": str(section_path),
            "task_id": self.task_id,
        }

    async def _persist_section_content(self, item: dict[str, Any], content: str) -> None:
        """按章节原位置回写：跨任务章写回其原任务文件与行（读取口径「最新任务先到
        先得」不变）；无原路径时落本任务 sections/ 并确保行存在。只刷新 word_count——
        written 是页面写入 Word 的回报状态，编号重排不得打回 generated。"""
        node_id = str(item.get("node_id") or "")
        if not node_id:
            return
        word_count = visible_word_count(content)
        target: Path | None = None
        src = str(item.get("content_path") or "")
        if src:
            candidate = Path(src)
            if not candidate.is_absolute():
                from backend.config import get_settings

                candidate = Path(get_settings().workspace_path) / candidate
            if candidate.parent.exists():
                target = candidate
        if target is None:
            target = self.workspace_dir / "sections" / f"{_safe_filename(node_id)}.md"
            target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        owners = [str(item.get("task_id") or ""), self.task_id]
        async with self.session_factory() as db:
            row = None
            for task_id in dict.fromkeys(owner for owner in owners if owner):
                row = (
                    await db.execute(
                        select(BidWizardSection).where(
                            BidWizardSection.task_id == task_id,
                            BidWizardSection.node_id == node_id,
                        )
                    )
                ).scalar_one_or_none()
                if row is not None:
                    break
            if row is None:
                db.add(
                    BidWizardSection(
                        task_id=self.task_id,
                        node_id=node_id[:200],
                        title=str(item.get("title") or node_id)[:500],
                        status="generated",
                        content_path=str(target),
                        word_count=word_count,
                    )
                )
            else:
                row.word_count = word_count
                if not row.content_path:
                    row.content_path = str(target)
            await db.commit()

    async def _renumber_and_persist(
        self, items: list[dict[str, Any]], *, info: dict[str, Any]
    ) -> list[dict[str, Any]]:
        """终态编号唯一权威：图题归一（剥 LLM 自带号+删围栏邻位冗余题注行+补占位号）
        → 全稿确定性重排（每章每类 X-1..N，题注与正文引用同步）→ 改动章按原路径回写。
        LLM 修订会随手重排编号（2026-10-25 复盘：修订章表1-5 与未修订章表3-3 撞号、
        机检 0 error 却与成稿不符）——本步骤在修订循环前后各跑一次，机检与落盘都在
        同一态上，保证「质检通过的=写入 Word 的」。"""
        items, fig_stats = normalize_figure_captions(items)
        items, renum_stats = renumber_captions(items)
        changed = set(fig_stats.get("changed_nodes") or []) | set(renum_stats.get("changed_nodes") or [])
        for item in items:
            node_id = str(item.get("node_id") or "")
            if node_id not in changed:
                continue
            try:
                await self._persist_section_content(item, str(item.get("content") or ""))
            except Exception:
                logger.exception(
                    "bid-wizard caption renumber persist failed: task=%s node=%s",
                    self.task_id, node_id,
                )
        if changed:
            info["renumbered_captions"] = int(info.get("renumbered_captions") or 0) + int(
                renum_stats.get("remapped") or 0
            )
            merged_nodes = list(info.get("renumbered_nodes") or [])
            for node_id in list(renum_stats.get("changed_nodes") or []) + list(
                fig_stats.get("changed_nodes") or []
            ):
                if node_id not in merged_nodes:
                    merged_nodes.append(node_id)
            info["renumbered_nodes"] = merged_nodes
            info["figure_titles_normalized"] = {
                "titles": fig_stats.get("titles", 0),
                "stripped": fig_stats.get("stripped", 0),
                "removed_lines": fig_stats.get("removed_lines", 0),
            }
            logger.info(
                "bid-wizard caption normalize+renumber: task=%s titles=%d stripped=%d "
                "removed_lines=%d remapped=%d nodes=%d",
                self.task_id, fig_stats.get("titles"), fig_stats.get("stripped"),
                fig_stats.get("removed_lines"), renum_stats.get("remapped"), len(changed),
            )
        return items

    async def auto_fix_machine_errors(
        self,
        *,
        spec: list[dict[str, Any]],
        requirements: Optional[dict[str, Any]],
        analysis: Optional[dict[str, Any]],
        sections: list[dict[str, Any]],
    ) -> tuple[list[dict[str, Any]], list[dict[str, str]], dict[str, Any]]:
        """质检自动修复闭环：机检 error 转定向修订 finding，逐章修订后复检。

        撰写任务（生成完成后）与审读任务（修订复算后）共用。error 清零或轮次用尽即停；
        单章修订失败保留原文（原文仍是可用基线），下轮复检仍报则再试。全稿级 stance
        冲突不直接下发 detail，而是按 stance_conflict_targets 的裁决口径定向下发涉事章
        （与审读轮 ①.5 同款指令），并把裁决注入 global_findings_text 保证涉事章同一结论。
        返回 (最终章节列表, 最终机检条目, auto_fix 摘要)。
        """
        requirements = requirements or {}
        analysis = analysis or {}
        spec_by_id = {str(node.get("node_id")): node for node in spec}
        outline_ids = {str(node.get("node_id") or "") for node in spec}
        # 文档顺序＝spec 顺序（重编号/压缩挑选都依赖全稿顺序）
        order_index = {str(node.get("node_id") or ""): index for index, node in enumerate(spec)}
        current = sorted(
            (dict(section) for section in sections),
            key=lambda item: order_index.get(str(item.get("node_id") or ""), len(order_index)),
        )
        # 大纲图表规划 → 机检规划图兑现核对（⑩）
        planned_figures = {
            str(node.get("node_id") or ""): (node.get("charts") or []) for node in spec
        }
        # 标的物是否软件/系统（ai_instruction_leak：非软件标里的「本系统」报 error；拿不准不报）
        is_software_bid = subject_is_software_bid(analysis)

        def _all_checks(items: list[dict[str, Any]]) -> list[dict[str, str]]:
            checks = draft_checks(
                items,
                style_card=requirements.get("style_card"),
                outline_ids=outline_ids,
                planned_figures=planned_figures,
                is_software_bid=is_software_bid,
            )
            try:
                checks.extend(
                    capability_stance_issues(spec, items, requirements.get("capability_map"))
                )
            except Exception:
                logger.exception(
                    "bid-wizard auto-fix capability checks failed: task=%s", self.task_id
                )
            return checks

        def _overlong_findings(items: list[dict[str, Any]]) -> dict[str, dict[str, str]]:
            """超稿压缩 finding（软预算收敛，2026-10-25 复盘：真实成稿为目标 180%、
            仅告警无收敛，篇幅与费用双超）：叶子节实际 > 规划×ratio 且超 600 字。"""
            ratio = _auto_fix_overlong_ratio()
            if ratio <= 0:
                return {}
            all_ids = [str(item.get("node_id") or "") for item in items]
            findings: dict[str, dict[str, str]] = {}
            for item in items:
                node_id = str(item.get("node_id") or "")
                if not node_id or node_id not in spec_by_id:
                    continue
                if any(other.startswith(node_id + ".") for other in all_ids if other != node_id):
                    continue  # 父章导语按约定精短，不参与压缩
                content = str(item.get("content") or "")
                actual = int(item.get("word_count") or 0) or visible_word_count(content)
                planned = max(
                    (int(item.get("article_count") or 2)) * (int(item.get("text_count") or 400)), 1
                )
                if actual > planned * ratio and actual - planned > AUTO_FIX_OVERLONG_MIN_EXCESS:
                    findings[node_id] = {
                        "node_id": node_id,
                        "severity": "medium",
                        "where": "篇幅（超稿压缩）",
                        "issue": (
                            "本章约 %d 字，达规划篇幅（约 %d 字）的 %d%%——请把本章压缩到约 %d 字"
                            "（允许 ±20%%）：删除重复展开与空泛修饰、合并同类表格与图示，"
                            "保留全部评分项响应、关键指标/承诺与图表编号" % (
                                actual, planned, int(actual * 100 / planned), planned,
                            )
                        )[:500],
                    }
            return findings

        def _error_findings(items: list[dict[str, Any]]) -> dict[str, list[dict[str, str]]]:
            findings: dict[str, list[dict[str, str]]] = {}

            def _add(node_id: str, where: str, issue: str) -> None:
                if node_id and node_id in spec_by_id:
                    findings.setdefault(node_id, []).append(
                        {"node_id": node_id, "severity": "high", "where": where, "issue": issue[:500]}
                    )

            for issue in _all_checks(items):
                if str(issue.get("severity")) != "error":
                    continue
                node_id = str(issue.get("node_id") or "")
                issue_type = str(issue.get("type") or "")
                detail = str(issue.get("detail") or "")
                if not node_id:
                    if issue_type == "forbidden_word":
                        # 全稿级禁用词分派到实际含残留词的章节（其余全稿级 error 由
                        # stance targets 按裁决口径下发）
                        from backend.agent.bid_doc_checks import _forbidden_residual_count

                        for item in items:
                            candidate = str(item.get("node_id") or "")
                            content = str(item.get("content") or "")
                            for raw in (requirements.get("style_card") or {}).get("forbidden_words") or []:
                                word = str(raw or "").strip()
                                if word and _forbidden_residual_count(content, word)[0]:
                                    hint = AUTO_FIX_TYPE_HINTS.get("forbidden_word", "")
                                    _add(
                                        candidate,
                                        "机检（forbidden_word）",
                                        ("口径卡禁用词「%s」在本章出现（技术术语除外）——%s" % (word, hint))[:500],
                                    )
                        continue
                    continue  # 全稿级（stance_conflict）由下方 targets 按裁决口径下发
                hint = AUTO_FIX_TYPE_HINTS.get(issue_type)
                _add(
                    node_id,
                    "机检（%s）" % issue_type or "机检",
                    (detail + ("——" + hint if hint else ""))[:500],
                )
            try:
                for target in stance_conflict_targets(items):
                    ruling = str(target.get("ruling") or "")
                    if not ruling:
                        continue
                    for affected in sorted(
                        (target.get("open_nodes") or set()) | (target.get("restricted_nodes") or set())
                    ):
                        _add(
                            affected,
                            "全稿口径（%s）" % target["topic"],
                            (
                                "（机检自动检出）全稿对「%s」并存多种口径，统一裁决为：%s。"
                                "请把本章与该裁决冲突的表述改写为裁决口径"
                                "（自动降级/无条件启用在线等表述删除或改为「经授权后可启用」），"
                                "本章内前后矛盾的同类表述一并对齐。" % (target["topic"], ruling)
                            )[:500],
                        )
            except Exception:
                logger.exception(
                    "bid-wizard auto-fix stance findings failed: task=%s", self.task_id
                )
            return findings

        checks = _all_checks(current)
        errors = [item for item in checks if str(item.get("severity")) == "error"]
        overlong = _overlong_findings(current)
        info: dict[str, Any] = {
            "enabled": _auto_fix_enabled(),
            "rounds": 0,
            "initial_errors": len(errors),
            "fixed_total": 0,
            "remaining_errors": len(errors),
            "revised_nodes": [],
            "renumbered_captions": 0,
            "renumbered_nodes": [],
            "overlong_initial": len(overlong),
            "compressed_nodes": [],
            # 修订后篇幅回补过的正文小节（2026-12-09）
            "length_restored": [],
        }
        if not info["enabled"]:
            return current, checks, info

        # 确定性图表编号重排（零 LLM，2026-10-25 复盘：图5-1×2/表7-1×3 各节独立起号）：
        # 每章每类按题注出现顺序编为 X-1..N，题注与正文引用同步替换；改动章节按原路径回写
        current = await self._renumber_and_persist(current, info=info)
        checks = _all_checks(current)
        errors = [item for item in checks if str(item.get("severity")) == "error"]
        overlong = _overlong_findings(current)
        info["overlong_initial"] = len(overlong)
        # 重排本身就是一种修复：此时就要把「剩余 error 数」更新成重排后的实况——否则重排已经清零、
        # 摘要里却还留着初始的数（2026-12-09 预发布 130 章的任务：初始 6 条图表重号，重排后 0 条，
        # remaining_errors 仍是 6，排查时会被误读成「自动修复没修完」）
        info["remaining_errors"] = len(errors)

        if not errors and not overlong:
            return current, checks, info

        requirements_text = build_requirements_text(requirements)
        scoring_items = scoring_items_of(analysis)
        generation_options = generation_options_of(requirements)
        fig_mode = (
            str(generation_options.get("fig_mode") or "bidfig") if generation_options else "bidfig"
        )
        rejections_text = rejection_items_text(analysis)
        tender_text = tender_requirements_text(analysis)

        for round_no in range(1, AUTO_FIX_MAX_ROUNDS + 1):
            self._check_cancel()
            error_findings = _error_findings(current)
            overlong_findings = _overlong_findings(current)
            findings: dict[str, list[dict[str, str]]] = {}
            for node_id in set(error_findings) | set(overlong_findings):
                merged = list(error_findings.get(node_id, []))
                if node_id in overlong_findings:
                    merged.append(overlong_findings[node_id])
                findings[node_id] = merged
            affected = [
                str(node.get("node_id"))
                for node in spec
                if str(node.get("node_id")) in findings
            ][: auto_fix_nodes_per_round(len(current))]
            if not affected:
                break
            info["rounds"] = round_no
            self._publish(
                "phase",
                {"phase": "auto_fixing", "round": round_no, "section_total": len(affected)},
            )
            # 全稿口径基准：立场裁决下发给每个涉事章的修订调用，各章按同一结论对齐
            global_findings_text = (
                "\n".join(
                    "- %s" % finding["issue"]
                    for node_id in affected
                    for finding in error_findings.get(node_id, [])
                    if str(finding.get("where") or "").startswith("全稿口径")
                )[:4_200]
                or "（无）"
            )
            for node_id in affected:
                self._check_cancel()
                section = next(
                    (item for item in current if str(item.get("node_id")) == node_id), None
                )
                if section is None:
                    continue
                if node_id in overlong_findings and node_id not in info["compressed_nodes"]:
                    info["compressed_nodes"].append(node_id)
                try:
                    revised = await self._revise_section(
                        spec_by_id[node_id],
                        current_content=str(section.get("content") or ""),
                        node_findings=findings[node_id],
                        requirements_text=requirements_text,
                        spec=spec,
                        score_items_text=render_score_items_text(
                            score_items_for_node(spec, spec_by_id[node_id], scoring_items)
                        ),
                        fig_mode=fig_mode,
                        global_findings_text=global_findings_text,
                        rejection_items_text=rejections_text,
                        tender_text=tender_text,
                        # 机检修订同样按标的物类型取提示词：非软件标不得写进能力三态口径词
                        is_software_bid=subject_is_software_bid(analysis),
                    )
                except BidWizardCancelled:
                    raise
                except Exception:
                    logger.exception(
                        "bid-wizard auto-fix revise failed: task=%s node=%s", self.task_id, node_id
                    )
                    continue
                current = [
                    revised if str(item.get("node_id")) == node_id else item for item in current
                ]
                if node_id not in info["revised_nodes"]:
                    info["revised_nodes"].append(node_id)
            checks = _all_checks(current)
            errors = [item for item in checks if str(item.get("severity")) == "error"]
            if not errors and not _overlong_findings(current):
                break
        # 修订后篇幅回补（2026-12-09 预发布实测：自动修复把一章从 11,344 字改写到 9,952 字，跌到规划的
        # 62%）。修订是整章重写，长度并不可控；被修订的正文小节若因此跌破 70%，按撰写阶段同款续写补回。
        # 放在终态重排之前——续写新增的图表要跟着一起编号归一。
        charts_enabled = bool(generation_options.get("charts", True)) if generation_options else True
        current, info["length_restored"] = await self._restore_revised_short_sections(
            current,
            revised=set(info["revised_nodes"]),
            spec=spec,
            analysis=analysis,
            requirements_text=requirements_text,
            charts_enabled=charts_enabled,
            fig_mode=fig_mode,
            scoring_items=scoring_items,
        )
        # 终态重排（2026-10-25 复盘）：循环内 LLM 修订会随手改编号/重排题注，
        # 收尾必须再归一一次，机检以归一后的态为准——保证「质检通过的=写入 Word 的」
        current = await self._renumber_and_persist(current, info=info)
        checks = _all_checks(current)
        errors = [item for item in checks if str(item.get("severity")) == "error"]
        info["remaining_errors"] = len(errors)
        info["fixed_total"] = max(0, int(info["initial_errors"]) - len(errors))
        return current, checks, info

    async def _restore_revised_short_sections(
        self,
        items: list[dict[str, Any]],
        *,
        revised: set[str],
        spec: list[dict[str, Any]],
        analysis: dict[str, Any],
        requirements_text: str,
        charts_enabled: bool,
        fig_mode: str,
        scoring_items: list[dict[str, Any]],
    ) -> tuple[list[dict[str, Any]], list[str]]:
        """质检修订后篇幅回补：本次被修订、且修订后不足预算 70% 的正文小节各续写一次。

        返回 (新的章节列表, 回补过的章节编号)。回补失败或模型判定无可续写时保留修订后的内容——
        回补只做锦上添花，不能影响已经完成的质检修复。
        """
        spec_by_id = {str(node.get("node_id") or ""): node for node in spec}
        all_ids = [str(item.get("node_id") or "") for item in items]
        analysis_json = json.dumps(analysis or {}, ensure_ascii=False)[:ANALYSIS_JSON_MAX_CHARS]
        restored: list[str] = []
        result: list[dict[str, Any]] = []
        for item in items:
            node_id = str(item.get("node_id") or "")
            node = spec_by_id.get(node_id)
            is_leaf = node is not None and not any(
                other.startswith(node_id + ".") for other in all_ids if other != node_id
            )
            if node_id not in revised or not is_leaf:
                result.append(item)
                continue
            heading, sep, body = str(item.get("content") or "").partition("\n")
            body = body.lstrip("\n")
            before = visible_word_count(body)
            if not should_continue_section(before, node_budget_words(node)):
                result.append(item)
                continue
            self._check_cancel()
            try:
                addition = await continue_section(
                    self.llm,
                    node,
                    draft=body,
                    analysis_json=analysis_json,
                    requirements_text=requirements_text,
                    spec=spec,
                    material_chunks=_REVISION_RESTORE_MATERIAL_NOTE,
                    charts_enabled=charts_enabled,
                    fig_mode=fig_mode,
                    score_items_text=render_score_items_text(
                        score_items_for_node(spec, node, scoring_items)
                    ),
                )
            except BidWizardCancelled:
                raise
            except Exception:
                logger.exception(
                    "bid-wizard auto-fix length restore failed: task=%s node=%s", self.task_id, node_id
                )
                result.append(item)
                continue
            if not addition:
                result.append(item)
                continue
            new_body = append_continuation(body, addition)
            new_content = f"{heading}\n\n{new_body}" if sep else new_body
            item = {**item, "content": new_content, "word_count": visible_word_count(new_content)}
            try:
                await self._persist_section_content(item, new_content)
            except Exception:
                logger.exception(
                    "bid-wizard auto-fix length restore persist failed: task=%s node=%s",
                    self.task_id, node_id,
                )
            restored.append(node_id)
            logger.info(
                "bid-wizard auto-fix length restore: task=%s node=%s before=%d after=%d budget=%d",
                self.task_id, node_id, before, int(item["word_count"]), node_budget_words(node),
            )
            result.append(item)
        return result, restored

    async def run(self) -> dict[str, Any]:
        context = await self._load_context()
        task = context["task"]
        wizard = context["wizard"]
        self._wizard_id = wizard.id
        spec = context["spec"]
        requirements = context["requirements"] or {}
        chapters = await self._load_latest_chapters(wizard.id, spec, context["selected"])
        if not chapters:
            raise RuntimeError("没有可审读的已生成章节")

        requirements_text = build_requirements_text(requirements)
        generation_options = generation_options_of(requirements)
        fig_mode = str(generation_options.get("fig_mode") or "bidfig") if generation_options else "bidfig"
        scoring_items = scoring_items_of(context["analysis"])
        rejections_text = rejection_items_text(context["analysis"])
        tender_text = tender_requirements_text(context["analysis"])
        # 招标原文证据与回查门禁（2026-12-21 复盘 50 号 §六）：审读此前只看得到 20 条解读要点，
        # 要点里没有的尺寸/分值/条款被成批判成「招标文件未给出」并自动删掉
        tender_evidence = await self._load_tender_evidence(wizard)
        is_software_bid = subject_is_software_bid(context["analysis"])
        spec_by_id = {str(node.get("node_id")): node for node in spec}

        # ① 审读（Reader）：按章分批；单批失败不终止整轮（审读是增值非必需环节）。
        # 继续修订（review_continue，2026-11-19 生产工单）：跳过 Reader 通读，沿用上轮
        # 审读结论（carried_findings/pending_nodes 由 API 创建任务时自上轮 summary 拷贝），
        # 只修订剩余问题章——费用与时长均低于完整审读，预估口径见 estimate_review_continue_usage。
        action = "review"
        if isinstance(task.summary, dict):
            action = str(task.summary.get("action") or "review")
        is_continue = action == "review_continue"
        findings: list[dict[str, str]] = []
        valid_nodes = {chapter["node_id"] for chapter in chapters}
        pending_nodes: list[str] = []
        if is_continue:
            raw_carried = task.summary.get("carried_findings") if isinstance(task.summary, dict) else None
            for item in raw_carried if isinstance(raw_carried, list) else []:
                if not isinstance(item, dict) or not item.get("issue"):
                    continue
                node_id = str(item.get("node_id") or "")
                if node_id not in valid_nodes:
                    continue
                findings.append(
                    {
                        "node_id": node_id,
                        "severity": str(item.get("severity") or "low"),
                        "where": str(item.get("where") or "")[:120],
                        "issue": str(item.get("issue") or "")[:500],
                    }
                )
            raw_pending = task.summary.get("pending_nodes") if isinstance(task.summary, dict) else None
            pending_nodes = [
                str(node)
                for node in (raw_pending if isinstance(raw_pending, list) else [])
                if str(node) in valid_nodes
            ]
        else:
            self._publish("phase", {"phase": "reviewing", "section_total": len(chapters)})
            for batch in batch_review_chapters(chapters):
                self._check_cancel()
                # 正在审读的批（2026-11-19 用户反馈）：前端全目录展示时据此给本章标「审读中」
                self._publish("review_batch", {"nodes": [item["node_id"] for item in batch]})
                chapters_text = "\n\n".join(
                    "### 章节 %s %s\n%s" % (chapter["node_id"], chapter["title"], chapter["content"][:REVIEW_CHAPTER_MAX_CHARS])
                    for chapter in batch
                )
                try:
                    payload = await self.llm.generate_json(
                        REVIEW_FINDINGS_SYSTEM_PROMPT,
                        REVIEW_FINDINGS_USER_TEMPLATE.replace("__OUTLINE_TEXT__", _outline_text(spec))
                        .replace("__REQUIREMENTS_TEXT__", (requirements_text or "无")[:SPEC_CONTEXT_MAX_CHARS])
                        .replace("__TENDER_REQ_TEXT__", tender_text or "（无）")
                        .replace("__TENDER_EVIDENCE_TEXT__", tender_evidence_block(tender_evidence, chapters_text))
                        .replace("__REJECTION_ITEMS_TEXT__", rejections_text or "（无）")
                        .replace("__CONFIRM_WORDING__", confirm_wording(is_software_bid))
                        .replace("__CHAPTERS__", chapters_text),
                    )
                    findings.extend(normalize_review_findings(payload, valid_nodes))
                    self._publish("review_findings", {"total": len(findings)})
                except BidWizardCancelled:
                    raise
                except Exception:
                    logger.exception("bid-wizard review findings batch failed: task=%s", self.task_id)
            findings = findings[:review_findings_limit(len(chapters))]

        # ①.4 回查门禁（2026-12-21 复盘 50 号 §六）：断言「招标文件未给出 X」而 X 在招标原文里检索
        # 得到的意见降为 low——必须排在跨章传播（①.7）与修订选章（②）之前，降下来的既不传播也不修订；
        # 续修轮带过来的上轮意见（carried_findings）同样过一遍。没有招标原文时不动
        guard_downgraded: list[dict[str, str]] = []
        try:
            findings, guard_downgraded = guard_absence_findings(findings, tender_evidence)
            if guard_downgraded:
                self._publish("review_findings", {"total": len(findings)})
                logger.warning(
                    "bid-wizard review tender guard downgraded %d findings: task=%s %s",
                    len(guard_downgraded),
                    self.task_id,
                    [
                        "%s:%s" % (item.get("node_id"), str(item.get("issue") or "")[:60])
                        for item in guard_downgraded[:12]
                    ],
                )
        except Exception:
            logger.exception("bid-wizard review tender guard failed: task=%s", self.task_id)

        # ①.5 口径冲突定向收敛（2026-10-24 第 2 轮质量轮）：机检检出跨章口径冲突后，
        # 涉事章若无 Reader finding 就不会进修订集（上轮统一方案只落实到有意见的 2.4/2.5
        # 的机制根因）——给每个涉事章补一条带裁决口径的 high finding，驱动各章按同一口径改写
        try:
            for target in stance_conflict_targets(chapters):
                ruling = str(target.get("ruling") or "")
                if not ruling:
                    continue
                affected_nodes = sorted(
                    (target.get("open_nodes") or set()) | (target.get("restricted_nodes") or set())
                )
                for affected in affected_nodes:
                    if affected not in valid_nodes:
                        continue
                    findings.append(
                        {
                            "node_id": affected,
                            "severity": "high",
                            "where": "全稿口径（%s）" % target["topic"],
                            "issue": (
                                "（机检自动检出）全稿对「%s」并存多种口径，统一裁决为：%s。"
                                "请把本章与该裁决冲突的表述改写为裁决口径"
                                "（自动降级/无条件启用在线等表述删除或改为「经授权后可启用」），"
                                "本章内前后矛盾的同类表述一并对齐。" % (target["topic"], ruling)
                            )[:500],
                        }
                    )
            self._publish("review_findings", {"total": len(findings)})
        except Exception:
            logger.exception("bid-wizard stance convergence findings failed: task=%s", self.task_id)

        # ①.6 图表占位定向清理（2026-10-24 第 3 轮质量轮）：chart_placeholder 机检上轮只报警，
        # 修订触发仍靠 Reader 配额（覆盖随机漏检、暗标主题 3 个 error 卡 gate）——转为 per-node
        # medium finding 驱动修订，同主题他章建议值可复用
        try:
            for issue in chart_placeholder_issues(chapters):
                if issue.get("node_id") in valid_nodes:
                    findings.append(
                        {
                            "node_id": str(issue["node_id"]),
                            "severity": "medium",
                            "where": "图表",
                            "issue": "（机检自动检出）%s" % str(issue.get("detail") or "")[:450],
                        }
                    )
            self._publish("review_findings", {"total": len(findings)})
        except Exception:
            logger.exception("bid-wizard chart placeholder findings failed: task=%s", self.task_id)

        # ①.7 同源跨章意见传播（第 3 轮质量轮）：Reader 的归并意见常在 issue 里点名关联章节
        # （「并见 1.1 末段、1.3 表第 8 行…三处同步统一」），但修订只按 node_id 触发主章——
        # 把 issue 文本点名的其他章节号复制为 per-node finding，同步意见才能真正落到各章
        try:
            propagated: list[dict[str, str]] = []
            for item in findings:
                if item["severity"] not in ("high", "medium"):
                    continue
                # 传播项不再二次传播（2026-11-19 预发布实测膨胀根因之一：传播副本的 issue
                # 仍点名其他章节号，下一轮被当作源再传播，findings 逐轮翻倍）
                if str(item["issue"]).startswith("（同源跨章意见"):
                    continue
                issue_text = item["issue"]
                mentioned = [
                    other
                    for other in sorted(valid_nodes, key=len, reverse=True)
                    if other != item["node_id"]
                    and re.search(r"(?<![\d.])%s(?![\d.])" % re.escape(other), issue_text)
                ]
                for other in mentioned[:3]:
                    propagated.append(
                        {
                            "node_id": other,
                            "severity": item["severity"],
                            "where": item["where"] or "本章",
                            "issue": "（同源跨章意见，主章 %s）%s"
                            % (item["node_id"], issue_text)[:500],
                        }
                    )
            findings.extend(propagated)
        except Exception:
            logger.exception("bid-wizard finding propagation failed: task=%s", self.task_id)
        # 去重+封顶（两分支统一收口；reader 分支此前的 [:上限] 只管 Reader 原始输出）
        findings = dedupe_review_findings(findings, limit=review_findings_limit(len(chapters)))

        # ② 修订（Revise）：仅 high/medium 触发；severity 优先选章（2026-11-19 生产工单：
        # 原按大纲序截断曾把 11 个含 high 的章挤出修订集、medium-only 章反占名额），
        # 超出单轮上限的章记入 revision_pending（供「继续修订」与 UI 说明，不再静默丢弃）；
        # 续修轮沿用上轮 pending 清单（已 severity 优先）继续取满；low 只进报告
        actionable, revision_pending = prioritize_review_revisions(
            chapters,
            findings,
            limit=review_revision_limit(len(chapters)),
            candidates=pending_nodes if is_continue else None,
        )
        self._publish("phase", {"phase": "revising", "section_total": len(actionable)})
        # 全稿口径基准：跨章 high 发现注入每个修订调用——口径/指标/承诺类问题跨章可见，
        # 修订代理才能按同一结论对齐（2026-10-24 质量轮：验收指标四章分裂、在线算力三套说法）；
        # 固定首行=口径呈现基准（第 3 轮质量轮：1.4 口径声明与 1.2 口径定义分裂为裸（请补充））。
        # 首行里 confirm 态的写法随标的物类型取：非软件标不写「本项目建设内容」类口径词（复盘 50 号 §六）
        if is_software_bid is False:
            baseline = (
                "全稿口径呈现基准：待确认（confirm）事项一律保留（请补充）占位与交付时限锚点，"
                "用面向采购人的交付性表述说明确认时点，不写「本项目建设内容」「需求确认阶段固化」"
                "这类软件项目口径词；"
            )
        else:
            baseline = (
                "全稿口径呈现基准：confirm 态条目一律写「本项目建设内容（具体规则需求确认阶段固化）」"
                "并保留交付时限锚点；"
            )
        global_findings_text = (
            baseline + "口径声明/对照表内不以裸「（请补充）」作为口径值，素材无实际编号时用功能名标注。\n"
            + "\n".join(
                "- [%s] %s %s：%s"
                % (item["severity"], item["node_id"], item["where"] or "", item["issue"])
                for item in findings
                if item["severity"] == "high"
            )
        )[:4_200] or "（无）"
        revised_map: dict[str, dict[str, Any]] = {}
        # 修订回看拦下的章（修订稿把招标原文里有、驱动意见质疑过的规格/分值/时限删没了——保留审读前正文）
        rejected_revisions: list[dict[str, Any]] = []
        for node_id in actionable:
            self._check_cancel()
            node = spec_by_id.get(node_id)
            if node is None:
                continue
            chapter = next(item for item in chapters if item["node_id"] == node_id)
            node_findings = [
                item
                for item in findings
                if item["node_id"] == node_id and item["severity"] in ("high", "medium")
            ]
            # 本章的招标原文片段：按本章正文 + 驱动意见里点名的尺寸/数值/短语检索——被质疑的取值
            # 在招标原文里有没有，修订模型当场看得到
            node_tender_text = (
                (tender_text or "")
                + "\n\n【招标文件原文检索片段（按本章正文与审读意见检索）】\n"
                + tender_evidence_block(
                    tender_evidence,
                    chapter["content"][:REVIEW_REVISE_INPUT_MAX_CHARS],
                    extra="\n".join(str(item.get("issue") or "") for item in node_findings),
                )
            )
            try:
                result = await self._revise_section(
                    node,
                    current_content=chapter["content"],
                    node_findings=node_findings,
                    requirements_text=requirements_text,
                    spec=spec,
                    score_items_text=render_score_items_text(
                        score_items_for_node(spec, node, scoring_items)
                    ),
                    fig_mode=fig_mode,
                    global_findings_text=global_findings_text,
                    rejection_items_text=rejections_text,
                    tender_text=node_tender_text,
                    tender_evidence=tender_evidence,
                    is_software_bid=is_software_bid,
                )
                if result.get("revision_rejected"):
                    rejected_revisions.append(
                        {"node_id": node_id, "lost": list(result["revision_rejected"])}
                    )
                    continue
                revised_map[node_id] = result
            except BidWizardCancelled:
                raise
            except Exception as exc:
                message = str(exc)[:500]
                await self._mark_section_failed(node_id, message)
                self._publish("section_failed", {"node_id": node_id, "error": message})

        self._check_cancel()
        # 修订后全稿状态复算（final = 修订版优先，未修订章用原内容）
        final_sections: list[dict[str, Any]] = []
        for chapter in chapters:
            result = revised_map.get(chapter["node_id"])
            if result is not None:
                final_sections.append(result)
                continue
            node = spec_by_id.get(chapter["node_id"], {})
            final_sections.append(
                {
                    "node_id": chapter["node_id"],
                    "title": chapter["title"],
                    "content": chapter["content"],
                    "word_count": chapter["word_count"],
                    "article_count": int(node.get("article_count") or 2),
                    "text_count": int(node.get("text_count") or 400),
                    # 未修订章来自更早任务：终态重排须写回其原任务文件（读取口径「最新任务先到先得」不变）
                    "content_path": chapter.get("content_path") or "",
                    "task_id": chapter.get("task_id") or "",
                }
            )
        review_of = ""
        if isinstance(task.summary, dict):
            review_of = str(task.summary.get("review_of") or "")
        # 质检自动修复闭环（2026-10-25，同撰写路径）：修订复算后机检仍有 error 时继续
        # 定向修复+复检直至清零——修订掷骰子引入的新缺陷也在这里兜住
        checks: list[dict[str, str]] = []
        auto_fix_info: dict[str, Any] = {}
        try:
            final_sections, checks, auto_fix_info = await self.auto_fix_machine_errors(
                spec=spec,
                requirements=requirements,
                analysis=context["analysis"],
                sections=final_sections,
            )
        except BidWizardCancelled:
            raise
        except Exception:
            logger.exception("bid-wizard review draft_checks/auto-fix failed: task=%s", self.task_id)
        summary: dict[str, Any] = {
            "action": action,
            "review_of": review_of,
            "chapters_total": len(chapters),
            "findings": findings,
            "findings_total": len(findings),
            "revised_nodes": list(revised_map),
            "revised_total": len(revised_map),
            # 有问题但本轮未获修订名额的章（severity 优先截断剩余）——驱动「继续修订」
            # 入口与 UI 说明（2026-11-19 生产工单：此前静默截断，11 个含 high 的章被跳过）
            "revision_pending": revision_pending,
            "revision_pending_total": len(revision_pending),
            "word_count": sum(int(item.get("word_count") or 0) for item in final_sections),
            "auto_fix": auto_fix_info,
            # 招标原文回查（2026-12-21 复盘 50 号 §六）：被门禁降级的意见（原文里能检索到的「招标文件
            # 未给出」断言）、修订回看拦下未采用的章（修订稿删了招标明文）；没有招标原文时两项皆空
            "tender_guard": {
                "evidence_available": bool(tender_evidence is not None and tender_evidence.available),
                "downgraded_total": len(guard_downgraded),
                "downgraded": [
                    {"node_id": item.get("node_id"), "severity": item.get("severity")}
                    for item in guard_downgraded
                ],
                "revision_rejected": rejected_revisions,
            },
        }
        summary["doc_checks"] = checks
        try:
            summary["score_coverage"] = score_coverage_matrix(
                spec, [chapter["node_id"] for chapter in chapters], scoring_items
            )
        except Exception:
            logger.exception("bid-wizard review score_coverage failed: task=%s", self.task_id)
        try:
            summary["fig_stats"] = fig_stats_of(final_sections, fig_mode)
        except Exception:
            logger.exception("bid-wizard review fig_stats failed: task=%s", self.task_id)
        return summary
