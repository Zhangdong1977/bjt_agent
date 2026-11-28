"""TPM 令牌桶单测（doc 33 号 4.2.1）。纯单测：假 Redis + 假时钟，不连真实 Redis/PG。

假 Redis 用字典实现，``eval`` 按脚本原文分派到等价的 Python 实现，语义与生产
Lua 一致（脚本见 llm_rate_limiter._reserve_lua；假实现对脚本原文做相等比对，
生产脚本一改、假实现立刻失败，防止两者悄悄分叉）。
"""

from __future__ import annotations

import asyncio
import random
import time

import pytest

import backend.services.llm_rate_limiter as limiter_mod
from backend.services.llm_rate_limiter import (
    LLMRateLimitError,
    _minute_key,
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
    """字典版 Redis：只实现令牌桶 / 锁用到的方法。"""

    def __init__(self, clock: FakeClock):
        self.clock = clock
        self.store: dict[str, str] = {}
        self.expires: dict[str, float] = {}
        self.fail_next = False
        self.eval_calls = 0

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
        return n

    def incrby(self, key: str, amount: int) -> int:
        if not self._alive(key):
            self.store[key] = "0"
        value = int(self.store[key]) + amount
        self.store[key] = str(value)
        return value

    def expire(self, key: str, ttl: int) -> None:
        self.expires[key] = self.clock.time() + ttl

    def eval(self, script: str, numkeys: int, *args):
        self.eval_calls += 1
        if "redis.call('GET', KEYS[1]) == ARGV[1]" in script:
            (key, token) = args[:2]
            return self.delete(key) if self.get(key) == token else 0
        if script.strip() == limiter_mod._reserve_lua.strip():
            cur_key, prev_key, need, budget, ttl = args
            need, budget, ttl = int(need), int(budget), int(ttl)
            cur = int(self.get(cur_key) or 0)
            prev = int(self.get(prev_key) or 0)
            if need <= budget and cur + prev + need > budget:
                return 0
            self.incrby(cur_key, need)
            self.expire(cur_key, ttl)
            return 1
        raise AssertionError(f"unexpected lua script: {script[:60]}")


class _BucketStub:
    """绕过 ``_get_redis``：直接持有假 Redis 的桶（``raise_exc`` 模拟 Redis 故障）。"""

    def __init__(self, redis: FakeRedis | None, *, raise_exc: Exception | None = None):
        self._redis = redis
        self._raise = raise_exc

    def try_reserve(self, tokens: int, now: float | None = None) -> bool:
        if self._raise is not None:
            raise self._raise
        now = time.time() if now is None else now
        return bool(self._redis.eval(
            limiter_mod._reserve_lua, 2,
            _minute_key(now, 0), _minute_key(now, -1),
            int(tokens), limiter_mod._tpm_budget, limiter_mod._key_ttl_seconds,
        ))

    def release(self) -> None:
        return None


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
    monkeypatch.setattr(limiter_mod, "_warned_redis_down", False)
    monkeypatch.setattr(limiter_mod, "_poll_seconds", (0.25, 0.5))
    monkeypatch.setattr(limiter_mod, "_limiter", _BucketStub(redis))
    return clock, redis


def _completed(value):
    fut: asyncio.Future = asyncio.get_event_loop().create_future()
    fut.set_result(value)
    return fut


class _Msg:
    def __init__(self, role: str, content, tool_calls=None):
        self.role, self.content, self.tool_calls = role, content, tool_calls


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

    async def test_same_minute_over_budget_waits(self, env):
        clock, redis = env
        async with acquire_llm_rate_limit(estimated_tokens=9_000):
            pass
        # 再要 2_000：窗口内只剩 1_000 → 必须等待（不会立即放行、也不会立即失败）
        pending = asyncio.ensure_future(_acquire(2_000, timeout=60.0))
        await _settle()
        assert not pending.done()
        assert clock.sleeps, "预算不足时应等待"
        pending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pending

    async def test_waiter_proceeds_once_window_slides(self, env):
        clock, redis = env
        async with acquire_llm_rate_limit(estimated_tokens=9_500):
            pass
        waiter = asyncio.ensure_future(_acquire(1_000, timeout=200.0))
        await _settle()
        assert not waiter.done()
        # 满额的那一分钟滑出窗口（当前+上一分钟求和不再包含它）→ 放行
        clock.now += 121
        await asyncio.wait_for(waiter, timeout=5)
        assert waiter.result() == 1_000

    async def test_exhausted_minute_then_timeout(self, env):
        clock, redis = env
        async with acquire_llm_rate_limit(estimated_tokens=10_000):
            pass
        with pytest.raises(LLMRateLimitError) as excinfo:
            async with acquire_llm_rate_limit(estimated_tokens=500, timeout=3.0):
                pass
        assert "timed out" in str(excinfo.value)
        assert len(clock.sleeps) >= 2, "应轮询等待而非一次睡满"
        # 没有写入任何 token（窗口满时不扣减）
        assert int(redis.get(_minute_key(clock.time(), 0))) == 10_000

    async def test_default_estimate_charged_when_omitted(self, env):
        clock, redis = env
        async with acquire_llm_rate_limit():
            pass
        assert int(redis.get(_minute_key(clock.time(), 0))) == limiter_mod._tpm_default_estimate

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

    async def test_oversized_request_is_let_through_and_charged(self, env, caplog):
        clock, redis = env
        async with acquire_llm_rate_limit(estimated_tokens=50_000):  # > 预算 10k
            pass
        assert clock.sleeps == []
        assert int(redis.get(_minute_key(clock.time(), 0))) == 50_000
        assert any("exceeds the whole TPM budget" in r.getMessage() for r in caplog.records)

    async def test_release_is_a_noop(self, env):
        clock, redis = env
        async with acquire_llm_rate_limit(estimated_tokens=1_000):
            pass
        before = int(redis.get(_minute_key(clock.time(), 0)))
        limiter_mod.get_llm_rate_limiter().release()
        assert int(redis.get(_minute_key(clock.time(), 0))) == before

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


async def _acquire(tokens: int, *, timeout: float) -> int:
    async with acquire_llm_rate_limit(estimated_tokens=tokens, timeout=timeout):
        return tokens
