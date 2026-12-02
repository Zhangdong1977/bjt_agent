"""Reliable lifecycle helpers for billable top-level AI tasks."""

from __future__ import annotations

import logging
import uuid
from datetime import datetime, timedelta
from typing import Any

from fastapi import HTTPException, status
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.config import get_settings
from backend.models import (
    TASK_MODEL_BY_KIND,
    BidDraftTask,
    BlindCheckTask,
    PolishTask,
    Project,
    ReviewTask,
    TaskDispatchOutbox,
    async_session_factory,
    usage_session_factory,
)
from backend.services.billing import ensure_wallet
from backend.services.sales import decimal_value, expire_user_lots, get_sales_config
from backend.utils.time_utils import utc_now

logger = logging.getLogger(__name__)

TERMINAL_STATUSES = ("completed", "failed", "cancelled")
UNSETTLED_BILLING_STATUSES = ("pending", "processing", "retry")

_TASK_NAMES = {
    "review": "backend.tasks.review_tasks.run_review",
    "duplicate": "backend.tasks.duplicate_tasks.run_duplicate_check",
    "blind_check": "backend.tasks.blind_check_tasks.run_blind_check",
    "bid_draft": "backend.tasks.bid_draft_tasks.run_bid_draft",
    "polish": "backend.tasks.polish_tasks.run_polish",
    "bid_wizard_index": "backend.tasks.bid_wizard_tasks.run_bid_wizard_index",
    "bid_wizard_write": "backend.tasks.bid_wizard_tasks.run_bid_wizard_write",
    "tender_parse": "backend.tasks.tender_parse_tasks.run_tender_parse",
}

# Outbox delivery queue per kind. bid_draft / bid_wizard_* run on a dedicated
# "generation" queue so long generation runs cannot starve review/duplicate workers.
# tender_parse 第一段跑 docling 解析（内存重），与 parse_document 同走 parser 队列。
_TASK_QUEUES = {
    "review": "review",
    "duplicate": "review",
    "blind_check": "review",
    "polish": "review",
    "bid_draft": "generation",
    "bid_wizard_index": "generation",
    "bid_wizard_write": "generation",
    "tender_parse": "parser",
}


async def count_unsettled_tasks(db: AsyncSession, *, user_id: str) -> int:
    """Count billable top-level tasks that are running or awaiting settlement."""

    review_count = (
        await db.execute(
            select(func.count(ReviewTask.id))
            .select_from(ReviewTask)
            .join(Project, Project.id == ReviewTask.project_id)
            .where(
                Project.user_id == user_id,
                ReviewTask.billing_status.in_(UNSETTLED_BILLING_STATUSES),
            )
        )
    ).scalar_one()
    blind_count = (
        await db.execute(
            select(func.count(BlindCheckTask.id)).where(
                BlindCheckTask.user_id == user_id,
                BlindCheckTask.billing_status.in_(UNSETTLED_BILLING_STATUSES),
            )
        )
    ).scalar_one()
    bid_draft_count = (
        await db.execute(
            select(func.count(BidDraftTask.id)).where(
                BidDraftTask.user_id == user_id,
                BidDraftTask.billing_status.in_(UNSETTLED_BILLING_STATUSES),
            )
        )
    ).scalar_one()
    polish_count = (
        await db.execute(
            select(func.count(PolishTask.id)).where(
                PolishTask.user_id == user_id,
                PolishTask.billing_status.in_(UNSETTLED_BILLING_STATUSES),
            )
        )
    ).scalar_one()
    from backend.models import BidWizardIndexTask, BidWizardQaTask, BidWritingTask

    wizard_qa_count = (
        await db.execute(
            select(func.count(BidWizardQaTask.id)).where(
                BidWizardQaTask.user_id == user_id,
                BidWizardQaTask.billing_status.in_(UNSETTLED_BILLING_STATUSES),
            )
        )
    ).scalar_one()
    wizard_index_count = (
        await db.execute(
            select(func.count(BidWizardIndexTask.id)).where(
                BidWizardIndexTask.user_id == user_id,
                BidWizardIndexTask.billing_status.in_(UNSETTLED_BILLING_STATUSES),
            )
        )
    ).scalar_one()
    wizard_write_count = (
        await db.execute(
            select(func.count(BidWritingTask.id)).where(
                BidWritingTask.user_id == user_id,
                BidWritingTask.billing_status.in_(UNSETTLED_BILLING_STATUSES),
            )
        )
    ).scalar_one()
    from backend.models import TenderParseRecord

    tender_parse_count = (
        await db.execute(
            select(func.count(TenderParseRecord.id)).where(
                TenderParseRecord.user_id == user_id,
                TenderParseRecord.billing_status.in_(UNSETTLED_BILLING_STATUSES),
            )
        )
    ).scalar_one()
    return (
        int(review_count or 0)
        + int(blind_count or 0)
        + int(bid_draft_count or 0)
        + int(polish_count or 0)
        + int(wizard_qa_count or 0)
        + int(wizard_index_count or 0)
        + int(wizard_write_count or 0)
        + int(tender_parse_count or 0)
    )


async def authorize_billable_task_start(
    db: AsyncSession,
    *,
    user_id: str,
    operation_name: str,
    max_active_tasks: int | None = None,
    quota_usage: str = "ai_task",
):
    """Lock the wallet and validate balance plus account-level concurrency.

    The wallet row is the per-account serialization point, so concurrent API
    workers cannot both pass the active-task count and create paid work.

    私有云模式（billing_mode=private_cloud）：余额预检替换为私有云后台的
    次数配额预检（企业共享池，无本地钱包）；并发任务限制照旧执行。
    ``quota_usage`` 选择预检的配额维度：ai_task（默认，标书检查/查重/生成/
    润色等）或 parse_task（招标文件解析独立配额池，2026-11-09 与 AI 次数
    拆开）；公有云 wallet 模式下该参数无效。

    ``max_active_tasks`` optionally overrides the account-level limit — used by
    the open API channel where the per-key quota replaces the default.
    """

    from backend.services.quota_client import (
        QuotaExhausted,
        check_ai_quota,
        check_parse_quota,
        is_private_cloud,
        is_quota_enabled,
    )

    private_cloud = is_private_cloud()
    if private_cloud:
        if not is_quota_enabled():
            # 客户自有算力无限额模式（如设计院）：不做配额预检，也不做计费未结算并发闸门
            return await get_sales_config(db)
        try:
            if quota_usage == "parse_task":
                await check_parse_quota()
            else:
                await check_ai_quota()
        except QuotaExhausted as exc:
            # 复用公有云 402 语义（前端 utils/apiError 已有余额不足弹窗文案处理）
            raise HTTPException(
                status_code=status.HTTP_402_PAYMENT_REQUIRED,
                detail={
                    "code": exc.code,
                    "message": exc.message or f"私有云配额不足，无法发起{operation_name}",
                    **exc.extra,
                },
            )
    else:
        wallet = await ensure_wallet(db, user_id, for_update=True)
        await expire_user_lots(db, wallet)
        available = decimal_value(wallet.recharge_balance_points) + decimal_value(
            wallet.gift_balance_points
        )
        if available <= 0:
            raise HTTPException(
                status_code=status.HTTP_402_PAYMENT_REQUIRED,
                detail={
                    "code": "INSUFFICIENT_BALANCE",
                    "message": f"余额不足，请先充值后再发起{operation_name}",
                    "balance_wen": wallet.balance_wen,
                    "available_points": float(available),
                },
            )

    await _reject_active_task_limit(db, user_id=user_id, max_active_tasks=max_active_tasks)
    return await get_sales_config(db)


async def _reject_active_task_limit(
    db: AsyncSession, *, user_id: str, max_active_tasks: int | None
) -> None:
    """Account-level concurrency gate, shared by the paid and the free-trial authorizations.

    Keep the account closed until the previous task is fully settled, not
    merely until its business status becomes terminal.  Otherwise a billing
    outage would let a user run tasks one-by-one against a stale positive
    wallet and accumulate unbounded debt despite the active-task limit.
    """

    unsettled_count = await count_unsettled_tasks(db, user_id=user_id)
    limit = max(
        1,
        int(
            max_active_tasks
            if max_active_tasks is not None
            else get_settings().billing_max_active_tasks_per_user
        ),
    )
    if unsettled_count >= limit:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": "ACTIVE_BILLING_TASK_EXISTS",
                "message": "当前账号已有 AI 任务（检查/生成/润色）正在执行或结算，请等待完成后再重试",
                "active_tasks": unsettled_count,
                "max_active_tasks": limit,
            },
        )


async def authorize_wizard_qa_start(
    db: AsyncSession, *, user_id: str, action: str
) -> tuple[Any, bool]:
    """AI 编标同步微任务（bid_wizard_qa）的发起授权，返回 ``(sales_config, 是否免费试用)``。

    2026-11-29 用户决策：可用余额 ≤ 0 的用户，「解读 / 问卷 / 追问」
    （services.bid_wizard_free_trial.FREE_TRIAL_ACTIONS）免费试用，生成大纲及之后仍须点数。

    * 付费 action（含没归过类的）：与改前一致，走 authorize_billable_task_start；只把零余额的
      402 文案换成付费墙说明（detail.code 仍是 INSUFFICIENT_BALANCE，结构不变）。
    * 免费 action 且余额 > 0：同样走 authorize_billable_task_start，照常计费扣点。
    * 免费 action 且余额 ≤ 0：改查「今日（北京时间自然日）已用的免费次数」
      （settings.bid_wizard_free_trial_daily_limit），未超限放行并返回 True。调用方必须把 True
      落到任务行的 free_trial 列——结算只认那一列，不读钱包现值。上限配成 0 = 关闭免费试用。

    私有云模式（billing_mode=private_cloud）不读本函数里的钱包与免费次数：私有云没有
    本地钱包余额，余额预检在 authorize_billable_task_start 的私有云分支里（按配额池
    拦截，或自有算力无限额模式直接放行），付费墙不适用——所有 action 都走那条路并
    返回 False，结算照常走私有云口径。

    两条路都过并发闸门：免费任务同样计入「未结算任务数」，超限照常 409。
    免费判定在钱包行锁内完成：同账号的并发请求串行化，每日次数不会因竞速多放。
    """

    from backend.services.bid_wizard_free_trial import (
        FREE_TRIAL_ACTIONS,
        FREE_TRIAL_LIMIT_CODE,
        FREE_TRIAL_LIMIT_MESSAGE,
        WIZARD_QA_OPERATION_NAME,
        paywall_message_for,
    )
    from backend.services.quota_client import is_private_cloud

    if is_private_cloud():
        # 私有云没有本地钱包余额：零余额会被下面的分支误判成「免费试用」并套上每日上限，
        # 而真正的额度预检在 authorize_billable_task_start 的私有云分支里（配额池拦截 /
        # 自有算力无限额模式放行）。一律按非免费任务授权，结算不读 free_trial 列。
        sales_config = await authorize_billable_task_start(
            db, user_id=user_id, operation_name=WIZARD_QA_OPERATION_NAME
        )
        return sales_config, False

    if action not in FREE_TRIAL_ACTIONS:
        try:
            sales_config = await authorize_billable_task_start(
                db, user_id=user_id, operation_name=WIZARD_QA_OPERATION_NAME
            )
        except HTTPException as exc:
            detail = exc.detail
            if (
                exc.status_code == status.HTTP_402_PAYMENT_REQUIRED
                and isinstance(detail, dict)
                and detail.get("code") == "INSUFFICIENT_BALANCE"
            ):
                raise HTTPException(
                    status_code=status.HTTP_402_PAYMENT_REQUIRED,
                    detail={**detail, "message": paywall_message_for(action)},
                ) from exc
            raise
        return sales_config, False

    wallet = await ensure_wallet(db, user_id, for_update=True)
    await expire_user_lots(db, wallet)
    available = decimal_value(wallet.recharge_balance_points) + decimal_value(
        wallet.gift_balance_points
    )
    limit = int(get_settings().bid_wizard_free_trial_daily_limit)
    if available > 0 or limit <= 0:
        # 有余额：照常计费。上限配成 0：免费试用关闭——两种情况都回到改前的授权路径
        sales_config = await authorize_billable_task_start(
            db, user_id=user_id, operation_name=WIZARD_QA_OPERATION_NAME
        )
        return sales_config, False

    used = await count_today_free_trial_tasks(db, user_id=user_id)
    if used >= limit:
        raise HTTPException(
            status_code=status.HTTP_402_PAYMENT_REQUIRED,
            detail={
                "code": FREE_TRIAL_LIMIT_CODE,
                "message": FREE_TRIAL_LIMIT_MESSAGE,
                "balance_wen": wallet.balance_wen,
                "available_points": float(available),
                "free_trial_used": used,
                "free_trial_limit": limit,
            },
        )
    await _reject_active_task_limit(db, user_id=user_id, max_active_tasks=None)
    return await get_sales_config(db), True


async def count_today_free_trial_tasks(
    db: AsyncSession, *, user_id: str, now: datetime | None = None
) -> int:
    """今日（北京时间自然日）已发起的免费试用微任务数。

    运行中、失败、已结算的都算——失败的也真实花了模型成本。``now`` 只为测试可注入。
    """

    from backend.models import BidWizardQaTask
    from backend.services.bid_wizard_free_trial import beijing_day_start

    day_start = beijing_day_start(now or utc_now())
    count = (
        await db.execute(
            select(func.count(BidWizardQaTask.id)).where(
                BidWizardQaTask.user_id == user_id,
                BidWizardQaTask.free_trial.is_(True),
                func.coalesce(BidWizardQaTask.started_at, BidWizardQaTask.created_at) >= day_start,
            )
        )
    ).scalar_one()
    return int(count or 0)


def add_task_dispatch(db: AsyncSession, *, task_kind: str, task_id: str) -> TaskDispatchOutbox:
    """Add an outbox row in the same transaction as the business task."""

    if task_kind not in _TASK_NAMES:
        raise ValueError(f"unsupported task kind: {task_kind}")
    celery_task_id = str(uuid.uuid4())
    row = TaskDispatchOutbox(
        task_kind=task_kind,
        task_id=task_id,
        celery_task_id=celery_task_id,
        status="pending",
    )
    db.add(row)
    return row


async def _dispatch_task_outbox(outbox_id: str) -> bool:
    """Deliver one outbox row, leaving it retryable on broker failure."""

    async with async_session_factory() as db:
        row = (
            await db.execute(
                select(TaskDispatchOutbox)
                .where(TaskDispatchOutbox.id == outbox_id)
                .with_for_update()
            )
        ).scalar_one_or_none()
        if row is None or row.status in {"dispatched", "cancelled"}:
            return False
        now = utc_now()
        if row.next_attempt_at and row.next_attempt_at > now:
            return False
        row.attempts += 1
        try:
            from backend.celery_app import celery_app

            celery_app.send_task(
                _TASK_NAMES[row.task_kind],
                args=[row.task_id],
                task_id=row.celery_task_id,
                queue=_TASK_QUEUES.get(row.task_kind, "review"),
            )
        except Exception as exc:
            row.status = "retry"
            row.last_error = str(exc)[:2_000]
            delay = min(300, 2 ** min(row.attempts, 8))
            row.next_attempt_at = now + timedelta(seconds=delay)
            await db.commit()
            logger.error(
                "[task-outbox] dispatch failed: kind=%s task=%s attempt=%s error=%s",
                row.task_kind,
                row.task_id,
                row.attempts,
                exc,
            )
            return False
        row.status = "dispatched"
        row.dispatched_at = now
        row.next_attempt_at = None
        row.last_error = None
        await db.commit()
        return True


async def dispatch_task_outbox(outbox_id: str) -> bool:
    """Fail-safe public dispatcher; the committed outbox remains retryable."""
    try:
        return await _dispatch_task_outbox(outbox_id)
    except Exception:
        logger.exception("[task-outbox] unexpected dispatch failure: outbox=%s", outbox_id)
        return False


async def dispatch_pending_task_outbox(
    *, limit: int = 50, kinds: list[str] | None = None
) -> dict[str, int]:
    now = utc_now()
    query = (
        select(TaskDispatchOutbox.id)
        .where(
            TaskDispatchOutbox.status.in_(("pending", "retry")),
            or_(
                TaskDispatchOutbox.next_attempt_at.is_(None),
                TaskDispatchOutbox.next_attempt_at <= now,
            ),
        )
    )
    if kinds:
        # kind 白名单：本地联调清扫器只重派本环境认识的 kind，避免抢共享库里
        # 其他环境（旧版预发布等）自己会派发的行。
        query = query.where(TaskDispatchOutbox.task_kind.in_(kinds))
    async with async_session_factory() as db:
        ids = list(
            (
                await db.execute(
                    query.order_by(TaskDispatchOutbox.created_at.asc()).limit(limit)
                )
            ).scalars()
        )
    delivered = 0
    for outbox_id in ids:
        delivered += int(await dispatch_task_outbox(outbox_id))
    return {"selected": len(ids), "delivered": delivered}


async def cancel_pending_dispatch(db: AsyncSession, *, task_kind: str, task_id: str) -> bool:
    row = (
        await db.execute(
            select(TaskDispatchOutbox)
            .where(
                TaskDispatchOutbox.task_kind == task_kind,
                TaskDispatchOutbox.task_id == task_id,
            )
            .with_for_update()
        )
    ).scalar_one_or_none()
    if row is None or row.status == "dispatched":
        return False
    row.status = "cancelled"
    row.next_attempt_at = None
    row.last_error = "task cancelled before dispatch"
    return True


async def finalize_task_usage(task_kind: str, task_id: str) -> bool:
    """Flush local usage writes and mark a terminal task ready to settle.

    A strict summary refresh is part of the gate.  Any failure leaves billing
    in retry state; it never creates a permanent zero-cost consumption record.
    """

    from backend.services.usage_recorder import flush_task_usage
    from backend.services.usage_summary import refresh_task_summary

    try:
        await flush_task_usage(task_id)
    except Exception as exc:
        await mark_billing_retry(
            task_kind, task_id, RuntimeError(f"USAGE_WRITE_FAILED: {exc}")
        )
        return False
    try:
        await refresh_task_summary(task_id, strict=True)
    except Exception as exc:
        await mark_billing_retry(
            task_kind, task_id, RuntimeError(f"SUMMARY_REFRESH_FAILED: {exc}")
        )
        return False

    model = TASK_MODEL_BY_KIND.get(task_kind, ReviewTask)
    # NullPool 短连接：finalize 会被业务任务的 finally 在 celery worker 里直调
    # （每任务 asyncio.run 换 loop），池化工厂 checkout 到上一 loop 的连接必报
    # "Event loop is closed"（2026-09-11 409 事故：索引任务结算卡 pending 占闸门）。
    # billing_tasks 侧的 settle/reconcile 因有 _run_with_global_engine 前后 dispose
    # 保护不受此影响；outbox 派发（208/280）同理，保持池化不动。
    async with usage_session_factory() as db:
        task = (
            await db.execute(select(model).where(model.id == task_id).with_for_update())
        ).scalar_one_or_none()
        if task is None or task.status not in TERMINAL_STATUSES:
            return False
        if task.billing_status == "legacy":
            return False
        task.usage_finalized_at = utc_now()
        if task.billing_status != "settled":
            task.billing_status = "pending"
            task.billing_error = None
        await db.commit()
    enqueue_billing_settlement(task_kind, task_id)
    return True


def enqueue_billing_settlement(task_kind: str, task_id: str, *, countdown: int = 0) -> None:
    try:
        from backend.tasks.billing_tasks import settle_task_billing

        settle_task_billing.apply_async(args=[task_kind, task_id], countdown=countdown)
    except Exception as exc:
        # Periodic reconciliation is the durable fallback.
        logger.error(
            "[billing] could not enqueue settlement: kind=%s task=%s error=%s",
            task_kind,
            task_id,
            exc,
        )


async def mark_billing_retry(task_kind: str, task_id: str, exc: Exception) -> None:
    model = TASK_MODEL_BY_KIND.get(task_kind, ReviewTask)
    # 同 finalize：celery 上下文直调，NullPool 防 "Event loop is closed"
    async with usage_session_factory() as db:
        task = (
            await db.execute(select(model).where(model.id == task_id).with_for_update())
        ).scalar_one_or_none()
        if task is None or task.billing_status in {"legacy", "settled"}:
            return
        task.billing_status = "retry"
        task.billing_error = str(exc)[:2_000]
        await db.commit()


async def claim_task_for_execution(db: AsyncSession, *, task_kind: str, task_id: str):
    """Claim an outbox-delivered task once, preventing duplicate provider work."""

    model = TASK_MODEL_BY_KIND.get(task_kind, ReviewTask)
    task = (
        await db.execute(select(model).where(model.id == task_id).with_for_update())
    ).scalar_one_or_none()
    if task is None:
        return None
    if getattr(task, "billing_status", "legacy") == "legacy":
        return None
    if isinstance(task, ReviewTask) and task.task_type != task_kind:
        return None
    allowed = (
        {"created", "waiting_for_document"}
        if task_kind == "blind_check"
        else {"pending"}
    )
    if task.status not in allowed:
        return None
    task.status = "running"
    task.started_at = task.started_at or utc_now()
    if isinstance(task, ReviewTask):
        task.last_heartbeat = utc_now()
    await db.commit()
    return task
