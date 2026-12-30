"""暗标检查方案解析接口的按用户限频（任务 36）。

``POST /blind-check/scheme/parse``（粘贴解析，每次 1 次模型调用、约 1.8 万 token）与
``POST /blind-check/scheme/parse-document``（上传要求文档解析，单次最多 8 次调用）不扣积分，
不限频就能被脚本刷量把模型额度烧光。本模块按登录用户 id 给两个接口各记一个分钟窗、一个天窗；
只管这两个要调模型的接口，validate / catalog / 官方方案的只读接口不经过这里。

口径（2026-12-17 定的默认值，要改只改配置）：

- 固定窗口：键里带窗口起点，窗口一过那个键就再也不会被读到（另有 TTL 兜底，不用清理）。
  分钟窗按整分钟对齐；天窗按**北京时间自然日**对齐（与未充值用户每日免费次数是同一个「自然日」口径），
  零点刷新，不是从第一次调用起算的 24 小时。
- 两个窗口在一次 Redis 调用（一段 Lua）里一起加一、一起判定。被拒的请求把两个计数都退回去：
  它不调模型，就不占额度——在分钟上限上多点几下，不会把当天的额度也扣掉。
- 先到哪个上限按哪个拒；两个都超了按要等得久的那个报（两个窗口都松开才会放行）。
- 上限 ≤ 0 = 关闭该窗；接口开关关了或两窗都关了就完全不碰 Redis。
- Redis 不可用（连接失败、超时、没配地址）：放行，记一条 ERROR（含用户 id 与接口名，不含请求内容）。
  限频是成本保险丝、不是安全边界，不能因为 Redis 故障让功能全挂。一次失败之后本进程
  ``DEGRADED_COOLDOWN_SECONDS`` 秒内不再试 Redis（直接放行、不再重复记），免得故障期间每个请求都白等一次
  连接超时；冷却结束再试，Redis 恢复了就照常计数。

三段：先是纯逻辑（窗口、键、判定，不碰 Redis）；``_RedisStore`` 是唯一碰 Redis 的地方；
最后是接口调用的入口 ``check_parse_rate_limit``（读配置、降级、记日志），返回 ``Decision``，
由接口层决定怎么回 429。
"""

from __future__ import annotations

import asyncio
import logging
import math
import threading
import time
from dataclasses import dataclass

from backend.config import get_settings

logger = logging.getLogger(__name__)

# 接口名：Redis 键、日志、配置里都用它
PARSE = "parse"
PARSE_DOCUMENT = "parse_document"

# 窗口名
MINUTE = "minute"
DAY = "day"

MINUTE_SECONDS = 60
DAY_SECONDS = 24 * 60 * 60
# 天窗整体平移 8 小时，窗口边界落在北京时间零点（中国不实行夏令时，固定偏移即可）
BEIJING_OFFSET_SECONDS = 8 * 60 * 60

# 键在窗口内第一次计数时建立，TTL 只要不短于「窗口结束 − 建立时刻」即可；多给一分钟余量
KEY_TTL_MARGIN_SECONDS = 60
KEY_PREFIX = "blind_parse_limit"

# Redis 出过错之后的冷却：期间不再试 Redis，直接放行
DEGRADED_COOLDOWN_SECONDS = 30.0
_REDIS_SOCKET_TIMEOUT_SECONDS = 1.0
_REDIS_MAX_CONNECTIONS = 16
# 连接都在用时最多等这么久（要短于下面一次调用的总上限）
_REDIS_POOL_WAIT_SECONDS = 2.0
# 一次 Redis 调用的总上限：连接、读、写各有 socket 超时，这里再兜一层（比如域名解析卡住）
_REDIS_CALL_TIMEOUT_SECONDS = 3.0


@dataclass(frozen=True)
class Window:
    """一个固定计数窗口：长度（秒）、上限（≤ 0 = 关闭）、对齐偏移（秒）。"""

    name: str
    seconds: int
    limit: int
    offset_seconds: int = 0

    @property
    def enabled(self) -> bool:
        return self.limit > 0

    def index(self, now: float) -> int:
        """``now``（Unix 秒）落在第几个窗口；带偏移的窗口从偏移后的零点起数。"""
        return int((now + self.offset_seconds) // self.seconds)

    def ends_at(self, now: float) -> float:
        """``now`` 所在窗口的结束时刻（Unix 秒，右开区间）。"""
        return (self.index(now) + 1) * self.seconds - self.offset_seconds

    def retry_after(self, now: float) -> int:
        """离这个窗口结束还差几秒：向上取整，至少 1。"""
        return max(1, math.ceil(self.ends_at(now) - now))

    def key(self, endpoint: str, user_id: str, now: float) -> str:
        """计数键：接口、用户、窗口、窗口序号都在键里，互不串账；换窗口就是换键。"""
        return f"{KEY_PREFIX}:{endpoint}:{user_id}:{self.name}:{self.index(now)}"

    def ttl(self) -> int:
        return self.seconds + KEY_TTL_MARGIN_SECONDS


@dataclass(frozen=True)
class EndpointLimit:
    """一个接口的限频配置：开关 + 若干个窗口（都关着等于不限）。"""

    endpoint: str
    enabled: bool
    windows: tuple[Window, ...]


@dataclass(frozen=True)
class Decision:
    """一次检查的结论。放行时只有 ``allowed``；被拒时带 ``retry_after``（秒，向上取整，至少 1）。"""

    allowed: bool
    retry_after: int = 0
    window: str | None = None  # 按哪个窗口拒的
    count: int = 0             # 那个窗口里含本次在内的计数（本次已被退回，不会留在 Redis 里）


ALLOWED = Decision(allowed=True)


def limits_from_settings(settings) -> dict[str, EndpointLimit]:
    """两个接口各自的开关与数值：Settings 的 ``blind_check_scheme_*_parse_*`` 六个字段。"""
    return {
        PARSE: EndpointLimit(
            PARSE,
            settings.blind_check_scheme_parse_limit_enabled,
            (
                Window(MINUTE, MINUTE_SECONDS, settings.blind_check_scheme_parse_per_minute),
                Window(DAY, DAY_SECONDS, settings.blind_check_scheme_parse_per_day, BEIJING_OFFSET_SECONDS),
            ),
        ),
        PARSE_DOCUMENT: EndpointLimit(
            PARSE_DOCUMENT,
            settings.blind_check_scheme_doc_parse_limit_enabled,
            (
                Window(MINUTE, MINUTE_SECONDS, settings.blind_check_scheme_doc_parse_per_minute),
                Window(DAY, DAY_SECONDS, settings.blind_check_scheme_doc_parse_per_day, BEIJING_OFFSET_SECONDS),
            ),
        ),
    }


def decide(windows, counts: dict[str, int], now: float) -> Decision:
    """按「先到哪个上限按哪个拒」判定。``windows`` 是开着的窗口，``counts`` 是含本次在内的计数。"""
    exceeded = [(window, counts[window.name]) for window in windows if counts[window.name] > window.limit]
    if not exceeded:
        return ALLOWED
    window, count = max(exceeded, key=lambda item: item[0].retry_after(now))
    return Decision(False, window.retry_after(now), window.name, count)


# 一次调用把各窗口的计数一起加一，返回加完后的计数。
#   KEYS[1..n] = 各窗口的计数键；ARGV[1..n] = 对应的上限；ARGV[n+1..2n] = 对应的 TTL（秒）。
# 计数键在这个窗口里第一次写入时还没有 TTL（或 TTL 丢了）就补上，键不会一直留着。
# 任何一个窗口超了上限，就把这次加的计数全部退回去：被拒的请求不调模型、不占额度。
# 整段在 Redis 里原子执行——同一用户同一瞬间并发打进来，恰好只有上限那么多个被计进去。
_TAKE_LUA = """
local n = #KEYS
local counts = {}
local over = 0
for i = 1, n do
  local count = redis.call('INCR', KEYS[i])
  counts[i] = count
  if redis.call('TTL', KEYS[i]) < 0 then
    redis.call('EXPIRE', KEYS[i], tonumber(ARGV[n + i]))
  end
  if count > tonumber(ARGV[i]) then
    over = 1
  end
end
if over == 1 then
  for i = 1, n do
    redis.call('DECR', KEYS[i])
  end
end
return counts
"""


class _RedisStore:
    """进程级的 Redis 访问点：惰性建客户端、记「Redis 出过错」之后的冷却期。只有这里 import redis 库。

    ``redis_url`` 可以是字符串，也可以是每次取值的函数（配置是进程级缓存的 Settings，惰性取值便于测试替换）；
    ``client_factory`` 给测试注入假客户端，生产走 ``redis_url``；``monotonic`` 是冷却期用的单调时钟（测试可拨）。
    客户端不设重试：出错就抛给调用方降级。
    """

    def __init__(self, redis_url=None, *, client_factory=None, monotonic=time.monotonic):
        self._redis_url = redis_url
        self._client_factory = client_factory
        self._monotonic = monotonic
        self._client = None
        self._client_lock = threading.Lock()
        self._degraded_until = 0.0

    def degraded(self) -> bool:
        """上一次 Redis 出错之后还在冷却期里（期间不再试 Redis）。"""
        return self._monotonic() < self._degraded_until

    def mark_degraded(self) -> None:
        self._degraded_until = self._monotonic() + DEGRADED_COOLDOWN_SECONDS

    def _get_client(self):
        if self._client is None:
            with self._client_lock:
                if self._client is None:
                    self._client = self._build_client()
        return self._client

    def _build_client(self):
        if self._client_factory is not None:
            return self._client_factory()
        import redis as redis_lib

        url = self._redis_url() if callable(self._redis_url) else self._redis_url
        if not url:
            raise RuntimeError("redis_url is not configured")
        # 连接池用阻塞式的：并发比池子大时排队等一个连接，而不是抛「Too many connections」。
        # 抛了就会被当成 Redis 故障放行并进入冷却——刷量的人只要一波并发就能把限频关掉 30 秒。
        pool = redis_lib.BlockingConnectionPool.from_url(
            url,
            max_connections=_REDIS_MAX_CONNECTIONS,
            timeout=_REDIS_POOL_WAIT_SECONDS,
            socket_timeout=_REDIS_SOCKET_TIMEOUT_SECONDS,
            socket_connect_timeout=_REDIS_SOCKET_TIMEOUT_SECONDS,
            decode_responses=True,
        )
        return redis_lib.Redis(connection_pool=pool)

    def take(self, endpoint: str, user_id: str, windows, now: float) -> dict[str, int]:
        """各窗口的计数一起加一，返回加完后的计数（含本次；被拒时本次已退回，数字只供日志与判定用）。

        Redis 出错时原样抛出，由调用方决定怎么降级。
        """
        keys = [window.key(endpoint, user_id, now) for window in windows]
        args = [str(window.limit) for window in windows] + [str(window.ttl()) for window in windows]
        reply = self._get_client().eval(_TAKE_LUA, len(keys), *keys, *args)
        return {window.name: int(count) for window, count in zip(windows, reply, strict=True)}


_store: _RedisStore | None = None


def _get_store() -> _RedisStore:
    """进程级单例：第一个请求到来时才建（不在 import 期连 Redis）。"""
    global _store
    if _store is None:
        _store = _RedisStore(redis_url=lambda: get_settings().redis_url)
    return _store


# 测试替换这两个名字，不去 patch asyncio.to_thread / time.time 本身（会漏到进程里别的使用者）
_now = time.time
_to_thread = asyncio.to_thread


async def check_parse_rate_limit(endpoint: str, user_id: str) -> Decision:
    """解析请求进来时调一次：放行返回 ``ALLOWED``，超限返回带 ``retry_after`` 的拒绝。

    必须在任何模型调用之前调；被拒的请求不计数、不调模型。接口开关关着、两窗都关着、
    Redis 出过错还在冷却期：直接放行，不碰 Redis。Redis 出错：放行、进入冷却、记一条 ERROR
    （含接口名与用户 id，不含请求内容）。
    """
    limit = limits_from_settings(get_settings())[endpoint]
    if not limit.enabled:
        return ALLOWED
    windows = [window for window in limit.windows if window.enabled]
    if not windows:
        return ALLOWED
    store = _get_store()
    if store.degraded():
        return ALLOWED

    now = _now()
    try:
        counts = await asyncio.wait_for(
            _to_thread(store.take, endpoint, user_id, windows, now), timeout=_REDIS_CALL_TIMEOUT_SECONDS
        )
    except Exception as exc:  # noqa: BLE001 — Redis 故障放行（CancelledError 不是 Exception，不在这里吞）
        store.mark_degraded()
        logger.error(
            "[blind-check-parse-limit] Redis 不可用，本次放行：endpoint=%s user_id=%s（%s: %s）",
            endpoint, user_id, type(exc).__name__, exc,
        )
        return ALLOWED

    decision = decide(windows, counts, now)
    if not decision.allowed:
        logger.warning(
            "[blind-check-parse-limit] 已限频：endpoint=%s user_id=%s window=%s count=%s retry_after=%ss",
            endpoint, user_id, decision.window, decision.count, decision.retry_after,
        )
    return decision
