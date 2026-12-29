"""任务可观测性的纯单测（2026-11-28 复盘 §7.3：beat 停摆 121s 未登记、LLM 故障不落日志）。

纯单测：不连 Redis、不连库。心跳用假 Redis 客户端；SQL 只断言绑定参数与文本形态，
不执行。另含 bid_review_agent 的模块级 logger 确认（它必须向 root 传播才进得了节点日志）。
"""

import logging
from datetime import datetime, timedelta, timezone

import pytest

from backend.services import task_observability as obs


class _FakeRedis:
    """最小假 Redis：get/set，记下最后一次 set 的参数。"""

    def __init__(self, stored=None, fail_get=False, fail_set=False):
        self.stored = dict(stored or {})
        self.fail_get = fail_get
        self.fail_set = fail_set
        self.last_set = None
        self.closed = False

    def get(self, key):
        if self.fail_get:
            raise ConnectionError("redis down")
        value = self.stored.get(key)
        return value.encode("utf-8") if isinstance(value, str) else value

    def set(self, key, value, ex=None):
        if self.fail_set:
            raise ConnectionError("redis down")
        self.stored[key] = value
        self.last_set = (key, value, ex)
        return True

    def close(self):
        self.closed = True


NOW = datetime(2026, 11, 28, 12, 0, 0, tzinfo=timezone.utc)


def _stamp(**delta):
    return (NOW - timedelta(**delta)).isoformat()


# ---------------------------------------------------------------------------
# 写心跳
# ---------------------------------------------------------------------------


def test_write_heartbeat_sets_key_with_ttl():
    client = _FakeRedis()
    assert obs.write_beat_heartbeat(client) is True
    key, value, ex = client.last_set
    assert key == obs.BEAT_HEARTBEAT_KEY == "beat:heartbeat"
    assert ex == obs.BEAT_HEARTBEAT_TTL_SECONDS
    # 值是可解析的带时区 ISO 时间戳
    parsed = datetime.fromisoformat(value)
    assert parsed.tzinfo is not None
    assert abs((parsed - datetime.now(timezone.utc)).total_seconds()) < 60


def test_write_heartbeat_never_raises_and_does_not_close_injected_client():
    client = _FakeRedis(fail_set=True)
    assert obs.write_beat_heartbeat(client) is False  # 不抛
    assert client.closed is False  # 注入的客户端不归它管，不能关


def test_write_heartbeat_without_redis_returns_false(monkeypatch):
    monkeypatch.setattr(obs, "_build_redis_client", lambda: None)
    assert obs.write_beat_heartbeat() is False


def test_self_built_client_is_closed_after_write(monkeypatch):
    """每 10s 调一次：自建的客户端用完必须关，否则稳定泄漏连接。"""
    client = _FakeRedis()
    monkeypatch.setattr(obs, "_build_redis_client", lambda: client)
    assert obs.write_beat_heartbeat() is True
    assert client.closed is True


def test_heartbeat_constants_are_sane():
    # 阈值必须大于调度间隔 10s，否则每次调度都会误报
    assert obs.BEAT_HEARTBEAT_MAX_GAP_SECONDS > 10.0
    assert obs.BEAT_HEARTBEAT_MAX_GAP_SECONDS >= 30.0  # 任务要求：间隔 >30s 告警
    # TTL 必须大于阈值：键先过期会让"稍微超时"直接变成"键不存在"
    assert obs.BEAT_HEARTBEAT_TTL_SECONDS > obs.BEAT_HEARTBEAT_MAX_GAP_SECONDS


# ---------------------------------------------------------------------------
# 判超时
# ---------------------------------------------------------------------------


def test_fresh_heartbeat_is_ok():
    client = _FakeRedis({obs.BEAT_HEARTBEAT_KEY: _stamp(seconds=5)})
    ok, gap, message = obs.check_beat_heartbeat(redis_client=client, now=NOW)
    assert ok is True and gap == 5.0 and message == ""


def test_exactly_at_threshold_is_ok():
    client = _FakeRedis({obs.BEAT_HEARTBEAT_KEY: _stamp(seconds=30)})
    ok, gap, _ = obs.check_beat_heartbeat(redis_client=client, now=NOW)
    assert ok is True and gap == 30.0


def test_over_threshold_is_timeout():
    client = _FakeRedis({obs.BEAT_HEARTBEAT_KEY: _stamp(seconds=31)})
    ok, gap, message = obs.check_beat_heartbeat(redis_client=client, now=NOW)
    assert ok is False and gap == 31.0
    assert "beat 心跳超时" in message and "31s" in message


def test_stalled_121s_is_reported_with_gap():
    """复盘事件：beat 停摆 121s。"""
    client = _FakeRedis({obs.BEAT_HEARTBEAT_KEY: _stamp(seconds=121)})
    ok, gap, message = obs.check_beat_heartbeat(redis_client=client, now=NOW)
    assert ok is False and gap == 121.0 and "121s" in message


def test_missing_key_is_timeout_not_exception():
    client = _FakeRedis()  # 键不存在（beat 从未启动 / 键已过期）
    ok, gap, message = obs.check_beat_heartbeat(redis_client=client, now=NOW)
    assert ok is False and gap is None
    assert "不存在或已过期" in message


def test_bytes_value_is_handled():
    client = _FakeRedis({obs.BEAT_HEARTBEAT_KEY: _stamp(seconds=3).encode("utf-8")})
    ok, gap, _ = obs.check_beat_heartbeat(redis_client=client, now=NOW)
    assert ok is True and gap == 3.0


def test_naive_timestamp_is_treated_as_utc():
    """没带时区的时间戳按 UTC 处理，不能与本机时区混淆后算出负数/巨大间隔。"""
    client = _FakeRedis({obs.BEAT_HEARTBEAT_KEY: (NOW - timedelta(seconds=4)).replace(tzinfo=None).isoformat()})
    ok, gap, _ = obs.check_beat_heartbeat(redis_client=client, now=NOW)
    assert ok is True and abs(gap - 4.0) < 1e-6


def test_garbage_value_is_reported_not_raised():
    client = _FakeRedis({obs.BEAT_HEARTBEAT_KEY: "not-a-timestamp"})
    ok, gap, message = obs.check_beat_heartbeat(redis_client=client, now=NOW)
    assert ok is False and gap is None and "无法解析" in message


def test_redis_read_failure_is_reported_not_raised():
    client = _FakeRedis(fail_get=True)
    ok, gap, message = obs.check_beat_heartbeat(redis_client=client, now=NOW)
    assert ok is False and "读取失败" in message


def test_no_redis_is_skip_not_crash(monkeypatch):
    monkeypatch.setattr(obs, "_build_redis_client", lambda: None)
    ok, gap, message = obs.check_beat_heartbeat(now=NOW)
    assert ok is False and gap is None and "跳过" in message


def test_self_built_client_is_closed_after_check(monkeypatch):
    client = _FakeRedis({obs.BEAT_HEARTBEAT_KEY: _stamp(seconds=1)})
    monkeypatch.setattr(obs, "_build_redis_client", lambda: client)
    obs.check_beat_heartbeat(now=NOW)
    assert client.closed is True


def test_injected_client_is_not_closed_by_check():
    client = _FakeRedis({obs.BEAT_HEARTBEAT_KEY: _stamp(seconds=1)})
    obs.check_beat_heartbeat(redis_client=client, now=NOW)
    assert client.closed is False


def test_custom_threshold_is_honoured():
    client = _FakeRedis({obs.BEAT_HEARTBEAT_KEY: _stamp(seconds=45)})
    assert obs.check_beat_heartbeat(redis_client=client, now=NOW, max_gap_seconds=60)[0] is True
    assert obs.check_beat_heartbeat(redis_client=client, now=NOW, max_gap_seconds=30)[0] is False


# ---------------------------------------------------------------------------
# 巡检入口：超时打 ERROR，正常不打
# ---------------------------------------------------------------------------


def test_check_and_log_emits_error_on_timeout(monkeypatch, caplog):
    monkeypatch.setattr(obs, "_build_redis_client", lambda: _FakeRedis())
    with caplog.at_level(logging.ERROR, logger=obs.__name__):
        assert obs.check_beat_heartbeat_and_log() is False
    errors = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert len(errors) == 1 and "beat 心跳超时" in errors[0].getMessage()


def test_check_and_log_is_quiet_on_ok(monkeypatch, caplog):
    monkeypatch.setattr(
        obs, "_build_redis_client",
        lambda: _FakeRedis({obs.BEAT_HEARTBEAT_KEY: datetime.now(timezone.utc).isoformat()}),
    )
    with caplog.at_level(logging.ERROR, logger=obs.__name__):
        assert obs.check_beat_heartbeat_and_log() is True
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]


# ---------------------------------------------------------------------------
# 解析失败分桶 SQL：只断言形态，不执行
# ---------------------------------------------------------------------------


def test_parse_failure_query_uses_bound_params_not_string_concatenation():
    sql, params = obs.parse_failure_counts_query(24)
    text = str(sql)
    assert ":prefix" in text and ":hours" in text
    assert params == {"prefix": obs.REJECTED_UPLOAD_PARSE_ERROR_SQL_PREFIX, "hours": 24}
    # 两个桶都要在：上传即拒 / 解析期失败
    assert "'upload_rejected'" in text and "'parse_failed'" in text
    assert "status = 'failed'" in text
    # LIKE 通配符只写一个百分号（SQLAlchemy text() 不做 % 格式化）
    assert "like :prefix || '%'" in text
    assert "%%" not in text


@pytest.mark.parametrize("hours", ["48", 7, 0, -1])
def test_parse_failure_query_coerces_hours_to_int(hours):
    _sql, params = obs.parse_failure_counts_query(hours)
    assert params["hours"] == int(hours) and isinstance(params["hours"], int)


def test_parse_failure_query_rejects_non_numeric_hours():
    with pytest.raises(ValueError):
        obs.parse_failure_counts_query("24; drop table documents")


def test_rejected_prefix_matches_backend_constant():
    """分桶 SQL 的前缀必须与 api/documents 留痕时写入的一致，否则一个桶都分不对。"""
    from backend.api.documents import REJECTED_UPLOAD_PARSE_ERROR_PREFIX

    prefix = REJECTED_UPLOAD_PARSE_ERROR_PREFIX
    # 后端常量带尾空格；SQL 侧按前缀匹配（LIKE 'prefix%'），两者只差那个尾空格
    assert prefix.rstrip() == obs.REJECTED_UPLOAD_PARSE_ERROR_SQL_PREFIX
    sample = f"{prefix}文件实为旧版 .doc"
    assert sample.startswith(obs.REJECTED_UPLOAD_PARSE_ERROR_SQL_PREFIX)


# ---------------------------------------------------------------------------
# LLM 超时日志：必须走会进节点主日志的 logger
# ---------------------------------------------------------------------------


def test_observability_logger_propagates_to_root():
    """sub_agent.<todo> 的 logger propagate=False，进不了节点日志；告警 logger 不能是它。"""
    from backend.agent import bid_review_agent as review

    logger = review._observability_logger
    assert logger.propagate is True
    assert not logger.name.startswith("sub_agent")


def test_sub_agent_logger_is_isolated_which_is_why_a_second_line_is_needed():
    """钉住根因：setup_sub_agent_logger 把 propagate 关掉。若将来有人改了它，这条会提醒重评。"""
    from pathlib import Path

    from backend.agent.master.sub_agent_executor import setup_sub_agent_logger

    logger = setup_sub_agent_logger("todo-x", Path("/tmp"))
    try:
        assert logger.propagate is False
        assert logger.name == "sub_agent.todo-x"
    finally:
        for handler in list(logger.handlers):
            logger.removeHandler(handler)
            handler.close()


def test_sub_agent_todo_id_is_derived_from_logger_name():
    from backend.agent.bid_review_agent import BidReviewAgent

    todo_logger = logging.getLogger("sub_agent.abc123")
    try:
        agent = BidReviewAgent.__new__(BidReviewAgent)
        agent._logger = todo_logger
        assert agent._sub_agent_todo_id() == "abc123"
        # 取不到时返回 None 而不是抛——它在超时处理路径上
        agent._logger = None
        assert agent._sub_agent_todo_id() is None
        agent._logger = logging.getLogger("something.else")
        assert agent._sub_agent_todo_id() is None
        agent._logger = logging.getLogger("sub_agent.")
        assert agent._sub_agent_todo_id() is None
    finally:
        for handler in list(todo_logger.handlers):
            todo_logger.removeHandler(handler)
            handler.close()
