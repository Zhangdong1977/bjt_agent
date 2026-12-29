"""33 号 5.4 预发布验证：扩写润色（输入过短提示 + 正常输入不回退）+ started_at 语义。

  P1 输入 <30 字 mode=expand：后端仍出结果（不报错），结果不引入原文没有的具体方法名（灌砂法/环刀法）
  P2 输入 >=30 字 mode=polish：正常完成
  顺带：任务终态后 started_at / completed_at 均非空（5.5-6），consumption 有记录

真实 LLM + 真实计费（润色很便宜）。
"""
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import opt_e2e_common as c  # noqa: E402

USERNAME = "test_opt_polish"
TIMEOUT = 600


def run_polish(s, mode: str, text: str, label: str, ck: c.Checks, requirements: str | None = None):
    body = {"mode": mode, "text": text}
    if requirements:
        body["requirements"] = requirements
    r = s.post(f"{c.BASE}/polish/tasks", json=body, timeout=60)
    ck.add(f"[{label}] 创建润色任务 201", r.status_code == 201, r.text[:240])
    if r.status_code != 201:
        return None
    tid = r.json()["id"]
    task = c.wait_task(s, f"{c.BASE}/polish/tasks/{tid}", TIMEOUT)
    ck.add(f"[{label}] 任务 completed", task.get("status") == "completed", task.get("error_message"))
    ck.note(f"{label}.result_text", (task.get("result_text") or "")[:400])
    return tid, task


def main() -> int:
    ck = c.Checks("polish")
    uid, token = c.ensure_user_and_token(USERNAME)
    s = c.session_with_token(token)
    try:
        r = run_polish(s, "expand", "路基压实度", "P1 短输入扩写", ck)
        if r:
            tid, task = r
            out = task.get("result_text") or ""
            ck.add("[5.4] 短输入扩写：输出不含原文没有的具体试验方法名（灌砂法/环刀法）",
                   not any(k in out for k in ("灌砂法", "环刀法", "核子密度仪")), [k for k in ("灌砂法", "环刀法", "核子密度仪") if k in out])
        r = run_polish(s, "polish", "本项目路基压实度按重型击实标准控制，路床顶面以下 0-80cm 压实度不小于 96%，"
                                  "施工中分层填筑分层碾压，每层松铺厚度不超过 30cm。", "P2 正常润色", ck,
                       requirements="语言更书面化，保持数据不变")
        if r:
            tid, task = r
            out = task.get("result_text") or ""
            ck.add("[5.4] 正常润色：输出非空且保留关键数据 96%", "96%" in out and len(out) > 20, out[:120])
            rows = c.db_rows("SELECT status, started_at, completed_at FROM polish_tasks WHERE id = $1", (tid,))
            ck.note("P2.db", rows)
            if rows:
                ck.add("[5.5-6] completed 任务 started_at / completed_at 均非空",
                       rows[0]["started_at"] is not None and rows[0]["completed_at"] is not None, rows[0])
            cons = c.db_rows("SELECT cost_points, sales_points, task_status FROM consumption_records WHERE task_id = $1", (tid,))
            ck.add("[计费] 润色任务有 consumption 记录", bool(cons), cons)
        # 前端拦截属于前端；后端对 5 字扩写不应 4xx
        return ck.finish()
    except Exception as exc:  # noqa: BLE001
        import traceback
        traceback.print_exc()
        ck.add("未捕获异常", False, repr(exc))
        return ck.finish()


if __name__ == "__main__":
    raise SystemExit(main())
