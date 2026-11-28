"""Celery task for live-document blind-mark compliance checks."""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

from sqlalchemy import select

from backend.agent.blind_check_agent import BlindCheckAgent, BlindCheckDocumentStateChanged
from backend.celery_app import celery_app
from backend.config import get_settings
from backend.models import BlindCheckFinding, BlindCheckTask, User, VstoToolSession
from backend.services.blind_check_cancel import (
    SESSION_CLOSED,
    USER,
    USER_CANCELLED_MESSAGE,
    apply_cancel_reason,
    cancelled_task_payload,
)
from backend.utils.time_utils import utc_now, utc_seconds_between

logger = logging.getLogger(__name__)

_CANCEL_PREFIX = "blind-check:cancel:"
_cancel_local: set[str] = set()
BLIND_CHECK_MAX_RUNTIME_SECONDS = 25 * 60
# agent 在预算内自行收尾；外层再给的宽限只为让最终汇总调用（≤90 s）落地。
BLIND_CHECK_GRACE_SECONDS = 120

# 中止信号（2026-11-28，批次一 1.1）。同一个 Redis 键用值区分两种语义：
#   cancel —— 用户点「取消检查」：任务停手，并落库「用户取消了暗标检查」；
#   stop   —— 页面关闭等非用户原因：只让任务停手，落库的状态/文案/原因由接口
#             先写好，Celery 侧原样保留。
# 值为 "1" 是本次改动之前写入的旧值（其它任务模块至今仍用 "1"）：按用户取消
# 处理，保证发布瞬间在途的任务行为不变。
SIGNAL_CANCEL = "cancel"
SIGNAL_STOP = "stop"
_LEGACY_SIGNAL = "1"
# 进程内集合只存「已中止」这一事实（同进程快速路径）；具体是哪种信号以 Redis
# 值为准——API 与 worker 不共享内存，跨进程只能靠 Redis。
_stop_local: set[str] = set()
_TTL_SECONDS = 7200


def _redis():
    settings = get_settings()
    if not settings.redis_url:
        return None
    try:
        import redis

        return redis.from_url(settings.redis_url, decode_responses=True, socket_timeout=5.0)
    except Exception:
        return None


def _set_signal(task_id: str, signal: str) -> None:
    client = _redis()
    if client is None:
        # 没有 Redis 可用（或未配置）：只剩进程内集合，同进程才看得到。
        _stop_local.add(task_id)
        return
    try:
        client.set(f"{_CANCEL_PREFIX}{task_id}", signal, ex=_TTL_SECONDS)
    except Exception:
        # Redis 写失败：仍记进进程内集合。API 与 worker 不共享内存，跨进程这次
        # 中止会丢——任务不会立刻停下，要等它下一次发工具调用时被 broker 的
        # 「task is no longer active」拒掉；同进程的调用方则能立即停手。
        # 该路径下任务仍可能多调几次 LLM（已知限制，Redis 正常时不发生）。
        _stop_local.add(task_id)
        logger.warning("blind-check %s signal for task %s could not reach Redis", signal, task_id)
    finally:
        try:
            client.close()
        except Exception:
            pass


def set_blind_check_cancelled(task_id: str) -> None:
    """用户点「取消检查」：中止执行，并由 Celery 侧落库「用户取消了暗标检查」。"""
    _set_signal(task_id, SIGNAL_CANCEL)


def stop_blind_check(task_id: str) -> None:
    """非用户原因中止执行（如 Word 页面已关闭）：只停手，不动接口已写的任务状态。"""
    _set_signal(task_id, SIGNAL_STOP)


def _read_signal(task_id: str):
    """返回中止信号（SIGNAL_CANCEL / SIGNAL_STOP / 旧值 "1"），未中止返回 None。

    以 Redis 值为准——它才区分得出是哪种信号；进程内集合只是 Redis 不可用时的
    兜底，此时按 SIGNAL_STOP 处理：任务照常停下，落库保持接口已写的值（用户取消
    的状态与文案接口已经写过，不需要 Celery 再覆盖一遍）。
    """
    client = _redis()
    if client is not None:
        try:
            value = client.get(f"{_CANCEL_PREFIX}{task_id}")
            if value:
                # decode_responses=False 的客户端会返回 bytes；统一成 str。
                return value.decode() if isinstance(value, bytes) else str(value)
        finally:
            try:
                client.close()
            except Exception:
                pass
    return SIGNAL_STOP if task_id in _stop_local else None


def is_blind_check_cancelled(task_id: str) -> bool:
    """任务是否被要求中止（用户取消或页面关闭都算）。"""
    return _read_signal(task_id) is not None


def clear_blind_check_cancelled(task_id: str) -> None:
    _stop_local.discard(task_id)
    client = _redis()
    if client is not None:
        try:
            client.delete(f"{_CANCEL_PREFIX}{task_id}")
        finally:
            try:
                client.close()
            except Exception:
                pass


def _publish(task_id: str, event_type: str, data: dict[str, Any]) -> None:
    # Reuse the production Redis Streams/SSE implementation so the new page
    # behaves exactly like existing review pages.
    from backend.tasks.review_tasks import _publish_event

    _publish_event(task_id, event_type, data)


def _safe_progress_value(value: Any, depth: int = 0) -> Any:
    """Bound nested agent/tool event data before it enters Redis/SSE."""
    if depth >= 4:
        return str(value)[:2_000]
    if isinstance(value, str):
        return value[:5_000]
    if isinstance(value, dict):
        return {
            str(key)[:100]: _safe_progress_value(item, depth + 1)
            for key, item in list(value.items())[:50]
        }
    if isinstance(value, (list, tuple)):
        return [_safe_progress_value(item, depth + 1) for item in list(value)[:50]]
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return str(value)[:2_000]


def _safe_progress_event(event_type: str, data: dict[str, Any]) -> dict[str, Any]:
    """Remove document/model contents that the progress UI does not need.

    ``vsto_tool_request`` is the one exception: its validated arguments are the
    actual function-call envelope that the page must relay to Word.  Generic
    Mini-Agent events only expose status metadata, never prompt text, thinking,
    tool arguments, or document evidence.
    """
    data = data or {}
    if event_type == "vsto_tool_request":
        # This is the executable, already allow-listed/size-validated envelope.
        # Preserve its arguments exactly; truncating a long requirement here
        # would make Word inspect a different rule set from the one the agent
        # is evaluating.
        return {
            "call_id": str(data.get("call_id") or "")[:36],
            "tool_session_id": str(data.get("tool_session_id") or "")[:36],
            "tool": str(data.get("tool") or "")[:100],
            "arguments": data.get("arguments") if isinstance(data.get("arguments"), dict) else {},
            "requested_at": str(data.get("requested_at") or "")[:100],
            "expires_at": str(data.get("expires_at") or "")[:100],
        }
    if event_type == "vsto_tool_result":
        return {
            "call_id": str(data.get("call_id") or "")[:36],
            "success": bool(data.get("success")),
        }
    if event_type == "llm_output":
        tool_calls = data.get("tool_calls") if isinstance(data.get("tool_calls"), list) else []
        return {
            "step": data.get("step"),
            "has_content": bool(data.get("content")),
            "has_thinking": bool(data.get("thinking")),
            "tools": [
                str(item.get("name") or "")[:100]
                for item in tool_calls[:20]
                if isinstance(item, dict)
            ],
        }
    if event_type in {"tool_call_start", "tool_call_end"}:
        safe = {
            "step": data.get("step"),
            "tool": str(data.get("tool") or "")[:100],
        }
        if event_type == "tool_call_end":
            safe["success"] = bool(data.get("success"))
            if not safe["success"] and data.get("error"):
                safe["error"] = str(data.get("error"))[:500]
        return safe
    return _safe_progress_value(data)


def _new_session_factory():
    from backend.tasks.review_tasks import create_session_factory

    return create_session_factory()


async def _cancel_watcher(task_id: str, event: asyncio.Event) -> None:
    while not event.is_set():
        if is_blind_check_cancelled(task_id):
            event.set()
            return
        await asyncio.sleep(1.0)


def _settle_cancelled_task(task, *, user_cancelled: bool) -> bool:
    """中止后落库：返回是否需要提交。

    只有用户真的点了取消（或旧值 "1" 的在途任务）才写「用户取消了暗标检查」；
    页面关闭 / 文档状态变化由接口先写好 status、文案和 cancel_reason，这里原样
    保留——此前这里无条件覆盖，是「会话已关闭」被记成「用户取消」的直接原因。
    接口已写了更具体的原因（快照失效等）而用户随后又点了取消时，同样不覆盖。
    """
    if task.status in {"completed", "failed"}:
        return False
    if task.status == "cancelled" and (task.error_message or task.cancel_reason):
        return False
    if not user_cancelled:
        # 接口没来得及落库（如 Redis 信号早到）：按页面关闭处理，不记到用户头上。
        apply_cancel_reason(task, SESSION_CLOSED)
    else:
        task.status = "cancelled"
        task.cancel_reason = USER
        task.error_message = USER_CANCELLED_MESSAGE
    task.completed_at = task.completed_at or utc_now()
    return True


async def _finish_cancelled(task_id: str, session_factory, *, user_cancelled: bool) -> dict[str, Any]:
    """中止落库并通知页面；返回 Celery 任务的结果。"""
    payload: dict[str, Any] = {"status": "cancelled"}
    async with session_factory() as db:
        task = (await db.execute(select(BlindCheckTask).where(BlindCheckTask.id == task_id))).scalar_one_or_none()
        if task is not None:
            if _settle_cancelled_task(task, user_cancelled=user_cancelled):
                await db.commit()
            payload = cancelled_task_payload(task)
    _publish(task_id, "status", payload)
    return {"status": "cancelled"}


def _finding_kwargs(task_id: str, value: dict[str, Any]) -> dict[str, Any]:
    """Clamp agent output before writing it to the database."""
    evidences = value.get("evidences") if isinstance(value.get("evidences"), list) else None
    if evidences:
        evidences = [
            {
                "text": str(item.get("text") or "")[:2_000],
                "page_number": item.get("page_number"),
                "paragraph_index": item.get("paragraph_index"),
                "story": item.get("story"),
                "locateable": bool(item.get("locateable")),
            }
            for item in evidences[:50]
            if isinstance(item, dict)
        ]
    rule_references = value.get("rule_references") if isinstance(value.get("rule_references"), list) else None
    if rule_references:
        rule_references = [str(ref)[:120] for ref in rule_references[:20]]
    return {
        "task_id": task_id,
        "category": str(value.get("category") or "other")[:40],
        "severity": str(value.get("severity") or "info")[:20],
        "verdict": str(value.get("verdict") or "unknown")[:20],
        "title": str(value.get("title") or "未命名检查项")[:255],
        "description": str(value.get("description") or "未提供判断说明")[:10_000],
        "evidence_text": str(value.get("evidence_text") or "")[:5_000] or None,
        "page_number": value.get("page_number"),
        "paragraph_index": value.get("paragraph_index"),
        "location": value.get("location") if isinstance(value.get("location"), dict) else {},
        "rule_reference": str(value.get("rule_reference") or "")[:5_000] or None,
        "evidences": evidences,
        "rule_references": rule_references,
        "confidence": value.get("confidence"),
    }


async def _run_blind_check(task_id: str) -> dict[str, Any]:
    session_factory, engine = _new_session_factory()
    cancel_event = asyncio.Event()
    watcher = asyncio.create_task(_cancel_watcher(task_id, cancel_event))
    try:
        async with session_factory() as db:
            from backend.services.task_lifecycle import claim_task_for_execution

            task = await claim_task_for_execution(
                db, task_kind="blind_check", task_id=task_id
            )
            if task is None:
                return {"status": "ignored", "message": "任务不存在、已结束或已由其他 worker 认领"}
            session = (
                await db.execute(
                    select(VstoToolSession).where(VstoToolSession.id == task.tool_session_id)
                )
            ).scalar_one_or_none()
            if session is None:
                task.status = "failed"
                task.error_message = "VSTO 工具会话不存在"
                task.completed_at = utc_now()
                await db.commit()
                return {"status": "error", "message": task.error_message}
            if session.status != "active" or session.expires_at <= utc_now():
                task.status = "failed"
                task.error_message = "VSTO 工具会话已失效，请重新打开 Word 页面"
                task.completed_at = utc_now()
                await db.commit()
                _publish(task_id, "status", {"status": "failed", "message": task.error_message})
                return {"status": "error", "message": task.error_message}
            if task.snapshot_id and session.snapshot_id and task.snapshot_id != session.snapshot_id:
                task.status = "failed"
                task.error_message = "Word 文档快照与工具会话不一致，请重新检查"
                task.completed_at = utc_now()
                await db.commit()
                _publish(task_id, "status", {"status": "failed", "message": task.error_message})
                return {"status": "error", "message": task.error_message}
            user = (
                await db.execute(select(User).where(User.id == task.user_id))
            ).scalar_one_or_none()
            usage_identity = {
                "external_user_id": user.external_user_id if user else None,
                "local_user_id": task.user_id,
                "user_name": (user.username if user else task.user_id) or task.user_id,
                "enterprise_name": user.enterprise_name if user else None,
                "interior_user": bool(user.interior_user) if user else False,
            }

        _publish(task_id, "status", {"status": "running", "phase": "agent_started"})

        def event_callback(event_type: str, data: dict[str, Any]) -> None:
            # Do not put full document contents into the event stream.  The
            # worker receives the complete result through the broker/DB; SSE is
            # only a progress channel and keeps short evidence previews.
            safe = _safe_progress_event(event_type, data or {})
            _publish(task_id, event_type, safe)

        total_budget = min(get_settings().agent_total_timeout, BLIND_CHECK_MAX_RUNTIME_SECONDS)
        async with session_factory() as db:
            task = (
                await db.execute(select(BlindCheckTask).where(BlindCheckTask.id == task_id))
            ).scalar_one()
            agent = BlindCheckAgent(
                task_id=task.id,
                tool_session_id=task.tool_session_id,
                requirement_text=task.requirement_text,
                session_factory=session_factory,
                event_callback=event_callback,
                cancel_event=cancel_event,
                snapshot_id=task.snapshot_id,
                scope=task.scope,
                total_budget_seconds=total_budget,
            )

        from backend.services.usage_context import (
            UsageContext,
            reset_usage_context,
            set_usage_context,
        )

        usage_token = set_usage_context(
            UsageContext(
                **usage_identity,
                project_id=None,
                task_id=task_id,
                todo_id=None,
            )
        )
        try:
            try:
                # agent 自己按 total_budget 分阶段收尾（ADR-0003）；这里的外层上限只是
                # 兜底安全网，多给一段宽限让“不再调工具”的最终汇总有机会写完。
                result = await asyncio.wait_for(
                    agent.run_blind_check(),
                    timeout=total_budget + BLIND_CHECK_GRACE_SECONDS,
                )
            except asyncio.TimeoutError as exc:
                raise RuntimeError("暗标检查超过系统允许的最长执行时间") from exc
        finally:
            reset_usage_context(usage_token)

        signal = _read_signal(task_id)
        if cancel_event.is_set() or signal is not None:
            # 值区分语义：cancel / 旧值 "1" = 用户点取消；stop = 页面关闭等，落库不动。
            user_cancelled = signal in {SIGNAL_CANCEL, _LEGACY_SIGNAL}
            return await _finish_cancelled(task_id, session_factory, user_cancelled=user_cancelled)

        findings = result.get("findings") if isinstance(result, dict) else []
        findings = findings if isinstance(findings, list) else []
        summary = result.get("summary") if isinstance(result, dict) else None
        if not isinstance(summary, dict):
            summary = {"overall": "unknown", "critical": 0, "major": 0, "minor": 0, "unknown": 1}

        async with session_factory() as db:
            task = (await db.execute(select(BlindCheckTask).where(BlindCheckTask.id == task_id))).scalar_one_or_none()
            if task is None:
                return {"status": "error", "message": "暗标检查任务不存在"}
            if task.status == "cancelled":
                return {"status": "cancelled"}
            task.summary = summary
            task.status = "completed"
            task.completed_at = utc_now()
            if task.started_at and task.completed_at:
                # Duration is not a model field; keep it in summary for the
                # first phase without changing existing task tables.
                summary["duration_seconds"] = utc_seconds_between(task.started_at, task.completed_at)
            for item in findings[:200]:
                if isinstance(item, dict):
                    db.add(BlindCheckFinding(**_finding_kwargs(task_id, item)))
            await db.commit()

        _publish(task_id, "result", {"status": "completed", "summary": summary, "finding_count": len(findings)})
        _publish(task_id, "status", {"status": "completed"})
        return {"status": "completed", "summary": summary, "finding_count": len(findings)}
    except BlindCheckDocumentStateChanged as exc:
        # 插件判定文档快照已失效 / 活动文档已切换：不是用户取消，也不是检查失败，
        # 落 cancelled + 明确的 cancel_reason（结算据此减免）。前端收到同一个失败结果后
        # 会自动关闭旧会话（close_session 随后到达），两侧都走 apply_cancel_reason，
        # 保证无论谁先写，最终都是更具体的原因而不是 session_closed。
        logger.warning(
            "Blind check task %s aborted: document state changed (tool=%s reason=%s)",
            task_id,
            exc.tool_name,
            exc.cancel_reason,
        )
        payload: dict[str, Any] = {"status": "cancelled"}
        async with session_factory() as db:
            task = (await db.execute(select(BlindCheckTask).where(BlindCheckTask.id == task_id))).scalar_one_or_none()
            if task is not None:
                apply_cancel_reason(task, exc.cancel_reason)
                task.completed_at = task.completed_at or utc_now()
                await db.commit()
                payload = cancelled_task_payload(task)
        _publish(task_id, "status", payload)
        return {"status": "cancelled", "cancel_reason": exc.cancel_reason}
    except Exception as exc:
        logger.exception("Blind check task %s failed", task_id)
        message = str(exc)[:2_000]
        already_cancelled: dict[str, Any] | None = None
        async with session_factory() as db:
            task = (await db.execute(select(BlindCheckTask).where(BlindCheckTask.id == task_id))).scalar_one_or_none()
            if task is not None and task.status == "cancelled":
                # 接口已先行取消（用户点取消 / 页面已关闭）：库里保持 cancelled，
                # 页面事件也必须是 cancelled——此前这里照发 failed，与库不一致。
                already_cancelled = cancelled_task_payload(task)
            elif task is not None:
                task.status = "failed"
                task.error_message = message
                task.completed_at = utc_now()
                await db.commit()
        if already_cancelled is not None:
            _publish(task_id, "status", already_cancelled)
            return {"status": "cancelled"}
        _publish(task_id, "error", {"message": message})
        _publish(task_id, "status", {"status": "failed"})
        return {"status": "error", "message": message}
    finally:
        watcher.cancel()
        try:
            await watcher
        except asyncio.CancelledError:
            pass
        from backend.services.task_lifecycle import finalize_task_usage

        try:
            await finalize_task_usage("blind_check", task_id)
        except Exception:
            logger.exception("Could not finalize blind-check usage: task=%s", task_id)
        try:
            clear_blind_check_cancelled(task_id)
        except Exception:
            logger.exception("Could not clear blind-check cancellation flag: task=%s", task_id)
        await engine.dispose()


@celery_app.task(bind=True, name="backend.tasks.blind_check_tasks.run_blind_check")
def run_blind_check(self, task_id: str) -> dict[str, Any]:
    """Celery entry point."""
    return asyncio.run(_run_blind_check(task_id))
