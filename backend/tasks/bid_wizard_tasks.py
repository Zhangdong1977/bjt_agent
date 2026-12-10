"""Celery tasks for AI编标（bid-wizard）：素材索引 + 逐章撰写.

骨架照 bid_draft_tasks.py：claim → run → finally finalize_task_usage；
取消经 Redis 标记；SSE 复用 review_tasks._publish_event。
"""

from __future__ import annotations

import asyncio
import logging
from datetime import timedelta
from pathlib import Path
from typing import Any

from sqlalchemy import select

from backend.agent.bid_wizard_agent import (
    BidWizardCancelled,
    BidWizardReviewAgent,
    BidWizardWriteAgent,
    WizardLLM,
    analyze_tender,
    extract_toc_tree,
    is_history_template_category,
    material_truncated_error,
    split_material_chunks_with_stats,
    write_material_index,
)
from backend.celery_app import celery_app
from backend.config import get_settings
from backend.models import (
    BidWizardIndexTask,
    BidWizardMaterial,
    BidWritingTask,
    Document,
    User,
)
from backend.utils.time_utils import utc_now

logger = logging.getLogger(__name__)

# 撰写/审读任务的应用层运行时限（asyncio.wait_for），随任务的章数伸缩：60 章以内仍是 110 分钟，
# 之后每多一章加 3 分钟，最多按 500 章取（约 23.8 小时）。固定 110 分钟时，章节多或单章篇幅大的
# 任务写到一半就会以「超过系统允许的最长执行时间」收场（2026-12-09 章节上限扩到 500 时改为伸缩）。
# 每章 3 分钟的依据：单章预算到上限（1.6 万字）时初稿加一次续写实测约 4 分钟，但一份大纲里只有
# 正文小节会这样、父章节只写导语；字数要求放到 500 万后，500 章的任务要写十几个小时以上。
# Celery 的 soft/hard 时限（celery_app.task_annotations）与计费对账看门狗都取这里的上限值，改时一并改。
# Keep below celery_app.task_annotations soft_time_limits.
BID_WIZARD_WRITE_BASE_RUNTIME_SECONDS = 110 * 60
BID_WIZARD_WRITE_BASE_SECTIONS = 60
BID_WIZARD_WRITE_SECONDS_PER_SECTION = 180
BID_WIZARD_WRITE_MAX_SECTIONS = 500
BID_WIZARD_WRITE_MAX_RUNTIME_SECONDS = BID_WIZARD_WRITE_BASE_RUNTIME_SECONDS + (
    BID_WIZARD_WRITE_SECONDS_PER_SECTION * (BID_WIZARD_WRITE_MAX_SECTIONS - BID_WIZARD_WRITE_BASE_SECTIONS)
)
BID_WIZARD_INDEX_MAX_RUNTIME_SECONDS = 20 * 60
_INDEX_RETRY_COUNTDOWN = 30
_INDEX_RETRY_MAX = 20  # 30s × 20 ≈ 10 分钟等待解析完成

# 索引 meta（分块摘要/关键词）LLM 调用的短内容阈值：几十字的证书扫描件解析产物
# 走 LLM 只会得到模板化摘要（实测 50 字证书产出 ~1.5k completion tokens），
# 总字数低于阈值时跳过该调用，索引文件按空 meta 回退原文渲染。
_INDEX_META_MIN_CHARS = 400


def index_meta_llm_needed(markdown: str) -> bool:
    return len(markdown.strip()) >= _INDEX_META_MIN_CHARS


def bid_wizard_write_runtime_seconds(section_count: Any) -> int:
    """撰写/审读任务的运行时限（秒）：60 章以内为基准时限，之后每章加一段，最多按 500 章取。
    section_count 为空或不是正数时按章数上限取（查询里选了哪些章就写哪些章，正常任务不会为空；
    存量行为空的行宁可多等，也不能把还在跑的任务提前判成失败）。
    """
    try:
        count = int(section_count or 0)
    except (TypeError, ValueError):
        count = 0
    extra = BID_WIZARD_WRITE_MAX_SECTIONS if count <= 0 else min(count, BID_WIZARD_WRITE_MAX_SECTIONS)
    return BID_WIZARD_WRITE_BASE_RUNTIME_SECONDS + BID_WIZARD_WRITE_SECONDS_PER_SECTION * max(
        0, extra - BID_WIZARD_WRITE_BASE_SECTIONS
    )


def bid_wizard_write_overdue(
    since: Any, section_count: Any, *, now: Any, grace_seconds: float
) -> bool:
    """撰写/审读任务从 since 起是否已超过它自己的运行时限加宽限（计费对账看门狗用）。

    看门狗据此判断一行是不是卡死：时限随章数伸缩，几百章的任务跑十几个小时也算正常。
    """
    if since is None:
        return False
    limit = bid_wizard_write_runtime_seconds(section_count) + max(0.0, float(grace_seconds or 0))
    return since <= now - timedelta(seconds=limit)

# meta 调用每批的分块数。等于块数上限提到 3000 之前的单次调用量，单批 prompt 体积不超过改动前
# （每块带前 600 字：200 块 ≈ 1.7 万 token）。
INDEX_META_BATCH_CHUNKS = 200


async def collect_index_metas(
    chunks: list[dict[str, Any]],
    llm: Any,
    *,
    batch_size: int = INDEX_META_BATCH_CHUNKS,
    batch_timeout: int = 240,
    logger_: Any = None,
    tag: str = "",
) -> tuple[dict[int, dict[str, Any]], str | None]:
    """按批生成分块摘要/关键词（2026-11-28：块数上限 200→3000 后一次调用会把 prompt 撑到约 11 万 token、
    240s 超时几乎必挂）。

    返回 (metas, error)。一批失败不影响其它批，也不丢整份索引：失败的批没有摘要
    （index.md 回退渲染原文），错误拼成一句话写进 index_error。CancelledError 原样抛出。
    """
    from backend.agent.bid_wizard_agent import INDEX_META_SYSTEM_PROMPT, INDEX_META_USER_TEMPLATE

    metas: dict[int, dict[str, Any]] = {}
    errors: list[str] = []
    for start in range(0, len(chunks), batch_size):
        batch = chunks[start:start + batch_size]
        chunk_list = "\n\n".join(
            f"#<no> {chunk['no']} {chunk.get('heading') or ''}\n{chunk['text'][:600]}"
            for chunk in batch
        )
        try:
            raw = await asyncio.wait_for(
                llm.generate_json(
                    INDEX_META_SYSTEM_PROMPT,
                    INDEX_META_USER_TEMPLATE.replace("__CHUNK_LIST__", chunk_list),
                ),
                timeout=batch_timeout,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 — 一批摘要失败只记一笔，继续下一批
            errors.append(f"第 {start + 1}～{start + len(batch)} 块的摘要生成失败：{str(exc)[:200]}")
            if logger_ is not None:
                logger_.warning(
                    "bid-wizard material index meta batch failed%s: batch=%d-%d error=%s",
                    f" ({tag})" if tag else "", start + 1, start + len(batch), exc,
                )
            continue
        for item in (raw if isinstance(raw, list) else []):
            if isinstance(item, dict):
                metas[int(item.get("no") or 0)] = item
    return metas, ("；".join(errors) if errors else None)

_CANCEL_PREFIX = "bid-wizard:cancel:"
_cancel_local: set[str] = set()


def _redis():
    settings = get_settings()
    if not settings.redis_url:
        return None
    try:
        import redis

        return redis.from_url(settings.redis_url, decode_responses=True, socket_timeout=5.0)
    except Exception:
        return None


def set_wizard_write_cancelled(task_id: str) -> None:
    _cancel_local.add(task_id)
    client = _redis()
    if client is not None:
        try:
            client.set(f"{_CANCEL_PREFIX}{task_id}", "1", ex=7200)
        finally:
            try:
                client.close()
            except Exception:
                pass


def is_wizard_write_cancelled(task_id: str) -> bool:
    if task_id in _cancel_local:
        return True
    client = _redis()
    if client is not None:
        try:
            return client.exists(f"{_CANCEL_PREFIX}{task_id}") == 1
        finally:
            try:
                client.close()
            except Exception:
                pass
    return False


def clear_wizard_write_cancelled(task_id: str) -> None:
    _cancel_local.discard(task_id)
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
    from backend.tasks.review_tasks import _publish_event

    _publish_event(task_id, event_type, data)


def _new_session_factory():
    from backend.tasks.review_tasks import create_session_factory

    return create_session_factory()


def _resolve(path_str: str) -> Path:
    path = Path(path_str)
    if not path.is_absolute():
        path = Path(get_settings().workspace_path) / path
    return path


# ------------------------------------------------------------------ index


async def _run_index(index_task_id: str) -> dict[str, Any]:
    session_factory, engine = _new_session_factory()
    try:
        from backend.services.task_lifecycle import claim_task_for_execution

        # 上传后立即建索引任务，但 parse_document 还在 parser 队列跑——
        # 未解析完先自重试等待（决策 17a：上传即自动索引）。
        # 等待检查必须放在认领**之前**：若先认领（pending→running）再抛 _AwaitParse，
        # autoretry 重入时 claim 只接受 pending，会把重试拒成 ignored、任务行永久卡住。
        async with session_factory() as db:
            task_row = (
                await db.execute(
                    select(BidWizardIndexTask).where(BidWizardIndexTask.id == index_task_id)
                )
            ).scalar_one_or_none()
            if task_row is None:
                return {"status": "ignored", "message": "任务不存在或已删除"}
            material = (
                await db.execute(
                    select(BidWizardMaterial).where(BidWizardMaterial.id == task_row.material_id)
                )
            ).scalar_one_or_none()
            if material is None:
                raise RuntimeError("素材已删除")
            document = (
                await db.execute(select(Document).where(Document.id == material.document_id))
            ).scalar_one_or_none()
            user = (
                await db.execute(select(User).where(User.id == task_row.user_id))
            ).scalar_one_or_none()
        if document is None:
            raise RuntimeError("素材文档不存在")
        if document.status in ("pending", "parsing"):
            raise _AwaitParse()
        if document.status != "parsed" or not document.parsed_markdown_path:
            raise RuntimeError(f"素材解析未成功（状态 {document.status}），请删除后重新上传")

        async with session_factory() as db:
            task = await claim_task_for_execution(
                db, task_kind="bid_wizard_index", task_id=index_task_id
            )
            if task is None:
                return {"status": "ignored", "message": "任务不存在、已结束或已由其他 worker 认领"}
        markdown = _resolve(document.parsed_markdown_path).read_text(
            encoding="utf-8", errors="replace"
        )
        if not markdown.strip():
            raise RuntimeError("素材解析结果为空")

        from backend.services.usage_context import (
            UsageContext,
            reset_usage_context,
            set_usage_context,
        )

        usage_identity = {
            "external_user_id": user.external_user_id if user else None,
            "local_user_id": task.user_id,
            "user_name": (user.username if user else task.user_id) or task.user_id,
            "enterprise_name": user.enterprise_name if user else None,
            "interior_user": bool(user.interior_user) if user else False,
        }
        usage_token = set_usage_context(
            # document.project_id = 素材归属项目（用量汇总按项目统计依赖此字段）
            UsageContext(**usage_identity, project_id=document.project_id, task_id=index_task_id, todo_id=None)
        )

        async def _mark_material(**fields: Any) -> None:
            async with session_factory() as db:
                row = (
                    await db.execute(
                        select(BidWizardMaterial).where(BidWizardMaterial.id == material.id)
                    )
                ).scalar_one()
                for key, value in fields.items():
                    setattr(row, key, value)
                await db.commit()

        try:
            await _mark_material(index_status="indexing")
            # 块数上限 2026-11-28 从 200 提到 3000（字数预算 30 万）。meta 调用必须随之分批：
            # 全部块塞进一次调用时 prompt 随块数线性涨（150k 字短段落文档约 11 万 token），
            # 240s 超时几乎必挂——大文档会从「静默截断」变成「索引失败」。每批 200 块，
            # 与提上限之前的单次调用等量，单批 prompt 体积不超过改动前。
            split = split_material_chunks_with_stats(markdown)
            chunks = split.chunks
            if not chunks:
                raise RuntimeError("素材分段结果为空")
            if split.truncated:
                logger.warning(
                    "bid-wizard material index truncated: wizard=%s material=%s covered=%d/%d reason=%s",
                    task.wizard_id, material.id, split.covered_chars, split.total_chars, split.limit_reason,
                )
            metas: dict[int, dict[str, Any]] = {}
            meta_error: str | None = None
            if index_meta_llm_needed(markdown):
                metas, meta_error = await collect_index_metas(
                    chunks, WizardLLM(), tag=f"wizard={task.wizard_id} material={material.id}"
                )
            write_material_index(
                get_settings().workspace_path,
                task.wizard_id,
                material.document_id,
                chunks,
                metas,
                # 历史模板素材（23 号 O7）：解析产物标题树进 index.md 顶部，供大纲生成目录参照
                toc_text=extract_toc_tree(markdown)
                if is_history_template_category(material.category)
                else "",
                coverage=(split.total_chars, split.covered_chars),
            )
            # 截断说明优先：它告诉用户「素材没索引全」；meta 摘要失败只影响检索质量，追加其后
            index_error = None
            if split.truncated:
                index_error = material_truncated_error(split.covered_chars, split.total_chars, split.limit_reason)
            if meta_error:
                index_error = f"{index_error + '；' if index_error else ''}{meta_error}"
            await _mark_material(
                index_status="indexed",
                indexed_at=utc_now(),
                index_error=index_error,
                chunk_count=len(chunks),
            )
            async with session_factory() as db:
                task_row = (
                    await db.execute(
                        select(BidWizardIndexTask).where(BidWizardIndexTask.id == index_task_id)
                    )
                ).scalar_one()
                task_row.status = "completed"
                task_row.completed_at = utc_now()
                await db.commit()
            return {"status": "completed", "chunk_count": len(chunks)}
        finally:
            reset_usage_context(usage_token)
    except _AwaitParse:
        # 交给 celery 自重试（见 run_bid_wizard_index 的 except 分支）
        raise
    except Exception as exc:
        logger.exception("bid-wizard index task %s failed", index_task_id)
        try:
            async with session_factory() as db:
                task_row = (
                    await db.execute(
                        select(BidWizardIndexTask).where(BidWizardIndexTask.id == index_task_id)
                    )
                ).scalar_one_or_none()
                if task_row and task_row.status != "cancelled":
                    task_row.status = "failed"
                    task_row.error_message = str(exc)[:2_000]
                    task_row.completed_at = utc_now()
                    await db.commit()
                material_row = (
                    await db.execute(
                        select(BidWizardMaterial).where(
                            BidWizardMaterial.id == task_row.material_id
                        )
                    )
                ).scalar_one_or_none()
                if material_row is not None:
                    material_row.index_status = "failed"
                    material_row.index_error = str(exc)[:2_000]
                    await db.commit()
        except Exception:
            logger.exception("bid-wizard index failure mark failed: %s", index_task_id)
        return {"status": "error", "message": str(exc)}
    finally:
        from backend.services.task_lifecycle import finalize_task_usage

        try:
            await finalize_task_usage("bid_wizard_index", index_task_id)
        except Exception:
            logger.exception("Could not finalize bid-wizard index usage: task=%s", index_task_id)
        await engine.dispose()


class _AwaitParse(RuntimeError):
    """Document still parsing; the celery wrapper retries after a countdown."""


async def _mark_index_wait_timeout(index_task_id: str) -> dict[str, Any]:
    """解析等待重试耗尽：把任务行标 failed，避免行永久停在 pending."""
    message = "等待文档解析超时，请重试建立索引"
    session_factory, engine = _new_session_factory()
    try:
        async with session_factory() as db:
            task_row = (
                await db.execute(
                    select(BidWizardIndexTask).where(BidWizardIndexTask.id == index_task_id)
                )
            ).scalar_one_or_none()
            if (
                task_row is not None
                and task_row.status not in ("completed", "failed", "cancelled")
            ):
                task_row.status = "failed"
                task_row.error_message = message
                task_row.completed_at = utc_now()
                material_row = (
                    await db.execute(
                        select(BidWizardMaterial).where(
                            BidWizardMaterial.id == task_row.material_id
                        )
                    )
                ).scalar_one_or_none()
                if material_row is not None:
                    material_row.index_status = "failed"
                    material_row.index_error = message
                await db.commit()
        return {"status": "error", "message": message}
    finally:
        from backend.services.task_lifecycle import finalize_task_usage

        try:
            await finalize_task_usage("bid_wizard_index", index_task_id)
        except Exception:
            logger.exception("Could not finalize bid-wizard index usage: task=%s", index_task_id)
        await engine.dispose()


@celery_app.task(
    bind=True,
    name="backend.tasks.bid_wizard_tasks.run_bid_wizard_index",
    autoretry_for=(_AwaitParse,),
    retry_kwargs={"countdown": _INDEX_RETRY_COUNTDOWN, "max_retries": _INDEX_RETRY_MAX},
)
def run_bid_wizard_index(self, index_task_id: str) -> dict[str, Any]:
    """Celery entry point: LLM 分段索引一份素材."""
    try:
        return asyncio.run(_run_index(index_task_id))
    except _AwaitParse:
        if self.request.retries < _INDEX_RETRY_MAX:
            raise  # 交给 autoretry 按 countdown 重试
        return asyncio.run(_mark_index_wait_timeout(index_task_id))


# ------------------------------------------------------------------ write


async def _cancel_watcher(task_id: str, event: asyncio.Event) -> None:
    while not event.is_set():
        if is_wizard_write_cancelled(task_id):
            event.set()
            return
        await asyncio.sleep(1.0)


async def _fail_write(session_factory, task_id: str, message: str, publish: bool = False) -> dict[str, Any]:
    async with session_factory() as db:
        task = (
            await db.execute(select(BidWritingTask).where(BidWritingTask.id == task_id))
        ).scalar_one_or_none()
        if task and task.status != "cancelled":
            task.status = "failed"
            task.error_message = message[:2_000]
            task.completed_at = utc_now()
            await db.commit()
    if publish:
        _publish(task_id, "error", {"message": message[:2_000]})
        _publish(task_id, "status", {"status": "failed"})
    return {"status": "error", "message": message}


async def _mark_cancelled(session_factory, task_id: str) -> dict[str, Any]:
    async with session_factory() as db:
        task = (
            await db.execute(select(BidWritingTask).where(BidWritingTask.id == task_id))
        ).scalar_one_or_none()
        if task and task.status not in {"completed"}:
            task.status = "cancelled"
            task.error_message = "用户取消了撰写任务"
            task.completed_at = utc_now()
            await db.commit()
    _publish(task_id, "status", {"status": "cancelled"})
    return {"status": "cancelled"}


async def _run_write(task_id: str) -> dict[str, Any]:
    session_factory, engine = _new_session_factory()
    cancel_event = asyncio.Event()
    watcher = asyncio.create_task(_cancel_watcher(task_id, cancel_event))
    try:
        async with session_factory() as db:
            from backend.services.task_lifecycle import claim_task_for_execution

            task = await claim_task_for_execution(
                db, task_kind="bid_wizard_write", task_id=task_id
            )
            if task is None:
                return {"status": "ignored", "message": "任务不存在、已结束或已由其他 worker 认领"}
            wizard_id = task.wizard_id
            user_id = task.user_id
            # O5 审读轮（含 2026-11-19 继续修订 review_continue）：同一 write 队列/计费 kind，
            # 任务行 summary.action 区分编排
            is_review = isinstance(task.summary, dict) and task.summary.get("action") in (
                "review",
                "review_continue",
            )
            user = (
                await db.execute(select(User).where(User.id == task.user_id))
            ).scalar_one_or_none()

        _publish(task_id, "status", {"status": "running"})

        def event_callback(event_type: str, data: dict[str, Any]) -> None:
            bounded = {
                str(key)[:100]: (value[:2_000] if isinstance(value, str) else value)
                for key, value in (data or {}).items()
            }
            _publish(task_id, event_type, bounded)

        agent_cls = BidWizardReviewAgent if is_review else BidWizardWriteAgent
        agent = agent_cls(
            task_id=task_id,
            workspace_dir=Path(get_settings().workspace_path) / "bid-wizard" / wizard_id / "writing" / task_id,
            session_factory=session_factory,
            event_callback=event_callback,
            cancel_event=cancel_event,
        )

        from backend.services.usage_context import (
            UsageContext,
            reset_usage_context,
            set_usage_context,
        )

        usage_identity = {
            "external_user_id": user.external_user_id if user else None,
            "local_user_id": user_id,
            "user_name": (user.username if user else user_id) or user_id,
            "enterprise_name": user.enterprise_name if user else None,
            "interior_user": bool(user.interior_user) if user else False,
        }
        usage_token = set_usage_context(
            # BidWritingTask.project_id = 向导归属项目（用量汇总按项目统计依赖此字段）
            UsageContext(**usage_identity, project_id=task.project_id, task_id=task_id, todo_id=None)
        )
        try:
            try:
                summary = await asyncio.wait_for(
                    agent.run(),
                    timeout=bid_wizard_write_runtime_seconds(len(task.selected_nodes or [])),
                )
            except asyncio.TimeoutError as exc:
                raise RuntimeError("标书撰写超过系统允许的最长执行时间") from exc
        finally:
            reset_usage_context(usage_token)

        if cancel_event.is_set() or is_wizard_write_cancelled(task_id):
            return await _mark_cancelled(session_factory, task_id)

        async with session_factory() as db:
            task = (
                await db.execute(select(BidWritingTask).where(BidWritingTask.id == task_id))
            ).scalar_one_or_none()
            if task is None:
                return {"status": "error", "message": "撰写任务不存在"}
            if task.status == "cancelled":
                return {"status": "cancelled"}
            task.status = "completed"
            task.summary = summary
            task.completed_at = utc_now()
            await db.commit()

        _publish(task_id, "result", {"status": "completed", "summary": summary or {}})
        _publish(task_id, "status", {"status": "completed"})
        return {"status": "completed", "summary": summary}
    except BidWizardCancelled:
        return await _mark_cancelled(session_factory, task_id)
    except Exception as exc:
        logger.exception("bid-wizard write task %s failed", task_id)
        return await _fail_write(session_factory, task_id, str(exc), publish=True)
    finally:
        watcher.cancel()
        try:
            await watcher
        except asyncio.CancelledError:
            pass
        from backend.services.task_lifecycle import finalize_task_usage

        try:
            await finalize_task_usage("bid_wizard_write", task_id)
        except Exception:
            logger.exception("Could not finalize bid-wizard write usage: task=%s", task_id)
        try:
            clear_wizard_write_cancelled(task_id)
        except Exception:
            logger.exception("Could not clear bid-wizard cancellation flag: task=%s", task_id)
        await engine.dispose()


@celery_app.task(bind=True, name="backend.tasks.bid_wizard_tasks.run_bid_wizard_write")
def run_bid_wizard_write(self, task_id: str) -> dict[str, Any]:
    """Celery entry point: 逐章撰写."""
    return asyncio.run(_run_write(task_id))


# ------------------------------------------------------------------ cleanup


@celery_app.task(name="backend.tasks.bid_wizard_tasks.cleanup_wizard_workspace")
def cleanup_wizard_workspace(wizard_id: str, user_id: str, project_id: str) -> dict[str, Any]:
    """删除项目后的异步物理清理（决策 29，不进计费）：索引/撰写产物目录 + 项目上传目录。

    NFS 上删目录可能耗时，故不放在 API 请求内；纯文件系统操作，无需 DB 会话。
    """
    import shutil

    root = Path(get_settings().workspace_path).resolve()
    targets = [
        root / "bid-wizard" / wizard_id,
        root / str(user_id) / project_id,
    ]
    removed: list[str] = []
    for target in targets:
        try:
            resolved = target.resolve()
            if root not in resolved.parents:
                logger.warning("bid-wizard cleanup skipped outside workspace: %s", resolved)
                continue
            if resolved.exists():
                shutil.rmtree(resolved, ignore_errors=True)
                removed.append(str(resolved))
        except Exception:
            logger.exception("bid-wizard cleanup failed: %s", target)
    logger.info("bid-wizard cleanup done wizard=%s removed=%s", wizard_id, removed)
    return {"wizard_id": wizard_id, "removed": removed}
