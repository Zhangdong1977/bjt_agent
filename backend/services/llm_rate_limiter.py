"""Cluster-wide LLM tokens-per-minute (TPM) budget shared by all Celery workers.

Why (2026-11-28 production retro, doc 32 §7.1): the TokenHub channel allows
1M tokens/minute. The system ran 35% of its active minutes above 700k and hit
the 1M ceiling 41 times in a month (429 ``TPM limit`` x10). The limiter that
used to live in this module was a per-second ``INCR``/``DECR`` concurrency
counter whose ``release`` re-read the clock, so any call longer than one second
decremented a *different* key — it effectively never limited anything and
leaked counters.

What this module does instead: every LLM call *reserves* an estimate of its
tokens in a 60-second sliding window kept in Redis before it is sent. When the
window is full the caller waits until capacity frees up, instead of the request
failing with 429 deep inside the provider.

Design:

- **Sliding window, 60 s** — one Redis ZSET (``llm_tpm:window``) holds one entry
  per reservation, scored by the Redis server timestamp when it was made; the
  window usage is the sum of the entries no older than 60 s. Entries age out
  exactly 60 s after they were made, so capacity reappears continuously.
  (2026-11-29 fix: the first version summed a *current-minute* key and a
  *previous-minute* key against the same budget — effectively a 2-minute window
  with a 1-minute budget.)
- **FIFO head-of-line fairness with waiter lease** (2026-12-03 fix):
  Without a queue, a large-context prompt (e.g. 110k–155k tokens) waiting for
  room is perpetually starved by smaller prompts (10k–50k) that grab every
  freed chunk of the 60 s window; on 2026-12-02 that caused 90 s wait timeouts
  which killed multi-step review sub-agents and triggered full restarts that
  flooded even more small prompts (positive-feedback livelock).
  Now waiting callers register in ``<window_key>:queue`` (FIFO arrival order)
  and refresh a short lease in ``<window_key>:seen`` on every poll. While a
  waiter is at the head of the queue, later arrivals cannot jump ahead of it,
  so the head drains within at most one 60 s window. Explicit cancellation /
  timeout removes the waiter immediately; crashed workers (SIGKILL) are
  auto-evicted after ``_waiter_ttl_seconds`` so the queue can never deadlock.
- **Redis server clock (``TIME``)** (2026-12-03 fix): production workers run on
  separate nodes with multi-second clock skew; using Redis ``TIME`` inside Lua
  gives every worker one authoritative timeline.
- **No release.** Reservations are not returned when a call finishes — the
  provider bills the prompt tokens that were *sent*, so charging them to the
  minute is the correct accounting. ``release()`` is kept as a no-op in case any
  caller invokes it directly.
- **Fail open.** If Redis is unreachable the limiter lets calls through and
  logs one WARNING per process; rate limiting must never take reviews down.
- **Runtime budget override** (2026-12-11): TokenHub raised the account quota
  from 1M to 20M TPM, so the default budget is now 14M and the limiter is a
  safety valve rather than the throughput regulator. The budget in effect can
  be changed while the workers are running — ``SET <window_key>:budget
  <positive integer>`` — and every worker applies it on its next reservation
  (the Lua script reads the key); ``DEL`` falls back to ``LLM_TPM_BUDGET``.
  Anything unreadable (non-numeric, zero, negative, wrong Redis type, expired
  key) is ignored, so a typo can only mean "no override", never "block
  everything"; lowering the budget is the one-command brake if the quota turns
  out lower than expected.

Public surface (names unchanged — existing callers need no edits)::

    async with acquire_llm_rate_limit():                     # default estimate
    async with acquire_llm_rate_limit(estimated_tokens=n)    # caller knows the prompt

``estimated_tokens`` is optional; when omitted a conservative default is
charged. Optional ``cancel_event`` lets waiting callers abort immediately on
task cancellation, and ``on_wait_tick`` lets long-running callers refresh their
heartbeat while waiting in the queue. ``LLMRateLimitError`` is raised only when
capacity never appeared within the wait limit — the request was **never sent**,
so it is not a model timeout.
"""

import asyncio
import logging
import os
import random
import time
import uuid
from typing import Awaitable, Callable

from backend.config import get_settings

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Tunables: module-level constants, each overridable by environment variable
# (the same pattern the previous limiter used for ``_max_concurrent``).
# ---------------------------------------------------------------------------
# Tokens per minute this system may spend on LLM calls, shared by every worker.
# TokenHub raised the account quota from 1M to 20M TPM on 2026-12-11. Until then
# the 800k budget was the throughput regulator and every concurrent review task
# got a smaller slice of it (2026-12-10: six concurrent tasks were all killed by
# the 115-minute watchdog, doc 46 §3).
#
# 14M, not 20M: the quota is shared with the task types that do not go through
# this limiter (bid-wizard writing, duplicate / blind checks, pre-release traffic
# — the two keys share the account quota), and the limiter charges an *estimate*
# that runs ~0.87x–1.17x of billed tokens. 14M x 1.17 plus the other traffic
# still fits under 20M, while one review task at full speed needs ~0.5-1.1M/min,
# so normal demand is no longer throttled — the limiter is the safety valve.
# Override per environment with LLM_TPM_BUDGET, or at runtime with the Redis key
# (``_budget_override_key``; no restart needed).
_tpm_budget = max(1, int(os.getenv("LLM_TPM_BUDGET", "14000000")))

# Charged when the caller gives no estimate (~a 12k-char Chinese prompt plus
# output). Deliberately on the high side: over-charging only makes the limiter
# slightly stricter, under-charging lets oversized requests through.
_tpm_default_estimate = max(1, int(os.getenv("LLM_TPM_DEFAULT_ESTIMATE", "8000")))

# Reserve for the model's reply, added to the prompt estimate.
_tpm_output_reserve = max(0, int(os.getenv("LLM_TPM_OUTPUT_RESERVE", "2048")))

# Chinese characters per token (~1.6); tokens = chars / 1.6, rounded up.
_chars_per_token = 1.6

# Poll interval range while waiting for capacity, and the floor on the wait cap.
_poll_seconds = (0.25, 0.6)
_min_wait_cap_seconds = 1.0

# Sliding-window length, and the single Redis key prefix that holds it.
_window_seconds = max(1.0, float(os.getenv("LLM_TPM_WINDOW_SECONDS", "60")))
_window_key = os.getenv("LLM_TPM_WINDOW_KEY", "llm_tpm:window")

# Lease TTL for a queued waiter. Live waiters poll every 0.25–0.6s (>25x margin);
# if a worker is SIGKILLed while at the head of the queue, other workers evict
# its stale entry after this lease expires so the queue cannot deadlock.
_waiter_ttl_seconds = max(3.0, float(os.getenv("LLM_TPM_WAITER_TTL_SECONDS", "15")))

# Interval between periodic heartbeat/progress ticks while waiting in the queue.
_wait_tick_interval_seconds = 30.0

# Keys must outlive the oldest entry that can still count (the window), with
# margin; refreshed on every reservation/wait and expire automatically when idle.
_key_ttl_seconds = 120

_warned_redis_down = False


def _wait_queue_keys() -> tuple[str, str]:
    """Derive the FIFO queue and waiter-heartbeat keys from ``_window_key``."""
    return f"{_window_key}:queue", f"{_window_key}:seen"


def _budget_override_key() -> str:
    """Redis key whose positive-integer value replaces ``_tpm_budget`` from the next
    reservation on, cluster-wide — changing the budget needs no restart (2026-12-11).
    Lives in the same Redis db as the window (``llm_tpm:window:budget`` by default)."""
    return f"{_window_key}:budget"


# 每个进程只在「生效预算」变化时记一行 INFO：运行时改预算要留痕，也是发布后核对各 worker
# 实际在用哪个预算的依据（节点 review 日志 grep 'TPM budget in effect'）。
_last_announced_budget: int | None = None


def _announce_budget(budget: int) -> None:
    global _last_announced_budget
    if budget == _last_announced_budget:
        return
    source = "LLM_TPM_BUDGET" if budget == _tpm_budget else f"Redis key {_budget_override_key()}"
    logger.info("[LLMRateLimiter] TPM budget in effect: %d/min (source: %s)", budget, source)
    _last_announced_budget = budget


# KEYS[1]=window ZSET (admitted reservations)
# KEYS[2]=queue ZSET  (FIFO arrival order: score = first enqueue ms, member = waiter_id)
# KEYS[3]=seen ZSET   (waiter heartbeat lease: score = last poll ms, member = waiter_id)
# KEYS[4]=budget override (string; a positive integer here replaces ARGV[2] for this call)
# ARGV[1]=tokens, ARGV[2]=budget, ARGV[3]=window_ms, ARGV[4]=ttl,
# ARGV[5]=unique_id, ARGV[6]=waiter_id ('' for one-shot try_reserve),
# ARGV[7]=waiter_ttl_ms, ARGV[8]=now_ms_override ('' -> Redis TIME)
#
# Each reservation member is "<now_ms>:<unique_id>:<tokens>" scored at now_ms.
# Returns {1|0, budget}: 1 if reserved, 0 if capacity is not yet available (or
# another waiter is ahead in the FIFO queue); ``budget`` is the one this call
# actually applied (ARGV[2] or the KEYS[4] override) — used only for logging.
# A single request larger than the whole budget is always let through (it could
# never be sent otherwise) and is still charged, so the rest of its window
# waits — the provider would reject those anyway.
_reserve_lua = """
local need = tonumber(ARGV[1])
local window_ms = tonumber(ARGV[3])
local ttl = tonumber(ARGV[4])
local unique_id = ARGV[5]
local waiter_id = ARGV[6]
local waiter_ttl_ms = tonumber(ARGV[7])
-- 运行时预算覆盖（2026-12-11）：KEYS[4] 是正整数就用它，否则用 ARGV[2]（环境变量 / 默认值）。
-- 读不出来的一律当没设（键不存在 / 已过期 / 类型不对 / 不是数 / 非正数 / 大得离谱）：
-- 预算设错只会「不生效」，不会把所有调用挡在外面。pcall：键是别的类型时 GET 会报 WRONGTYPE。
local budget = tonumber(ARGV[2])
local override_raw = redis.pcall('GET', KEYS[4])
if type(override_raw) == 'string' then
  local override = tonumber(override_raw)
  if override and override > 0 and override < 1000000000000 then
    budget = math.floor(override)
  end
end
local now_ms
if ARGV[8] and ARGV[8] ~= '' then
  now_ms = math.floor(tonumber(ARGV[8]))
else
  local t = redis.call('TIME')
  now_ms = tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000)
end

-- 丢掉已经滑出窗口的预留：窗口是 (now - window, now]，严格早于 now - window 的才释放。
-- 不含端点是保守方向——按毫秒取整后，"差 1ms 才满 60s" 的预留不会被提前释放（任意 60s 内的放行量才守得住上限）。
redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', '(' .. tostring(math.floor(now_ms - window_ms)))

-- 清理已失联的等待者（worker 被强杀未来得及退队），防止死等阻塞队首。
local stale_cutoff = '(' .. tostring(math.floor(now_ms - waiter_ttl_ms))
local stale = redis.call('ZRANGEBYSCORE', KEYS[3], '-inf', stale_cutoff)
for _, id in ipairs(stale) do
  redis.call('ZREM', KEYS[2], id)
end
if #stale > 0 then
  redis.call('ZREMRANGEBYSCORE', KEYS[3], '-inf', stale_cutoff)
end

-- 防御性自愈：若 queue 队首在 seen 中无记录（例如外部删 key），自动摘除。
while true do
  local head_check = redis.call('ZRANGE', KEYS[2], '0', '0')
  if #head_check == 0 then
    break
  end
  if redis.call('ZSCORE', KEYS[3], head_check[1]) then
    break
  end
  redis.call('ZREM', KEYS[2], head_check[1])
end

local total = 0
local members = redis.call('ZRANGE', KEYS[1], '0', '-1')
for _, m in ipairs(members) do
  total = total + tonumber(string.match(m, '^[^:]+:[^:]+:(%d+)$'))
end

if need > budget then
  if waiter_id ~= '' then
    redis.call('ZREM', KEYS[2], waiter_id)
    redis.call('ZREM', KEYS[3], waiter_id)
  end
  local member = tostring(now_ms) .. ':' .. unique_id .. ':' .. tostring(need)
  redis.call('ZADD', KEYS[1], now_ms, member)
  redis.call('EXPIRE', KEYS[1], ttl)
  return {1, budget}
end

-- FIFO 公平：队列为空或自己是队首，且窗口容量足够时才放行，防止小请求持续插队饿死大请求。
local head = redis.call('ZRANGE', KEYS[2], '0', '0')
local can_take_turn = (#head == 0) or (waiter_id ~= '' and head[1] == waiter_id)
if can_take_turn and (total + need <= budget) then
  if waiter_id ~= '' then
    redis.call('ZREM', KEYS[2], waiter_id)
    redis.call('ZREM', KEYS[3], waiter_id)
  end
  local member = tostring(now_ms) .. ':' .. unique_id .. ':' .. tostring(need)
  redis.call('ZADD', KEYS[1], now_ms, member)
  redis.call('EXPIRE', KEYS[1], ttl)
  return {1, budget}
end

-- 未放行：登记/续租排队（NX 保留首次入队时间戳以维持严格 FIFO 顺序）。
if waiter_id ~= '' then
  redis.call('ZADD', KEYS[2], 'NX', now_ms, waiter_id)
  redis.call('ZADD', KEYS[3], now_ms, waiter_id)
  redis.call('EXPIRE', KEYS[2], ttl)
  redis.call('EXPIRE', KEYS[3], ttl)
end
return {0, budget}
"""

# KEYS[1]=queue ZSET, KEYS[2]=seen ZSET, ARGV[1]=waiter_id
_cancel_waiter_lua = """
redis.call('ZREM', KEYS[1], ARGV[1])
redis.call('ZREM', KEYS[2], ARGV[1])
return 1
"""


def estimate_tokens_from_messages(messages, tools=None) -> int:
    """Estimate the tokens of one request from its messages (and tool schemas).

    ``messages`` items may be ``Message`` models (``.content``), dicts with a
    ``content`` key, or plain strings; ``content`` may be a string or a list of
    content blocks (text blocks carry ``text``). Unknown shapes are skipped
    rather than guessed. Rounds up and adds the output reserve.
    """
    chars = 0

    def _count(content) -> None:
        nonlocal chars
        if isinstance(content, str):
            chars += len(content)
        elif isinstance(content, list):
            for block in content:
                if isinstance(block, str):
                    chars += len(block)
                elif isinstance(block, dict) and isinstance(block.get("text"), str):
                    chars += len(block["text"])

    for msg in messages or []:
        if isinstance(msg, str):
            chars += len(msg)
            continue
        if isinstance(msg, dict):
            _count(msg.get("content"))
            calls = msg.get("tool_calls") or []
        else:
            _count(getattr(msg, "content", None))
            calls = getattr(msg, "tool_calls", None) or []
        for call in calls:
            args = call.get("arguments") if isinstance(call, dict) else getattr(call, "arguments", None)
            if isinstance(args, str):
                chars += len(args)

    if tools:
        chars += len(repr(tools)) // 2

    prompt_tokens = int(chars / _chars_per_token) + 1
    return max(1, prompt_tokens + _tpm_output_reserve)


_pool_exhausted_last_warn = float("-inf")     # 第一次出现必告警（不受进程启动多久影响）
_POOL_EXHAUSTED_WARN_INTERVAL = 60.0


def _warn_redis_down(exc) -> None:
    global _warned_redis_down, _pool_exhausted_last_warn
    if "too many connections" in str(exc).lower():
        # 连接池被本进程里同时等令牌的协程占满（每次 try_reserve 占一个连接）：Redis 没挂，
        # 但这一次调用同样没被限流。池子 2026-12-04 从 3 扩到 _REDIS_MAX_CONNECTIONS 个连接；
        # 再出现说明并发又超了，每 60 秒提示一次。
        now = time.monotonic()
        if now - _pool_exhausted_last_warn >= _POOL_EXHAUSTED_WARN_INTERVAL:
            logger.warning(
                "[LLMRateLimiter] Redis connection pool exhausted (%s: %s); this call was sent "
                "unthrottled (fail-open).", type(exc).__name__, exc,
            )
            _pool_exhausted_last_warn = now
        return
    if not _warned_redis_down:
        logger.warning(
            "[LLMRateLimiter] Redis unavailable (%s); LLM calls are NOT rate limited "
            "(fail-open). Not warning again in this process.", exc,
        )
        _warned_redis_down = True


# 限流器自己用的 Redis 连接池大小。每个等令牌的协程各占一个连接：3 个连接时，
# 一个任务里二十来个子代理 + 汇总层同时等令牌，后来的报 "Too many connections" 被按
# fail-open 放行——限流在最需要它的时候失效（38 号复盘 P1-4）。
_REDIS_MAX_CONNECTIONS = 32


class _TokenBucket:
    """Process-level handle onto the shared Redis TPM bucket."""

    def __init__(self):
        self._redis_url = get_settings().redis_url
        self._redis = None
        # 最近一次 try_reserve 实际生效的预算（含 Redis 覆盖键）；只供日志与报错文案用
        self.last_budget_applied: int | None = None

    def _get_redis(self):
        if self._redis is None:
            import redis as redis_lib

            self._redis = redis_lib.Redis.from_url(
                self._redis_url,
                max_connections=_REDIS_MAX_CONNECTIONS,
                socket_timeout=3.0,
                socket_connect_timeout=3.0,
                decode_responses=True,
            )
        return self._redis

    def try_reserve(
        self,
        tokens: int,
        now: float | None = None,
        *,
        waiter_id: str = "",
    ) -> bool:
        """Atomically reserve ``tokens`` if it is this caller's turn and room exists.

        Runs as a Lua script so prune-queue-check-add is atomic across workers.
        When ``now`` is ``None`` (production default), the Lua script uses Redis
        server ``TIME`` so multi-node clock skew cannot affect window accounting.
        Returns ``False`` when waiting is required. Raises on Redis failure;
        the async wrapper decides how to degrade.
        """
        queue_key, seen_key = _wait_queue_keys()
        unique_id = uuid.uuid4().hex[:12]
        now_ms_arg = "" if now is None else str(int(now * 1000))
        reply = self._get_redis().eval(
            _reserve_lua, 4, _window_key, queue_key, seen_key, _budget_override_key(),
            int(tokens),
            _tpm_budget,
            int(_window_seconds * 1000),
            _key_ttl_seconds,
            unique_id,
            waiter_id,
            int(_waiter_ttl_seconds * 1000),
            now_ms_arg,
        )
        # 脚本回 {是否放行, 本次实际生效的预算}。预算以脚本用到的为准（可能是 Redis 覆盖键）。
        self.last_budget_applied = int(reply[1])
        return int(reply[0]) == 1

    def cancel_waiter(self, waiter_id: str) -> None:
        """Immediately remove ``waiter_id`` from the FIFO queue on timeout/cancel."""
        if not waiter_id:
            return
        queue_key, seen_key = _wait_queue_keys()
        self._get_redis().eval(_cancel_waiter_lua, 2, queue_key, seen_key, waiter_id)

    def release(self) -> None:
        """No-op: reservations are not returned when a call finishes."""
        return None


# Module-level singleton
_limiter: _TokenBucket | None = None


def get_llm_rate_limiter() -> _TokenBucket:
    """Get or create the process-level rate limiter singleton."""
    global _limiter
    if _limiter is None:
        _limiter = _TokenBucket()
    return _limiter


class LLMRateLimitError(Exception):
    """The TPM budget could not be obtained within the wait limit.

    Not a model timeout: the request was never sent.
    """


class acquire_llm_rate_limit:
    """Async context manager reserving TPM budget for one LLM call.

    Usage::

        async with acquire_llm_rate_limit():
            response = await llm_client.generate(...)
        async with acquire_llm_rate_limit(estimated_tokens=12_000):
            ...

    Waits in FIFO arrival order while the shared minute budget is exhausted,
    up to ``timeout`` seconds. ``timeout`` defaults to half of
    ``llm_call_timeout``. Raises :class:`LLMRateLimitError` if capacity never
    appears. If ``cancel_event`` is set while waiting, raises
    :class:`asyncio.CancelledError` promptly and leaves the queue. Redis
    failures let the call through (fail-open).
    """

    def __init__(
        self,
        timeout: float | None = None,
        *,
        estimated_tokens: int | None = None,
        cancel_event: asyncio.Event | None = None,
        on_wait_tick: Callable[[], Awaitable[None]] | None = None,
    ):
        if timeout is None:
            timeout = max(_min_wait_cap_seconds, float(get_settings().llm_call_timeout) / 2)
        self._timeout = float(timeout)
        self._tokens = (
            max(1, int(estimated_tokens)) if estimated_tokens else _tpm_default_estimate
        )
        self._cancel_event = cancel_event
        self._on_wait_tick = on_wait_tick

    async def __aenter__(self):
        await reserve_llm_tokens(
            self._tokens,
            timeout=self._timeout,
            cancel_event=self._cancel_event,
            on_wait_tick=self._on_wait_tick,
        )
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        return False


async def reserve_llm_tokens(
    tokens: int,
    timeout: float,
    *,
    cancel_event: asyncio.Event | None = None,
    on_wait_tick: Callable[[], Awaitable[None]] | None = None,
) -> None:
    """Reserve ``tokens`` from the shared bucket, waiting up to ``timeout`` seconds."""
    limiter = get_llm_rate_limiter()
    started = time.monotonic()
    deadline = started + timeout
    last_tick = started
    waiter_id = uuid.uuid4().hex[:16]
    waited = False
    enqueued = False
    reserved = False

    try:
        while True:
            if cancel_event is not None and cancel_event.is_set():
                raise asyncio.CancelledError("Task cancelled while waiting for LLM TPM capacity")

            try:
                reserved = await _to_thread(limiter.try_reserve, tokens, waiter_id=waiter_id)
            except Exception as exc:  # noqa: BLE001 — fail open, never block on Redis
                _warn_redis_down(exc)
                reserved = True
                return

            if reserved:
                budget = getattr(limiter, "last_budget_applied", None) or _tpm_budget
                if tokens > budget:
                    logger.warning(
                        "[LLMRateLimiter] request estimate %d exceeds the whole TPM budget %d; "
                        "sent unthrottled", tokens, budget,
                    )
                _announce_budget(budget)
                if waited:
                    waited_s = time.monotonic() - started
                    logger.info(
                        "[LLMRateLimiter] reserved %d tokens after waiting %.1fs for TPM capacity",
                        tokens, waited_s,
                    )
                return

            enqueued = True
            now_mono = time.monotonic()
            remaining = deadline - now_mono
            if remaining <= 0:
                budget = getattr(limiter, "last_budget_applied", None) or _tpm_budget
                raise LLMRateLimitError(
                    f"LLM rate limit: timed out after {timeout:.0f}s waiting for {tokens} tokens "
                    f"in the {budget}/min budget"
                )

            if not waited:
                waited = True
                budget = getattr(limiter, "last_budget_applied", None) or _tpm_budget
                logger.warning(
                    "[LLMRateLimiter] TPM budget exhausted; waiting up to %.0fs for %d tokens "
                    "(budget %d/min)",
                    timeout, tokens, budget,
                )
            elif now_mono - last_tick >= _wait_tick_interval_seconds:
                last_tick = now_mono
                logger.info(
                    "[LLMRateLimiter] still waiting for TPM capacity "
                    "(elapsed=%.0fs/%.0fs, tokens=%d)",
                    now_mono - started, timeout, tokens,
                )
                if on_wait_tick is not None:
                    try:
                        await on_wait_tick()
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:  # noqa: BLE001 — heartbeat tick failure must not break wait
                        logger.warning("[LLMRateLimiter] on_wait_tick failed: %s", exc)

            # Randomised so workers polling the same full bucket do not sync up.
            await _sleep(min(remaining, random.uniform(*_poll_seconds)))
    finally:
        if enqueued and not reserved:
            try:
                await _to_thread(limiter.cancel_waiter, waiter_id)
            except Exception:  # noqa: BLE001 — lease TTL guarantees cleanup even if Redis fails
                pass


# Indirection for tests: they patch these two names instead of patching
# ``asyncio.sleep`` / ``asyncio.to_thread`` (which would leak into every other
# asyncio user in the process).
_sleep = asyncio.sleep
_to_thread = asyncio.to_thread
