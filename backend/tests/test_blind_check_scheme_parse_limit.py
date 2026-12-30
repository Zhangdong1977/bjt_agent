"""解析接口限频（任务 36）：窗口、键、判定、Redis 故障降级、配置。

全程用假 Redis（``blind_check_parse_limit_fixtures.FakeRedis``），不连库、不连 Redis。
接口层面的 429（文案、Retry-After、模型没被调、未登录不计数）在 test_blind_check_scheme_parse_limit_routes.py。
"""

from __future__ import annotations

import asyncio
import datetime as dt
import logging
import time
from pathlib import Path

import pytest
import redis

from backend.config import Settings
from backend.services import blind_check_parse_limiter as limiter
from backend.tests import blind_check_parse_limit_fixtures as fx

pytestmark = pytest.mark.unit

LOGGER = "backend.services.blind_check_parse_limiter"
BEIJING = dt.timezone(dt.timedelta(hours=8))
T, F = True, False


@pytest.fixture
def harness(monkeypatch) -> fx.Harness:
    return fx.Harness(monkeypatch)


def allowed(decisions) -> list[bool]:
    return [decision.allowed for decision in decisions]


# ---------------------------------------------------------------------------
# 纯逻辑：窗口对齐、剩余秒数、键
# ---------------------------------------------------------------------------

def test_minute_window_is_aligned_to_the_clock():
    window = limiter.Window(limiter.MINUTE, limiter.MINUTE_SECONDS, 10)
    start = fx.BASE_NOW - 20  # 22:13:00 整

    assert dt.datetime.fromtimestamp(start, dt.timezone.utc).second == 0
    assert window.index(start) == window.index(start + 59.999) == int(start // 60)
    assert window.ends_at(start) == start + 60
    # 离窗口结束还差几秒：向上取整，至少 1
    assert [window.retry_after(start + gone) for gone in (0, 20, 39.0001, 59.5, 59.999)] == [60, 40, 21, 1, 1]
    assert window.index(start + 60) == window.index(start) + 1  # 下一分钟是下一个窗口


def test_day_window_is_the_beijing_calendar_day_not_a_rolling_24_hours():
    window = limiter.Window(limiter.DAY, limiter.DAY_SECONDS, 50, limiter.BEIJING_OFFSET_SECONDS)
    now = fx.BASE_NOW  # 北京时间 2023-11-15 06:13:20
    end = window.ends_at(now)

    assert dt.datetime.fromtimestamp(now, BEIJING).strftime("%Y-%m-%d %H:%M:%S") == "2023-11-15 06:13:20"
    assert dt.datetime.fromtimestamp(end, BEIJING).time() == dt.time(0, 0)  # 北京时间零点刷新
    assert dt.datetime.fromtimestamp(end, BEIJING).strftime("%Y-%m-%d %H:%M:%S") == "2023-11-16 00:00:00"
    assert dt.datetime.fromtimestamp(end - 1, BEIJING).date() == dt.datetime.fromtimestamp(now, BEIJING).date()
    assert end - now == fx.SECONDS_UNTIL_BEIJING_MIDNIGHT == 17 * 3600 + 46 * 60 + 40
    assert window.retry_after(now) == fx.SECONDS_UNTIL_BEIJING_MIDNIGHT
    assert window.retry_after(end - 0.001) == 1
    assert window.index(end) == window.index(now) + 1
    # 北京时间 23:00 与 06:13 在同一个天窗里；按 UTC 零点对齐的话会在早上 8 点就换成新窗口
    assert window.index(now + fx.SECONDS_UNTIL_BEIJING_MIDNIGHT - 3600) == window.index(now)
    assert window.retry_after(now + fx.SECONDS_UNTIL_BEIJING_MIDNIGHT - 3600) == 3600


def test_key_names_the_endpoint_the_user_the_window_and_its_index():
    minute = limiter.Window(limiter.MINUTE, limiter.MINUTE_SECONDS, 10)
    day = limiter.Window(limiter.DAY, limiter.DAY_SECONDS, 2, limiter.BEIJING_OFFSET_SECONDS)
    key = minute.key("parse", "u1", fx.BASE_NOW)

    assert key.startswith("blind_parse_limit:parse:u1:minute:")
    others = {
        minute.key("parse_document", "u1", fx.BASE_NOW),  # 另一个接口
        minute.key("parse", "u2", fx.BASE_NOW),  # 另一个用户
        day.key("parse", "u1", fx.BASE_NOW),  # 另一个窗口
        minute.key("parse", "u1", fx.BASE_NOW + limiter.MINUTE_SECONDS),  # 下一个窗口
    }
    assert key not in others and len(others) == 4
    assert minute.key("parse", "u1", fx.BASE_NOW + 30) == key  # 同一个窗口里键不变


# ---------------------------------------------------------------------------
# 纯逻辑：判定
# ---------------------------------------------------------------------------

def test_decide_goes_by_the_first_limit_reached_and_takes_the_longer_wait_when_both_are_over():
    minute = limiter.Window(limiter.MINUTE, limiter.MINUTE_SECONDS, 2)
    day = limiter.Window(limiter.DAY, limiter.DAY_SECONDS, 3, limiter.BEIJING_OFFSET_SECONDS)
    windows = (minute, day)

    assert limiter.decide(windows, {"minute": 2, "day": 3}, fx.BASE_NOW) == limiter.ALLOWED  # 正好到上限还放行

    over_minute = limiter.decide(windows, {"minute": 3, "day": 2}, fx.BASE_NOW)
    assert (over_minute.allowed, over_minute.window, over_minute.count) == (False, limiter.MINUTE, 3)
    assert over_minute.retry_after == minute.retry_after(fx.BASE_NOW) == 40

    over_day = limiter.decide(windows, {"minute": 1, "day": 4}, fx.BASE_NOW)
    assert (over_day.allowed, over_day.window, over_day.count) == (False, limiter.DAY, 4)
    assert over_day.retry_after == fx.SECONDS_UNTIL_BEIJING_MIDNIGHT

    both = limiter.decide(windows, {"minute": 3, "day": 4}, fx.BASE_NOW)
    # 两个窗口都松开才会放行：报要等得久的那个，不然用户按提示等完还被拒
    assert (both.allowed, both.window, both.retry_after) == (False, limiter.DAY, fx.SECONDS_UNTIL_BEIJING_MIDNIGHT)


# ---------------------------------------------------------------------------
# 入口 + 真 _RedisStore + 假 Redis：计数语义
# ---------------------------------------------------------------------------

def windows_of(harness: fx.Harness, endpoint: str) -> tuple[limiter.Window, ...]:
    return limiter.limits_from_settings(harness.settings)[endpoint].windows


def test_the_nth_plus_one_request_in_a_minute_is_refused(monkeypatch):
    harness = fx.Harness(monkeypatch, blind_check_scheme_parse_per_minute=3, blind_check_scheme_parse_per_day=100)

    decisions = harness.check_many(5)

    assert allowed(decisions) == [T, T, T, F, F]
    refusal = decisions[3]
    assert (refusal.window, refusal.count, refusal.retry_after) == (limiter.MINUTE, 4, 40)
    # 被拒的请求不留在计数里：两个窗口都停在实际放行的次数上
    assert (harness.count(limiter.MINUTE), harness.count(limiter.DAY)) == (3, 3)


def test_access_comes_back_when_the_minute_rolls_over(monkeypatch):
    harness = fx.Harness(monkeypatch, blind_check_scheme_parse_per_minute=3)

    assert allowed(harness.check_many(4)) == [T, T, T, F]
    harness.advance(30)  # 还在这一分钟里
    assert harness.check().allowed is F
    harness.advance(10)  # 下一分钟：换了窗口、换了键，从头数
    assert harness.check().allowed is T
    assert harness.count(limiter.MINUTE) == 1
    assert harness.count(limiter.DAY) == 4  # 天窗照旧累计


def test_the_daily_cap_keeps_refusing_until_beijing_midnight(monkeypatch):
    harness = fx.Harness(monkeypatch, blind_check_scheme_parse_per_minute=1000, blind_check_scheme_parse_per_day=2)

    decisions = harness.check_many(4)

    assert allowed(decisions) == [T, T, F, F]
    assert (decisions[2].window, decisions[2].count) == (limiter.DAY, 3)
    assert decisions[2].retry_after == fx.SECONDS_UNTIL_BEIJING_MIDNIGHT  # 「操作过于频繁，请 64000 秒后再试」
    harness.advance(60)
    assert harness.check().window == limiter.DAY  # 分钟窗刷新也没用：天窗到了
    harness.advance(fx.SECONDS_UNTIL_BEIJING_MIDNIGHT - 60 - 1)
    assert harness.check().allowed is F  # 离零点还差 1 秒
    harness.advance(1)
    assert harness.check().allowed is T  # 北京时间零点：新的一天


def test_refused_requests_do_not_eat_into_the_daily_allowance(monkeypatch):
    harness = fx.Harness(monkeypatch, blind_check_scheme_parse_per_minute=2, blind_check_scheme_parse_per_day=3)

    assert allowed(harness.check_many(6)) == [T, T, F, F, F, F]
    assert harness.count(limiter.DAY) == 2  # 被分钟窗拒掉的 4 次没有算进天窗
    harness.advance(60)
    assert harness.check().allowed is T and harness.count(limiter.DAY) == 3
    harness.advance(60)
    assert harness.check().window == limiter.DAY  # 天窗的 3 次用完了


def test_the_two_endpoints_do_not_share_a_counter(monkeypatch):
    harness = fx.Harness(monkeypatch)

    assert allowed(harness.check_many(6, limiter.PARSE_DOCUMENT)) == [T, T, T, T, T, F]  # 上传：5 次 / 分钟
    assert allowed(harness.check_many(10, limiter.PARSE)) == [T] * 10  # 粘贴解析有自己的计数（10 次 / 分钟）
    assert harness.check(limiter.PARSE).window == limiter.MINUTE  # 第 11 次


def test_one_user_being_limited_does_not_affect_another(monkeypatch):
    harness = fx.Harness(monkeypatch, blind_check_scheme_parse_per_minute=2)

    assert allowed(harness.check_many(3, user_id="user-1")) == [T, T, F]
    assert allowed(harness.check_many(2, user_id="user-2")) == [T, T]
    assert harness.check("parse", "user-2").window == limiter.MINUTE
    assert harness.check(limiter.PARSE_DOCUMENT, "user-1").allowed is T  # user-1 只是粘贴解析被限


def test_the_store_hands_the_script_one_key_per_window_then_the_limits_then_the_ttl(monkeypatch):
    harness = fx.Harness(monkeypatch)
    minute, day = windows_of(harness, limiter.PARSE)

    harness.check(limiter.PARSE, "user-1")

    assert harness.fake.calls == [
        (
            [minute.key(limiter.PARSE, "user-1", fx.BASE_NOW), day.key(limiter.PARSE, "user-1", fx.BASE_NOW)],
            [str(minute.limit), str(day.limit), str(minute.ttl()), str(day.ttl())],  # 10, 200, 120, 86460
        )
    ]
    assert (minute.ttl(), day.ttl()) == (120, 86_460)


def test_counters_are_created_with_an_expiry_that_is_not_pushed_back(monkeypatch):
    harness = fx.Harness(monkeypatch)
    minute, day = windows_of(harness, limiter.PARSE)

    harness.check()
    harness.advance(30)
    harness.check()

    # 窗口内第一次计数时定的过期时刻不往后挪：键最晚在「窗口结束 + 一分钟」之后消失
    assert harness.fake.ttl(minute.key(limiter.PARSE, "user-1", fx.BASE_NOW)) == 120 - 30
    assert harness.fake.ttl(day.key(limiter.PARSE, "user-1", fx.BASE_NOW)) == 86_460 - 30
    assert min(minute.ttl() - limiter.MINUTE_SECONDS, day.ttl() - limiter.DAY_SECONDS) == limiter.KEY_TTL_MARGIN_SECONDS


# ---------------------------------------------------------------------------
# 配置：默认值、环境变量、0 / 负数 = 关闭该窗、开关
# ---------------------------------------------------------------------------

# (Settings 字段, 环境变量, .env.example 里登记的值)
CONFIG = (
    ("blind_check_scheme_parse_limit_enabled", "BLIND_CHECK_SCHEME_PARSE_LIMIT_ENABLED", "true"),
    ("blind_check_scheme_parse_per_minute", "BLIND_CHECK_SCHEME_PARSE_PER_MINUTE", "10"),
    ("blind_check_scheme_parse_per_day", "BLIND_CHECK_SCHEME_PARSE_PER_DAY", "200"),
    ("blind_check_scheme_doc_parse_limit_enabled", "BLIND_CHECK_SCHEME_DOC_PARSE_LIMIT_ENABLED", "true"),
    ("blind_check_scheme_doc_parse_per_minute", "BLIND_CHECK_SCHEME_DOC_PARSE_PER_MINUTE", "5"),
    ("blind_check_scheme_doc_parse_per_day", "BLIND_CHECK_SCHEME_DOC_PARSE_PER_DAY", "50"),
)


def _settings_from_environment(monkeypatch) -> Settings:
    for _, name, _ in CONFIG:
        monkeypatch.delenv(name, raising=False)
    return Settings(_env_file=None)


def test_defaults_are_the_numbers_agreed_on_and_env_example_registers_them(monkeypatch):
    settings = _settings_from_environment(monkeypatch)
    limits = limiter.limits_from_settings(settings)

    def shape(limit: limiter.EndpointLimit):
        return limit.enabled, [(window.name, window.limit) for window in limit.windows]

    assert {name: shape(limit) for name, limit in limits.items()} == {
        "parse": (True, [("minute", 10), ("day", 200)]),
        "parse_document": (True, [("minute", 5), ("day", 50)]),
    }
    # 默认值与 .env.example 登记的是同一组数（两个接口各自的开关与数值分开配）
    example = (Path(limiter.__file__).resolve().parents[1] / ".env.example").read_text(encoding="utf-8")
    for field, name, value in CONFIG:
        assert f"\n{name}={value}\n" in example, name
        raw = getattr(settings, field)
        assert str(raw).lower() == value, (name, raw)


def test_every_switch_and_number_comes_from_its_own_environment_variable(monkeypatch):
    for name, value in (
        ("BLIND_CHECK_SCHEME_PARSE_LIMIT_ENABLED", "false"),
        ("BLIND_CHECK_SCHEME_PARSE_PER_MINUTE", "11"),
        ("BLIND_CHECK_SCHEME_PARSE_PER_DAY", "201"),
        ("BLIND_CHECK_SCHEME_DOC_PARSE_LIMIT_ENABLED", "false"),
        ("BLIND_CHECK_SCHEME_DOC_PARSE_PER_MINUTE", "6"),
        ("BLIND_CHECK_SCHEME_DOC_PARSE_PER_DAY", "51"),
    ):
        monkeypatch.setenv(name, value)
    limits = limiter.limits_from_settings(Settings(_env_file=None))

    assert limits["parse"].enabled is False
    assert [window.limit for window in limits["parse"].windows] == [11, 201]
    assert limits["parse_document"].enabled is False
    assert [window.limit for window in limits["parse_document"].windows] == [6, 51]


@pytest.mark.parametrize("value", [0, -1])
def test_a_limit_of_zero_or_less_turns_that_window_off(monkeypatch, value):
    minute_off = fx.Harness(monkeypatch, blind_check_scheme_parse_per_minute=value)
    day = windows_of(minute_off, limiter.PARSE)[1]

    assert allowed(minute_off.check_many(50)) == [T] * 50  # 分钟窗不再拦
    assert minute_off.fake.calls[0] == ([day.key(limiter.PARSE, "user-1", fx.BASE_NOW)], ["200", "86460"])  # 只剩天窗

    day_off = fx.Harness(monkeypatch, blind_check_scheme_parse_per_day=value)
    minute = windows_of(day_off, limiter.PARSE)[0]

    assert allowed(day_off.check_many(30)) == [T] * 10 + [F] * 20  # 天窗关了，分钟窗照拦
    assert day_off.fake.calls[0] == ([minute.key(limiter.PARSE, "user-1", fx.BASE_NOW)], ["10", "120"])


@pytest.mark.parametrize(
    "overrides",
    [
        {"blind_check_scheme_parse_per_minute": 0, "blind_check_scheme_parse_per_day": 0},  # 两窗都关
        {"blind_check_scheme_parse_per_minute": 0, "blind_check_scheme_parse_per_day": -3},
        {"blind_check_scheme_parse_limit_enabled": False},  # 接口开关关
    ],
)
def test_nothing_touches_redis_when_the_endpoint_is_switched_off_or_both_windows_are(monkeypatch, overrides):
    harness = fx.Harness(monkeypatch, **overrides)

    assert allowed(harness.check_many(3)) == [T, T, T]
    assert harness.fake.attempts == 0
    # 另一个接口不受影响，照常计数
    assert allowed(harness.check_many(6, limiter.PARSE_DOCUMENT)) == [T, T, T, T, T, F]
    assert harness.fake.attempts == 6


def test_the_real_client_waits_for_a_free_connection_instead_of_failing_when_the_pool_is_busy():
    """不连 Redis，只看建出来的客户端。连接池一满就抛错的话，抛的错会被当成 Redis 故障放行并进入冷却——
    刷量的人一波并发（比连接池大）就能把限频关掉 30 秒；所以要用阻塞式的池，等一会儿。"""
    pool = limiter._RedisStore(redis_url="redis://127.0.0.1:1/0")._get_client().connection_pool

    assert isinstance(pool, redis.BlockingConnectionPool)
    assert pool.max_connections == limiter._REDIS_MAX_CONNECTIONS
    assert pool.timeout == limiter._REDIS_POOL_WAIT_SECONDS < limiter._REDIS_CALL_TIMEOUT_SECONDS
    assert pool.connection_kwargs["socket_timeout"] == pool.connection_kwargs["socket_connect_timeout"] == 1.0
    assert pool.connection_kwargs["decode_responses"] is True


# ---------------------------------------------------------------------------
# Redis 不可用：放行 + ERROR 日志 + 冷却
# ---------------------------------------------------------------------------

def error_messages(caplog) -> list[str]:
    return [record.getMessage() for record in caplog.records if record.levelno >= logging.ERROR]


def test_redis_failure_lets_the_request_through_and_logs_who_it_was(harness, caplog):
    harness.fake.fail_with = ConnectionError("Error 111 connecting to 10.0.0.1:6379. Connection refused.")

    with caplog.at_level(logging.DEBUG, logger=LOGGER):
        decision = harness.check(limiter.PARSE_DOCUMENT, "user-9")

    assert decision == limiter.ALLOWED
    [message] = error_messages(caplog)
    assert "endpoint=parse_document" in message and "user_id=user-9" in message  # 接口名 + 用户 id
    assert "Connection refused" in message and "ConnectionError" in message  # 原因看得出
    assert harness.store.degraded() is True
    # 放行的请求不该留下一行像「已限频」的日志
    assert not [record for record in caplog.records if "已限频" in record.getMessage()]


def test_redis_failures_are_tried_once_per_cooldown_logged_once_and_tried_again_after_it(harness, caplog):
    harness.fake.fail_with = ConnectionError("down")

    with caplog.at_level(logging.DEBUG, logger=LOGGER):
        assert harness.check_many(20) == [limiter.ALLOWED] * 20
        assert harness.fake.attempts == 1  # 冷却期内不再试 Redis：故障期间每个请求都白等一次连接超时
        assert len(error_messages(caplog)) == 1

        harness.advance(limiter.DEGRADED_COOLDOWN_SECONDS + 1)
        assert harness.check() == limiter.ALLOWED  # 冷却结束又试了一次，还是坏的
        assert harness.fake.attempts == 2 and len(error_messages(caplog)) == 2

        harness.fake.fail_with = None  # Redis 恢复
        harness.advance(limiter.DEGRADED_COOLDOWN_SECONDS + 1)
        assert harness.check().allowed is T
        assert harness.store.degraded() is False and harness.count(limiter.MINUTE) == 1  # 恢复后照常计数


def test_an_unconfigured_redis_address_passes_and_is_logged(monkeypatch, caplog):
    monkeypatch.setattr(limiter, "_store", limiter._RedisStore(redis_url=lambda: ""))
    monkeypatch.setattr(limiter, "get_settings", lambda: fx.settings())

    with caplog.at_level(logging.DEBUG, logger=LOGGER):
        decision = asyncio.run(limiter.check_parse_rate_limit(limiter.PARSE, "user-1"))

    assert decision == limiter.ALLOWED
    [message] = error_messages(caplog)
    assert "redis_url is not configured" in message and "user_id=user-1" in message


def test_a_redis_call_that_hangs_gives_up_after_the_call_timeout_and_lets_the_request_through(monkeypatch, caplog):
    harness = fx.Harness(monkeypatch)
    monkeypatch.setattr(limiter, "_REDIS_CALL_TIMEOUT_SECONDS", 0.05)

    async def hang(function, *args, **kwargs):
        await asyncio.sleep(30)

    monkeypatch.setattr(limiter, "_to_thread", hang)
    with caplog.at_level(logging.DEBUG, logger=LOGGER):
        started = time.perf_counter()
        decision = harness.check()

    assert decision == limiter.ALLOWED
    assert time.perf_counter() - started < 5  # 没有陪着 Redis 干等
    assert harness.store.degraded() is True
    assert "TimeoutError" in error_messages(caplog)[0]


def test_a_refused_request_leaves_a_log_line_for_support(monkeypatch, caplog):
    harness = fx.Harness(monkeypatch, blind_check_scheme_parse_per_minute=1)

    with caplog.at_level(logging.WARNING, logger=LOGGER):
        decisions = harness.check_many(2)

    refusal = decisions[1]
    assert (refusal.allowed, refusal.window, refusal.count) == (F, limiter.MINUTE, 2)
    [line] = [record.getMessage() for record in caplog.records if record.levelno == logging.WARNING]
    for part in ("endpoint=parse", "user_id=user-1", "window=minute", "count=2", f"retry_after={refusal.retry_after}s"):
        assert part in line, part
    assert not error_messages(caplog)  # 限频命中不是故障，不记 ERROR
