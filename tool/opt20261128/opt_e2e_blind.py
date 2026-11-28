"""33 号 1.1 / 1.2 预发布验证：暗标取消原因结构化 + 非用户原因不扣费 + 熔断后 overall=unknown。

本脚本扮演 Word 插件：轮询 vsto_tool_calls 里该任务的 pending 调用，经 POST /vsto-tools/results 回传结果。
不走 SSE（broker 先读 Redis 结果键、再回退查调用行状态，直接回传即可）。

场景（各跑一轮，共 5 个暗标任务，每个都会调一次真实 LLM）：
  S1 normal   正常完成（全部 coverage=complete、无违规）           -> completed
  S2 user     第 2 个工具调用时用户点取消                            -> cancelled, cancel_reason=user
  S3 close    第 2 个工具调用时关闭任务窗格（POST sessions/close）   -> cancelled, cancel_reason=session_closed,
                                                                        文案「Word 页面已关闭，检查已取消」不被覆盖
  S4 stale    第 2 个工具调用时插件回传「文档已修改」失败            -> cancelled, cancel_reason=snapshot_stale
  S5 breaker  text_style 回传失败（模拟熔断/插件无响应）+ page_setup 1 条违规 -> overall=unknown 且 blocked_by 含 text_style

判据见 Checks.add 的名称。
"""
import json
import sys
import time
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import opt_e2e_common as c  # noqa: E402

USERNAME = "test_opt_blind"
REVISION = "2026-11-28 07:00:00|True|1200|40|" + "a" * 64
REQUIREMENT = (
    "本标书为暗标：正文使用宋体小四、黑色字体、不得斜体下划线；A4 纸张、页边距上下 2.5cm 左右 2.5cm；"
    "不得出现投标人名称、人员姓名、公司logo等身份信息；不得含有图片、表格以外的图形对象。"
)
STALE_ERROR = "Word 文档已修改，当前检查快照失效，请重新检查"

# 每个工具的「干净」返回：coverage=complete、0 违规
def clean_data(tool: str, args: dict) -> dict:
    base = {"snapshot_id": args.get("snapshot_id"), "coverage": "complete", "checked_count": 40, "violation_count": 0, "violations": [], "unknown_reasons": []}
    if tool == "word_get_overview":
        return {"snapshot_id": args.get("snapshot_id"), "paragraph_count": 40, "characters": 1200, "table_count": 0, "page_count": 2,
                "section_count": 1, "shape_count": 0, "inline_shape_count": 0, "word_count": 1200}
    if tool == "word_scan_identity_clues":
        return {"snapshot_id": args.get("snapshot_id"), "truncated": False, "clue_count": 0, "clues": [],
                "categories": args.get("categories") or [], "coverage": "complete", "checked_count": 40, "violation_count": 0, "violations": [], "unknown_reasons": []}
    if tool == "word_check_page_setup":
        return {**base, "paper_size": "A4", "margins_cm": {"top": 2.5, "bottom": 2.5, "left": 2.5, "right": 2.5}, "background": "white"}
    if tool == "word_check_headers_footers":
        return {**base, "has_page_numbers": True, "headers": [], "footers": []}
    if tool in ("word_check_text_style", "word_check_paragraph_format", "word_check_heading_numbering"):
        return {**base, "paragraph_start": args.get("paragraph_start"), "paragraph_end": args.get("paragraph_end")}
    if tool == "word_check_objects":
        return {**base, "objects": [], "shape_count": 0, "inline_shape_count": 0}
    if tool == "word_check_signatures":
        return {**base, "is_signed": False, "signature_count": 0}
    if tool == "word_check_blank_pages":
        return {**base, "blank_pages": []}
    if tool == "word_search":
        return {**base, "results": [], "match_count": 0}
    if tool == "word_check_format":
        return {**base, "sections": [], "entries": []}
    return base


def failed_data(tool: str, args: dict, error: str) -> dict:
    return {"snapshot_id": args.get("snapshot_id"), "coverage": "none", "checked_count": 0, "violation_count": 0,
            "violations": [], "unknown_reasons": [error]}


def pending_calls(task_id: str):
    return c.db_rows(
        "SELECT call_id, tool_name, arguments, status, requested_at FROM vsto_tool_calls "
        "WHERE task_id = $1 AND status = 'pending' ORDER BY requested_at",
        (task_id,),
    )


def run_scenario(s, token, uid, name: str, ck: c.Checks, plan) -> dict:
    """建会话 -> 建任务 -> 按计划回传工具结果 -> 返回任务终态与数据库行。"""
    sess = s.post(f"{c.BASE}/vsto-tools/sessions", json={
        "client_instance_id": str(uuid.uuid4())[:36], "document_name": f"opt-{name}.docx",
        "document_key": uuid.uuid4().hex, "document_revision": REVISION, "snapshot_id": str(uuid.uuid4()),
    }, timeout=30)
    ck.add(f"[{name}] 建工具会话 201", sess.status_code == 201, sess.text[:200])
    sid = sess.json()["id"]
    snap = sess.json().get("snapshot_id")
    task = s.post(f"{c.BASE}/blind-check/tasks", json={
        "tool_session_id": sid, "requirement_text": REQUIREMENT, "document_name": f"opt-{name}.docx",
        "document_key": sess.json().get("document_key"), "document_revision": REVISION,
        "scope": {"mode": "whole_document", "confirmed": True},
    }, timeout=30)
    ck.add(f"[{name}] 建暗标任务 201", task.status_code == 201, task.text[:240])
    if task.status_code != 201:
        return {}
    tid = task.json()["id"]
    c.log(f"[{name}] task={tid}")
    answered: set[str] = set()
    deadline = time.time() + 900
    n = 0
    while time.time() < deadline:
        cur = s.get(f"{c.BASE}/blind-check/tasks/{tid}", timeout=30).json()
        if cur.get("status") in c.TERMINAL_TASK:
            break
        for row in pending_calls(tid):
            if row["call_id"] in answered:
                continue
            answered.add(row["call_id"])
            n += 1
            args = row["arguments"] or {}
            args_snapshot = args.get("snapshot_id") or snap
            action = plan(n, row["tool_name"], s, sid, tid)
            if action is None:
                continue  # 场景已在此处触发取消/关闭，不再回传
            success, data, error = action
            r = s.post(f"{c.BASE}/vsto-tools/results", json={
                "tool_session_id": sid, "call_id": row["call_id"], "success": success,
                "data": data, "content": json.dumps(data, ensure_ascii=False) if data else "",
                "error": error, "snapshot_id": args_snapshot,
            }, timeout=30)
            c.log(f"[{name}] answer #{n} {row['tool_name']} success={success} -> {r.status_code} {r.text[:120]}")
        time.sleep(0.5)
    time.sleep(3)
    final = s.get(f"{c.BASE}/blind-check/tasks/{tid}", timeout=30).json()
    rows = c.db_rows(
        "SELECT status, error_message, cancel_reason, billing_status FROM blind_check_tasks WHERE id = $1", (tid,))
    consumption = c.db_rows(
        "SELECT cost_points, sales_points, note FROM consumption_records WHERE task_id = $1", (tid,))
    allocations = c.db_rows(
        "SELECT count(*) AS n FROM consumption_allocations WHERE consumption_id IN "
        "(SELECT id FROM consumption_records WHERE task_id = $1)", (tid,))
    calls = c.db_rows("SELECT tool_name, status, error_message FROM vsto_tool_calls WHERE task_id = $1 ORDER BY requested_at", (tid,))
    return {"task_id": tid, "final": final, "row": rows[0] if rows else {}, "consumption": consumption,
            "allocations": allocations[0]["n"] if allocations else None, "calls": calls}


def main() -> int:
    ck = c.Checks("blind")
    uid, token = c.ensure_user_and_token(USERNAME)
    s = c.session_with_token(token)
    try:
        # ---------- S1 正常完成 ----------
        r = run_scenario(s, token, uid, "normal", ck, lambda n, tool, s_, sid, tid: (True, clean_data(tool, {"snapshot_id": None}), None))
        ck.add("S1 正常完成: status=completed", r and r["row"].get("status") == "completed", r.get("row"))
        if r:
            res = s.get(f"{c.BASE}/blind-check/tasks/{r['task_id']}/results", timeout=60).json()
            summ = res.get("summary") or {}
            ck.note("S1.summary", {k: summ.get(k) for k in ("overall", "critical", "unknown", "coverage_incomplete_details", "blocked_by")})
        # ---------- S2 用户点取消（第 2 个调用时不回传，直接取消）----------
        def plan_user(n, tool, s_, sid, tid):
            if n == 2:
                cr = s_.post(f"{c.BASE}/blind-check/tasks/{tid}/cancel", timeout=30)
                c.log(f"[user] cancel -> {cr.status_code}")
                return None
            return (True, clean_data(tool, {"snapshot_id": None}), None)
        r = run_scenario(s, token, uid, "user", ck, plan_user)
        ck.add("S2 用户取消: status=cancelled", r and r["row"].get("status") == "cancelled", r.get("row"))
        ck.add("S2 用户取消: cancel_reason=user", r and r["row"].get("cancel_reason") == "user", r.get("row"))
        ck.add("S2 用户取消: 文案=用户取消了暗标检查", r and r["row"].get("error_message") == "用户取消了暗标检查", (r or {}).get("row"))
        # ---------- S3 页面关闭（第 2 个调用时关会话）----------
        def plan_close(n, tool, s_, sid, tid):
            if n == 2:
                cr = s_.post(f"{c.BASE}/vsto-tools/sessions/{sid}/close", timeout=30)
                c.log(f"[close] close session -> {cr.status_code}")
                return None
            return (True, clean_data(tool, {"snapshot_id": None}), None)
        r = run_scenario(s, token, uid, "close", ck, plan_close)
        ck.add("S3 页面关闭: status=cancelled", r and r["row"].get("status") == "cancelled", r.get("row"))
        ck.add("S3 页面关闭: cancel_reason=session_closed", r and r["row"].get("cancel_reason") == "session_closed", r.get("row"))
        ck.add("S3 页面关闭: 文案=Word 页面已关闭，检查已取消（未被覆盖成用户取消）",
               r and r["row"].get("error_message") == "Word 页面已关闭，检查已取消", (r or {}).get("row"))
        if r:
            ck.add("S3 页面关闭: 任务停止后没有新的工具调用（总调用数=2）", len(r["calls"]) == 2, [x["tool_name"] for x in r["calls"]])
            time.sleep(5)
            cons = c.db_rows("SELECT cost_points, sales_points, note FROM consumption_records WHERE task_id = $1", (r["task_id"],))
            ck.note("S3.consumption", cons)
            ck.add("S3 页面关闭: 不扣销售点（无记录或 sales_points=0）",
                   all((x["sales_points"] or 0) == 0 for x in cons), cons)
        # ---------- S4 快照失效（第 2 个调用时插件回传文档已修改）----------
        def plan_stale(n, tool, s_, sid, tid):
            if n == 2:
                return (False, {}, STALE_ERROR)
            return (True, clean_data(tool, {"snapshot_id": None}), None)
        r = run_scenario(s, token, uid, "stale", ck, plan_stale)
        ck.add("S4 快照失效: status=cancelled", r and r["row"].get("status") == "cancelled", r.get("row"))
        ck.add("S4 快照失效: cancel_reason=snapshot_stale", r and r["row"].get("cancel_reason") == "snapshot_stale", r.get("row"))
        ck.add("S4 快照失效: 文案不再是「用户取消了暗标检查」",
               r and r["row"].get("error_message") != "用户取消了暗标检查", (r or {}).get("row"))
        ck.add("S4 快照失效: 文案提示文档内容变化",
               r and "文档" in (r["row"].get("error_message") or "") and ("变化" in r["row"].get("error_message") or "修改" in r["row"].get("error_message")),
               (r or {}).get("row"))
        # ---------- S5 熔断：text_style 失败 + page_setup 1 条违规 ----------
        def plan_breaker(n, tool, s_, sid, tid):
            if tool == "word_check_text_style":
                return (False, failed_data(tool, {}, "Word 工具调用超时，文档可能已关闭或页面未连接"), "Word 工具调用超时，文档可能已关闭或页面未连接")
            if tool == "word_check_page_setup":
                d = clean_data(tool, {})
                d.update({"violation_count": 1, "checked_count": 1, "violations": [
                    {"rule": "margin", "severity": "serious", "expected": "上下边距 2.5cm", "actual": "上边距 3.0cm",
                     "paragraph_index": 1, "story": "main", "text": "某投标公司技术方案", "page_number": 1}]})
                return (True, d, None)
            return (True, clean_data(tool, {"snapshot_id": None}), None)
        r = run_scenario(s, token, uid, "breaker", ck, plan_breaker)
        ck.add("S5 熔断: 任务 completed（有违规照常出卡）", r and r["row"].get("status") == "completed", r.get("row"))
        if r:
            res = s.get(f"{c.BASE}/blind-check/tasks/{r['task_id']}/results", timeout=60).json()
            summ = res.get("summary") or {}
            ck.note("S5.summary", {k: summ.get(k) for k in ("overall", "critical", "unknown", "blocked_by", "coverage_incomplete_details")})
            ck.add("S5 熔断: overall=unknown（核心维度 text_style 未查，不给「不通过」）", summ.get("overall") == "unknown", summ.get("overall"))
            ck.add("S5 熔断: blocked_by 含 text_style", "text_style" in json.dumps(summ.get("blocked_by") or [], ensure_ascii=False), summ.get("blocked_by"))
            viol = [f for f in (res.get("findings") or []) if (f.get("severity") or f.get("level")) in ("serious", "严重", "violation")]
            ck.note("S5.findings_count", len(res.get("findings") or []))
            ck.add("S5 熔断: 页边距违规仍在结果里", len(res.get("findings") or []) >= 1, len(res.get("findings") or []))
        return ck.finish()
    except Exception as exc:  # noqa: BLE001
        import traceback
        traceback.print_exc()
        ck.add("未捕获异常", False, repr(exc))
        return ck.finish()


if __name__ == "__main__":
    raise SystemExit(main())
