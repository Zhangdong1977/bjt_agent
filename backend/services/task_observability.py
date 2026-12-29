"""任务可观测性：beat 心跳、解析失败留痕的巡检口径。

2026-11-28 复盘 §7.3 的几条"看不见"的问题在这里给出轻量、零迁移的观测面。本模块只有
两个部分，都不新增 Celery 任务（新增任务必须登记 ``task_routes``，漏配会静默滞留）：

1. **beat 心跳**：``dispatch_pending_task_outbox``（beat 每 10s 调度一次）每次执行时写一个
   带 TTL 的 Redis 键；:func:`check_beat_heartbeat` 读它，间隔超过阈值即判定超时。
   复盘事件：beat 单点，11-26 15:55 停摆 121s 未登记——正常派发不依赖 beat 故无用户
   可见影响，但 reconcile / expire / poll 停了 2 分钟且无人知晓。
2. **解析失败留痕口径**：:func:`PARSE_FAILURE_COUNTS_SQL` 给 14 号巡检用，把
   ``documents.status='failed'`` 按失败原因分桶（上传即拒 / 解析期失败）。

为什么心跳写在 worker 侧而不是 beat 进程里
------------------------------------------
beat 进程侧（``celery.signals`` 或自定义 Scheduler）能精确测"beat 活着"，但要改
``celery_app.py`` 或加 beat 插件。写在周期任务体里测的是"**beat 派发了、且 worker 执行了**"
——这其实是更贴近用户影响的信号：review 队列积压、全部 worker 重启时 beat 明明活着，
周期任务同样停摆，该告警。文案据此写准，不叫"beat 挂了"。
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone

logger = logging.getLogger(__name__)

# 心跳键：值为最后一次执行的 ISO 时间戳，TTL 防止 beat 永久停摆后键残留成"假活"
BEAT_HEARTBEAT_KEY = "beat:heartbeat"
# 正常调度间隔 10s（celery_app.beat_schedule["dispatch-pending-task-outbox"]）；留 3 倍余量
BEAT_HEARTBEAT_MAX_GAP_SECONDS = 30.0
# 键的存活时间：远大于阈值即可，beat 停摆后让键自然过期（读不到 = 超时）
BEAT_HEARTBEAT_TTL_SECONDS = 120


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def write_beat_heartbeat(redis_client=None) -> bool:
    """记一次 beat 心跳。成功返回 True；Redis 不可用返回 False（绝不抛出）。

    调用方是 Celery 任务体，心跳是旁路——Redis 故障不能让周期任务本身失败。
    ``redis_client`` 可注入（单测用假客户端）；为 None 时按 settings.redis_url 自建一个
    短连接客户端并**在返回前关闭**（本函数每 10s 被调一次，不自关会稳定泄漏连接）。
    """
    owned_client = None
    if redis_client is None:
        owned_client = _build_redis_client()
        if owned_client is None:
            return False
        redis_client = owned_client
    try:
        redis_client.set(
            BEAT_HEARTBEAT_KEY, _now_iso(), ex=BEAT_HEARTBEAT_TTL_SECONDS
        )
        return True
    except Exception as exc:  # noqa: BLE001 - 旁路，任何异常都不能冒泡
        logger.warning("[beat-heartbeat] write failed: %s", exc)
        return False
    finally:
        _close_quietly(owned_client)


def _close_quietly(client) -> None:
    if client is None:
        return
    try:
        client.close()
    except Exception:
        pass


def _build_redis_client():
    """按 settings.redis_url 建一个短连接客户端；没配 Redis 或导入失败返回 None。"""
    try:
        from backend.config import get_settings

        url = get_settings().redis_url
        if not url:
            return None
        import redis

        return redis.from_url(url, socket_timeout=2.0, socket_connect_timeout=2.0)
    except Exception as exc:  # noqa: BLE001
        logger.warning("[beat-heartbeat] redis client unavailable: %s", exc)
        return None


def check_beat_heartbeat(
    *,
    redis_client=None,
    now: datetime | None = None,
    max_gap_seconds: float = BEAT_HEARTBEAT_MAX_GAP_SECONDS,
) -> tuple[bool, float | None, str]:
    """判断 beat 心跳是否超时。

    返回 ``(ok, gap_seconds, message)``：

    - 键在且间隔 ≤ ``max_gap_seconds`` → ``(True, gap, "")``
    - 键不在 / 太旧 / 读失败 → ``(False, gap|None, 可直接进日志的中文说明)``

    ``ok=False`` **不抛异常**，由调用方决定打 ERROR 日志还是写巡检表——巡检本身不该
    因为 Redis 抖动而中断。``now`` 可注入，单测不必依赖真实时钟。
    """
    owned_client = None
    if redis_client is None:
        owned_client = _build_redis_client()
        if owned_client is None:
            return False, None, "beat 心跳检查跳过：Redis 不可用"
        redis_client = owned_client
    try:
        return _evaluate_beat_heartbeat(
            redis_client, now=now, max_gap_seconds=max_gap_seconds
        )
    finally:
        _close_quietly(owned_client)


def _evaluate_beat_heartbeat(
    redis_client, *, now: datetime | None, max_gap_seconds: float
) -> tuple[bool, float | None, str]:
    """读键并判定；自建客户端的开关由调用方 :func:`check_beat_heartbeat` 负责。"""
    try:
        raw = redis_client.get(BEAT_HEARTBEAT_KEY)
    except Exception as exc:  # noqa: BLE001
        return False, None, f"beat 心跳读取失败：{exc}"
    if not raw:
        return False, None, (
            f"beat 心跳超时：{BEAT_HEARTBEAT_KEY} 不存在或已过期"
            f"（beat 未启动，或停摆超过 {BEAT_HEARTBEAT_TTL_SECONDS}s）"
        )
    try:
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8")
        last = datetime.fromisoformat(str(raw))
        if last.tzinfo is None:
            last = last.replace(tzinfo=timezone.utc)
    except Exception as exc:  # noqa: BLE001
        return False, None, f"beat 心跳时间戳无法解析（{raw!r}）：{exc}"

    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    gap = (current - last).total_seconds()
    if gap > max_gap_seconds:
        return False, gap, (
            f"beat 心跳超时：距上次周期任务执行 {gap:.0f}s（阈值 {max_gap_seconds:.0f}s）"
        )
    return True, gap, ""


def check_beat_heartbeat_and_log() -> bool:
    """巡检入口：心跳超时打一条 ERROR 日志并返回 False；正常返回 True。

    供 14 号巡检脚本 / 定时巡检调用（见下方"调用方式"），不新增 Celery 任务。
    """
    ok, gap, message = check_beat_heartbeat()
    if ok:
        logger.info("[beat-heartbeat] ok, last gap %.1fs", gap or 0.0)
    else:
        logger.error("[beat-heartbeat] %s", message)
    return ok


# ---------------------------------------------------------------------------
# 解析失败留痕：巡检 SQL（给 14 号巡检用；documents 表的 failed 行现在会被保留）
# ---------------------------------------------------------------------------

# 分桶：上传即被文件头判型拒收（parse_error 带前缀）vs 解析期失败。二者都 status='failed'。
# 小时数与前缀都走绑定参数，不做字符串拼接。PostgreSQL 的 LIKE 只认 % 和 _，
# 前缀里的 '[' 是字面量，不用转义；SQLAlchemy text() 不做 % 格式化，'%' 写一个即可。
PARSE_FAILURE_COUNTS_SQL = """
select
  case
    when coalesce(parse_error, '') like :prefix || '%' then 'upload_rejected'
    else 'parse_failed'
  end as bucket,
  count(*) as failures
from documents
where status = 'failed'
  and created_at >= now() - make_interval(hours => :hours)
group by 1
order by 1
"""
# 与 api/documents.REJECTED_UPLOAD_PARSE_ERROR_PREFIX 去掉尾空格后的前缀保持一致
REJECTED_UPLOAD_PARSE_ERROR_SQL_PREFIX = "[上传被拒:文件头与扩展名不符]"


def parse_failure_counts_query(hours: int = 24):
    """返回 ``(text_sql, params)``，交给 SQLAlchemy ``conn.execute(text_sql, params)``。

    ``hours`` 强转 int（防注入，也让负数/非数字尽早报错而不是静默查出全表）。
    """
    from sqlalchemy import text

    return (
        text(PARSE_FAILURE_COUNTS_SQL),
        {
            "prefix": REJECTED_UPLOAD_PARSE_ERROR_SQL_PREFIX,
            "hours": int(hours),
        },
    )


__all__ = [
    "BEAT_HEARTBEAT_KEY",
    "BEAT_HEARTBEAT_MAX_GAP_SECONDS",
    "BEAT_HEARTBEAT_TTL_SECONDS",
    "PARSE_FAILURE_COUNTS_SQL",
    "REJECTED_UPLOAD_PARSE_ERROR_SQL_PREFIX",
    "check_beat_heartbeat",
    "check_beat_heartbeat_and_log",
    "parse_failure_counts_query",
    "write_beat_heartbeat",
]
