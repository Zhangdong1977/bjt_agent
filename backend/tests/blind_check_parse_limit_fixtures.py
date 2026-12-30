"""解析接口限频（任务 36）单测共用的替身：假 Redis 客户端、六个配置的替身、把这些装进限频模块的 Harness。

不连 Redis、不连库：假客户端只实现 ``eval``，按 ``_TAKE_LUA`` 的约定用内存字典模拟。
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

from backend.services import blind_check_parse_limiter as limiter

# 2023-11-14 22:13:20 UTC = 北京时间 2023-11-15 06:13:20：整分钟过去 20 秒，离下一个北京时间零点还有 64,000 秒
BASE_NOW = 1_700_000_000.0
SECONDS_UNTIL_BEIJING_MIDNIGHT = 64_000


class FakeRedis:
    """假 Redis 客户端：只实现 ``eval``，约定与 ``_TAKE_LUA`` 一致——

    KEYS 是各窗口的计数键；ARGV 前一半是与 KEYS 一一对应的上限，后一半是对应的 TTL（秒）。
    用内存字典模拟 INCR / EXPIRE / DECR，键到没到期按 ``now``（测试自己拨）判断。
    ``calls`` 记下每次调用收到的 (keys, args)，用来核对键名与参数；``fail_with`` 设了就每次都抛它。
    """

    def __init__(self):
        self.now = 0.0
        self.values: dict[str, int] = {}
        self.expires_at: dict[str, float] = {}
        self.calls: list[tuple[list[str], list[str]]] = []
        self.attempts = 0  # 收到几次调用（出错的那次也算）
        self.fail_with: BaseException | None = None

    def eval(self, script: str, numkeys: int, *keys_and_args: Any) -> list[int]:
        # Lua 改了，这里的模拟要跟着改（脚本连同注释一起比，宁可多跑一次也不要两边悄悄分叉）
        assert script.strip() == limiter._TAKE_LUA.strip(), "_TAKE_LUA changed: update FakeRedis.eval"
        self.attempts += 1
        if self.fail_with is not None:
            raise self.fail_with
        keys = [str(key) for key in keys_and_args[:numkeys]]
        args = [str(arg) for arg in keys_and_args[numkeys:]]
        self.calls.append((keys, args))
        counts: list[int] = []
        over = False
        for position, key in enumerate(keys):
            self._drop_expired(key)
            count = self.values.get(key, 0) + 1  # INCR
            self.values[key] = count
            if key not in self.expires_at:  # 还没有过期时间才补：EXPIRE
                self.expires_at[key] = self.now + int(args[len(keys) + position])
            counts.append(count)
            over = over or count > int(args[position])
        if over:
            for key in keys:  # 超限的这次不占额度：DECR
                self.values[key] -= 1
        return counts

    def _drop_expired(self, key: str) -> None:
        if key in self.expires_at and self.expires_at[key] <= self.now:
            self.values.pop(key, None)
            self.expires_at.pop(key, None)

    def ttl(self, key: str) -> float | None:
        """键还剩几秒过期；没有过期时间返回 None。"""
        self._drop_expired(key)
        return self.expires_at[key] - self.now if key in self.expires_at else None


def settings(**overrides: Any) -> SimpleNamespace:
    """六个配置的替身，默认值与 ``backend.config.Settings`` 相同；只改要改的那几个。"""
    values = {
        "blind_check_scheme_parse_limit_enabled": True,
        "blind_check_scheme_parse_per_minute": 10,
        "blind_check_scheme_parse_per_day": 200,
        "blind_check_scheme_doc_parse_limit_enabled": True,
        "blind_check_scheme_doc_parse_per_minute": 5,
        "blind_check_scheme_doc_parse_per_day": 50,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def user(user_id: str = "user-1") -> SimpleNamespace:
    """假登录用户：限频只用到 ``id``；解析接口记用量归属时还要读其余几个字段。"""
    return SimpleNamespace(
        id=user_id, username="张三", external_user_id=42, enterprise_name="某公司", interior_user=False
    )


class Harness:
    """把假 Redis、配置替身、可控时钟装进限频模块（``monkeypatch`` 在测试结束时自动还原）。"""

    def __init__(self, monkeypatch, **overrides: Any):
        self.fake = FakeRedis()
        self.settings = settings(**overrides)
        self.now = BASE_NOW          # 墙上时钟：算窗口用
        self.tick = 1000.0           # 单调时钟：算 Redis 故障后的冷却用
        self.store = limiter._RedisStore(client_factory=lambda: self.fake, monotonic=lambda: self.tick)
        monkeypatch.setattr(limiter, "_store", self.store)
        monkeypatch.setattr(limiter, "get_settings", lambda: self.settings)
        monkeypatch.setattr(limiter, "_now", lambda: self.now)

    def advance(self, seconds: float) -> None:
        self.now += seconds
        self.tick += seconds

    def check(self, endpoint: str = limiter.PARSE, user_id: str = "user-1") -> limiter.Decision:
        """走一遍入口 ``check_parse_rate_limit``（同步跑一次事件循环）。"""
        self.fake.now = self.now
        return asyncio.run(limiter.check_parse_rate_limit(endpoint, user_id))

    def check_many(self, times: int, endpoint: str = limiter.PARSE, user_id: str = "user-1") -> list[limiter.Decision]:
        """连着走 ``times`` 遍入口，同一个事件循环里（省得每遍起一个线程池）。"""
        self.fake.now = self.now

        async def run() -> list[limiter.Decision]:
            return [await limiter.check_parse_rate_limit(endpoint, user_id) for _ in range(times)]

        return asyncio.run(run())

    def count(self, window: str, endpoint: str = limiter.PARSE, user_id: str = "user-1") -> int:
        """某个窗口此刻记在 Redis 里的次数（键名按入口的算法重新算一遍）。"""
        self.fake.now = self.now
        return self.fake.values.get(self.key(window, endpoint, user_id), 0)

    def key(self, window: str, endpoint: str = limiter.PARSE, user_id: str = "user-1") -> str:
        limit = limiter.limits_from_settings(self.settings)[endpoint]
        return next(item for item in limit.windows if item.name == window).key(endpoint, user_id, self.now)
