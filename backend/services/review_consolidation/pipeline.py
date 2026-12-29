"""汇总层编排：A 原子化 ∥ C1 台账 →（B 归组 ∥ C2 对账 ∥ 总体报告 LLM）→ 收尾.

被 report_agent.generate_overall_report 调用，分三步：

1. run_stage1(ctx)          A 原子化与 C1 评分台账并行，共用一个阶段预算；
2. run_stage2(ctx)          B 归组与 C2 对账（调用方把它和总体报告 LLM 放在一起并行）；
3. finish(ctx, report)      回填涉废标标记与关联评分项，排序、统计，产出清单与评分表。

各部件独立降级；本模块任何未预料的异常都由调用方兜住（清单退回 P0 粒度），
绝不阻塞报告生成。
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Optional

from backend.services.review_consolidation.atomize import atomize_all, load_report_sections
from backend.services.review_consolidation.common import (
    assign_keys,
    check_item_row,
    finalize_checklist,
    get,
    hint_row,
    split_hint_packs,
    index_check_item_packs,
    row_inline_severity,
    rule_doc_code,
)
from backend.services.review_consolidation.e_seal import (
    apply_e_seal_process_guard,
    bid_has_platform_seals,
    e_seal_note,
    find_e_seal_clause,
)
from backend.services.review_consolidation.grouping import group_items
from backend.services.review_consolidation.llm import CallBudget, ConsolidationLlm
from backend.services.review_consolidation.scoring import (
    _round_scores,
    build_evidence_text,
    build_ledger,
    build_score_evidence,
    category_table,
    locate_ledger,
    make_score_table,
    reconcile_scores,
    write_back_score_refs,
)

logger = logging.getLogger(__name__)


@dataclass
class ConsolidationOptions:
    """开关与预算（来自 Settings；测试可直接构造）."""

    consolidation_enabled: bool = True
    grouping_enabled: bool = True
    score_table_enabled: bool = True
    budget_seconds: float = 90.0
    call_timeout: float = 60.0
    concurrency: int = 6
    rate_limit_wait: float = 90.0       # 汇总层调用等集群限流器放行的最长时间（秒）
    rate_wait_total: float = 150.0      # 单任务累计等限流的额度（秒），用完后回到 10 秒短等待


def options_from_settings() -> ConsolidationOptions:
    from backend.config import get_settings

    s = get_settings()
    return ConsolidationOptions(
        consolidation_enabled=bool(s.review_consolidation_enabled),
        grouping_enabled=bool(s.review_grouping_enabled),
        score_table_enabled=bool(s.review_score_table_enabled),
        budget_seconds=float(s.review_consolidation_budget_seconds),
        call_timeout=float(s.review_consolidation_call_timeout),
        concurrency=int(s.review_consolidation_concurrency),
        rate_limit_wait=float(getattr(s, "review_consolidation_rate_limit_wait", 90.0)),
        rate_wait_total=float(getattr(s, "review_consolidation_rate_wait_total", 150.0)),
    )


@dataclass
class ConsolidationContext:
    """一个任务的汇总层上下文（输入、中间产物、统计）."""

    task_id: str
    todos: list
    findings: list
    options: ConsolidationOptions
    # [(document_id, 文件名, parsed_markdown_path)]：项目下已解析的招标文件
    tender_docs: list = field(default_factory=list)
    # 该任务投标文档的页数上限（多份取最大；docx / 无可靠 page_count 时为 None，不做越界判断）
    page_limit: Optional[int] = None
    llm_client: Any = None
    meter_usage: bool = False
    # 台账复用查找：(招标文件 id 列表) -> 同项目最近任务记下的台账（没有为 None）
    reuse_lookup: Optional[Callable[[list[str]], Awaitable[Optional[dict]]]] = None

    # 中间产物
    rows: list = field(default_factory=list)          # 已分配行键的清单行
    rows_initialized: bool = False                    # stage1 是否已产出并完成 E001 过滤（区分"全滤空"与"未产出"）
    degraded: list = field(default_factory=list)
    llm: Optional[ConsolidationLlm] = None
    budget: Optional[CallBudget] = None
    ledger: Optional[dict] = None                     # {stated_total, groups, items, balanced, ...}
    ledger_status: str = "not_found"                  # ok | incomplete | not_found | reused
    ledger_source: list = field(default_factory=list)
    score_table: Optional[dict] = None                # 对账成功后的评分表
    score_failed: bool = False                        # 对账调用失败 → 收尾时退回大类级
    # 总体报告 LLM 调用前按清单预判的废标风险等级（写进了提示词）；收尾时与最终等级比对
    prompt_level: Optional[str] = None
    # 各子代理的工具调用记录 {规则编码: [{name, arguments, result}…]}（agent_steps），图片取证门禁用；
    # 拿不到（老任务 / 查询失败）时为空字典，门禁不生效
    tool_calls_by_rule: dict = field(default_factory=dict)
    # 该任务投标文档里预识别成功且有内容的图片名（document_image_annotations，状态 ok 且有标签或 OCR 文本）；
    # 拿不到时为空集合——门禁就只认子代理自己调过的识图工具
    annotated_images: set = field(default_factory=set)
    # 该任务投标文件的扫描 / OCR 可读情况（2026-12-29：低可读扫描件上的「未见 / 缺失」类断言不定 critical）；
    # 拿不到时为默认值（low_yield=False），门禁不生效
    bid_scan_facts: Any = None
    # 统计（日志用）
    stats: dict = field(default_factory=dict)
    started_at: float = field(default_factory=time.monotonic)


# ---------------------------------------------------------------------------
# 第 1 步：A 原子化 ∥ C1 台账
# ---------------------------------------------------------------------------

def p0_rows(ctx: ConsolidationContext) -> list:
    """P0 粒度的清单行（一个不合规明细一行），已分配行键."""
    rows: list[dict] = []
    packs, hint_packs = split_hint_packs(index_check_item_packs(ctx.findings, ctx.todos))
    for pack in packs:
        for f in pack.findings:
            rows.append(check_item_row(pack, f))
    for pack in hint_packs:
        for f in pack.findings:
            rows.append(hint_row(pack, f))
    assign_keys(rows)
    return rows


def _make_llm(ctx: ConsolidationContext) -> ConsolidationLlm:
    if ctx.llm_client is None:
        from backend.services.llm_factory import create_llm_client

        # 汇总层是结构化整理（拆分 / 归组 / 台账 / 对账），输出是短 JSON：关掉思考模式。
        # 开着思考时单次调用十几到几十秒，12–17 个大类在 90 秒预算里跑不完。
        ctx.llm_client = create_llm_client(timeout=ctx.options.call_timeout, thinking=False)
    return ConsolidationLlm(
        ctx.llm_client,
        meter_usage=ctx.meter_usage,
        call_timeout=ctx.options.call_timeout,
        concurrency=ctx.options.concurrency,
        rate_limit_wait=ctx.options.rate_limit_wait,
        rate_wait_total=ctx.options.rate_wait_total,
    )


async def _atomize(ctx: ConsolidationContext) -> None:
    # 提示性包（其他观察 / 预检提示）不拆分：一个明细一行，直接挂在拆分结果后面
    packs, hint_packs = split_hint_packs(index_check_item_packs(ctx.findings, ctx.todos))
    md_by_rule: dict[str, list] = {}
    for pack in packs:
        todo = pack.todo
        report_path = get(get(todo, "result"), "report_path") if todo is not None else None
        if report_path and pack.rule_name not in md_by_rule:
            md_by_rule[pack.rule_name] = await asyncio.to_thread(load_report_sections, report_path)
    result = await atomize_all(packs, llm=ctx.llm, budget=ctx.budget, md_by_rule=md_by_rule)
    assign_keys(result.rows)
    if hint_packs:
        hint_rows = [hint_row(pack, f) for pack in hint_packs for f in pack.findings]
        assign_keys(hint_rows)
        result.rows.extend(hint_rows)
    ctx.rows = result.rows
    ctx.degraded.extend(result.degraded)
    ctx.stats["dropped"] = result.dropped
    ctx.stats["parent_page_dropped"] = result.parent_page_dropped
    ctx.stats["inline_severity"] = result.inline_severity


async def _build_ledger(ctx: ConsolidationContext) -> None:
    location = await asyncio.to_thread(locate_ledger, ctx.tender_docs)
    if not location.text:
        return
    ctx.ledger_source = location.sources
    if ctx.reuse_lookup is not None:
        try:
            reused = await ctx.reuse_lookup(list(location.tender_doc_ids))
        except Exception:  # noqa: BLE001 — 复用查找失败只是多一次调用
            logger.exception("[Consolidation] ledger reuse lookup failed")
            reused = None
        if isinstance(reused, dict) and reused.get("items"):
            ctx.ledger = dict(reused)
            ctx.ledger_status = "reused"
            return
    ledger, status = await build_ledger(location, llm=ctx.llm, budget=ctx.budget)
    if ledger:
        ledger["tender_doc_ids"] = list(location.tender_doc_ids)
        ledger["tender_source"] = list(location.sources)
    ctx.ledger, ctx.ledger_status = ledger, status


PART_LABELS = {"atomize": "原子化", "ledger": "评分台账", "grouping": "归组", "scoring": "评分对账"}


async def _run_parts(parts: list[tuple[str, Any]], ctx: ConsolidationContext) -> None:
    """并行跑各部件并等全部结束；单个部件抛异常只记日志，不影响其它部件."""
    results = await asyncio.gather(*(coro for _, coro in parts), return_exceptions=True)
    for (name, _), result in zip(parts, results):
        if isinstance(result, BaseException):
            logger.error("[Consolidation] %s crashed", name, exc_info=result)
            if name == "scoring":
                ctx.score_failed = True       # 收尾时退回大类级并在 degraded 里说明
            else:
                ctx.degraded.append(f"{PART_LABELS.get(name, name)}阶段异常，已降级")


async def _e_seal_process_guard(ctx: ConsolidationContext) -> None:
    """平台后置签章守卫（2026-12-21 复盘 50 号 §三）：招标文件规定投标文件在电子平台加盖 CA 电子签章、
    且本次任务没有在任何图片里检出投标人印章、也没看到 PDF 签章注释（送审的是未签章草稿）时，E001 的
    「未盖章」类行降为 minor、不涉废标、不标待确认，「未签字 / 签字栏空白」类行改为 major + 待确认
    （委托代理人签字多数要线下手写后扫描插入，不能一概当流程性放过）。必须排在判定表之后、总体报告
    组装之前——严重段看到的才是改过的等级。任何失败只是不降级。"""
    try:
        from backend.services.review_consolidation.conflicts import seal_facts_from_tool_calls

        if not any((row.get("rule_code") or "").upper() == "E001" for row in ctx.rows):
            return
        e001_calls = ctx.tool_calls_by_rule.get("E001") or []
        # 文件里已经检出投标人印章、或解析出了 PDF 签章注释：不是未签章的草稿，缺章结论照旧
        if seal_facts_from_tool_calls(e001_calls) or bid_has_platform_seals(e001_calls):
            return
        clause = await asyncio.to_thread(find_e_seal_clause, ctx.tender_docs)
        if not clause:
            return
        handled = apply_e_seal_process_guard(ctx.rows, clause)
        if not handled:
            return
        ctx.stats["e_seal_process"] = sum(1 for r in handled if r.get("e_seal_kind") == "seal")
        ctx.stats["e_seal_signature"] = sum(1 for r in handled if r.get("e_seal_kind") == "signature")
        ctx.degraded.append(e_seal_note(clause, handled))
        logger.info(
            "[Consolidation] e-seal process guard handled %d rows for task=%s: %s | clause=%s",
            len(handled),
            ctx.task_id,
            [f"{r.get('key')}:{r.get('e_seal_kind')}:{str(r.get('title') or '')[:30]}" for r in handled[:12]],
            clause[:120],
        )
    except Exception:  # noqa: BLE001 — 守卫失败只是不降级
        logger.exception("[Consolidation] e-seal process guard failed")


def _scan_readability_guard(ctx: ConsolidationContext) -> None:
    """扫描投标件可读性门禁（2026-12-29 生产反馈）：投标文件是扫描件且预识别 OCR 几乎读不出字时，
    清单里说它「未见 / 缺失」什么的行无法核实——不再定 critical、不涉废标、标待确认并写明原因。
    排在判定表与签章守卫之后、总体报告组装之前。任何失败只是不处理。"""
    try:
        from backend.services.review_consolidation.scan_gate import (
            apply_scan_readability_gate,
            scan_gate_note,
        )

        facts = ctx.bid_scan_facts
        if facts is None or not getattr(facts, "low_yield", False):
            return
        handled = apply_scan_readability_gate(ctx.rows, facts)
        if not handled:
            return
        ctx.stats["scan_gated"] = len(handled)
        ctx.stats["scan_gated_critical"] = sum(1 for r in handled if r.get("severity_before_scan_gate") == "critical")
        ctx.degraded.append(scan_gate_note(facts, handled))
        logger.info(
            "[Consolidation] scan readability gate handled %d rows for task=%s: facts=%s rows=%s",
            len(handled), ctx.task_id, getattr(facts, "to_dict", lambda: None)(),
            [f"{r.get('key')}:{str(r.get('title') or '')[:30]}" for r in handled[:12]],
        )
    except Exception:  # noqa: BLE001 — 门禁失败只是不处理
        logger.exception("[Consolidation] scan readability gate failed")


async def run_stage1(ctx: ConsolidationContext) -> None:
    """A 原子化与 C1 评分台账并行（共用阶段预算）；各自失败互不影响；末尾按判定表定级."""
    ctx.started_at = time.monotonic()
    score_on = ctx.options.score_table_enabled
    atomize_on = ctx.options.consolidation_enabled
    if not score_on and not atomize_on:
        ctx.rows = _apply_e001_filter(ctx, p0_rows(ctx))
        ctx.rows_initialized = True
        table_pass(ctx)
        await _e_seal_process_guard(ctx)
        _scan_readability_guard(ctx)
        return
    try:
        ctx.llm, ctx.budget = _make_llm(ctx), CallBudget(ctx.options.budget_seconds)
    except Exception:  # noqa: BLE001 — 连 LLM 客户端都建不出来：全部走兜底
        logger.exception("[Consolidation] create LLM client failed")
        ctx.rows = _apply_e001_filter(ctx, p0_rows(ctx))
        ctx.rows_initialized = True
        ctx.degraded.append("汇总层 LLM 客户端创建失败，清单按检查项粒度给出")
        table_pass(ctx)
        await _e_seal_process_guard(ctx)
        _scan_readability_guard(ctx)
        return

    parts: list[tuple[str, Any]] = []
    if score_on:
        parts.append(("ledger", _build_ledger(ctx)))
    if atomize_on:
        parts.append(("atomize", _atomize(ctx)))
    await _run_parts(parts, ctx)
    if not ctx.rows:
        ctx.rows = p0_rows(ctx)
    ctx.rows = _apply_e001_filter(ctx, ctx.rows)
    ctx.rows_initialized = True
    # 判定表在这里就定级：后面 build_report_input 组装总体报告的严重段时看到的才是最终等级
    # （38 号复盘：严重段用的是定级前的等级，16 条 critical 落错了段）
    table_pass(ctx)
    await _e_seal_process_guard(ctx)
    _scan_readability_guard(ctx)


# ---------------------------------------------------------------------------
# 第 2 步：B 归组 ∥ C2 对账
# ---------------------------------------------------------------------------

async def _group(ctx: ConsolidationContext) -> None:
    ctx.stats["groups"] = await group_items(ctx.rows, llm=ctx.llm)


async def _score(ctx: ConsolidationContext) -> None:
    ledger = ctx.ledger or {}
    ledger_items = ledger.get("items") or []
    if not ledger_items:
        return                                  # 没有台账：收尾时退回大类级
    pack = build_score_evidence(ctx.todos, ctx.findings, ctx.rows)
    ctx.stats["evidence_chars"] = len(build_evidence_text(pack))
    rows = await reconcile_scores(
        ledger_items, pack, {r["key"]: r for r in ctx.rows}, llm=ctx.llm,
    )
    if rows is None:
        ctx.score_failed = True
        return
    ctx.score_table = make_score_table(
        _round_scores(rows),
        ledger_status=ctx.ledger_status,
        stated_total=ledger.get("stated_total"),
        tender_source=list(ctx.ledger_source),
        groups=[dict(g) for g in (ledger.get("groups") or [])],
        ledger={
            "tender_doc_ids": list(ledger.get("tender_doc_ids") or []),
            "groups": [dict(g) for g in (ledger.get("groups") or [])],
            "items": [dict(i) for i in ledger_items],
            "balanced": ledger.get("balanced"),
        },
    )


async def run_stage2(ctx: ConsolidationContext) -> None:
    """B 归组与 C2 对账各自独立降级；任一失败不影响另一个。之后跑 D 矛盾调和（零 LLM）."""
    parts: list[tuple[str, Any]] = []
    if ctx.rows:
        if ctx.options.consolidation_enabled and ctx.options.grouping_enabled:
            parts.append(("grouping", _group(ctx)))
        if ctx.options.score_table_enabled:
            parts.append(("scoring", _score(ctx)))
    await _run_parts(parts, ctx)
    reconcile_step(ctx)


# ---------------------------------------------------------------------------
# D 跨子代理矛盾调和（挂在 B 之后；零 LLM）
# ---------------------------------------------------------------------------

def collect_tool_calls(steps: list, todos: list) -> dict[str, list[dict]]:
    """把 agent_steps 的行整理成 {规则编码: [按调用顺序的工具记录]}.

    agent_steps 的行只带 todo_id，规则名从 todos（todo.id → rule_doc_name）对出来。
    子代理每个 LLM 步在 agent_steps 里一行：tool_args.tool_calls 是这一步发起的调用
    （name / arguments），tool_result.tool_results 是对应的结果（name / result.content）。
    两边按出现顺序对齐（Mini-Agent 逐个执行同一轮的 tool_calls）。对不出规则的行跳过。
    """
    rule_by_todo: dict[str, str] = {}
    for todo in todos or []:
        todo_id = get(todo, "id")
        code = rule_doc_code(get(todo, "rule_doc_name"))
        if todo_id and code:
            rule_by_todo[str(todo_id)] = code
    by_rule: dict[str, list[dict]] = {}
    for step in steps or []:
        rule = rule_by_todo.get(str(get(step, "todo_id") or ""))
        if not rule:
            continue
        calls = get(get(step, "tool_args"), "tool_calls") or []
        results = get(get(step, "tool_result"), "tool_results") or []
        for i, call in enumerate(calls):
            if not isinstance(call, dict):
                continue
            result = results[i] if i < len(results) and isinstance(results[i], dict) else {}
            content = result.get("result") if isinstance(result.get("result"), dict) else {}
            by_rule.setdefault(rule, []).append({
                "name": str(call.get("name") or result.get("name") or ""),
                "arguments": call.get("arguments") or call.get("args") or {},
                "result": content.get("content") if isinstance(content, dict) else None,
            })
    return by_rule


def _row_text(row: dict) -> str:
    """判定用文本：标题 + 问题 + 引用."""
    return "\n".join(str(row.get(k) or "") for k in ("title", "problem", "source_quote"))


# 句读：谓语、实质词里的通配一律不跨句读。「未见…印章」曾把上一分句的"未见提供"和下一分句的
# "甲方印章字迹模糊"拼成一个匹配（「…未见提供；甲方印章…」），整条实质 major 行被当成纯签章删掉
_NOT_PUNCT = r"[^，。；、！？：:,;!?\n]"
# 语境剥离：先剔除文档/章节名、括号内栏目名、日期/页类名词，避免实质缺陷落在这些名称上被误判为签章问题。
# 「签署页 / 签章页 / 盖章页」是材料页、「签订日期」是日期栏，都是名词而不是签章动作：不先剔掉，
# 「无验收结论、无签字页」会被读成「无签字」（37 号样本 A）
_SEAL_CONTEXT_STRIP_RE = re.compile(
    r"《?公章对投标专用章授权书(?:（格式）|\(格式\))?》?|"
    r"[（(][^）)]{0,12}(?:盖章|公章|印章|签字|签章|签署)[^）)]{0,12}[）)]|"
    r"(?:签署|签订|签字|签章)(?:日期|时间|页)|盖章页"
)
# 签章缺失/待核验谓语（要求明确谓语，不因裸名词"公章/盖章/签署"触发）
_SEAL_PREDICATE_RE = re.compile(
    r"未加盖|未盖(?:单位)?公章|未盖章|未签字|未签章|"
    r"未按(?:要求|格式|规定)(?:签署|盖章|签字|签章)|"
    r"无(?:手写)?签(?:名|字|章)(?!页)|无(?:单位)?(?:公章|印章)(?!要求)|"
    r"缺少?(?:单位)?(?:公章|印章|法人章|骑缝章|签字|签章)|"
    r"签(?:字|章|署|名)(?:或|及|和|与)?(?:盖章|签字|签章|签名)?(?:栏|处)(?:均|皆|为|均为)?(?:空白|未填|缺失|无(?:任何)?(?:实际)?内容)|"
    r"盖章栏(?:空白|未填|缺失)|"
    r"签章缺失|签(?:字|名)(?:与|和|及|、)(?:个人)?(?:公章|印章|盖章|签章)(?:均|皆)?缺失|"
    rf"未见{_NOT_PUNCT}{{0,8}}(?:公章|印章|签章|签字|手写签名)|"
    rf"未检出{_NOT_PUNCT}{{0,8}}(?:公章|印章|签章|手写签名)|"
    rf"(?:加盖|盖章|签字|签章|印章){_NOT_PUNCT}{{0,8}}"
    rf"(?:(?:无法|未能){_NOT_PUNCT}{{0,6}}(?:确认|核实|核验|辨认)|待确认|未检出)|"
    rf"(?:签章|签字|盖章|印章)(?:情况)?[待需](?:人工)?(?:确认|核对|核实|核验)|"
    rf"仅(?:有|保留){_NOT_PUNCT}{{0,12}}(?:模板文字|占位符){_NOT_PUNCT}{{0,16}}(?:签字|盖章|公章|签章)"
)
# 剥离纯签章栏位描述，避免"签字栏未填"误触发实质缺陷词"未填"
_SEAL_FIELD_BLANK_RE = re.compile(
    r"(?:签(?:字|章|署)栏|盖章栏)(?:空白|未填写|未填|缺失)"
)
# 实质缺陷保护词：宁漏勿误杀（不以裸文档名无条件放行，聚焦真实实质缺陷信号）。
# 第二段是材料完整性 / 错页 / 涂改类信号（37 号）：这类行常在末尾顺带提一句签章，不得当纯签章行删
_SUBSTANTIVE_ISSUE_RE = re.compile(
    r"最高限价|超限价|偏离|偏差|未响应|遗漏.{0,8}项|"
    r"未提供.{0,12}(?:承诺函|证明|材料|清单|方案|报表|执照|证书|合同|身份证|复印件|扫描件)|"
    r"不(?:完全)?一致|错误|笔误|错别字|名称.{0,6}不符|编号.{0,6}不符|"
    r"授权期限|过期|失效|伪造|弄虚作假|机器码|"
    r"未填写|未录入|未勾选|漏填|全部空白|整页空白|整份未填写|整体空白|整表.{0,6}(?:空白|XXX)|"
    r"模板占位|占位符|XXX|被删除|未保留|误填|误标|空白模板|未经填写|本体缺失|"
    r"落款日期|递交截止时间|零对价|固定文字被改动|汇总|无法比对|"
    r"缺(?:少|失).{0,6}(?:封面|姓名|名称|金额|报价|工期|日期|内容|条款|附件)|"
    r"(?:姓名|名称|单位名称|金额|报价|总价|单价|工期|交货期|有效期|质保期|保证金).{0,6}(?:空白|缺失|未填|不符|有误|超|低|高)|"
    r"扫描件不完整|(?:材料|资料)(?:不完整|不全)|大面积缺失|实体文件|涂改|遮盖|篡改|"
    r"无验收结论|未载明|未显示|递交份数|密封(?:封条|要求|情况)|"
    rf"等(?:无法|未能|不能)(?:由|从|在|通过|据)|"
    rf"(?:名称|姓名|日期|金额)(?:与|和|及|、|／|/){_NOT_PUNCT}{{0,14}}(?:签字|签章|盖章)|"
    rf"仅(?:提供|附|含){_NOT_PUNCT}{{0,6}}(?:\d+\s*(?:页|张|份)|封面)|"
    rf"未见(?:提供|附)|实为{_NOT_PUNCT}{{0,10}}(?:合同|申请|协议|截图)|"
    rf"非{_NOT_PUNCT}{{0,10}}(?:竣工验收|验收|证明|合同|正式)(?:文件|报告|材料)|"
    rf"未(?:实际)?提供{_NOT_PUNCT}{{0,12}}(?:承诺函|证明|材料|清单|方案|报表|执照|证书|合同|身份证|复印件|扫描件|凭证|截图|保函|报告)|"
    rf"(?:材料|证明材料|证书|证件|报告|附件){_NOT_PUNCT}{{0,8}}(?<![签章字名印署])(?:缺失|缺少|不全|不完整|未提供|遗漏)"
)


def task_has_e001(todos: list | None, findings: list | None) -> bool:
    """判断本次审查任务是否勾选了 E001 签字盖章检查."""
    from backend.services.usage_context import seal_required_for_rule_doc

    if todos:
        return any(
            seal_required_for_rule_doc(
                getattr(t, "rule_doc_path", None)
                or (t.get("rule_doc_path") if isinstance(t, dict) else None)
                or getattr(t, "rule_doc_name", None)
                or (t.get("rule_doc_name") if isinstance(t, dict) else None)
            )
            for t in todos
        )
    if findings:
        return any(
            seal_required_for_rule_doc(
                getattr(f, "rule_doc_name", None)
                or (f.get("rule_doc_name") if isinstance(f, dict) else None)
            )
            for f in findings
        )
    return True


def _check_item_lines_all_seal(problem: str) -> bool:
    """P0 行的 problem 是整段检查说明：逐行看，每一行都有签章谓语才算纯签章.

    首句讲没盖章、后面的编号项讲别的缺陷，是这类行最常见的混合形态（「1. 执照复印件未盖公章
    2. 信用查询截图的查询时点早于投标截止日」）；标题和实质词都拦不住，这里按行兜底。
    """
    lines = [ln for ln in _SEAL_CONTEXT_STRIP_RE.sub("", problem).splitlines() if ln.strip()]
    return bool(lines) and all(_SEAL_PREDICATE_RE.search(ln) for ln in lines)


def is_pure_seal_signature_row(row: dict) -> bool:
    """判断一条清单行是否纯属签字/盖章问题（宁漏勿误杀，仅看 title + problem）.

    签章谓语必须出现在标题里：标题在讲别的缺陷、正文顺带提一句没盖章的，是「实质缺陷 + 未签章」
    的混合行，不删。P0 行（origin="check_item"，problem 是整段检查说明）再要求逐行都有谓语。
    """
    if not isinstance(row, dict):
        return False
    if (row.get("rule_code") or "").upper() == "E001":
        return False
    title = str(row.get("title") or "")
    problem = str(row.get("problem") or "")
    raw_text = " ".join((title, problem))
    cleaned = _SEAL_CONTEXT_STRIP_RE.sub("", raw_text)
    cleaned_title = _SEAL_CONTEXT_STRIP_RE.sub("", title)
    if not cleaned_title or not _SEAL_PREDICATE_RE.search(cleaned_title):
        return False
    substantive_text = _SEAL_FIELD_BLANK_RE.sub("", cleaned)
    if _SUBSTANTIVE_ISSUE_RE.search(substantive_text):
        return False
    if (row.get("origin") or "") == "check_item" and not _check_item_lines_all_seal(problem):
        return False
    return True


def filter_non_e001_seal_rows(rows: list) -> tuple[list, int]:
    """未勾选 E001 时，过滤掉纯签字/盖章类清单行，返回 (保留行, 过滤条数)."""
    kept = []
    removed = 0
    for row in rows or []:
        if is_pure_seal_signature_row(row):
            removed += 1
        else:
            kept.append(row)
    return kept, removed


def _apply_e001_filter(ctx: ConsolidationContext, rows: list) -> list:
    """在未勾选 E001 时执行汇总层纯签章过滤、重排行键并记录可观测日志."""
    if not rows or task_has_e001(ctx.todos, ctx.findings):
        return rows
    kept = []
    removed_rows = []
    for row in rows:
        if is_pure_seal_signature_row(row):
            removed_rows.append(row)
        else:
            kept.append(row)
    if removed_rows:
        ctx.stats["e001_filtered"] = ctx.stats.get("e001_filtered", 0) + len(removed_rows)
        assign_keys(kept)
        summary = [
            f"{r.get('key')}/{r.get('rule_code')}:{str(r.get('title') or '')[:40]}"
            for r in removed_rows
        ]
        logger.info(
            "[Consolidation] E001 scope guard filtered %d rows for task=%s: %s",
            len(removed_rows),
            ctx.task_id,
            summary,
        )
    return kept


_RANK = {"critical": 3, "major": 2, "minor": 1}
# 与前端清单的等级名一致（confirm_reason 是给用户看的）
_SEVERITY_LABEL_ZH = {"critical": "严重", "major": "重要", "minor": "一般"}


def apply_severity_table(
    rows: list,
    *,
    enabled: bool = True,
    only_new: bool = False,
    ignore_seal_terms: bool = False,
) -> dict:
    """按严重度判定表重写清单行的等级（doc 33 的 3.3）；返回统计.

    - 表命中：severity 用表的值，severity_source="table"；needs_confirmation 表示"看不清、要核对原件"；
      命中的词记在 severity_table_keyword（调表时看是哪个词改的等级）；
    - 表想把等级定到 minor 以上、而行文里自带「（轻微）/（minor）」标签：以行里的标签为准，不往上调，
      severity_source="table_low_label"（38 号复盘：「表述不一致（轻微）」被"不一致"升成 critical）；
    - 该检查项有表、措辞没对上任何 symptom（表外）：等级不动、needs_confirmation=True，
      severity_source="table_unmatched"（2026-12-04 起不再降成 major——被降的行里「报价超最高限价」
      「全文未见投标人公章」这类真废标项有二十多行，降级把它们藏了起来）；
    - 合规说明行 / 无问题陈述行（对没有表的规则同样认）：不是修改事项——按 minor 列出、不标待确认，
      severity_source="compliant_statement"；
    - 该规则没有表：不动，severity_source 按 "llm" / "inherited" 标注现状。
    等级被改写的行保留 severity_before_table。任何异常都由调用方兜住（只是不重写等级）。

    only_new：只处理还没有 severity_source 的行（已处理过的不重复改写——矛盾调和可能已经
    降过级，再按表重写会把降下来的 critical 升回去）。
    """
    from backend.services.review_consolidation.severity_tables import (
        CRITICAL,
        MAJOR,
        MINOR,
        resolve_severity,
        table_for,
    )

    stats = {
        "table": 0, "table_unmatched": 0, "compliant_statement": 0, "table_low_label": 0,
        "changed": 0, "capped": 0, "confirm": 0, "llm": 0, "inherited": 0, "skipped": 0,
    }
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        if row.get("severity_source") == "hint":
            # 提示性行（其他观察 / 预检提示）：等级由 hint_row 定，不按表重写，也不标表外待确认
            stats["hint"] = stats.get("hint", 0) + 1
            continue
        if only_new and row.get("severity_source"):
            stats["skipped"] += 1
            continue
        if not enabled:
            row["severity_source"] = "inherited" if row.get("severity_inherited") else "llm"
            stats[row["severity_source"]] += 1
            continue
        try:
            table = table_for(row.get("rule_code"), row.get("check_item"))
            r = resolve_severity(
                row.get("rule_code"), row.get("check_item"), _row_text(row),
                title=row.get("title"), problem=row.get("problem"), source_quote=row.get("source_quote"),
                ignore_seal_terms=ignore_seal_terms,
            )
        except Exception:  # noqa: BLE001 — 单行判定失败只跳过这一行
            logger.exception("[Consolidation] severity table lookup failed: %s", row.get("key"))
            continue
        if r is None or r["source"] is None:
            row["severity_source"] = "inherited" if row.get("severity_inherited") else "llm"
            stats[row["severity_source"]] += 1
            continue
        source, level = r["source"], r["level"]
        low_label = False
        # 只看这一条的标题句：整检查项合成的行（兜底路径）问题描述里有好几条，其中一条的「（轻微）」代表不了整行
        if source in ("table", "table_unmatched") and (level not in _RANK or _RANK[level] > 1) and (
            row_inline_severity(row.get("title"), row.get("problem")) == MINOR
        ):
            # 表没给等级（表外 / keep），或给的比 minor 高，而行文里自带「（轻微）/（minor）」：
            # 以行里的标签为准
            if level in _RANK:
                source = "table_low_label"
            level = MINOR
            low_label = True
        stats[source] = stats.get(source, 0) + 1
        row["severity_source"] = source
        if source != "compliant_statement":
            row["severity_table_keyword"] = r["keyword"]
        before = row.get("severity")

        # 1) 定了等级就用定下来的（表的等级 / 行内标签 / 合规陈述的 minor）；keep = 严重度不动
        if level in (CRITICAL, MAJOR, MINOR):
            row["severity"] = level
            row["severity_inherited"] = False
        if source == "compliant_statement":
            # 合规说明行：只是信息，不是待办；把上一次（若有）留下的待确认标记也撤掉
            row["compliant_note"] = True
            row["needs_confirmation"] = False
            row["confirm_reason"] = None
        # 2) 检查项的严重度上限（"只能人工确认"的检查项封顶在 major）
        capped = table.cap(row.get("severity")) if table is not None else row.get("severity")
        if capped != row.get("severity"):
            row["severity"] = capped
            stats["capped"] += 1
        if row.get("severity") != before:
            row["severity_before_table"] = before
            stats["changed"] += 1
        # 3) 待确认：表里说要核对原件 / 表外（等级不动，但要说明没按表定的原因）
        if r["confirm"]:
            row["needs_confirmation"] = True
            if source == "table_unmatched":
                judged = _SEVERITY_LABEL_ZH.get(row.get("severity_before_table") or row.get("severity"))
                shown = _SEVERITY_LABEL_ZH.get(row.get("severity"))
                if judged and judged != shown and low_label:
                    kept = f"子代理判定为「{judged}」，但行文里自带的等级标签是「{shown}」，按「{shown}」列出"
                elif judged and judged != shown:
                    # 只做人工确认的检查项封顶 major：写明「子代理判的」和「列出的」不是一档
                    kept = f"子代理判定为「{judged}」，该检查项只做人工确认、按「{shown}」列出"
                elif judged:
                    kept = f"按子代理判定的「{judged}」保留"
                else:
                    kept = "按子代理的判定保留"
                row["confirm_reason"] = (
                    f"该问题不在「{row.get('check_item') or ''}」的严重度判定表里，{kept}；请人工核对其性质"
                )
            elif not row.get("confirm_reason"):
                row["confirm_reason"] = "问题性质需要人工核对原件才能定性（如印章模糊、无法辨认，或单位、数值存疑）"
            stats["confirm"] += 1
    return stats


def _severity_table_step(
    rows: list,
    *,
    only_new: bool = False,
    ignore_seal_terms: bool = False,
) -> dict:
    """跑严重度判定表；开关与任何异常都在这里兜住（失败只是不重写等级）."""
    try:
        from backend.config import get_settings

        enabled = bool(getattr(get_settings(), "review_severity_table_enabled", True))
        return apply_severity_table(
            rows,
            enabled=enabled,
            only_new=only_new,
            ignore_seal_terms=ignore_seal_terms,
        )
    except Exception:  # noqa: BLE001 — 判定表失败只是不重写等级
        logger.exception("[Consolidation] severity table failed")
        return {}


def table_pass(ctx: ConsolidationContext, *, only_new: bool = False) -> None:
    """对 ctx.rows 跑一遍判定表，统计并进 ctx.stats["severity_table"]（多次跑的计数累加）."""
    if not ctx.rows:
        return
    stats = _severity_table_step(
        ctx.rows, only_new=only_new, ignore_seal_terms=not task_has_e001(ctx.todos, ctx.findings),
    )
    if not stats:
        return
    merged = dict(ctx.stats["severity_table"]) if only_new and ctx.stats.get("severity_table") else {}
    for k, v in stats.items():
        merged[k] = merged.get(k, 0) + v if isinstance(v, (int, float)) else v
    ctx.stats["severity_table"] = merged


def _image_gate_enabled() -> bool:
    try:
        from backend.config import get_settings

        return bool(getattr(get_settings(), "review_image_evidence_gate_enabled", True))
    except Exception:  # noqa: BLE001 — 读不到配置按开启处理（门禁只会加待确认，不会升级）
        return True


def reconcile_step(ctx: ConsolidationContext) -> None:
    """D：确定性预检 + 图片取证门禁。任何失败都只是不调和，绝不阻塞报告.

    - 补跑判定表（只处理还没定级的行）；
    - 预检：指控行 vs 其它大类的肯定性结论（同一主体 + 同一属性）→ 降为 major + 待确认；
    - 印章冲突：E001 在某页检出了印章、别的规则却说这一页没盖章 → 待确认并写明冲突（等级不动）；
    - 门禁：指控行所属子代理的取证里，章节图片清单有列出了却没识别的图（也没做过预识别）→ 只能判待确认
      （等级不动，只加待确认；取证不全与"结论相反"是两回事）。
    """
    if not ctx.rows:
        return
    try:
        # 判定表已在 run_stage1 末尾定过级；这里只补 stage1 之后才出现的行，再做矛盾调和——
        # 顺序要紧，反过来会把调和刚降下来的 critical 升回去
        table_pass(ctx, only_new=True)
        from backend.services.review_consolidation.conflicts import (
            check_image_evidence,
            evidence_from_task,
            find_seal_conflicts,
            image_gate_reason,
            needs_image_gate,
            reconcile,
            seal_facts_from_tool_calls,
        )

        verdict = reconcile(ctx.rows, evidence_from_task(ctx.findings, ctx.todos))
        if verdict.conflicts:
            ctx.degraded.extend(verdict.notes())
        ctx.stats["conflicts"] = len(verdict.conflicts)

        # E001 在某页检出了印章、别的规则却说这一页没盖章：同一事实两个结论，标待确认并写明冲突。
        # 这一步失败只是不标，不能连带把后面的图片取证门禁也跳过
        try:
            seal_conflicts = find_seal_conflicts(
                ctx.rows, seal_facts_from_tool_calls(ctx.tool_calls_by_rule.get("E001") or []),
            )
        except Exception:  # noqa: BLE001 — 印章事实整理失败只是不标冲突
            logger.exception("[Consolidation] seal conflict reconcile failed")
            seal_conflicts = []
        for row in seal_conflicts:
            ctx.degraded.append(f"{row.get('key')}：E001 的印章检出结果与该行「未盖章」的结论不一致，已标为待确认")
        ctx.stats["seal_conflicts"] = len(seal_conflicts)

        gated = 0
        gate_rows = ctx.rows if _image_gate_enabled() else []
        for row in gate_rows:
            if row.get("hint"):
                continue                            # 提示性行本来就不是取证结论
            if not needs_image_gate(_row_text(row)) or row.get("conflicts_with"):
                continue
            calls = ctx.tool_calls_by_rule.get(row.get("rule_code") or "")
            if not calls:
                continue
            v = check_image_evidence(
                calls, annotated=ctx.annotated_images, row_text=_row_text(row),
            )
            if not v.complete:
                row["needs_confirmation"] = True
                row["image_evidence"] = {
                    "listed": v.listed, "recognized": v.recognized, "preannotated": v.preannotated,
                    "missing": v.missing,
                }
                row["confirm_reason"] = row.get("confirm_reason") or image_gate_reason(v)
                gated += 1
        if gated:
            ctx.degraded.append(f"{gated} 条证照一致性结论的图片取证不完整，已标为待确认")
            ctx.stats["image_gated"] = gated
    except Exception:  # noqa: BLE001 — 调和失败只意味着不降级
        logger.exception("[Consolidation] conflict reconcile failed")


# ---------------------------------------------------------------------------
# 第 3 步：收尾
# ---------------------------------------------------------------------------

def _finalize_rejection_risk(ctx: ConsolidationContext, report: dict, rows: list) -> None:
    """涉废标回填之后，按最终的清单行重算废标风险等级（doc 33 的 3.4）.

    报告组装时只有"规则直接涉废标"的行带了标记，其余大类要等总体报告的判定回填，
    所以最终等级在这里定。预判等级（写进了提示词）与最终等级不一致时，模型那句理由
    是对着另一个等级写的——改用代码给出的说明，保证等级与理由说的是同一件事。
    任何失败都保留报告里已有的评级，不阻塞报告。
    """
    try:
        from backend.agent.report_agent import rejection_level_from_items

        final = rejection_level_from_items(rows)
        if final is None:
            return                                   # 清单行没带标记：沿用按风险条目的旧规则
        level, fallback_reason, basis = final
        risk = report.setdefault("rejection_risk", {"level": level, "reason": fallback_reason})
        if ctx.prompt_level is not None and ctx.prompt_level != level:
            logger.info(
                "[Consolidation] rejection level changed after backfill: prompt=%s final=%s "
                "(reason rewritten by code)", ctx.prompt_level, level,
            )
            risk["reason"] = fallback_reason
        risk["level"] = level
        risk["level_source"] = "code"
        risk["level_basis"] = basis
        ctx.stats["rejection_level"] = f"{level}/{basis}"
    except Exception:  # noqa: BLE001 — 评级失败只保留组装时的结果
        logger.exception("[Consolidation] finalize rejection risk failed")


def finish(ctx: ConsolidationContext, report: dict) -> dict:
    """回填涉废标标记与关联评分项 → 排序统计 → 把清单与评分表挂到报告上.

    返回 action_checklist；同时就地更新 report（schema_version=2）。
    """
    if ctx.rows_initialized:
        rows = ctx.rows
    else:
        rows = _apply_e001_filter(ctx, ctx.rows or p0_rows(ctx))
        ctx.rows, ctx.rows_initialized = rows, True

    # 严重度判定表（doc 33 的 3.3）：原子化 / 规则切分的行已在 run_stage1 末尾按表定过级；
    # 这里只补兜底生成的行（stage1 失败时 ctx.rows 为空，P0 行是上面这一句才生成的）
    table_pass(ctx, only_new=True)

    # 涉废标回填：规则编码之外的行，按所属检查项是否被总体报告判"涉及废标条款"
    judged: set[str] = set()
    for entry in (report.get("risk_sections") or {}).get("critical") or []:
        if entry.get("rejection_related"):
            judged.update(entry.get("item_keys") or [])
    for row in rows:
        if row.get("hint"):
            continue                # 提示性行不计涉废标（它们的行键本就不会进风险条目，这里再拦一道）
        # 平台后置签章的流程行（e_seal_process）即使被总体报告点名也不算涉废标
        if row["key"] in judged and not row.get("e_seal_process"):
            row["rejection_related"] = True

    _finalize_rejection_risk(ctx, report, rows)

    # 汇总层有调用因等限流超时而退化的，在报告里留一句（各部件自己的降级说明只说"已按条目切分"）
    if ctx.llm is not None:
        ctx.degraded.extend(ctx.llm.degraded_notes())

    if ctx.options.score_table_enabled:
        table = ctx.score_table
        if table is None:
            # 台账找不到 / 对账调用失败：退回 3 行大类级，行来自现有的 score_items
            if ctx.score_failed:
                ctx.degraded.append("评分对账未完成，评分表退回按检查大类给出")
            table = category_table(report.get("score_items") or [], ledger_status=ctx.ledger_status)
        write_back_score_refs(rows, table["rows"])
        report["score_table"] = table

    checklist = finalize_checklist(
        rows, degraded=list(dict.fromkeys(ctx.degraded)), page_limit=ctx.page_limit,
    )
    checklist["stats"]["e001_filtered"] = ctx.stats.get("e001_filtered", 0)
    # 印章冲突行数（E001 检出印章、别的规则说没盖章 → 待确认）：巡检与排障时不用逐行翻
    checklist["stats"]["seal_conflicts"] = ctx.stats.get("seal_conflicts", 0)
    # 平台后置签章守卫处理过的条数（单位章类 / 签字类）；没动过就不写，清单 stats 的结构保持原样
    if "e_seal_process" in ctx.stats:
        checklist["stats"]["e_seal_process"] = ctx.stats["e_seal_process"]
        checklist["stats"]["e_seal_signature"] = ctx.stats.get("e_seal_signature", 0)
    report["action_checklist"] = checklist
    report["schema_version"] = 2
    return checklist


def hint_entries(rows: list) -> list[dict]:
    """总体报告里的「补充提示」：清单里提示性行的精简版（其他观察 / 预检提示），按规则与种类排列."""
    entries: list[dict] = []
    for row in rows or []:
        kind = row.get("hint") if isinstance(row, dict) else None
        if not kind or not row.get("group_primary", True):
            continue
        loc = row.get("location") or {}
        entries.append({
            "key": row.get("key"),
            "kind": kind,
            "rule_code": row.get("rule_code"),
            "rule_name": row.get("rule_name"),
            "severity": row.get("severity"),
            "title": row.get("title"),
            "problem": row.get("problem"),
            "fix": row.get("fix"),
            "needs_confirmation": bool(row.get("needs_confirmation")),
            "confirm_reason": row.get("confirm_reason"),
            "location_text": str(loc.get("location_text") or ""),
        })
    return entries


def log_line(ctx: ConsolidationContext, checklist: dict) -> str:
    """每个任务一行汇总日志（上线后按它跟踪 mode / degraded / 评分表分布）."""
    stats = checklist.get("stats") or {}
    if not ctx.options.score_table_enabled:
        score = "off"
    elif ctx.score_failed or ctx.score_table is None:
        score = "category"
    else:
        score = str(ctx.score_table.get("mode"))
    llm_stats = getattr(ctx.llm, "stats", None)
    table = ctx.stats.get("severity_table") or {}
    return (
        f"task={ctx.task_id} mode={checklist.get('mode')} items={stats.get('total')} "
        f"rule_modes={checklist.get('rule_modes')} dropped={ctx.stats.get('dropped', 0)} "
        f"e001_filtered={ctx.stats.get('e001_filtered', 0)} hints={stats.get('hints', 0)} "
        f"parent_page_unknown={ctx.stats.get('parent_page_dropped', 0)} "
        f"inline_sev={ctx.stats.get('inline_severity', 0)} "
        f"table={table.get('table', 0)}/unmatched={table.get('table_unmatched', 0)}"
        f"/compliant={table.get('compliant_statement', 0)}/low_label={table.get('table_low_label', 0)} "
        f"groups={ctx.stats.get('groups', 0)} ledger={ctx.ledger_status} score={score} "
        f"conflicts={ctx.stats.get('conflicts', 0)} seal_conflicts={ctx.stats.get('seal_conflicts', 0)} "
        f"e_seal={ctx.stats.get('e_seal_process', 0)}/sig={ctx.stats.get('e_seal_signature', 0)} "
        f"degraded={len(checklist.get('degraded') or [])} llm={llm_stats} "
        f"risk={ctx.stats.get('rejection_level', '-')} page_limit={ctx.page_limit or '-'} "
        f"elapsed={time.monotonic() - ctx.started_at:.1f}s"
    )
