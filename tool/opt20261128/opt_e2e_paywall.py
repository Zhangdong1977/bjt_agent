"""33 号 §七 3 预发布验证：未充值用户免费试用（付费墙后移到「生成大纲」，2026-11-29 用户决策）。

用户决策：未充值（可用余额 ≤ 0）的用户放开「解读招标文件 + 问卷」两步，放开到生成大纲之前。
此前零余额用户在 AI 编标第一步（解读）就被 402 拦住——近 30 天 25 个流失用户里 6 个停在这一步。

流程与判据（逐条记进 Checks）：
  A. 零余额（钱包置 0）
     1. 建向导 -> 上传招标文件 -> 等解析完成（解析不计费）
     2. 解读 200；问卷 200；保存作答 200（无 LLM、不计费）
     3. 生成大纲 402：detail.code == INSUFFICIENT_BALANCE，文案含「免费试用」
     4. 查库：解读 / 问卷两行 bid_wizard_qa_tasks 存在、free_trial = true、billing_status = settled；
        对应 consumption_records：cost_points > 0、sales_points = 0、note =「未充值用户免费试用，不计费」；
        consumption_allocations 无行；钱包仍是 0；生成大纲没有留下任务行（拦在建行、调模型之前）
  B. 每日上限（BID_WIZARD_FREE_TRIAL_DAILY_LIMIT，默认 5，按北京时间自然日）——验证方式＝真实请求：
     侧栏追问（qa_ask，轻调用）再跑 3 次 200（今日免费任务 2 + 3 = 5），第 6 次免费请求 402 且
     detail.code == FREE_TRIAL_LIMIT_REACHED、detail.free_trial_used == free_trial_limit == 上限。
     北京时间跨日重置不适合在预发布实跑（要等到北京时间零点），由单测用注入时钟覆盖
     （backend/tests/test_bid_wizard_free_trial.py::test_daily_free_count_resets_at_beijing_midnight）。
  C. 钱包置正数：生成大纲 200；该行 free_trial = false，consumption sales_points > 0、note 为空；
     再解读一次 200 且照常扣点（有余额用户与改前一致）
  D. 钱包再置 0：AI 修改大纲（spec/revise）402 INSUFFICIENT_BALANCE；AI 生成口径建议（capability，
     归付费）402 INSUFFICIENT_BALANCE；侧栏追问仍 402 FREE_TRIAL_LIMIT_REACHED（今日额度不因中途充值恢复）

真实 LLM + 真实计费。零余额阶段的模型成本由平台承担（每人约 0.2 元）。

⚠️ 同一天重跑：免费额度按账号、按自然日计，第二次运行会在 A.2 就撞上限。换账号：
    OPT_PAYWALL_USER=test_opt_paywall_2 /home/sales-deploy/runtime/miniconda3/bin/python opt_e2e_paywall.py
  （前缀 test_opt_ 命中 tool/cleanup_pre_release_test_users.py 的清理模式）。脚本开头先查该账号今日
  已用的免费次数，不为 0 就直接退出并提示换账号——不留半截数据。

前提：迁移 053 已执行（bid_wizard_qa_tasks.free_trial 列存在），backend 已重启到含本改动的版本。

运行（预发布机 10.0.3.23，脚本经 scp 放到 /home/sales-deploy/incoming/opt20261128/）：
  cd /home/sales-deploy/apps/bjt-agent && PYTHONIOENCODING=utf-8 PYTHONPATH=/home/sales-deploy/apps/bjt-agent \\
    /home/sales-deploy/runtime/miniconda3/bin/python /home/sales-deploy/incoming/opt20261128/opt_e2e_paywall.py
结果落盘 /home/sales-deploy/incoming/opt20261128/reports/paywall.json；退出码 0 = 全部通过。
"""
import os
import sys
import time
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import opt_e2e_common as c  # noqa: E402

USERNAME = os.environ.get("OPT_PAYWALL_USER", "test_opt_paywall")
PARSE_TIMEOUT = 2400
SETTLE_TIMEOUT = 180
QA_TIMEOUT = 300
TENDER_CANDIDATES = [c.MATERIAL / "review" / "3cb41f69_tender.docx", c.MATERIAL / "review" / "98f7cfff_tender.pdf"]
FREE_TRIAL_NOTE = "未充值用户免费试用，不计费"
QA_QUESTION = "本项目对项目经理有什么资质要求？"


# ---------------------------------------------------------------- 写库 / 读库小工具


def set_wallet(uid: str, recharge: float, gift: float = 0.0) -> None:
    """测试账号钱包置数。ensure_user_and_token 固定给 100 万点，零余额场景要自己置 0。"""
    from sqlalchemy import select

    from backend.models import UserWallet, async_session_factory
    from backend.services.sales import sync_legacy_balance

    async def main():
        async with async_session_factory() as session:
            wallet = (
                await session.execute(select(UserWallet).where(UserWallet.user_id == uid))
            ).scalar_one()
            wallet.recharge_balance_points = Decimal(str(recharge))
            wallet.gift_balance_points = Decimal(str(gift))
            sync_legacy_balance(wallet)
            await session.commit()

    # 不能用 asyncio.run(main())：ensure_user_and_token 已经跑过一次事件循环，全局 engine 的池里
    # 留着绑定旧循环的连接，再来一次 asyncio.run 会报「Event loop is closed」（2026-11-29 首跑即中）
    c.run_isolated(main)


def daily_limit() -> int:
    from backend.config import get_settings

    return int(get_settings().bid_wizard_free_trial_daily_limit)


def free_tasks_today(uid: str) -> list[dict]:
    """该账号今日（北京时间）的免费微任务行——与授权层 count_today_free_trial_tasks 同一个下界口径。"""
    from backend.services.bid_wizard_free_trial import beijing_day_start
    from backend.utils.time_utils import utc_now

    return c.db_rows(
        "SELECT id, action, status, billing_status FROM bid_wizard_qa_tasks "
        "WHERE user_id = $1 AND free_trial = true AND coalesce(started_at, created_at) >= $2",
        (uid, beijing_day_start(utc_now())),
    )


def wizard_qa_tasks(wid: str) -> list[dict]:
    return c.db_rows(
        "SELECT id, action, status, free_trial, billing_status FROM bid_wizard_qa_tasks "
        "WHERE wizard_id = $1 ORDER BY started_at",
        (wid,),
    )


def consumption_for(task_id: str) -> list[dict]:
    return c.db_rows(
        "SELECT id, cost_points, sales_points, note, task_status, consumed_wen FROM consumption_records "
        "WHERE task_id = $1",
        (task_id,),
    )


def allocation_count(consumption_id: str) -> int:
    return c.db_rows(
        "SELECT count(*) AS n FROM consumption_allocations WHERE consumption_id = $1", (consumption_id,)
    )[0]["n"]


def wallet(uid: str) -> dict:
    return c.db_rows(
        "SELECT recharge_balance_points, gift_balance_points, balance_wen FROM user_wallets WHERE user_id = $1",
        (uid,),
    )[0]


def wait_settled(task_ids: list[str], timeout: int) -> dict[str, dict]:
    """等结算落库：billing_status = settled（结算经 celery 异步，秒级）。"""
    deadline = time.time() + timeout
    rows: dict[str, dict] = {}
    while time.time() < deadline:
        rows = {tid: (wizard_qa_tasks_by_id(tid) or {}) for tid in task_ids}
        if all(row.get("billing_status") == "settled" for row in rows.values()):
            return rows
        time.sleep(3)
    return rows


def wizard_qa_tasks_by_id(task_id: str) -> dict | None:
    rows = c.db_rows(
        "SELECT id, action, status, free_trial, billing_status FROM bid_wizard_qa_tasks WHERE id = $1",
        (task_id,),
    )
    return rows[0] if rows else None


def detail(response) -> dict:
    try:
        value = response.json().get("detail")
        return value if isinstance(value, dict) else {"message": str(value)}
    except Exception:  # noqa: BLE001
        return {"message": response.text[:200]}


def check_402(ck: c.Checks, name: str, response, code: str, needle: str = "") -> None:
    body = detail(response)
    message = str(body.get("message", ""))
    ck.add(
        name,
        response.status_code == 402 and body.get("code") == code and (needle in message if needle else True),
        {"status": response.status_code, "detail": body},
    )


def ask_sidebar(s, wid: str):
    return s.post(f"{c.BASE}/bid-wizard/wizards/{wid}/qa/ask", json={"question": QA_QUESTION}, timeout=QA_TIMEOUT)


# ---------------------------------------------------------------- 主流程


def main() -> int:
    ck = c.Checks("paywall")
    limit = daily_limit()
    ck.note("daily_limit", limit)
    uid, token = c.ensure_user_and_token(USERNAME)
    ck.note("user", {"username": USERNAME, "id": uid})
    s = c.session_with_token(token)
    try:
        used = free_tasks_today(uid)
        if used:
            ck.add(
                "前置：账号今日免费额度未被占用（同一天重跑请换账号：OPT_PAYWALL_USER=test_opt_paywall_2）",
                False,
                f"{USERNAME} 今日已有 {len(used)} 条免费记录（上限 {limit}）——直接退出，未发起任何向导请求",
            )
            return ck.finish()
        if limit < 3:
            ck.add("前置：每日免费上限 >= 3（本脚本按默认 5 编排：解读 + 问卷 + 3 次追问）", False, limit)
            return ck.finish()

        # ---- 前置：零余额账号 + 向导 + 已解析的招标文件
        set_wallet(uid, 0)
        row = wallet(uid)
        ck.add(
            "前置：钱包置 0",
            row["recharge_balance_points"] == 0 and row["gift_balance_points"] == 0 and row["balance_wen"] == 0,
            row,
        )
        acc = s.get(f"{c.BASE}/bid-wizard/access", timeout=30)
        ck.add("前置：/bid-wizard/access 200 且 enabled", acc.status_code == 200 and acc.json().get("enabled") is True, acc.text[:200])
        wiz = s.post(f"{c.BASE}/bid-wizard/wizards", json={}, timeout=30)
        ck.add("前置：建向导 201", wiz.status_code == 201, wiz.text[:240])
        if wiz.status_code != 201:
            return ck.finish()
        wid, pid = wiz.json()["id"], wiz.json()["project_id"]
        ck.note("wizard_id", wid)
        tender = next((p for p in TENDER_CANDIDATES if p.exists()), None)
        if tender is None:
            ck.add("前置：素材目录下有招标文件", False, [str(p) for p in TENDER_CANDIDATES])
            return ck.finish()
        with open(tender, "rb") as fh:
            up = s.post(f"{c.BASE}/bid-wizard/wizards/{wid}/tender", files={"file": (tender.name, fh)}, timeout=1800)
        ck.add("前置：上传招标文件 201", up.status_code == 201, up.text[:200])
        docs = c.wait_documents(s, pid, PARSE_TIMEOUT)
        tender_doc = next((x for x in docs if x.get("id") == up.json().get("document_id")), None)
        ck.add(
            "前置：招标文件解析完成",
            bool(tender_doc) and tender_doc.get("status") == "parsed",
            {k: (tender_doc or {}).get(k) for k in ("doc_status", "status", "word_count")},
        )

        # ---- A. 零余额：解读 / 问卷 / 保存作答放行，生成大纲 402
        an = s.post(f"{c.BASE}/bid-wizard/wizards/{wid}/analysis", timeout=1200)
        ck.add("[A] 零余额：解读招标文件 200", an.status_code == 200 and bool(an.json().get("analysis")), an.text[:200])
        qn = s.post(f"{c.BASE}/bid-wizard/wizards/{wid}/questionnaire", timeout=1200)
        questions = ((qn.json().get("questionnaire") or {}).get("questions") or []) if qn.status_code == 200 else []
        ck.add("[A] 零余额：生成问卷 200", qn.status_code == 200 and len(questions) >= 1, qn.text[:200])
        req = s.put(
            f"{c.BASE}/bid-wizard/wizards/{wid}/requirements",
            json={
                "answers": [{"question_id": q["id"], "action": "adopted", "answer": None} for q in questions],
                "generation_options": {"parts": ["technical"], "word_count": 50_000, "charts": True, "fig_mode": "bidfig"},
            },
            timeout=60,
        )
        ck.add(
            "[A] 零余额：保存作答 200",
            req.status_code == 200 and req.json().get("requirements") is not None,
            req.text[:200],
        )
        spec = s.post(f"{c.BASE}/bid-wizard/wizards/{wid}/spec", timeout=1200)
        check_402(ck, "[A] 零余额：生成大纲 402 INSUFFICIENT_BALANCE（文案含「免费试用」）", spec, "INSUFFICIENT_BALANCE", "免费试用")

        rows = wizard_qa_tasks(wid)
        analysis_row = next((r for r in rows if r["action"] == "tender_analysis"), None)
        questionnaire_row = next((r for r in rows if r["action"] == "questionnaire"), None)
        ck.add(
            "[A] 查库：解读 / 问卷任务行存在且 free_trial = true",
            bool(analysis_row and questionnaire_row)
            and analysis_row["free_trial"] is True
            and questionnaire_row["free_trial"] is True,
            rows,
        )
        ck.add("[A] 查库：生成大纲没有留下任务行（拦在建行之前）", not any(r["action"] == "spec_generate" for r in rows), rows)
        if not (analysis_row and questionnaire_row):
            return ck.finish()
        settled = wait_settled([analysis_row["id"], questionnaire_row["id"]], SETTLE_TIMEOUT)
        ck.add("[A] 查库：解读 / 问卷任务行 billing_status = settled", all(r.get("billing_status") == "settled" for r in settled.values()), settled)
        for label, task in (("解读", analysis_row), ("问卷", questionnaire_row)):
            cons = consumption_for(task["id"])
            ck.add(
                f"[A] 查库：{label} consumption：cost_points > 0、sales_points = 0、note = 免费试用",
                bool(cons)
                and cons[0]["cost_points"] > 0
                and cons[0]["sales_points"] == 0
                and cons[0]["note"] == FREE_TRIAL_NOTE
                and cons[0]["consumed_wen"] == 0,
                cons,
            )
            ck.add(f"[A] 查库：{label} 无 consumption_allocations 行", bool(cons) and allocation_count(cons[0]["id"]) == 0, cons)
        after_free = wallet(uid)
        ck.add(
            "[A] 查库：钱包仍为 0（免费任务没扣点）",
            after_free["recharge_balance_points"] == 0 and after_free["balance_wen"] == 0,
            after_free,
        )

        # ---- B. 每日上限：真实请求把今日免费次数用满，第 limit+1 次 402
        for index in range(limit - 2):
            qa = ask_sidebar(s, wid)
            ck.add(f"[B] 零余额：侧栏追问 200（今日第 {3 + index} 次免费任务）", qa.status_code == 200, qa.text[:160])
        extra = ask_sidebar(s, wid)
        check_402(ck, f"[B] 第 {limit + 1} 次免费请求 402 FREE_TRIAL_LIMIT_REACHED", extra, "FREE_TRIAL_LIMIT_REACHED")
        body = detail(extra)
        ck.add("[B] 402 detail 带 free_trial_used / free_trial_limit", body.get("free_trial_used") == limit and body.get("free_trial_limit") == limit, body)
        ck.add("[B] 查库：今日免费任务行数 = 上限", len(free_tasks_today(uid)) == limit, len(free_tasks_today(uid)))

        # ---- C. 充值后：生成大纲 200 且照常扣点；有余额的解读照常扣点
        set_wallet(uid, 1_000_000.0)
        spec = s.post(f"{c.BASE}/bid-wizard/wizards/{wid}/spec", timeout=1200)
        ck.add("[C] 充值后：生成大纲 200", spec.status_code == 200 and len(spec.json().get("spec") or []) >= 1, spec.text[:200])
        spec_row = next((r for r in wizard_qa_tasks(wid) if r["action"] == "spec_generate"), None)
        ck.add("[C] 查库：大纲任务行 free_trial = false", bool(spec_row) and spec_row["free_trial"] is False, spec_row)
        an = s.post(f"{c.BASE}/bid-wizard/wizards/{wid}/analysis", timeout=1200)
        ck.add("[C] 有余额：解读招标文件 200", an.status_code == 200, an.text[:200])
        paid_rows = [r for r in wizard_qa_tasks(wid) if r["action"] in ("spec_generate", "tender_analysis") and r["free_trial"] is False]
        settled = wait_settled([r["id"] for r in paid_rows], SETTLE_TIMEOUT)
        ck.add("[C] 查库：付费任务行 billing_status = settled", bool(paid_rows) and all(r.get("billing_status") == "settled" for r in settled.values()), settled)
        for task in paid_rows:
            cons = consumption_for(task["id"])
            ck.add(
                f"[C] 查库：{task['action']} consumption sales_points > 0、note 为空、有 allocation",
                bool(cons) and cons[0]["sales_points"] > 0 and cons[0]["note"] is None and allocation_count(cons[0]["id"]) >= 1,
                cons,
            )

        # ---- D. 再置 0：大纲及之后一律 402；今日免费额度不因中途充值恢复
        set_wallet(uid, 0)
        revise = s.post(f"{c.BASE}/bid-wizard/wizards/{wid}/spec/revise", json={"instruction": "把第一章标题精简到 15 字以内"}, timeout=600)
        check_402(ck, "[D] 零余额：AI 修改大纲 402 INSUFFICIENT_BALANCE", revise, "INSUFFICIENT_BALANCE")
        capability = s.post(f"{c.BASE}/bid-wizard/wizards/{wid}/capability", timeout=600)
        check_402(ck, "[D] 零余额：AI 生成应答口径建议 402 INSUFFICIENT_BALANCE（归付费）", capability, "INSUFFICIENT_BALANCE")
        check_402(ck, "[D] 零余额：今日额度已用完——侧栏追问 402 FREE_TRIAL_LIMIT_REACHED", ask_sidebar(s, wid), "FREE_TRIAL_LIMIT_REACHED")
        ck.add(
            "[D] 查库：spec_revise / capability 没有留下任务行",
            not any(r["action"] in ("spec_revise", "capability") for r in wizard_qa_tasks(wid)),
            wizard_qa_tasks(wid),
        )
        ck.note("qa_tasks", wizard_qa_tasks(wid))

        # 收尾：钱包恢复正数，与其他场景的测试账号一致
        set_wallet(uid, 1_000_000.0)
        return ck.finish()
    except Exception as exc:  # noqa: BLE001
        import traceback
        traceback.print_exc()
        ck.add("未捕获异常", False, repr(exc))
        return ck.finish()


if __name__ == "__main__":
    raise SystemExit(main())
