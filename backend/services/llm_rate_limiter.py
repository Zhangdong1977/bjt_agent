"""Cluster-wide LLM tokens-per-minute (TPM) budget shared by all Celery workers.

Why (2026-11-28 production retro, doc 32 §7.1): the TokenHub channel allows
1M tokens/minute. The system ran 35% of its active minutes above 700k and hit
the 1M ceiling 41 times in a month (429 ``TPM limit`` x10). The limiter that
used to live in this module was a per-second ``INCR``/``DECR`` concurrency
counter whose ``release`` re-read the clock, so any call longer than one second
decremented a *different* key — it effectively never limited anything and
leaked counters.

What this module does instead: every LLM call *reserves* an estimate of its
tokens in a per-minute Redis bucket before it is sent. When the bucket is short
the caller waits until capacity frees up, instead of the request failing with
429 deep inside the provider.

Design:

- **Sliding window, 60 s** — usage is the sum of the *current* minute key and
  the *previous* minute key (``llm_tpm:{yyyymmddHHMM}``, TTL 120 s). A plain
  fixed window would let 2x the budget through across a minute boundary (full
  bucket at 00:59 plus a fresh one at 01:00); summing two keys bounds *any* 60 s
  span. Right after a boundary this is conservative (it still counts up to 59 s
  of history), which is the safe direction to be wrong in.
- **No release.** Reservations are not returned when a call finishes — the
  provider bills the prompt tokens that were *sent*, so charging them to the
  minute is the correct accounting. ``release()`` is kept as a no-op in case any
  caller invokes it directly.
- **Fail open.** If Redis is unreachable the limiter lets calls through and
  logs one WARNING per process; rate limiting must never take reviews down.

Public surface (names unchanged — existing callers need no edits)::

    async with acquire_llm_rate_limit():                     # default estimate
    async with acquire_llm_rate_limit(estimated_tokens=n)    # caller knows the prompt

``estimated_tokens`` is optional; when omitted a conservative default is
charged. ``LLMRateLimitError`` is raised only when capacity never appeared
within the wait limit — the request was **never sent**, so it is not a model
timeout.
"""

import asyncio
import logging
import os
import random
import time

from backend.config import get_settings

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Tunables: module-level constants, each overridable by environment variable
# (the same pattern the previous limiter used for ``_max_concurrent``).
# ---------------------------------------------------------------------------
# Tokens per minute this system may spend on LLM calls, shared by every worker.
# TokenHub grants 1M TPM; 600k leaves ~40% headroom for other traffic (retries,
# bursts, non-review tasks) so the bucket throttles *before* the provider 429s.
_tpm_budget = max(1, int(os.getenv("LLM_TPM_BUDGET", "600000")))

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

# Both the current and the previous minute key are read, so TTL must exceed 60 s
# with margin.
_key_ttl_seconds = 120

_warned_redis_down = False

# KEYS[1]=current minute key, KEYS[2]=previous minute key
# ARGV[1]=tokens, ARGV[2]=budget, ARGV[3]=ttl
# Returns 1 if reserved, 0 if the sliding window is full (nothing written).
# A single request larger than the whole budget is always let through (it could
# never be sent otherwise) and is still charged, so the rest of that minute
# waits — the provider would reject those anyway.
_reserve_lua = """
local cur = tonumber(redis.call('GET', KEYS[1]) or '0')
local prev = tonumber(redis.call('GET', KEYS[2]) or '0')
local need = tonumber(ARGV[1])
local budget = tonumber(ARGV[2])
if need <= budget and cur + prev + need > budget then
  return 0
end
redis.call('INCRBY', KEYS[1], need)
redis.call('EXPIRE', KEYS[1], ARGV[3])
return 1
"""


def _minute_key(now: float, offset: int = 0) -> str:
    """Redis key of the minute ``offset`` minutes away from ``now`` (``-1`` = previous)."""
    minute_index = int(now // 60) + offset
    return f"llm_tpm:{time.strftime('%Y%m%d%H%M', time.gmtime(minute_index * 60))}"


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


def _warn_redis_down(exc) -> None:
    global _warned_redis_down
    if not _warned_redis_down:
        logger.warning(
            "[LLMRateLimiter] Redis unavailable (%s); LLM calls are NOT rate limited "
            "(fail-open). Not warning again in this process.", exc,
        )
        _warned_redis_down = True


class _TokenBucket:
    """Process-level handle onto the shared Redis TPM bucket."""

    def __init__(self):
        self._redis_url = get_settings().redis_url
        self._redis = None

    def _get_redis(self):
        if self._redis is None:
            import redis as redis_lib

            self._redis = redis_lib.Redis.from_url(
                self._redis_url,
                max_connections=3,
                socket_timeout=3.0,
                socket_connect_timeout=3.0,
                decode_responses=True,
            )
        return self._redis

    def try_reserve(self, tokens: int, now: float | None = None) -> bool:
        """Atomically reserve ``tokens`` if the sliding window has room.

        Runs as a Lua script so check-then-increment is atomic across workers.
        Returns ``False`` (and writes nothing) when the window is full. Raises on
        Redis failure; the async wrapper decides how to degrade.
        """
        now = time.time() if now is None else now
        return bool(self._get_redis().eval(
            _reserve_lua, 2,
            _minute_key(now, 0), _minute_key(now, -1),
            int(tokens), _tpm_budget, _key_ttl_seconds,
        ))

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

    Not a model timeout: the request was never sent. Callers handle it as a
    generic failure (``bid_review_agent._wrap_llm_generate`` only retries
    ``TimeoutError``, so this is logged and re-raised once).
    """


class acquire_llm_rate_limit:
    """Async context manager reserving TPM budget for one LLM call.

    Usage::

        async with acquire_llm_rate_limit():
            response = await llm_client.generate(...)
        async with acquire_llm_rate_limit(estimated_tokens=12_000):
            ...

    Waits while the shared minute budget is exhausted, up to ``timeout``
    seconds. ``timeout`` defaults to half of ``llm_call_timeout`` (the previous
    default was a fixed 60 s). Raises :class:`LLMRateLimitError` if capacity
    never appears. Redis failures let the call through.
    """

    def __init__(self, timeout: float | None = None, *, estimated_tokens: int | None = None):
        if timeout is None:
            timeout = max(_min_wait_cap_seconds, float(get_settings().llm_call_timeout) / 2)
        self._timeout = float(timeout)
        self._tokens = (
            max(1, int(estimated_tokens)) if estimated_tokens else _tpm_default_estimate
        )

    async def __aenter__(self):
        await reserve_llm_tokens(self._tokens, timeout=self._timeout)
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        return False


async def reserve_llm_tokens(tokens: int, timeout: float) -> None:
    """Reserve ``tokens`` from the shared bucket, waiting up to ``timeout`` seconds."""
    limiter = get_llm_rate_limiter()
    deadline = time.monotonic() + timeout
    waited = False
    while True:
        try:
            reserved = await _to_thread(limiter.try_reserve, tokens)
        except Exception as exc:  # noqa: BLE001 — fail open, never block on Redis
            _warn_redis_down(exc)
            return
        if reserved:
            if tokens > _tpm_budget:
                logger.warning(
                    "[LLMRateLimiter] request estimate %d exceeds the whole TPM budget %d; "
                    "sent unthrottled", tokens, _tpm_budget,
                )
            if waited:
                logger.info(
                    "[LLMRateLimiter] reserved %d tokens after waiting for TPM capacity", tokens,
                )
            return
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise LLMRateLimitError(
                f"LLM rate limit: timed out after {timeout:.0f}s waiting for {tokens} tokens "
                f"in the {_tpm_budget}/min budget"
            )
        if not waited:
            waited = True
            logger.warning(
                "[LLMRateLimiter] TPM budget exhausted; waiting up to %.0fs for %d tokens",
                timeout, tokens,
            )
        # Randomised so workers polling the same full bucket do not sync up.
        await _sleep(min(remaining, random.uniform(*_poll_seconds)))


# Indirection for tests: they patch these two names instead of patching
# ``asyncio.sleep`` / ``asyncio.to_thread`` (which would leak into every other
# asyncio user in the process).
_sleep = asyncio.sleep
_to_thread = asyncio.to_thread
