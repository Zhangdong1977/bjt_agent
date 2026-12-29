"""33 号 1.3/1.5/3.x/4.1/4.2 预发布验证：标书检查全链路（解析 -> 预识别 -> 审查 -> 汇总层 -> 总体报告 -> PDF）。

两个审查任务，素材取自生产（只读拉取，预发布重新解析）：
  A 「只勾纯文本规则」  预识别必须整体跳过（stats.skipped=no_image_rules），OCR 调用数=0
  B 「勾图片相关规则」  预识别执行；汇总层产出 action_checklist / score_table；页码不再把序号当页码；
                        critical 全部呈现在清单；PDF 可导出且含「修改清单」章

规则清单从预发布运行时 GET /review/rule-docs 取（不写死；节点规则库非 git 跟踪）。
真实 LLM + 真实计费，单任务 20～60 分钟。
"""
import json
import re
import sys
import time
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import opt_e2e_common as c  # noqa: E402

USERNAME = "test_opt_review"
M = c.MATERIAL / "review"
# 与 backend/services/image_annotation.py 的 _RULE_PREFIX_NEEDS_IMAGES 保持一致（2026-11-28 逐份核对 19 份规则文档）。
# 注意与 doc 33 原文不同：C001（重点项响应文字比对）不需要图片；A005/A006/A007/C002/D003 需要。
TEXT_ONLY_PREFIXES = ("A001", "A002", "A003", "A004", "A008", "A010", "A011", "C001")
IMAGE_RULE_PREFIXES = ("A005", "A006", "A007", "A009", "B001", "C002", "D001", "D002", "D003", "E001")
PARSE_TIMEOUT = 2400
REVIEW_TIMEOUT = 4800


def rule_names(s):
    r = s.get(f"{c.BASE}/review/rule-docs", timeout=60)
    r.raise_for_status()
    body = r.json()
    return [x["name"] for x in body.get("rule_docs", body if isinstance(body, list) else [])]


def run_review(s, pid: str, rules: list[str], label: str, ck: c.Checks):
    r = s.post(f"{c.BASE}/projects/{pid}/review", json={"selected_rule_docs": rules}, timeout=60)
    ck.add(f"[{label}] 发起审查 201（{len(rules)} 条规则）", r.status_code == 201, r.text[:240])
    if r.status_code != 201:
        return None
    tid = r.json()["id"]
    c.log(f"[{label}] task={tid}")
    deadline = time.time() + REVIEW_TIMEOUT
    task = {}
    last = None
    t0 = time.time()
    while time.time() < deadline:
        task = s.get(f"{c.BASE}/projects/{pid}/review/tasks/{tid}", timeout=60).json()
        snap = {k: task.get(k) for k in ("status", "error_message")}
        if snap != last:
            c.log(f"[{label}] {json.dumps(snap, ensure_ascii=False, default=str)[:200]}")
            last = snap
        if task.get("status") in c.TERMINAL_TASK:
            break
        time.sleep(15)
    elapsed = round(time.time() - t0, 1)
    ck.add(f"[{label}] 任务 completed", task.get("status") == "completed", task.get("error_message"))
    ck.note(f"{label}.elapsed_seconds", elapsed)
    if task.get("status") != "completed":
        return {"task_id": tid, "task": task, "elapsed": elapsed}
    return {"task_id": tid, "task": task, "elapsed": elapsed}


# 判定表覆盖的四个规则（backend/services/review_consolidation/severity_tables.py 的 SEVERITY_TABLES 键）
SEVERITY_TABLE_RULES = ("A009", "B001", "C001", "E001")


def _kinds_by_item(rows: list) -> dict:
    """每个检查项（规则前缀, 检查项名）下出现过的严重度集合——只记 note 用."""
    by_item: dict = {}
    for x in rows:
        by_item.setdefault((str(x.get("rule_code") or "")[:4], x.get("check_item")), set()).add(x.get("severity"))
    return by_item


def inspect_switches_on(ck: c.Checks, label: str, report: dict, rows: list):
    """2026-11-29 用户决策：P1 原子化/归组、P2 评分表、严重度判定表默认开启——这里验证开启后的形态.

    判据来源：29 号 §八（预发布验收 5：estimated / risk 行 100% 有可核对引用）与 33 号 §3.3（同一检查项
    内部严重度种类数 ≤2、"签章缺失"类不再 critical 与 minor 并存）+ 表外行不许 critical。
    拿不到的数据只记 note，不判 FAIL。
    """
    checklist = report.get("action_checklist") or {}
    mode = checklist.get("mode")
    ck.note(f"{label}.checklist_stats", checklist.get("stats"))
    ck.note(f"{label}.checklist_degraded", checklist.get("degraded"))
    # P1 原子化：全部退回检查项粒度（mode=check_item 且无 atomic 行）才算没生效；部分回退是 mixed，可接受
    atomic = sum(1 for x in rows if x.get("origin") == "atomic")
    ck.add(f"[{label}] P1 原子化生效：清单 mode in (atomic, mixed)", mode in ("atomic", "mixed"),
           f"mode={mode} atomic_rows={atomic}/{len(rows)} degraded={checklist.get('degraded')}")
    # P1 归组：组只标记不删除，行数不应因归组减少；组数记 note（素材里没有跨大类重复时为 0 属正常）
    grouped = [x for x in rows if x.get("group_id") and (x.get("group_size") or 0) > 1]
    n_groups = len({x.get("group_id") for x in grouped})
    ck.note(f"{label}.groups", {"groups": n_groups, "rows_in_groups": len(grouped)})
    if grouped:
        bad = [x.get("key") for x in grouped if not any(y.get("group_primary") for y in grouped if y.get("group_id") == x.get("group_id"))]
        ck.add(f"[{label}] P1 归组：每组恰有主行且任何一行都未删除", not bad, bad[:5])
    # P2 评分表：开着就必须有结构；台账找不到或对账失败时退回 3 行大类级（mode=category）属设计内降级
    st = report.get("score_table") or {}
    srows = st.get("rows") or []
    ck.add(f"[{label}] P2 评分表：存在且 mode in (ledger, category)，有行", st.get("mode") in ("ledger", "category") and len(srows) > 0,
           f"mode={st.get('mode')} ledger_status={st.get('ledger_status')} rows={len(srows)}")
    if st.get("mode") == "ledger":
        # 29 号 §八 #5：只有出了预估值（estimated）/ 判了失分风险（risk）的行才要求有可核对引用；
        # unquantified（没有可核对的依据，显示"无法量化"）本身就是没依据，不要求引用
        status = dict(Counter(r.get("status") for r in srows))
        no_ref = [r.get("key") for r in srows if r.get("status") in ("estimated", "risk") and not r.get("evidence")]
        ck.add(f"[{label}] P2 评分表：estimated/risk 行 100% 有可核对引用（29 号 §八 #5）", not no_ref,
               {"missing": no_ref[:5], "status": status})
        ck.note(f"{label}.score_rows_status", status)
    # 判定表：只覆盖 A009/B001/C001/E001。2026-12-04（38 号复盘）起表外行不再降成 major：
    # 等级保留、必须标待确认；行文自带「（轻微）/（minor）」的行不按表往上调（table_low_label）
    table_rows = [x for x in rows if x.get("severity_source") in ("table", "table_unmatched", "compliant_statement", "table_low_label")]
    in_scope = [x for x in rows if str(x.get("rule_code") or "")[:4] in SEVERITY_TABLE_RULES]
    ck.add(f"[{label}] 判定表生效：四个规则覆盖范围内存在按表定级的行", bool(table_rows) or not in_scope,
           f"table_rows={len(table_rows)} in_scope_rows={len(in_scope)} source={dict(Counter(x.get('severity_source') for x in in_scope))}")
    unmatched_crit = [x.get("key") for x in rows if x.get("severity_source") == "table_unmatched"
                      and x.get("severity") == "critical" and not x.get("needs_confirmation")]
    ck.add(f"[{label}] 判定表硬规则：表外行（table_unmatched）保留 critical 的必须标待确认", not unmatched_crit, unmatched_crit[:5])
    # 合规说明行（2026-11-29 修复）：标题「…未发现不符合项」、正文没有问题措辞的行不是修改事项——
    # 只能是 minor 且不标待确认；出现 critical / major 就是把「没有这个问题」判成了有问题
    bad_compliant = [x.get("key") for x in rows if x.get("severity_source") == "compliant_statement"
                     and (x.get("severity") != "minor" or x.get("needs_confirmation"))]
    ck.add(f"[{label}] 判定表：合规说明行（compliant_statement）只能是 minor 且不待确认", not bad_compliant, bad_compliant[:5])
    bad_low = [x.get("key") for x in rows if x.get("severity_source") == "table_low_label" and x.get("severity") != "minor"]
    ck.add(f"[{label}] 判定表：行文自带「（轻微）/（minor）」的行（table_low_label）只能是 minor", not bad_low, bad_low[:5])
    # 33 号 3.3 验收：同一检查项内部的严重度种类数 ≤2（判定表本身定义了多种的，以判定表为准——每张表最多两档）；
    # 「签章缺失」类（E001）不再出现 critical 与 minor 并存。
    # 只看按表定级的行（source=table）：表外待确认行保留的是模型原判，合规说明行只是信息，都不计入种类。
    by_item: dict = {}
    for x in rows:
        if x.get("severity_source") == "table":
            by_item.setdefault((str(x.get("rule_code") or "")[:4], x.get("check_item")), set()).add(x.get("severity"))
    over2 = {f"{k[0]}/{k[1]}": sorted(v - {None}) for k, v in by_item.items() if len(v - {None}) > 2}
    ck.add(f"[{label}] 同一检查项内部严重度种类数 ≤2（33 号 3.3 验收，按表定级的行）", not over2, over2)
    mixed = [f"{k[0]}/{k[1]}" for k, v in by_item.items() if k[0] == "E001" and {"critical", "minor"} <= v]
    ck.add(f"[{label}] 签章缺失类（E001）不再 critical 与 minor 并存（33 号 3.3 验收）", not mixed, mixed[:5])
    ck.note(f"{label}.items_with_over_2_severities_all_rows",
            {f"{k[0]}/{k[1]}": sorted(v - {None}) for k, v in _kinds_by_item(rows).items() if len(v - {None}) > 2})
    e001 = dict(Counter(x.get("severity") for x in rows if str(x.get("rule_code") or "")[:4] == "E001"))
    e001_confirm = sum(1 for x in rows if str(x.get("rule_code") or "")[:4] == "E001" and x.get("needs_confirmation"))
    ck.note(f"{label}.E001_severity_distribution", {"severity": e001, "needs_confirmation": e001_confirm})
    ck.note(f"{label}.conflicts_with_rows", sum(1 for x in rows if x.get("conflicts_with")))
    ck.note(f"{label}.image_evidence_gated_rows", sum(1 for x in rows if x.get("image_evidence")))


def inspect(ck: c.Checks, s, pid: str, tid: str, label: str, expect_preannotation: bool, elapsed=None):
    # ---- 解析侧：coverage_summary 的扫描件键 ----
    # 实现按「不新增枚举值」的约束：status 保持 complete/partial/insufficient，扫描件结论放在 is_scanned 键里
    # （33 号原文写的 status='scanned' 已被 scan_detection.py 的设计约束否决）。键只写在 PDF 文档上——
    # docx/xlsx 没有检测就不写键（2026-11-29 任务 B 首跑时断言对所有文档要求带键，对 docx/xlsx 误报）。
    # 素材 3cb41f69_bid_scan.pdf 虽然叫 scan，实测每页都有文本层（每页中位 621 字）——预期 is_scanned=false；
    # 「真扫描件被识别」的正向路径由现场构造样本的 [scan] 场景验证。
    cov = c.db_rows(
        "SELECT doc_type, original_filename, coverage_summary->>'status' AS cov_status, coverage_summary ? 'is_scanned' AS has_key, "
        "coverage_summary->>'is_scanned' AS is_scanned, coverage_summary->>'no_text_layer_pages' AS no_text_layer_pages, "
        "page_count FROM documents WHERE project_id = $1 ORDER BY original_filename", (pid,))
    ck.note(f"{label}.coverage", cov)
    pdfs = [x for x in cov if str(x.get("original_filename") or "").lower().endswith(".pdf")]
    others = [x for x in cov if not str(x.get("original_filename") or "").lower().endswith(".pdf")]
    ck.add(f"[{label}] 非 PDF 文档不带扫描件键（没有检测就不写键）",
           all(not x["has_key"] and x["cov_status"] in ("complete", "partial", "insufficient") for x in others), others)
    ck.add(f"[{label}] PDF 文档的 coverage_summary 带 is_scanned / no_text_layer_pages 键（status 仍为三值枚举）",
           bool(pdfs) and all(x["has_key"] and x["is_scanned"] in ("true", "false") and x["no_text_layer_pages"] is not None
                              and x["cov_status"] in ("complete", "partial", "insufficient") for x in pdfs), pdfs)
    # ---- 预识别 ----
    ann = c.db_rows("SELECT status, count(*) AS n FROM document_image_annotations WHERE document_id IN "
                    "(SELECT id FROM documents WHERE project_id = $1) GROUP BY status", (pid,))
    ck.note(f"{label}.annotations", ann)
    usage = c.db_rows(
        "SELECT usage_type, provider, count(*) AS calls, sum(cost_cny) AS cost_cny, sum(ocr_calls) AS ocr_calls, "
        "sum(prompt_tokens) AS prompt_tokens, sum(completion_tokens) AS completion_tokens "
        "FROM ai_usage_records WHERE task_id = $1 "
        "GROUP BY usage_type, provider ORDER BY calls DESC", (tid,))
    ck.note(f"{label}.usage_by_type", usage)
    ocr = c.db_rows("SELECT coalesce(sum(ocr_calls),0) AS n FROM ai_usage_records WHERE task_id = $1 AND provider <> 'baidu_seal'", (tid,))
    ocr_n = int(ocr[0]["n"]) if ocr else 0
    # 预识别阶段的 OCR = 首笔 LLM 调用之前的 OCR（33 号 §4.1 的口径）。
    # 2026-11-29 任务 A 实测：整个任务 10 次 OCR 全在任务开始 15 分钟之后、归属于两个子代理——那是子代理审查中
    # 遇到图片自己调的；按「整个任务的 OCR」统计会把它们算成预识别，判据必误报。
    pre = c.db_rows(
        "SELECT coalesce(sum(ocr_calls),0) AS n FROM ai_usage_records WHERE task_id = $1 AND usage_type = 'ocr' "
        "AND provider <> 'baidu_seal' AND created_at < "
        "(SELECT min(created_at) FROM ai_usage_records WHERE task_id = $1 AND usage_type = 'llm')", (tid,))
    pre_ocr_n = int(pre[0]["n"]) if pre else 0
    ck.note(f"{label}.ocr_calls", {"before_first_llm": pre_ocr_n, "whole_task": ocr_n, "by_subagents": ocr_n - pre_ocr_n})
    # 汇总层 + 总体报告的 LLM 调用（todo_id 为空的那部分）：29 号 §八第 6 条要求每任务新增 ≤ 25 次
    cons = c.db_rows(
        "SELECT count(*) AS n, to_char(min(created_at) at time zone 'Asia/Shanghai', 'HH24:MI:SS') AS first, "
        "to_char(max(created_at) at time zone 'Asia/Shanghai', 'HH24:MI:SS') AS last "
        "FROM ai_usage_records WHERE task_id = $1 AND usage_type = 'llm' AND todo_id IS NULL", (tid,))
    cons_n = int(cons[0]["n"]) if cons else 0
    ck.note(f"{label}.consolidation_llm_calls", cons[0] if cons else None)
    ck.add(f"[{label}] 汇总层 + 总体报告的 LLM 调用 ≤ 25（29 号 §八第 6 条）", 0 < cons_n <= 25, cons_n)
    if not expect_preannotation:
        ck.add(f"[{label}] 只勾纯文本规则：预识别阶段 OCR 调用 = 0（首笔 LLM 调用之前）", pre_ocr_n == 0, pre_ocr_n)
        ck.add(f"[{label}] 只勾纯文本规则：没有预识别标签落库", not any((a["status"] or "") in ("ok", "decorative") for a in ann), ann)
    else:
        ck.add(f"[{label}] 勾图片规则：预识别有标签落库（ok > 0）", any(a["status"] == "ok" and a["n"] > 0 for a in ann), ann)
        ck.add(f"[{label}] 勾图片规则：预识别阶段产生了 OCR 调用（首笔 LLM 调用之前）", pre_ocr_n > 0, pre_ocr_n)
    # 进度：ReviewTaskResponse 不带进度字段，进度在 agent_steps 里
    prog = s.get(f"{c.BASE}/projects/{pid}/review/tasks/{tid}/steps", timeout=120)
    step_rows = prog.json() if prog.status_code == 200 else []
    ck.note(f"{label}.agent_steps", {"count": len(step_rows),
                                      "types": sorted({str(x.get("step_type")) for x in step_rows})[:30]})
    # ---- 结果与总体报告 ----
    rs = s.get(f"{c.BASE}/projects/{pid}/review/tasks/{tid}/results", timeout=180)
    ck.add(f"[{label}] results 200", rs.status_code == 200, rs.text[:200])
    items = rs.json() if rs.status_code == 200 else []
    non_compliant = [x for x in items if not x.get("is_compliant")]
    ck.note(f"{label}.findings", {"total": len(items), "non_compliant": len(non_compliant),
                                   "by_severity": dict(Counter(x.get("severity") for x in non_compliant))})
    orr = s.get(f"{c.BASE}/projects/{pid}/review/tasks/{tid}/overall-report", timeout=180)
    ck.add(f"[{label}] overall-report 200", orr.status_code == 200, orr.text[:200])
    report = (orr.json().get("report") if orr.status_code == 200 else None) or {}
    ck.note(f"{label}.report_schema_version", report.get("schema_version"))
    checklist = report.get("action_checklist") or {}
    rows = checklist.get("items") or []
    crit_detail = [x for x in non_compliant if x.get("severity") == "critical"]
    crit_rows = [x for x in rows if x.get("severity") == "critical"]
    ck.note(f"{label}.checklist", {"mode": checklist.get("mode"), "degraded": checklist.get("degraded"),
                                    "rows": len(rows), "stats": checklist.get("stats"),
                                    "critical_rows": len(crit_rows), "critical_detail": len(crit_detail)})
    if rows:
        table_rows = [x for x in rows if x.get("severity_source") in ("table", "table_unmatched", "compliant_statement")]
        if table_rows:
            # 判定表开启后（2026-11-29 用户决策），模型误判的 critical 会被按表降级或标待确认——
            # 清单 critical 行少于明细 critical 是预期效果，改为：行全覆盖 + 差额留痕
            ck.add(f"[{label}] 判定表开启：清单行数 >= 不合规明细数（每条明细都有呈现）",
                   len(rows) >= len(non_compliant), f"rows={len(rows)} non_compliant={len(non_compliant)}")
            ck.note(f"{label}.critical_delta_by_table",
                    {"detail_critical": len(crit_detail), "checklist_critical": len(crit_rows),
                     "difference": len(crit_detail) - len(crit_rows)})
        else:
            ck.add(f"[{label}] 清单 critical 呈现率 100%（清单 critical 行 >= 明细 critical 数）",
                   len(crit_rows) >= len(crit_detail), f"rows={len(crit_rows)} detail={len(crit_detail)}")
        # 页码在 location.pages[]；清单行数 >= 明细数时每条明细至少占一行
        ck.add(f"[{label}] 清单行数 >= 不合规明细数（一条问题一行）", len(rows) >= len(non_compliant),
               f"rows={len(rows)} non_compliant={len(non_compliant)}")
        pages = []
        for x in rows:
            pages.extend((x.get("location") or {}).get("pages") or [])
        one = sum(1 for p in pages if p == 1)
        ck.note(f"{label}.location_pages", {"with_page": len(pages), "page_is_1": one, "max": max(pages) if pages else None})
        # 复盘里 17.4% 的 location_page=1 是「序号当页码」的假页码；这里只防回到那个量级
        if len(pages) >= 10:
            ck.add(f"[{label}] location_page=1 占比 < 15%（复盘基线 17.4% 为假页码）", one / len(pages) < 0.15, f"{one}/{len(pages)}")
        over = [p for p in pages if p > 1300]
        ck.add(f"[{label}] 越界页码 0 条（> 1300 页，素材最大 309 页）", not over, over[:10])
        need_confirm = [x for x in rows if x.get("needs_confirmation")]
        ck.note(f"{label}.needs_confirmation_rows", len(need_confirm))
        src = Counter(x.get("severity_source") for x in rows)
        ck.note(f"{label}.severity_source", dict(src))
    rr = report.get("rejection_risk") or {}
    ck.note(f"{label}.rejection_risk", {k: rr.get(k) for k in ("level", "level_source", "reason")})
    ck.add(f"[{label}] rejection_risk 等级由代码判定（level in high/medium/low）",
           rr.get("level") in ("high", "medium", "low", "高", "中", "低"), rr.get("level"))
    st = report.get("score_table") or {}
    ck.note(f"{label}.score_table", {"mode": st.get("mode"), "ledger_status": st.get("ledger_status"),
                                      "rows": len(st.get("rows") or []), "totals": st.get("totals")})
    if rows:
        inspect_switches_on(ck, label, report, rows)
    if elapsed is not None:
        ck.note(f"{label}.llm_calls_and_cost", {"elapsed_seconds": elapsed,
                                                "usage_by_type": usage})
    # ---- PDF 导出 ----
    pdf = s.get(f"{c.BASE}/projects/{pid}/review/tasks/{tid}/export.pdf", timeout=300)
    ck.add(f"[{label}] PDF 导出 200 且为 PDF", pdf.status_code == 200 and pdf.content[:4] == b"%PDF", f"{pdf.status_code} {len(pdf.content)}B")
    if pdf.status_code == 200:
        (c.REPORTS / f"review_{label}.pdf").write_bytes(pdf.content)
        ck.note(f"{label}.pdf_bytes", len(pdf.content))
    return report


def make_scanned_pdf(dst: Path, pages: int = 6) -> None:
    """现场构造一份真正的扫描件 PDF：每页只有整页图、没有文本层。

    素材里的 3cb41f69_bid_scan.pdf 虽然叫 scan，实测每页都有文本层（每页中位 621 字、共 16.9 万字），
    验证不了「无文本层扫描件被识别」这条正向路径（2026-11-29 预发布实测）。
    做法：把招标文件 PDF 的前几页各渲染成一张图，逐页贴进新 PDF。
    """
    import fitz

    src = fitz.open(str(M / "98f7cfff_tender.pdf"))
    out = fitz.open()
    try:
        for i in range(pages):
            sp = src[i % len(src)]
            pix = sp.get_pixmap(dpi=60)
            np_ = out.new_page(width=sp.rect.width, height=sp.rect.height)
            np_.insert_image(np_.rect, pixmap=pix)
        out.save(str(dst))
    finally:
        out.close()
        src.close()


def scenario_scan(ck: c.Checks, s) -> None:
    """快场景：现场构造 6 页无文本层 PDF -> 解析 -> coverage_summary.is_scanned = true。"""
    proj = s.post(f"{c.BASE}/projects", json={"name": "opt20261128-scan", "description": "33 号优化预发布验证（验证专用，可删）",
                                               "project_type": "review"}, timeout=30)
    proj.raise_for_status()
    pid = proj.json()["id"]
    scanned_pdf = c.REPORTS / "_true_scan_6p.pdf"
    make_scanned_pdf(scanned_pdf, 6)
    up = c.upload(s, pid, scanned_pdf, "bid")
    ck.add("[scan] 上传现场构造的 6 页无文本层 PDF 201", up.status_code == 201, f"{up.status_code} {up.text[:160]}")
    if up.status_code != 201:
        return
    sdocs = c.wait_documents(s, pid, 600, want=1)
    ck.add("[scan] 构造样本 parsed", bool(sdocs) and all(d.get("status") == "parsed" for d in sdocs),
           [(d.get("doc_type"), d.get("status")) for d in sdocs])
    srow = c.db_rows(
        "SELECT status, page_count, coverage_summary->>'status' AS cov_status, "
        "coverage_summary ? 'is_scanned' AS has_key, coverage_summary->>'is_scanned' AS is_scanned, "
        "coverage_summary->>'no_text_layer_pages' AS no_text_layer_pages, "
        "source_metadata->'scan_detection' AS scan_detection FROM documents WHERE project_id = $1", (pid,))
    r0 = srow[0] if srow else {}
    sd = r0.get("scan_detection") or {}
    ck.note("scan.document", srow)
    ck.add("[scan] coverage_summary：status 仍为 complete（不新增枚举值），is_scanned 键存在且为 true",
           r0.get("cov_status") == "complete" and bool(r0.get("has_key")) and str(r0.get("is_scanned")).lower() == "true", srow)
    ck.add("[scan] coverage_summary.no_text_layer_pages = 页数（6）",
           str(r0.get("no_text_layer_pages")) == str(r0.get("page_count")) == "6", r0.get("no_text_layer_pages"))
    ck.add("[scan] source_metadata.scan_detection：is_scanned=true、no_text_pages=6、no_text_pages_with_image=6",
           sd.get("is_scanned") is True and sd.get("no_text_pages") == 6 and sd.get("no_text_pages_with_image") == 6, sd)
    lst = s.get(f"{c.BASE}/projects/{pid}/documents", timeout=60)
    ck.note("scan.documents_api_status", lst.status_code)


def scenario_magic(ck: c.Checks, s) -> None:
    """快场景：伪装的 .docx（旧 .doc 文件头）被拒且留痕。"""
    proj = s.post(f"{c.BASE}/projects", json={"name": "opt20261128-magic", "description": "33 号优化预发布验证（验证专用，可删）",
                                               "project_type": "review"}, timeout=30)
    proj.raise_for_status()
    pid = proj.json()["id"]
    fake = c.REPORTS / "_fake_old_doc.docx"
    fake.write_bytes(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\x00" * 512)
    up = c.upload(s, pid, fake, "bid")
    ck.add("[magic] 旧版 .doc 改名 .docx：上传被拒 400 且提示另存为 .docx",
           up.status_code == 400 and ".docx" in up.text, f"{up.status_code} {up.text[:200]}")
    rows = c.db_rows("SELECT status, parse_error FROM documents WHERE project_id = $1", (pid,))
    ck.add("[magic] documents 留下一行 status=failed", bool(rows) and any(r["status"] == "failed" for r in rows), rows)
    ck.note("magic.project_id", pid)


CASES = {
    "A": ("A_text_only", "text", False, [("98f7cfff_tender.pdf", "tender"), ("98f7cfff_bid.docx", "bid")]),
    "B": ("B_image_rules", "image", True, [("3cb41f69_tender.docx", "tender"), ("3cb41f69_score.xlsx", "tender"),
                                          ("3cb41f69_bid_scan.pdf", "bid")]),
}


def run_case(ck: c.Checks, s, rules: list, key: str):
    """一个审查任务：建项目 -> 上传 -> 等解析 -> 发起审查 -> 等终态 -> 核对。返回 (project_id, task_id or None)。"""
    label, kind, expect_pre, docs = CASES[key]
    prefixes = TEXT_ONLY_PREFIXES if kind == "text" else IMAGE_RULE_PREFIXES
    rule_set = [n for n in rules if n[:4] in prefixes]
    proj = s.post(f"{c.BASE}/projects", json={"name": f"opt20261128-{label}", "description": "33 号优化预发布验证（验证专用，可删）",
                                               "project_type": "review"}, timeout=30)
    proj.raise_for_status()
    pid = proj.json()["id"]
    ck.note(f"{label}.project_id", pid)
    upload_failed = False
    for fname, doc_type in docs:
        t0 = time.time()
        up = c.upload(s, pid, M / fname, doc_type)
        ck.add(f"[{label}] 上传 {fname} 201", up.status_code == 201, f"{up.status_code} {up.text[:160]} in {time.time()-t0:.3f}s")
        if up.status_code != 201:
            # 上传失败就不要再等解析（PARSE_TIMEOUT 是 40 分钟）；先把能取的证取了，
            # 并立刻打进日志（Checks.note 只在 finish() 才落盘，进程被杀就没了）
            upload_failed = True
            g = s.get(f"{c.BASE}/projects/{pid}", timeout=30)
            l = s.get(f"{c.BASE}/projects/{pid}/documents", timeout=30)
            probe = {"pid": pid, "upload_status": up.status_code, "upload_body": up.text[:200],
                     "get_project": g.status_code, "get_project_body": g.text[:200],
                     "list_documents": l.status_code, "elapsed_s": round(time.time() - t0, 3)}
            ck.note(f"{label}.upload_fail_probe", probe)
            c.log("UPLOAD-FAIL-PROBE " + json.dumps(probe, ensure_ascii=False)[:900])
    if upload_failed:
        return pid, None
    ddocs = c.wait_documents(s, pid, PARSE_TIMEOUT, want=len(docs))
    ck.note(f"{label}.documents", [{k: d.get(k) for k in ("doc_type", "status", "page_count", "word_count")} for d in ddocs])
    ck.add(f"[{label}] 全部文档 parsed", bool(ddocs) and all(d.get("status") == "parsed" for d in ddocs),
           [(d.get("doc_type"), d.get("status")) for d in ddocs])
    # coverage_summary 的扫描件键在 inspect() 里核对（PDF 带键、非 PDF 不带键）
    if not all(d.get("status") == "parsed" for d in ddocs):
        return pid, None
    r = run_review(s, pid, rule_set, label, ck)
    tid = (r or {}).get("task_id")
    if r and r["task"].get("status") == "completed":
        inspect(ck, s, pid, tid, label, expect_pre, elapsed=r.get("elapsed"))
    return pid, tid


def main() -> int:
    """子命令（2026-11-29 重构：一个长任务 20～60 分钟，脚本自身出错时不该让跑完的任务白跑）：

      无参数 / all                       全部：scan -> A -> B -> magic
      scan | magic | A | B               只跑这一个场景
      inspect <label> <project_id> <task_id> <expect_pre 0|1>
                                        只对已完成的任务做结果核对（不发起任务）
    """
    argv = sys.argv[1:]
    what = argv[0] if argv else "all"
    ck = c.Checks("review" if what == "all" else f"review_{what}")
    uid, token = c.ensure_user_and_token(USERNAME)
    s = c.session_with_token(token)
    try:
        if what == "inspect":
            if len(argv) != 5:
                raise SystemExit("usage: opt_e2e_review.py inspect <label> <project_id> <task_id> <expect_pre 0|1>")
            inspect(ck, s, argv[2], argv[3], argv[1], argv[4] == "1")
            return ck.finish()
        rules = rule_names(s)
        ck.note("runtime_rules", rules)
        text_rules = [n for n in rules if n[:4] in TEXT_ONLY_PREFIXES]
        img_rules = [n for n in rules if n[:4] in IMAGE_RULE_PREFIXES]
        ck.add("运行时规则库可读且有纯文本规则与图片规则各至少 1 条", len(text_rules) >= 1 and len(img_rules) >= 1,
               f"text={len(text_rules)} image={len(img_rules)}")
        c.REPORTS.mkdir(parents=True, exist_ok=True)
        if what in ("all", "scan"):
            scenario_scan(ck, s)
        for key in ("A", "B"):
            if what in ("all", key):
                pid, tid = run_case(ck, s, rules, key)
                ck.note(f"{key}.ids", {"project_id": pid, "task_id": tid})
        if what in ("all", "magic"):
            scenario_magic(ck, s)
        return ck.finish()
    except Exception as exc:  # noqa: BLE001
        import traceback
        traceback.print_exc()
        ck.add("未捕获异常", False, repr(exc))
        return ck.finish()


if __name__ == "__main__":
    raise SystemExit(main())
