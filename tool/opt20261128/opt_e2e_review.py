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
    while time.time() < deadline:
        task = s.get(f"{c.BASE}/projects/{pid}/review/tasks/{tid}", timeout=60).json()
        snap = {k: task.get(k) for k in ("status", "error_message")}
        if snap != last:
            c.log(f"[{label}] {json.dumps(snap, ensure_ascii=False, default=str)[:200]}")
            last = snap
        if task.get("status") in c.TERMINAL_TASK:
            break
        time.sleep(15)
    ck.add(f"[{label}] 任务 completed", task.get("status") == "completed", task.get("error_message"))
    if task.get("status") != "completed":
        return {"task_id": tid, "task": task}
    return {"task_id": tid, "task": task}


def inspect(ck: c.Checks, s, pid: str, tid: str, label: str, expect_preannotation: bool):
    # ---- 预识别 ----
    ann = c.db_rows("SELECT status, count(*) AS n FROM document_image_annotations WHERE document_id IN "
                    "(SELECT id FROM documents WHERE project_id = $1) GROUP BY status", (pid,))
    ck.note(f"{label}.annotations", ann)
    usage = c.db_rows(
        "SELECT usage_type, provider, count(*) AS calls, sum(cost_cny) AS cost_cny, sum(ocr_calls) AS ocr_calls, "
        "sum(llm_calls) AS llm_calls, sum(prompt_tokens) AS prompt_tokens FROM ai_usage_records WHERE task_id = $1 "
        "GROUP BY usage_type, provider ORDER BY calls DESC", (tid,))
    ck.note(f"{label}.usage_by_type", usage)
    ocr = c.db_rows("SELECT coalesce(sum(ocr_calls),0) AS n FROM ai_usage_records WHERE task_id = $1 AND provider <> 'baidu_seal'", (tid,))
    ocr_n = int(ocr[0]["n"]) if ocr else 0
    ck.note(f"{label}.ocr_calls", ocr_n)
    if not expect_preannotation:
        ck.add(f"[{label}] 只勾纯文本规则：预识别 OCR 调用 = 0", ocr_n == 0, ocr_n)
        ck.add(f"[{label}] 只勾纯文本规则：没有预识别标签落库", not any((a["status"] or "") in ("ok", "decorative") for a in ann), ann)
    else:
        ck.add(f"[{label}] 勾图片规则：预识别有标签落库（ok > 0）", any(a["status"] == "ok" and a["n"] > 0 for a in ann), ann)
        ck.add(f"[{label}] 勾图片规则：产生了 OCR 调用", ocr_n > 0, ocr_n)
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
    # ---- PDF 导出 ----
    pdf = s.get(f"{c.BASE}/projects/{pid}/review/tasks/{tid}/export.pdf", timeout=300)
    ck.add(f"[{label}] PDF 导出 200 且为 PDF", pdf.status_code == 200 and pdf.content[:4] == b"%PDF", f"{pdf.status_code} {len(pdf.content)}B")
    if pdf.status_code == 200:
        (c.REPORTS / f"review_{label}.pdf").write_bytes(pdf.content)
        ck.note(f"{label}.pdf_bytes", len(pdf.content))
    return report


def main() -> int:
    ck = c.Checks("review")
    uid, token = c.ensure_user_and_token(USERNAME)
    s = c.session_with_token(token)
    try:
        rules = rule_names(s)
        ck.note("runtime_rules", rules)
        text_rules = [n for n in rules if n[:4] in TEXT_ONLY_PREFIXES]
        img_rules = [n for n in rules if n[:4] in IMAGE_RULE_PREFIXES]
        ck.add("运行时规则库可读且有纯文本规则与图片规则各至少 1 条", len(text_rules) >= 1 and len(img_rules) >= 1,
               f"text={len(text_rules)} image={len(img_rules)}")
        c.REPORTS.mkdir(parents=True, exist_ok=True)

        for label, rule_set, expect_pre, docs in (
            ("A_text_only", text_rules, False, [("98f7cfff_tender.pdf", "tender"), ("98f7cfff_bid.docx", "bid")]),
            ("B_image_rules", img_rules, True, [("3cb41f69_tender.docx", "tender"), ("3cb41f69_score.xlsx", "tender"),
                                                ("3cb41f69_bid_scan.pdf", "bid")]),
        ):
            proj = s.post(f"{c.BASE}/projects", json={"name": f"opt20261128-{label}", "description": "33 号优化预发布验证（验证专用，可删）",
                                                       "project_type": "review"}, timeout=30)
            proj.raise_for_status()
            pid = proj.json()["id"]
            ck.note(f"{label}.project_id", pid)
            for fname, doc_type in docs:
                t0 = time.time()
                up = c.upload(s, pid, M / fname, doc_type)
                ck.add(f"[{label}] 上传 {fname} 201", up.status_code == 201, f"{up.status_code} {up.text[:160]} in {time.time()-t0:.1f}s")
            ddocs = c.wait_documents(s, pid, PARSE_TIMEOUT, want=len(docs))
            ck.note(f"{label}.documents", [{k: d.get(k) for k in ("doc_type", "status", "page_count", "word_count")} for d in ddocs])
            ck.add(f"[{label}] 全部文档 parsed", bool(ddocs) and all(d.get("status") == "parsed" for d in ddocs),
                   [(d.get("doc_type"), d.get("status")) for d in ddocs])
            if label == "B_image_rules":
                cov = c.db_rows("SELECT doc_type, coverage_summary->>'status' AS cov_status, page_count FROM documents WHERE project_id = $1", (pid,))
                ck.note(f"{label}.coverage", cov)
                scanned = [x for x in cov if x["doc_type"] == "bid"]
                ck.add(f"[{label}] 扫描件投标 PDF 的 coverage_summary.status='scanned'", bool(scanned) and all(x["cov_status"] == "scanned" for x in scanned), cov)
            if not all(d.get("status") == "parsed" for d in ddocs):
                continue
            r = run_review(s, pid, rule_set, label, ck)
            if r and r["task"].get("status") == "completed":
                inspect(ck, s, pid, r["task_id"], label, expect_pre)

        # ---------- magic bytes：伪装的 .docx 被拒且留痕 ----------
        proj = s.post(f"{c.BASE}/projects", json={"name": "opt20261128-magic", "description": "33 号优化预发布验证（验证专用，可删）",
                                                   "project_type": "review"}, timeout=30)
        pid = proj.json()["id"]
        fake = c.REPORTS / "_fake_old_doc.docx"
        fake.write_bytes(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\x00" * 512)
        up = c.upload(s, pid, fake, "bid")
        ck.add("[magic] 旧版 .doc 改名 .docx：上传被拒 400 且提示另存为 .docx",
               up.status_code == 400 and ".docx" in up.text, f"{up.status_code} {up.text[:200]}")
        rows = c.db_rows("SELECT status, parse_error FROM documents WHERE project_id = $1", (pid,))
        ck.add("[magic] documents 留下一行 status=failed", bool(rows) and any(r["status"] == "failed" for r in rows), rows)
        ck.note("magic.project_id", pid)
        return ck.finish()
    except Exception as exc:  # noqa: BLE001
        import traceback
        traceback.print_exc()
        ck.add("未捕获异常", False, repr(exc))
        return ck.finish()


if __name__ == "__main__":
    raise SystemExit(main())
