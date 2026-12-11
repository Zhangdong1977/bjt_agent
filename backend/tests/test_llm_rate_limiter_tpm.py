"""TPM 令牌桶单测（doc 33 号 4.2.1 + 2026-12-03 FIFO 防饿死修复）。纯单测：假 Redis + 假时钟，不连真实 Redis/PG。

假 Redis 用字典实现（含 ZSET），``eval`` 按脚本原文分派到等价的 Python 实现，语义与生产
Lua 一致（脚本见 llm_rate_limiter._reserve_lua / _cancel_waiter_lua；假实现对脚本原文做
相等比对，生产脚本一改、假实现立刻失败，防止两者悄悄分叉）。测试桩直接继承生产的
``_TokenBucket``，只把 ``_get_redis`` 换成假 Redis——``try_reserve`` / ``cancel_waiter``
走的是生产代码。

覆盖维度：
- 安全：任意 60s 窗口放行量 ≤ 预算；
- 活性：低于预算的稳定消费者不能被限流（2026-11-29 回归）；
- 公平与防饿死：大上下文请求在持续小请求冲击下不能被饿死（2026-12-02 线上事故回归）；
- 租约与自愈：强杀 worker 遗留的死队首在租约过期后自动摘除，不死锁；超时/取消立即退队；
- 上游集成：BidReviewAgent 传入长排队预算 + cancel_event + 心跳回调；MasterAgent 耗尽重试保留真实错误。
- 运行时预算覆盖（2026-12-11，TokenHub 配额 100 万 → 2000 万）：Redis 键改预算从下一次预留起生效、
  读不出来的一律忽略，覆盖值下安全 / 活性 / 公平照旧成立。真实 Redis 上的 Lua 另由
  ``tool/verify_tpm_budget_override.py`` 验证（假实现测不到 WRONGTYPE、pcall 与脚本出错）。
"""

from __future__ import annotations

import asyncio
import logging
import math
import os
import random
import subprocess
import sys
import tempfile
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import backend.services.llm_rate_limiter as limiter_mod
from backend.services.llm_rate_limiter import (
    LLMRateLimitError,
    acquire_llm_rate_limit,
    estimate_tokens_from_messages,
)


# ---------------------------------------------------------------------------
# 假时钟 / 假 Redis
# ---------------------------------------------------------------------------
class FakeClock:
    """墙钟与单调钟同源推进，便于「睡到下一分钟」类用例。

    ``sleep`` 推进假时钟并让出一次事件循环（真实的 ``sleep(0)``），这样
    并发等待的协程不会在一个时间片里空转到超时，测试能观察到中间态。
    """

    def __init__(self, start: float = 1_700_000_000.0):
        self.now = start
        self.sleeps: list[float] = []

    def time(self) -> float:
        return self.now

    def monotonic(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds
        await asyncio.sleep(0)


class FakeRedis:
    """字典版 Redis：只实现令牌桶 / FIFO 队列用到的方法。"""

    def __init__(self, clock: FakeClock):
        self.clock = clock
        self.store: dict[str, str] = {}
        self.expires: dict[str, float] = {}
        self.fail_next = False
        self.eval_calls = 0
        self.last_eval_args: tuple | None = None
        self.zsets: dict[str, dict[str, float]] = {}     # key -> {member: score}

    def _alive(self, key: str) -> bool:
        return key in self.store and self.expires.get(key, float("inf")) > self.clock.time()

    def get(self, key: str):
        return self.store.get(key) if self._alive(key) else None

    def set(self, key: str, value: str, nx: bool = False, ex: int | None = None):
        if self.fail_next:
            self.fail_next = False
            raise ConnectionError("redis down")
        if nx and self._alive(key):
            return None
        self.store[key] = value
        self.expires[key] = self.clock.time() + (ex if ex is not None else 10**9)
        return "OK"

    def delete(self, *keys: str) -> int:
        n = 0
        for key in keys:
            if key in self.store:
                n += 1
            self.store.pop(key, None)
            self.expires.pop(key, None)
            self.zsets.pop(key, None)
        return n

    def expire(self, key: str, ttl: int) -> None:
        if key in self.store:
            self.expires[key] = self.clock.time() + ttl

    # ---- ZSET（滑动窗口 / FIFO 队列 / 等待者心跳）----
    def _z(self, key: str) -> dict[str, float]:
        """活着的 ZSET（过期即视为空，不新建）；key 不存在时返回空 dict（调用方不要写入）。"""
        if not self._alive(key):
            self.zsets.pop(key, None)
        return self.zsets.get(key, {})

    @staticmethod
    def _in_score(score: float, lo: str, hi: str) -> bool:
        def bound(s: str) -> tuple[float, bool]:
            if s == "-inf":
                return float("-inf"), False
            if s == "+inf":
                return float("inf"), False
            if s.startswith("("):                      # Redis 的「开区间」前缀
                return float(s[1:]), True
            return float(s), False

        (lo_v, lo_x), (hi_v, hi_x) = bound(lo), bound(hi)
        return (score > lo_v if lo_x else score >= lo_v) and (score < hi_v if hi_x else score <= hi_v)

    def zadd(self, key: str, score: float, *members: str, nx: bool = False) -> int:
        if not self._alive(key):
            self.store[key] = "ZSET"
            self.expires[key] = float("inf")
            self.zsets[key] = {}
        added = 0
        for m in members:
            if nx and m in self.zsets[key]:
                continue
            self.zsets[key][m] = float(score)
            added += 1
        return added

    def zrem(self, key: str, *members: str) -> int:
        z = self._z(key)
        removed = 0
        for m in members:
            if m in z:
                z.pop(m, None)
                removed += 1
        return removed

    def zscore(self, key: str, member: str) -> float | None:
        return self._z(key).get(member)

    def zrangebyscore(self, key: str, lo: str, hi: str) -> list[str]:
        items = sorted(self._z(key).items(), key=lambda kv: (kv[1], kv[0]))
        return [m for m, s in items if self._in_score(s, lo, hi)]

    def zremrangebyscore(self, key: str, lo: str, hi: str) -> int:
        z = self._z(key)
        drop = [m for m, s in z.items() if self._in_score(s, lo, hi)]
        for m in drop:
            z.pop(m, None)
        return len(drop)

    def zrange(self, key: str, start: int, stop: int) -> list[str]:
        items = sorted(self._z(key).items(), key=lambda kv: (kv[1], kv[0]))
        sliced = items[start:] if stop == -1 else items[start:stop + 1]
        return [member for member, _score in sliced]

    def eval(self, script: str, numkeys: int, *args):
        self.eval_calls += 1
        self.last_eval_args = args
        if "redis.call('GET', KEYS[1]) == ARGV[1]" in script:
            (key, token) = args[:2]
            return self.delete(key) if self.get(key) == token else 0
        if script.strip() == limiter_mod._cancel_waiter_lua.strip():
            queue_key, seen_key, waiter_id = args
            self.zrem(queue_key, waiter_id)
            self.zrem(seen_key, waiter_id)
            return 1
        if script.strip() == limiter_mod._reserve_lua.strip():
            (
                win_key, queue_key, seen_key, budget_key,
                need, budget, window_ms, ttl, unique_id, waiter_id, waiter_ttl_ms, now_ms_arg,
            ) = args
            need, budget, window_ms, ttl, waiter_ttl_ms = (
                int(x) for x in (need, budget, window_ms, ttl, waiter_ttl_ms)
            )
            if now_ms_arg not in ("", None):
                now_ms = int(float(now_ms_arg))
            else:
                # 等价于 Lua 内的 redis.call('TIME')
                now_ms = int(self.clock.time() * 1000)

            budget = self._lua_override_budget(budget_key, budget)

            self.zremrangebyscore(win_key, "-inf", f"({now_ms - window_ms}")
            stale_cutoff = f"({now_ms - waiter_ttl_ms}"
            stale = self.zrangebyscore(seen_key, "-inf", stale_cutoff)
            for wid in stale:
                self.zrem(queue_key, wid)
            if stale:
                self.zremrangebyscore(seen_key, "-inf", stale_cutoff)

            while True:
                head_check = self.zrange(queue_key, 0, 0)
                if not head_check:
                    break
                if self.zscore(seen_key, head_check[0]) is not None:
                    break
                self.zrem(queue_key, head_check[0])

            total = sum(int(m.rsplit(":", 1)[1]) for m in self.zrange(win_key, 0, -1))
            if need > budget:
                if waiter_id:
                    self.zrem(queue_key, waiter_id)
                    self.zrem(seen_key, waiter_id)
                member = f"{now_ms}:{unique_id}:{need}"
                self.zadd(win_key, now_ms, member)
                self.expire(win_key, ttl)
                return [1, budget]

            head = self.zrange(queue_key, 0, 0)
            can_take_turn = (len(head) == 0) or (waiter_id != "" and head[0] == waiter_id)
            if can_take_turn and (total + need <= budget):
                if waiter_id:
                    self.zrem(queue_key, waiter_id)
                    self.zrem(seen_key, waiter_id)
                member = f"{now_ms}:{unique_id}:{need}"
                self.zadd(win_key, now_ms, member)
                self.expire(win_key, ttl)
                return [1, budget]

            if waiter_id:
                self.zadd(queue_key, now_ms, waiter_id, nx=True)
                self.zadd(seen_key, now_ms, waiter_id)
                self.expire(queue_key, ttl)
                self.expire(seen_key, ttl)
            return [0, budget]
        raise AssertionError(f"unexpected lua script: {script[:60]}")

    def _lua_override_budget(self, budget_key: str, budget: int) -> int:
        """等价于 Lua 的预算覆盖段：GET 读到正整数（且小于 1e12）就用它，其余一律保留原预算。"""
        # 假 Redis 的 GET 不查类型。真 Redis 上对 ZSET 键 GET 报 WRONGTYPE，Lua 用 pcall 吃掉 → 当作没设
        if budget_key in self.zsets and self._alive(budget_key):
            return budget
        raw = self.get(budget_key)
        try:
            # Lua tonumber 只认 ASCII（Python 的 float 还认全角数字）
            override = float(raw) if isinstance(raw, str) and raw.isascii() else None
        except ValueError:
            override = None
        if override is not None and override == override and override > 0 and override < 1e12:
            return math.floor(override)
        return budget


def _window_tokens(redis: FakeRedis) -> int:
    """窗口 ZSET 里全部条目的 token 之和（测试断言用）。"""
    return sum(int(m.rsplit(":", 1)[1]) for m in redis.zrange(limiter_mod._window_key, 0, -1))


def _queued_waiters(redis: FakeRedis) -> list[str]:
    q_key, _ = limiter_mod._wait_queue_keys()
    return redis.zrange(q_key, 0, -1)


def _seen_waiters(redis: FakeRedis) -> list[str]:
    _, s_key = limiter_mod._wait_queue_keys()
    return redis.zrange(s_key, 0, -1)


class _BucketStub(limiter_mod._TokenBucket):
    """生产的 ``_TokenBucket``，只把 ``_get_redis`` 换成假 Redis（``raise_exc`` 模拟 Redis 故障）。

    ``try_reserve`` 与 ``cancel_waiter`` 不在这里重写——它们就是生产代码。
    """

    def __init__(self, redis: FakeRedis | None, *, raise_exc: Exception | None = None):
        self._redis = redis
        self._raise = raise_exc

    def _get_redis(self):
        if self._raise is not None:
            raise self._raise
        return self._redis


@pytest.fixture
def env(monkeypatch):
    """隔离环境：假时钟 + 假 Redis + 小预算（10k/分钟）。返回 (clock, redis)。"""
    clock = FakeClock()
    redis = FakeRedis(clock)
    monkeypatch.setattr(limiter_mod.time, "time", clock.time)
    monkeypatch.setattr(limiter_mod.time, "monotonic", clock.monotonic)
    monkeypatch.setattr(limiter_mod, "_sleep", clock.sleep)
    # 不开真线程：to_thread 直接在事件循环里同步执行（假 Redis 本就是内存对象）
    monkeypatch.setattr(
        limiter_mod, "_to_thread",
        lambda fn, *a, **kw: _completed(fn(*a, **kw)),
    )
    monkeypatch.setattr(limiter_mod, "_tpm_budget", 10_000)
    monkeypatch.setattr(limiter_mod, "_last_announced_budget", None)
    monkeypatch.setattr(limiter_mod, "_warned_redis_down", False)
    monkeypatch.setattr(limiter_mod, "_pool_exhausted_last_warn", float("-inf"))
    monkeypatch.setattr(limiter_mod, "_poll_seconds", (0.25, 0.5))
    monkeypatch.setattr(limiter_mod, "_waiter_ttl_seconds", 15.0)
    monkeypatch.setattr(limiter_mod, "_wait_tick_interval_seconds", 30.0)
    monkeypatch.setattr(limiter_mod, "_limiter", _BucketStub(redis))
    return clock, redis


def _completed(value):
    fut: asyncio.Future = asyncio.get_event_loop().create_future()
    fut.set_result(value)
    return fut


class _Msg:
    def __init__(self, role: str, content, tool_calls=None, tool_call_id=None):
        self.role, self.content, self.tool_calls, self.tool_call_id = (
            role, content, tool_calls, tool_call_id,
        )


async def _settle() -> None:
    """让事件循环空转几轮（不推进假时钟）。"""
    for _ in range(8):
        await asyncio.sleep(0)


# ---------------------------------------------------------------------------
# 估算
# ---------------------------------------------------------------------------
class TestEstimate:
    def test_scales_with_chars_and_adds_reserve(self):
        small = estimate_tokens_from_messages([_Msg("user", "a" * 160)])
        big = estimate_tokens_from_messages([_Msg("user", "a" * 1600)])
        assert small == int(160 / 1.6) + 1 + limiter_mod._tpm_output_reserve
        assert big == int(1600 / 1.6) + 1 + limiter_mod._tpm_output_reserve

    def test_model_dict_and_blocks_counted_equally(self):
        by_model = estimate_tokens_from_messages([_Msg("user", "b" * 160)])
        by_dict = estimate_tokens_from_messages([{"role": "user", "content": "b" * 160}])
        by_blocks = estimate_tokens_from_messages([
            {"role": "user", "content": [{"type": "text", "text": "b" * 160}]}
        ])
        assert by_model == by_dict == by_blocks

    def test_tool_call_arguments_are_counted(self):
        without = estimate_tokens_from_messages([_Msg("assistant", "")])
        with_call = estimate_tokens_from_messages([
            _Msg("assistant", "", tool_calls=[{"arguments": "y" * 1600}])
        ])
        assert with_call > without

    def test_tools_schema_is_counted(self):
        without = estimate_tokens_from_messages([_Msg("user", "hi")])
        with_tools = estimate_tokens_from_messages([_Msg("user", "hi")], tools=[{"name": "x" * 400}])
        assert with_tools > without

    def test_empty_messages_still_reserve_output(self):
        assert estimate_tokens_from_messages([]) >= 1 + limiter_mod._tpm_output_reserve


# ---------------------------------------------------------------------------
# 预留 / 等待 / 超时 / 降级
# ---------------------------------------------------------------------------
class TestReserve:
    async def test_under_budget_is_immediate(self, env):
        clock, redis = env
        async with acquire_llm_rate_limit(estimated_tokens=1_000):
            pass
        assert redis.eval_calls == 1
        assert clock.sleeps == []
        assert _queued_waiters(redis) == []

    async def test_same_minute_over_budget_waits(self, env):
        clock, redis = env
        async with acquire_llm_rate_limit(estimated_tokens=9_000):
            pass
        # 再要 2_000：窗口内只剩 1_000 → 必须等待（不会立即放行、也不会立即失败）
        pending = asyncio.ensure_future(_acquire(2_000, timeout=60.0))
        await _settle()
        assert not pending.done()
        assert clock.sleeps, "预算不足时应等待"
        assert len(_queued_waiters(redis)) == 1
        pending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pending
        assert _queued_waiters(redis) == [], "取消后应立即退队"
        assert _seen_waiters(redis) == []

    async def test_waiter_proceeds_once_window_slides(self, env):
        clock, redis = env
        async with acquire_llm_rate_limit(estimated_tokens=9_500):
            pass
        waiter = asyncio.ensure_future(_acquire(1_000, timeout=200.0))
        await _settle()
        assert not waiter.done()
        # 满额的那笔预留满 60s 滑出窗口 → 放行（不用等到分钟交界：窗口按时间戳算，不按自然分钟）
        clock.now += 61
        await asyncio.wait_for(waiter, timeout=5)
        assert waiter.result() == 1_000
        assert _queued_waiters(redis) == []

    async def test_exhausted_minute_then_timeout(self, env):
        clock, redis = env
        async with acquire_llm_rate_limit(estimated_tokens=10_000):
            pass
        with pytest.raises(LLMRateLimitError) as excinfo:
            async with acquire_llm_rate_limit(estimated_tokens=500, timeout=3.0):
                pass
        assert "timed out" in str(excinfo.value)
        assert len(clock.sleeps) >= 2, "应轮询等待而非一次睡满"
        # 没有写入任何 token（窗口满时不扣减），且等待者已退队
        assert _window_tokens(redis) == 10_000
        assert _queued_waiters(redis) == []
        assert _seen_waiters(redis) == []

    async def test_zero_timeout_still_cleans_waiter_immediately(self, env):
        clock, redis = env
        async with acquire_llm_rate_limit(estimated_tokens=10_000):
            pass
        with pytest.raises(LLMRateLimitError):
            async with acquire_llm_rate_limit(estimated_tokens=500, timeout=0.0):
                pass
        assert _queued_waiters(redis) == []
        assert _seen_waiters(redis) == []

    async def test_default_estimate_charged_when_omitted(self, env):
        clock, redis = env
        async with acquire_llm_rate_limit():
            pass
        assert _window_tokens(redis) == limiter_mod._tpm_default_estimate

    def test_default_timeout_is_half_llm_call_timeout(self, monkeypatch):
        settings = limiter_mod.get_settings()
        original = settings.llm_call_timeout
        try:
            settings.llm_call_timeout = 180
            assert acquire_llm_rate_limit()._timeout == 90.0
            settings.llm_call_timeout = 1
            assert acquire_llm_rate_limit()._timeout == limiter_mod._min_wait_cap_seconds
        finally:
            settings.llm_call_timeout = original

    def test_explicit_timeout_is_respected(self):
        assert acquire_llm_rate_limit(timeout=12.5)._timeout == 12.5
        assert acquire_llm_rate_limit(timeout=12.5, estimated_tokens=321)._tokens == 321

    async def test_redis_down_fails_open(self, env, monkeypatch, caplog):
        clock, redis = env
        monkeypatch.setattr(
            limiter_mod, "_limiter", _BucketStub(None, raise_exc=ConnectionError("down"))
        )
        async with acquire_llm_rate_limit(estimated_tokens=999_999):
            pass  # 放行，不抛
        async with acquire_llm_rate_limit(estimated_tokens=1):
            pass
        assert clock.sleeps == []
        warnings = [r for r in caplog.records if "NOT rate limited" in r.getMessage()]
        assert len(warnings) == 1, "Redis 故障只告警一次"

    async def test_pool_exhausted_fails_open_with_its_own_warning(self, env, monkeypatch, caplog):
        """连接池占满（Too many connections）同样放行，但告警与「Redis 不可达」分开说。

        2026-12-03 生产出现过：Redis 没挂，只是同时等令牌的协程把 3 个连接占满，后来的调用
        没被限流就发出去了——原先被归到「Redis unavailable」里，看不出是并发超了池子。"""
        clock, redis = env
        monkeypatch.setattr(
            limiter_mod, "_limiter",
            _BucketStub(None, raise_exc=ConnectionError("Too many connections in the pool")),
        )
        for _ in range(3):
            async with acquire_llm_rate_limit(estimated_tokens=1):
                pass  # 放行，不抛
        clock.now += 61.0
        async with acquire_llm_rate_limit(estimated_tokens=1):
            pass
        assert clock.sleeps == []
        exhausted = [r for r in caplog.records if "connection pool exhausted" in r.getMessage()]
        assert len(exhausted) == 2, "连发 3 次只告警一次；过了 60 秒再提示一次"
        assert "Too many connections in the pool" in exhausted[0].getMessage()
        assert not [r for r in caplog.records if "NOT rate limited" in r.getMessage()]
        assert limiter_mod._warned_redis_down is False, "不占用「Redis 不可达」的一次性告警"

    def test_limiter_pool_is_wide_enough_for_waiting_callers(self, monkeypatch):
        """限流器的连接池按「同时等令牌的协程数」配置：一个任务二十来个子代理加汇总层。"""
        import redis as redis_lib

        assert limiter_mod._REDIS_MAX_CONNECTIONS >= 32
        seen: dict = {}

        def fake_from_url(url, **kwargs):
            seen.update(kwargs)
            return object()

        monkeypatch.setattr(redis_lib.Redis, "from_url", staticmethod(fake_from_url))
        assert limiter_mod._TokenBucket()._get_redis() is not None
        assert seen["max_connections"] == limiter_mod._REDIS_MAX_CONNECTIONS
        assert seen["socket_timeout"] == 3.0 and seen["decode_responses"] is True

    async def test_oversized_request_is_let_through_and_charged(self, env, caplog):
        clock, redis = env
        async with acquire_llm_rate_limit(estimated_tokens=50_000):  # > 预算 10k
            pass
        assert clock.sleeps == []
        assert _window_tokens(redis) == 50_000
        assert any("exceeds the whole TPM budget" in r.getMessage() for r in caplog.records)

    async def test_release_is_a_noop(self, env):
        clock, redis = env
        async with acquire_llm_rate_limit(estimated_tokens=1_000):
            pass
        before = _window_tokens(redis)
        limiter_mod.get_llm_rate_limiter().release()
        assert _window_tokens(redis) == before

    async def test_concurrent_50_acquire_admitted_total_within_budget(self, env):
        """50 个并发 acquire，估算合计 25k > 预算 10k：同一分钟放行的 token 总和 ≤ 预算。"""
        clock, redis = env
        admitted: list[int] = []

        async def worker():
            try:
                async with acquire_llm_rate_limit(estimated_tokens=500, timeout=0.8):
                    admitted.append(500)
            except LLMRateLimitError:
                admitted.append(0)

        await asyncio.gather(*(worker() for _ in range(50)))
        assert sum(admitted) <= limiter_mod._tpm_budget
        assert sum(admitted) == 10_000  # 恰好 20 个放行（整数倍），其余超时
        assert admitted.count(0) == 30
        assert _queued_waiters(redis) == [], "全部超时后队列应清空"

    def test_production_try_reserve_passes_empty_now_for_redis_time(self, env):
        """不传 now 时 ARGV[8] 必须为空串，让 Lua 调用 Redis 服务端 TIME 避免多节点时钟漂移。"""
        clock, redis = env
        limiter = limiter_mod.get_llm_rate_limiter()
        assert limiter.try_reserve(500) is True
        assert redis.last_eval_args is not None
        assert redis.last_eval_args[-1] == ""


# ---------------------------------------------------------------------------
# FIFO 公平 / 防饿死 / 死队首自愈 / 取消与心跳（2026-12-02 事故回归）
# ---------------------------------------------------------------------------
class TestFifoFairness:
    def test_large_request_not_starved_by_continuous_small_requests(self, env):
        """直接复现 2026-12-02 线上事故：大请求（4k）等待窗口释放时，持续涌入的小请求（500）
        不能插队把释放出来的额度抢光，大请求必须在 1 个窗口（≤60s）内拿到额度。"""
        clock, redis = env
        limiter = limiter_mod.get_llm_rate_limiter()
        t0 = clock.now
        # 先在 0..54s 均匀占满 10k 窗口（每 6s 一笔 1k）
        for i in range(10):
            assert limiter.try_reserve(1_000, now=t0 + 6 * i) is True

        # t0 + 55s：大请求（4k）到达，窗口满 → 入队成为队首
        large_id = "waiter-large"
        assert limiter.try_reserve(4_000, now=t0 + 55.0, waiter_id=large_id) is False
        assert _queued_waiters(redis) == [large_id]

        # t0 + 56s .. t0 + 89s：旧预留陆续滑出；同时每 1s 来一个新的小请求（500）企图抢额度
        large_admitted_at: float | None = None
        small_admitted_before_large = 0
        for step in range(1, 35):
            now = t0 + 55.0 + step * 1.0
            small_id = f"waiter-small-{step}"
            if limiter.try_reserve(500, now=now, waiter_id=small_id):
                if large_admitted_at is None:
                    small_admitted_before_large += 1
            else:
                limiter.cancel_waiter(small_id)

            if large_admitted_at is None and limiter.try_reserve(4_000, now=now, waiter_id=large_id):
                large_admitted_at = now
                break

        assert small_admitted_before_large == 0, "大请求在队首等待时，小请求不得插队"
        assert large_admitted_at is not None, "大请求应顺利获得额度而非饿死"
        # 需 4 笔 1k 滑出（t0+0,6,12,18 → t0+78.1s 释放第 4 笔），等待时间约 24s << 60s
        assert large_admitted_at - (t0 + 55.0) <= 30.0

    def test_fifo_preserves_arrival_order_among_waiters(self, env):
        """多个等待者按首次入队顺序依次放行，不会因后续轮询重置入队时间。"""
        clock, redis = env
        limiter = limiter_mod.get_llm_rate_limiter()
        t0 = clock.now
        # 先填满窗口
        assert limiter.try_reserve(10_000, now=t0) is True

        # w1、w2、w3 依次在 t+1, t+2, t+3 入队
        assert limiter.try_reserve(3_000, now=t0 + 1, waiter_id="w1") is False
        assert limiter.try_reserve(3_000, now=t0 + 2, waiter_id="w2") is False
        assert limiter.try_reserve(3_000, now=t0 + 3, waiter_id="w3") is False
        assert _queued_waiters(redis) == ["w1", "w2", "w3"]

        # 持续轮询续租（每 10s 续一次，确保租约不超时），顺序不能变
        for offset in (10, 20, 30, 40, 50, 58):
            assert limiter.try_reserve(3_000, now=t0 + offset, waiter_id="w3") is False
            assert limiter.try_reserve(3_000, now=t0 + offset, waiter_id="w2") is False
            assert limiter.try_reserve(3_000, now=t0 + offset, waiter_id="w1") is False
            assert _queued_waiters(redis) == ["w1", "w2", "w3"]

        # t+61 窗口滑空：w2、w3 先轮询也必须让位于队首 w1
        assert limiter.try_reserve(3_000, now=t0 + 61, waiter_id="w2") is False
        assert limiter.try_reserve(3_000, now=t0 + 61, waiter_id="w3") is False
        assert limiter.try_reserve(3_000, now=t0 + 61, waiter_id="w1") is True
        # w1 放行后轮到 w2，w3 仍不能抢在 w2 前
        assert limiter.try_reserve(3_000, now=t0 + 61.1, waiter_id="w3") is False
        assert limiter.try_reserve(3_000, now=t0 + 61.1, waiter_id="w2") is True
        assert limiter.try_reserve(3_000, now=t0 + 61.2, waiter_id="w3") is True
        assert _queued_waiters(redis) == []

    def test_dead_waiter_auto_evicted_after_lease_ttl(self, env):
        """队首 worker 被强杀未调用 cancel_waiter：超过租约 TTL 后自动摘除，不死锁。"""
        clock, redis = env
        limiter = limiter_mod.get_llm_rate_limiter()
        t0 = clock.now
        assert limiter.try_reserve(9_000, now=t0) is True
        # 队首入队（要 4k，窗口剩 1k）后“崩溃”，不再轮询
        assert limiter.try_reserve(4_000, now=t0 + 1, waiter_id="dead-worker") is False
        # t+5（未过 15s 租约）：活请求被队首挡住
        assert limiter.try_reserve(500, now=t0 + 5, waiter_id="alive-worker") is False
        # t+17（已过 15s 租约）：dead-worker 自动摘除，alive-worker 升为队首且 9000+500<=10000 立即放行
        assert limiter.try_reserve(500, now=t0 + 17, waiter_id="alive-worker") is True
        assert _queued_waiters(redis) == []
        assert _seen_waiters(redis) == []

    def test_orphan_head_without_seen_entry_is_self_healed(self, env):
        """防御性自愈：queue 中残留无对应 seen 记录的孤儿队首时自动清理。"""
        clock, redis = env
        limiter = limiter_mod.get_llm_rate_limiter()
        q_key, _ = limiter_mod._wait_queue_keys()
        redis.zadd(q_key, clock.now * 1000, "orphan-id")
        assert limiter.try_reserve(1_000, now=clock.now + 1, waiter_id="real-id") is True
        assert _queued_waiters(redis) == []

    async def test_cancel_event_aborts_wait_promptly_and_cleans_queue(self, env):
        """等待期间 cancel_event 被置位 → 立即抛 CancelledError 并退队，不死等到 timeout。"""
        clock, redis = env
        async with acquire_llm_rate_limit(estimated_tokens=10_000):
            pass

        cancel_event = asyncio.Event()

        async def _waiter():
            async with acquire_llm_rate_limit(
                estimated_tokens=1_000, timeout=300.0, cancel_event=cancel_event
            ):
                return "admitted"

        task = asyncio.ensure_future(_waiter())
        await _settle()
        assert not task.done()
        assert len(_queued_waiters(redis)) == 1

        cancel_event.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=2.0)
        assert _queued_waiters(redis) == []
        assert _seen_waiters(redis) == []
        assert clock.now - 1_700_000_000.0 < 30.0, "应迅速退出，不能等到 300s 超时"

    async def test_on_wait_tick_invoked_periodically_and_errors_swallowed(self, env, monkeypatch):
        """长排队期间定期调用 on_wait_tick 刷新心跳，且回调偶发异常不中断排队。"""
        clock, redis = env
        monkeypatch.setattr(limiter_mod, "_wait_tick_interval_seconds", 10.0)
        async with acquire_llm_rate_limit(estimated_tokens=10_000):
            pass

        ticks = 0

        async def _tick():
            nonlocal ticks
            ticks += 1
            if ticks == 1:
                raise RuntimeError("transient db blip")

        # 排队 65s：前 60s 窗口满，期间应至少触发 5 次心跳回调，第 61s 窗口滑出后顺利放行
        async with acquire_llm_rate_limit(
            estimated_tokens=2_000, timeout=120.0, on_wait_tick=_tick
        ):
            pass
        assert ticks >= 5

    async def test_async_concurrent_large_and_small_waiters_zero_starvation(self, env):
        """并发混合负载端到端：2 个大请求（4k）+ 15 个小请求（500）同时争抢 10k 预算，
        全部按 FIFO 顺利放行（0 超时、0 饿死），任意 60s 窗口不超预算，结束后队列清空。"""
        clock, redis = env
        admitted: list[tuple[float, int, str]] = []

        # 先占满 9k，迫使后续大小请求全部进入排队竞争
        async with acquire_llm_rate_limit(estimated_tokens=9_000):
            admitted.append((clock.now, 9_000, "seed"))

        async def _run_req(name: str, tokens: int):
            async with acquire_llm_rate_limit(estimated_tokens=tokens, timeout=240.0):
                admitted.append((clock.now, tokens, name))

        tasks = [
            asyncio.ensure_future(_run_req("large-1", 4_000)),
            asyncio.ensure_future(_run_req("large-2", 4_000)),
            *[asyncio.ensure_future(_run_req(f"small-{i}", 500)) for i in range(15)],
        ]
        # 注意：env 把 time.monotonic 换成了假时钟，asyncio.wait_for 会按假时钟计时，此处直接 gather
        await asyncio.gather(*tasks)

        names = [name for _, _, name in admitted]
        assert "large-1" in names and "large-2" in names
        assert names[1] == "large-1", f"large-1 应排在所有小请求之前放行，实际顺序：{names[:6]}"
        assert names[2] == "large-2", f"large-2 应紧随 large-1 放行，实际顺序：{names[:6]}"
        assert len(admitted) == 1 + 2 + 15
        assert _queued_waiters(redis) == []
        assert _seen_waiters(redis) == []
        for t_i, _, _ in admitted:
            w_sum = sum(tok for (t, tok, _) in admitted if t_i <= t < t_i + 60.0)
            assert w_sum <= limiter_mod._tpm_budget, f"@{t_i:.1f}: window sum {w_sum} > budget"


# ---------------------------------------------------------------------------
# 活性：低于预算的稳定消费者不能被限流（2026-11-29 预发布回归的回归用例）
# ---------------------------------------------------------------------------
class TestLiveness:
    async def test_steady_consumer_below_budget_is_never_throttled(self, env):
        """每 3s 预留 400（= 8k/分钟，预算 10k）：连跑 10 分钟，每次都立即放行。

        第一版实现（上一分钟 + 本分钟之和 ≤ 预算）在第 2 分钟就撞线，且只能等到分钟交界。"""
        clock, redis = env
        for _ in range(200):                      # 200 × 3s = 600s
            clock.now += 3.0
            async with acquire_llm_rate_limit(estimated_tokens=400):
                pass
        assert clock.sleeps == [], "低于预算的稳定消费者不应有任何等待"
        # 窗口是 (now-60s, now]：恰好满 60s 的那笔还在，所以是 T-60…T 共 21 笔（8,400 + 400 仍 ≤ 预算 10k）
        assert _window_tokens(redis) == 21 * 400

    def test_capacity_is_freed_right_after_a_reservation_ages_out(self, env):
        """上一分钟用满预算，不会让下一分钟整分钟干等：每笔预留一超过 60s 就释放。

        恰好满 60s 的那一毫秒仍占着窗口（开区间，保守方向；见性质测试），之后立即释放。"""
        clock, redis = env
        limiter = limiter_mod.get_llm_rate_limiter()
        t0 = clock.now
        for i in range(10):                       # 第 0,6,…,54 秒各预留 1k，共 10k = 预算
            assert limiter.try_reserve(1_000, now=t0 + 6 * i)
        assert limiter.try_reserve(1_000, now=t0 + 59.9) is False     # 10 笔都还在窗口里
        assert limiter.try_reserve(1_000, now=t0 + 60.0) is False     # 第 0 秒那笔恰好满 60s，仍占着
        assert limiter.try_reserve(1_000, now=t0 + 60.1) is True      # 一超过 60s 就释放 → 放行（不用等整分）
        assert limiter.try_reserve(1_000, now=t0 + 65.9) is False     # 又满了（6…54 秒的 9 笔 + 刚才那笔）
        assert limiter.try_reserve(1_000, now=t0 + 66.0) is False     # 第 6 秒那笔恰好满 60s
        assert limiter.try_reserve(1_000, now=t0 + 66.1) is True      # 第 6 秒那笔滑出 → 放行

    @pytest.mark.parametrize("seed", range(8))
    def test_random_load_below_budget_is_never_blocked(self, seed):
        """随机间隔、随机大小、总量约 6k/分钟 < 预算 10k：400 次预留无一被挡。"""
        budget = 10_000
        rng = random.Random(seed)
        clock = FakeClock()
        redis = FakeRedis(clock)
        bucket = _BucketStub(redis)
        original_budget = limiter_mod._tpm_budget
        limiter_mod._tpm_budget = budget
        try:
            for _ in range(400):
                clock.now += rng.uniform(0.2, 0.6)       # 平均 ~0.4s 一次 → 每分钟约 150 次
                assert bucket.try_reserve(rng.randint(20, 60), now=clock.now), (
                    f"seed={seed} t={clock.now:.1f}: 低于预算的负载被挡"
                )
        finally:
            limiter_mod._tpm_budget = original_budget


# ---------------------------------------------------------------------------
# 性质测试
# ---------------------------------------------------------------------------
class TestProperties:
    """随机到达 + 随机 token 估算：任意 60s 窗口内放行 token 之和 ≤ 预算。"""

    @pytest.mark.parametrize("seed", range(12))
    def test_any_60s_window_admitted_tokens_within_budget(self, seed):
        budget = 10_000
        rng = random.Random(seed)
        clock = FakeClock()
        redis = FakeRedis(clock)
        admitted: list[tuple[float, int]] = []  # (放行时刻, tokens)
        bucket = _BucketStub(redis)
        original_budget = limiter_mod._tpm_budget
        limiter_mod._tpm_budget = budget
        try:
            for _ in range(150):
                clock.now += rng.uniform(0, 20)        # 覆盖远超两分钟
                want = rng.choice([200, 700, 1_500, 4_000, 9_500])
                deadline = clock.now + 400.0            # 足够长：等到就放行
                while not bucket.try_reserve(want, now=clock.now):
                    if clock.now >= deadline:
                        break
                    clock.now += rng.uniform(0.25, 0.6)
                else:
                    admitted.append((clock.now, want))
        finally:
            limiter_mod._tpm_budget = original_budget

        assert admitted, "随机序列应至少放行一些请求"
        for t_i, _ in admitted:
            window_sum = sum(n for (t, n) in admitted if t_i <= t < t_i + 60)
            assert window_sum <= budget, (
                f"seed={seed}: 60s 窗口 @{t_i:.1f} 放行 {window_sum} > 预算 {budget}"
            )

    @pytest.mark.parametrize("seed", range(4))
    def test_fixed_window_would_burst_but_sliding_does_not(self, seed):
        """分钟交界：固定窗口可放 2x 预算，滑动窗口不可。"""
        budget = 10_000
        rng = random.Random(seed)
        clock = FakeClock(start=1_700_000_000.0 + 59.0)   # 本分钟第 59 秒
        redis = FakeRedis(clock)
        bucket = _BucketStub(redis)
        original_budget = limiter_mod._tpm_budget
        limiter_mod._tpm_budget = budget
        admitted = 0
        try:
            for _ in range(100):
                clock.now += rng.uniform(0.05, 0.3)        # 跨过分钟交界
                if bucket.try_reserve(1_000, now=clock.now):
                    admitted += 1_000
                if clock.now >= 1_700_000_000.0 + 59.0 + 30:
                    break
        finally:
            limiter_mod._tpm_budget = original_budget
        assert admitted <= budget


# ---------------------------------------------------------------------------
# 运行时预算覆盖（2026-12-11：TokenHub 配额 100 万 → 2000 万，预算支持热更新）
# ---------------------------------------------------------------------------
def _set_override(redis: FakeRedis, value, ex: int | None = None) -> None:
    redis.set(limiter_mod._budget_override_key(), str(value), ex=ex)


class TestBudgetOverride:
    """``<window_key>:budget`` 里的正整数从下一次预留起生效，不用重启 worker；读不出来的一律忽略。"""

    def test_override_key_is_passed_as_fourth_key(self, env):
        clock, redis = env
        assert limiter_mod.get_llm_rate_limiter().try_reserve(500) is True
        assert redis.last_eval_args[:4] == (
            limiter_mod._window_key, *limiter_mod._wait_queue_keys(), limiter_mod._budget_override_key(),
        )
        assert limiter_mod._budget_override_key() == limiter_mod._window_key + ":budget"

    def test_lua_reads_the_override_key_defensively(self):
        """覆盖键只能经 pcall 读：键被设成别的类型时 GET 报 WRONGTYPE，不能让整段脚本失败
        （脚本失败=这一次调用没被限流；假 Redis 测不到，真实 Redis 上由 verify 脚本验）。"""
        assert "redis.pcall('GET', KEYS[4])" in limiter_mod._reserve_lua
        assert "redis.call('GET', KEYS[4])" not in limiter_mod._reserve_lua

    def test_lower_budget_applies_from_the_next_reservation(self, env):
        clock, redis = env
        limiter = limiter_mod.get_llm_rate_limiter()
        assert limiter.try_reserve(9_000) is True                 # 环境变量预算 10k
        _set_override(redis, 4_000)
        assert limiter.try_reserve(500) is False                  # 窗口内已有 9k > 新预算 4k → 等
        clock.now += 61
        assert limiter.try_reserve(4_000) is True
        assert limiter.try_reserve(1) is False
        assert limiter.last_budget_applied == 4_000

    def test_higher_budget_applies_from_the_next_reservation(self, env):
        clock, redis = env
        limiter = limiter_mod.get_llm_rate_limiter()
        assert limiter.try_reserve(9_500) is True                 # 10k 预算下只剩 500
        _set_override(redis, 20_000)
        assert limiter.try_reserve(9_000) is True                 # 同一时刻按新预算放行
        assert limiter.try_reserve(1_500) is True                 # 20k 用满
        assert limiter.try_reserve(1) is False
        assert limiter.last_budget_applied == 20_000

    @pytest.mark.parametrize(
        "bad", ["abc", "0", "-5", "", "nan", "inf", "1e999", "12abc", "1,000", "１２３４５"],
    )
    def test_unreadable_override_is_ignored(self, env, bad):
        """设错只会「不生效」：预算仍是环境变量那份。0 / 负数若被当成预算，任何请求都会走
        「超过整份预算」直通；非法字符串若被当成 0 同理。"""
        clock, redis = env
        limiter = limiter_mod.get_llm_rate_limiter()
        _set_override(redis, bad)
        assert limiter.try_reserve(10_000) is True
        assert limiter.try_reserve(1) is False
        assert limiter.last_budget_applied == 10_000

    @pytest.mark.parametrize(
        "raw, expected",
        [("15000", 15_000), (" 16000 ", 16_000), ("1.7e4", 17_000), ("18000.9", 18_000), ("2e8", 200_000_000)],
    )
    def test_numeric_forms_are_floored(self, env, raw, expected):
        clock, redis = env
        limiter = limiter_mod.get_llm_rate_limiter()
        _set_override(redis, raw)
        assert limiter.try_reserve(500) is True
        assert limiter.last_budget_applied == expected

    def test_wrong_type_key_is_ignored(self, env):
        clock, redis = env
        limiter = limiter_mod.get_llm_rate_limiter()
        redis.zadd(limiter_mod._budget_override_key(), 0.0, "x")  # GET 报 WRONGTYPE，被 pcall 吃掉
        assert limiter.try_reserve(10_000) is True
        assert limiter.try_reserve(1) is False
        assert limiter.last_budget_applied == 10_000

    def test_delete_and_expiry_revert_to_env_budget(self, env):
        clock, redis = env
        limiter = limiter_mod.get_llm_rate_limiter()
        _set_override(redis, 20_000)
        assert limiter.try_reserve(15_000) is True
        redis.delete(limiter_mod._budget_override_key())
        clock.now += 61
        assert limiter.try_reserve(9_000) is True
        assert limiter.try_reserve(1_500) is False                 # 回到 10k
        assert limiter.last_budget_applied == 10_000

        clock.now += 61
        _set_override(redis, 30_000, ex=5)
        assert limiter.try_reserve(20_000) is True
        clock.now += 10                                           # 覆盖键过期
        assert limiter.try_reserve(20_000) is True                # 超过整份预算的单个请求照旧直通并计费
        assert limiter.last_budget_applied == 10_000
        assert limiter.try_reserve(1) is False

    async def test_queued_waiter_is_admitted_as_soon_as_budget_is_raised(self, env):
        """排队中的等待者不用等窗口滑出：预算一调大，下一次轮询就放行。"""
        clock, redis = env
        async with acquire_llm_rate_limit(estimated_tokens=10_000):
            pass
        t0 = clock.now
        waiter = asyncio.ensure_future(_acquire(3_000, timeout=300.0))
        await _settle()
        assert not waiter.done()
        assert len(_queued_waiters(redis)) == 1
        _set_override(redis, 20_000)
        await asyncio.wait_for(waiter, timeout=5)
        assert waiter.result() == 3_000
        assert clock.now - t0 < 60, "应在一两次轮询内放行，不是等窗口滑出"
        assert _queued_waiters(redis) == []

    async def test_timeout_and_wait_messages_name_the_budget_in_effect(self, env):
        clock, redis = env
        async with acquire_llm_rate_limit(estimated_tokens=10_000):
            pass
        _set_override(redis, 4_000)
        with pytest.raises(LLMRateLimitError) as excinfo:
            async with acquire_llm_rate_limit(estimated_tokens=1_000, timeout=2.0):
                pass
        assert str(excinfo.value) == (
            "LLM rate limit: timed out after 2s waiting for 1000 tokens in the 4000/min budget"
        )

    async def test_oversized_request_is_judged_against_the_override(self, env, caplog):
        clock, redis = env
        _set_override(redis, 50_000)
        async with acquire_llm_rate_limit(estimated_tokens=20_000):   # 低于生效预算 50k：常规放行、不告警
            pass
        async with acquire_llm_rate_limit(estimated_tokens=60_000):
            pass
        oversized = [r.getMessage() for r in caplog.records if "exceeds the whole TPM budget" in r.getMessage()]
        assert oversized == [
            "[LLMRateLimiter] request estimate 60000 exceeds the whole TPM budget 50000; sent unthrottled"
        ]

    async def test_budget_change_is_logged_once_per_process(self, env, caplog):
        """生效预算变了才记一行（运行时改预算要留痕；也是发布后核对各 worker 在用哪个预算的依据）。"""
        clock, redis = env
        caplog.set_level(logging.INFO, logger="backend.services.llm_rate_limiter")
        async with acquire_llm_rate_limit(estimated_tokens=100):
            pass
        async with acquire_llm_rate_limit(estimated_tokens=100):
            pass
        _set_override(redis, 50_000)
        async with acquire_llm_rate_limit(estimated_tokens=100):
            pass
        async with acquire_llm_rate_limit(estimated_tokens=100):
            pass
        assert [r.getMessage() for r in caplog.records if "TPM budget in effect" in r.getMessage()] == [
            "[LLMRateLimiter] TPM budget in effect: 10000/min (source: LLM_TPM_BUDGET)",
            "[LLMRateLimiter] TPM budget in effect: 50000/min (source: Redis key llm_tpm:window:budget)",
        ]

    async def test_steady_consumer_below_override_is_never_throttled(self, env):
        clock, redis = env
        _set_override(redis, 4_000)
        for _ in range(100):                     # 每 3s 预留 150（窗口内最多 21 笔 = 3,150 < 覆盖值 4k）
            clock.now += 3.0
            async with acquire_llm_rate_limit(estimated_tokens=150):
                pass
        assert clock.sleeps == [], "低于生效预算的稳定消费者不应有任何等待"

    @pytest.mark.parametrize("seed", range(6))
    def test_any_60s_window_within_the_override(self, seed):
        """随机负载下，覆盖值（6k，低于环境变量预算 10k）同样是硬上限：任意 60s 窗口放行量 ≤ 6k。"""
        rng = random.Random(seed)
        clock = FakeClock()
        redis = FakeRedis(clock)
        _set_override(redis, 6_000)
        admitted: list[tuple[float, int]] = []
        bucket = _BucketStub(redis)
        for _ in range(150):
            clock.now += rng.uniform(0, 20)
            want = rng.choice([200, 700, 1_500, 4_000, 5_500])
            deadline = clock.now + 400.0         # 足够长：等到就放行
            while not bucket.try_reserve(want, now=clock.now):
                if clock.now >= deadline:
                    break
                clock.now += rng.uniform(0.25, 0.6)
            else:
                admitted.append((clock.now, want))

        assert admitted, "随机序列应至少放行一些请求"
        assert bucket.last_budget_applied == 6_000
        for t_i, _ in admitted:
            window_sum = sum(n for (t, n) in admitted if t_i <= t < t_i + 60)
            assert window_sum <= 6_000, (
                f"seed={seed}: 60s 窗口 @{t_i:.1f} 放行 {window_sum} > 覆盖值 6000"
            )

    def test_default_budget_is_14m_for_the_20m_quota(self):
        """没设 LLM_TPM_BUDGET 时的新进程拿到默认预算 1400 万（配额 2000 万留约 30% 余量）。"""
        repo_root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(limiter_mod.__file__))))
        env = {k: v for k, v in os.environ.items() if k != "LLM_TPM_BUDGET"}
        env["PYTHONPATH"] = repo_root + os.pathsep + env.get("PYTHONPATH", "")
        out = subprocess.run(
            [sys.executable, "-c",
             "import backend.services.llm_rate_limiter as m; print(m._tpm_budget, m._budget_override_key())"],
            cwd=repo_root, env=env, capture_output=True, text=True, timeout=120,
        )
        assert out.returncode == 0, out.stderr[-800:]
        assert out.stdout.split() == ["14000000", "llm_tpm:window:budget"]


# ---------------------------------------------------------------------------
# 上游调用方集成（BidReviewAgent & MasterAgent）
# ---------------------------------------------------------------------------
class TestCallerIntegration:
    async def test_bid_review_agent_passes_wait_timeout_cancel_and_heartbeat(self, monkeypatch):
        """BidReviewAgent 包装层向限流器传配置超时、cancel_event 和心跳回调，且不将限流误计为 429。"""
        from backend.agent.bid_review_agent import BidReviewAgent

        captured: dict = {}

        class _SpyLimiter:
            def __init__(self, timeout=None, *, estimated_tokens=None, cancel_event=None, on_wait_tick=None):
                captured.update(
                    timeout=timeout,
                    estimated_tokens=estimated_tokens,
                    cancel_event=cancel_event,
                    on_wait_tick=on_wait_tick,
                )

            async def __aenter__(self):
                raise LLMRateLimitError("LLM rate limit: timed out after 360s")

            async def __aexit__(self, *exc):
                return False

        monkeypatch.setattr(limiter_mod, "acquire_llm_rate_limit", _SpyLimiter)

        with tempfile.NamedTemporaryFile(mode="w", suffix=".md", delete=False, encoding="utf-8") as f:
            f.write("# Test Rule\n检查规则")
            rule_path = f.name

        try:
            agent = BidReviewAgent(
                project_id="proj_1",
                tender_doc_path="/tmp/t.md",
                bid_doc_path="/tmp/b.md",
                user_id="user_1",
                rule_doc_path=rule_path,
                max_steps=5,
            )
            agent.llm_client = SimpleNamespace(generate=AsyncMock())
            recorded_429 = []
            agent._record_llm_429 = lambda *a, **kw: recorded_429.append((a, kw))
            agent._wrap_llm_generate()

            with pytest.raises(LLMRateLimitError):
                await agent.llm_client.generate(messages=[_Msg("user", "测试内容")])

            assert captured["timeout"] == limiter_mod.get_settings().llm_rate_limit_wait_timeout
            assert captured["cancel_event"] is agent.cancel_event
            assert captured["on_wait_tick"] == agent._update_heartbeat
            assert recorded_429 == [], "本地 TPM 排队耗尽不应误计为上游 429"
        finally:
            os.unlink(rule_path)

    async def test_master_agent_preserves_last_error_on_max_retries_exceeded(self, monkeypatch):
        """异常重试耗尽后，todo.error_message 保留最后一次真实错误原因，且保持 Max retries exceeded 前缀。"""
        from backend.agent.master.master_agent import MasterAgent
        import backend.agent.master.master_agent as master_mod

        class _FakeExecutor:
            def __init__(self, **kwargs):
                pass

            async def execute(self):
                return {
                    "success": False,
                    "error": "LLM rate limit: timed out after 360s waiting for 120000 tokens",
                    "findings": [],
                    "brain_capacity": 12.5,
                }

        monkeypatch.setattr(master_mod, "SubAgentExecutor", _FakeExecutor)

        status_updates: list[dict] = []

        class _FakeTodoService:
            async def update_todo_status(self, todo_id, status, **kwargs):
                status_updates.append({"todo_id": todo_id, "status": status, **kwargs})

            async def reset_todo_for_retry(self, todo_id, retry_count):
                pass

        agent = MasterAgent(
            project_id="proj_1",
            rule_library_path="/rules",
            tender_docs=[("t.md", "/tmp/t.md")],
            bid_docs=[("b.md", "/tmp/b.md")],
            user_id="user_1",
            max_retries=0,  # 首轮即耗尽重试，直接走失败写库分支
        )
        todo = SimpleNamespace(
            id="todo_d001",
            project_id="proj_1",
            rule_doc_path="/rules/D001.md",
            rule_doc_name="D001_业绩得分检查.md",
        )
        res = await agent._run_single_sub_agent(todo, _FakeTodoService())
        assert res["success"] is False
        assert res["error"].startswith("Max retries exceeded: LLM rate limit:")
        assert status_updates[-1]["status"] == "failed"
        assert status_updates[-1]["error_message"].startswith("Max retries exceeded: LLM rate limit:")


async def _acquire(tokens: int, *, timeout: float) -> int:
    async with acquire_llm_rate_limit(estimated_tokens=tokens, timeout=timeout):
        return tokens
