"""汇总层的 LLM 调用封装：超时、并行上限、阶段预算、用量计量、JSON 解析.

每次调用 = 一次"取 JSON 对象"：超时 / 阶段预算耗尽 / 输出不是 JSON 都返回
None，不向上抛异常——汇总层的任何失败都由调用方按兜底链降级，绝不阻塞报告生成。

限流：与子 agent 一样过集群级 LLM 限流器（acquire_llm_rate_limit，Redis 计数、
故障时放行），再受本模块的并行上限（review_consolidation_concurrency）约束。
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, Optional

from backend.utils.llm_json import parse_json_object
from backend.utils.mini_agent_utils import setup_mini_agent_path

setup_mini_agent_path()

from mini_agent.schema import Message

logger = logging.getLogger(__name__)

# 等集群限流器放行的最长时间（秒）；等不到视为本次调用失败，由调用方降级
_RATE_LIMIT_WAIT_SECONDS = 10.0


class CallBudget:
    """阶段预算：从创建起计时，每次调用只能用剩余时间；耗尽后不再发起调用."""

    def __init__(self, seconds: float):
        self._deadline = time.monotonic() + max(0.0, float(seconds))

    def remaining(self) -> float:
        return self._deadline - time.monotonic()

    def exhausted(self) -> bool:
        return self.remaining() <= 0.0

    def expire(self) -> None:
        """把预算标为耗尽（一次以预算为上限的调用超时后，预算必然已经花完）."""
        self._deadline = time.monotonic()


class ConsolidationLlm:
    """汇总层共用的 LLM 调用器（一个任务一个实例）."""

    def __init__(
        self,
        client: Any,
        *,
        meter_usage: bool = False,
        call_timeout: float = 60.0,
        concurrency: int = 6,
        use_rate_limiter: bool = True,
    ):
        self._client = client
        self._meter_usage = meter_usage
        self._call_timeout = float(call_timeout)
        self._semaphore = asyncio.Semaphore(max(1, int(concurrency)))
        self._use_rate_limiter = use_rate_limiter
        self.stats = {"calls": 0, "ok": 0, "failed": 0, "timeout": 0, "skipped": 0}

    @property
    def call_timeout(self) -> float:
        return self._call_timeout

    async def call_json(
        self,
        system: str,
        user: str,
        *,
        budget: Optional[CallBudget] = None,
    ) -> Optional[dict]:
        """调用一次并解析 JSON 对象；任何失败返回 None（已计入 stats）."""
        timeout = self._call_timeout
        budget_limited = False
        if budget is not None:
            remaining = budget.remaining()
            if remaining <= 0:
                self.stats["skipped"] += 1
                return None
            budget_limited = remaining < timeout      # 这次调用以阶段预算为上限
            timeout = min(timeout, remaining)

        messages = [
            Message(role="system", content=system),
            Message(role="user", content=user),
        ]

        async def _run() -> Any:
            async with self._semaphore:
                if budget is not None and budget.exhausted():
                    raise _BudgetExhausted()
                if self._use_rate_limiter:
                    from backend.services.llm_rate_limiter import (
                        acquire_llm_rate_limit,
                        estimate_tokens_from_messages,
                    )

                    # 汇总层的调用同样占用集群 TPM 预算（doc 33 §4.2.1）；不传估算则按默认值扣减
                    async with acquire_llm_rate_limit(
                        timeout=min(_RATE_LIMIT_WAIT_SECONDS, timeout),
                        estimated_tokens=estimate_tokens_from_messages(messages),
                    ):
                        return await self._client.generate(messages=messages)
                return await self._client.generate(messages=messages)

        self.stats["calls"] += 1
        started = time.monotonic()
        try:
            response = await asyncio.wait_for(_run(), timeout=timeout)
        except (_BudgetExhausted, asyncio.TimeoutError) as e:
            self.stats["skipped" if isinstance(e, _BudgetExhausted) else "timeout"] += 1
            if budget_limited and budget is not None and not isinstance(e, _BudgetExhausted):
                # 以预算为上限的调用超时 = 预算已花完；显式标记，避免时钟粒度造成"还差几毫秒"
                budget.expire()
            self._record(started, status="timeout", error=str(e) or "timeout")
            return None
        except Exception as e:  # noqa: BLE001 — 任何异常都降级，不阻塞报告
            self.stats["failed"] += 1
            logger.warning("[Consolidation] LLM call failed: %s", e)
            self._record(started, status="error", error=str(e)[:500])
            return None

        self._record(started, response=response, status="success")
        content = getattr(response, "content", None) or ""
        parsed = parse_json_object(content)
        if parsed is None:
            self.stats["failed"] += 1
        else:
            self.stats["ok"] += 1
        return parsed

    def _record(self, started: float, *, status: str, response: Any = None, error: str = "") -> None:
        """按现有方式计量到当前任务（UsageContext 未设置时不记，尊重 meter_usage）."""
        if not self._meter_usage:
            return
        try:
            from backend.services.usage_recorder import record_llm_usage

            record_llm_usage(
                response=response,
                latency_ms=int((time.monotonic() - started) * 1000),
                status=status,
                error_message=error[:500] or None,
            )
        except Exception:  # noqa: BLE001 — 计量失败不影响主流程
            pass


class _BudgetExhausted(Exception):
    """排队等并行名额时阶段预算已耗尽（调用没有真正发出）。"""
