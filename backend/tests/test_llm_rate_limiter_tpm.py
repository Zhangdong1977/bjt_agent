"""TPM 令牌桶单测（doc 33 号 4.2.1）。纯单测：假 Redis + 假时钟，不连真实 Redis/PG。

假 Redis 用字典实现（含 ZSET），``eval`` 按脚本原文分派到等价的 Python 实现，语义与生产
Lua 一致（脚本见 llm_rate_limiter._reserve_lua；假实现对脚本原文做相等比对，
生产脚本一改、假实现立刻失败，防止两者悄悄分叉）。测试桩直接继承生产的 ``_TokenBucket``，
只把 ``_get_redis`` 换成假 Redis——``try_reserve`` 走的是生产代码。

2026-11-29 补：除了「安全」（任意 60s 窗口放行量 ≤ 预算），还必须有「活性」——低于预算的
稳定消费者不能被限流。第一版实现把上一分钟与本分钟的用量之和跟预算比（两分钟共用一分钟
预算），安全性质全过，却在预发布把单个审查任务每分钟卡住 45 秒。
"""

from __future__ import annotations

import asyncio
import random
import time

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
    """字典版 Redis：只实现令牌桶 / 锁用到的方法。"""

    def __init__(self, clock: FakeClock):
        self.clock = clock
        self.store: dict[str, str] = {}
        self.expires: dict[str, float] = {}
        self.fail_next = False
        self.eval_calls = 0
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
        return n

    def incrby(self, key: str, amount: int) -> int:
        if not self._alive(key):
            self.store[key] = "0"
        value = int(self.store[key]) + amount
        self.store[key] = str(value)
        return value

    def expire(self, key: str, ttl: int) -> None:
        self.expires[key] = self.clock.time() + ttl

    # ---- ZSET（滑动窗口用的那一个 key）----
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

    def zadd(self, key: str, score: float, *members: str) -> int:
        if not self._alive(key):
            self.store[key] = "ZSET"
            self.expires[key] = float("inf")
            self.zsets[key] = {}
        for m in members:
            self.zsets[key][m] = float(score)
        return len(members)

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
        if "redis.call('GET', KEYS[1]) == ARGV[1]" in script:
            (key, token) = args[:2]
            return self.delete(key) if self.get(key) == token else 0
        if script.strip() == limiter_mod._reserve_lua.strip():
            key, need, budget, now_ms, window_ms, ttl, member = args
            need, budget, now_ms, window_ms, ttl = (int(x) for x in (need, budget, now_ms, window_ms, ttl))
            self.zremrangebyscore(key, "-inf", f"({now_ms - window_ms}")     # 开区间：严格早于 now-60s 的才释放
            total = sum(int(m.rsplit(":", 1)[1]) for m in self.zrange(key, 0, -1))
            if need <= budget and total + need > budget:
                return 0
            self.zadd(key, now_ms, member)
            self.expire(key, ttl)
            return 1
        raise AssertionError(f"unexpected lua script: {script[:60]}")


def _window_tokens(redis: FakeRedis) -> int:
    """窗口 ZSET 里全部条目的 token 之和（测试断言用）。"""
    return sum(int(m.rsplit(":", 1)[1]) for m in redis.zrange(limiter_mod._window_key, 0, -1))


class _BucketStub(limiter_mod._TokenBucket):
    """生产的 ``_TokenBucket``，只把 ``_get_redis`` 换成假 Redis（``raise_exc`` 模拟 Redis 故障）。

    ``try_reserve`` 不在这里重写——它就是生产代码。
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
        # 满额的那笔预留满 60s 滑出窗口 → 放行（不用等到分钟交界：窗口按时间戳算，不按自然分钟）
        clock.now += 61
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
        assert _window_tokens(redis) == 10_000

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


async def _acquire(tokens: int, *, timeout: float) -> int:
    async with acquire_llm_rate_limit(estimated_tokens=tokens, timeout=timeout):
        return tokens
