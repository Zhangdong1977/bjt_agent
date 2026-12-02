"""Tests for private-cloud unlimited-compute mode (PRIVATE_CLOUD_QUOTA_ENABLED=false)."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from backend.api import billing as billing_api
from backend.api import config_features
from backend.services import quota_client, task_lifecycle


def _make_settings(**overrides):
    defaults = dict(
        billing_mode="private_cloud",
        private_cloud_quota_enabled=False,
        private_cloud_quota_cache_seconds=30.0,
        private_cloud_sub_agent_concurrency=3,
        billing_max_active_tasks_per_user=3,
    )
    defaults.update(overrides)
    return SimpleNamespace(**defaults)


@pytest.mark.asyncio
async def test_features_flags_across_modes(monkeypatch):
    # 1. Design Institute: private_cloud + quota disabled
    s_unlimited = _make_settings(billing_mode="private_cloud", private_cloud_quota_enabled=False)
    monkeypatch.setattr(quota_client, "get_settings", lambda: s_unlimited)
    monkeypatch.setattr(config_features, "get_settings", lambda: s_unlimited)
    res = await config_features.get_features()
    assert res.private_cloud is True
    assert res.quota_enabled is False
    assert res.recharge_enabled is False
    assert res.sms_enabled is False
    assert res.register_enabled is False
    assert res.coupon_enabled is False

    # 2. Quota-enforced private cloud (e.g. XAJF)
    s_quota = _make_settings(billing_mode="private_cloud", private_cloud_quota_enabled=True)
    monkeypatch.setattr(quota_client, "get_settings", lambda: s_quota)
    monkeypatch.setattr(config_features, "get_settings", lambda: s_quota)
    res2 = await config_features.get_features()
    assert res2.private_cloud is True
    assert res2.quota_enabled is True
    assert res2.recharge_enabled is False

    # 3. Public cloud wallet mode
    s_wallet = _make_settings(billing_mode="wallet", private_cloud_quota_enabled=False)
    monkeypatch.setattr(quota_client, "get_settings", lambda: s_wallet)
    monkeypatch.setattr(config_features, "get_settings", lambda: s_wallet)
    res3 = await config_features.get_features()
    assert res3.private_cloud is False
    assert res3.quota_enabled is True
    assert res3.recharge_enabled is True


@pytest.mark.asyncio
async def test_check_quota_bypasses_when_unlimited(monkeypatch):
    s = _make_settings(billing_mode="private_cloud", private_cloud_quota_enabled=False)
    monkeypatch.setattr(quota_client, "get_settings", lambda: s)
    called = AsyncMock()
    monkeypatch.setattr(quota_client, "fetch_quota_status", called)

    ai_res = await quota_client.check_ai_quota()
    parse_res = await quota_client.check_parse_quota()

    assert ai_res["valid"] is True
    assert ai_res["quotaLimited"] is False
    assert parse_res["valid"] is True
    assert parse_res["quotaLimited"] is False
    called.assert_not_awaited()


@pytest.mark.asyncio
async def test_check_quota_honors_upstream_quota_limited_false(monkeypatch):
    s = _make_settings(billing_mode="private_cloud", private_cloud_quota_enabled=True)
    monkeypatch.setattr(quota_client, "get_settings", lambda: s)
    monkeypatch.setattr(
        quota_client,
        "fetch_quota_status",
        AsyncMock(return_value={"valid": True, "quotaLimited": False, "aiRemaining": None, "parseRemaining": None}),
    )

    ai_res = await quota_client.check_ai_quota()
    parse_res = await quota_client.check_parse_quota()
    assert ai_res["quotaLimited"] is False
    assert parse_res["quotaLimited"] is False


@pytest.mark.asyncio
async def test_check_quota_still_enforces_when_enabled(monkeypatch):
    s = _make_settings(billing_mode="private_cloud", private_cloud_quota_enabled=True)
    monkeypatch.setattr(quota_client, "get_settings", lambda: s)
    monkeypatch.setattr(
        quota_client,
        "fetch_quota_status",
        AsyncMock(return_value={"valid": True, "quotaLimited": True, "aiRemaining": 0, "parseRemaining": 0}),
    )

    with pytest.raises(quota_client.QuotaExhausted) as ai_exc:
        await quota_client.check_ai_quota()
    assert ai_exc.value.code == "QUOTA_EXHAUSTED"

    with pytest.raises(quota_client.QuotaExhausted) as parse_exc:
        await quota_client.check_parse_quota()
    assert parse_exc.value.code == "PARSE_QUOTA_EXHAUSTED"


@pytest.mark.asyncio
async def test_authorize_billable_task_start_skips_quota_and_concurrency_when_unlimited(monkeypatch):
    s = _make_settings(billing_mode="private_cloud", private_cloud_quota_enabled=False)
    monkeypatch.setattr(quota_client, "get_settings", lambda: s)
    check_ai = AsyncMock()
    count_unsettled = AsyncMock(return_value=99)
    fake_config = SimpleNamespace(sales_multiplier=4)
    monkeypatch.setattr(quota_client, "check_ai_quota", check_ai)
    monkeypatch.setattr(task_lifecycle, "count_unsettled_tasks", count_unsettled)
    monkeypatch.setattr(task_lifecycle, "get_sales_config", AsyncMock(return_value=fake_config))

    result = await task_lifecycle.authorize_billable_task_start(
        None,
        user_id="u-1",
        operation_name="AI 检查",
    )
    assert result is fake_config
    check_ai.assert_not_awaited()
    count_unsettled.assert_not_awaited()


@pytest.mark.asyncio
async def test_get_wallet_returns_no_low_balance_when_unlimited(monkeypatch):
    s = _make_settings(billing_mode="private_cloud", private_cloud_quota_enabled=False)
    monkeypatch.setattr(quota_client, "get_settings", lambda: s)
    fetch_mock = AsyncMock()
    monkeypatch.setattr(quota_client, "fetch_quota_status", fetch_mock)

    wallet = await billing_api.get_wallet(db=None, current_user=SimpleNamespace(id="u-1"))
    assert wallet.low_balance is False
    assert wallet.parse_remaining_points is None
    fetch_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_settle_task_consumption_succeeds_even_if_usage_report_fails_when_unlimited(monkeypatch):
    from contextlib import asynccontextmanager
    from datetime import datetime, timezone
    from decimal import Decimal
    from unittest.mock import MagicMock

    from backend.models import ReviewTask
    from backend.services import billing as billing_service

    s = _make_settings(billing_mode="private_cloud", private_cloud_quota_enabled=False)
    monkeypatch.setattr(quota_client, "get_settings", lambda: s)
    monkeypatch.setattr(
        quota_client,
        "consume_ai_task",
        AsyncMock(side_effect=RuntimeError("pc-admin temporarily unreachable")),
    )

    task = ReviewTask(
        id="task-unlimited-1",
        project_id="project-1",
        task_type="review",
        status="completed",
        billing_multiplier=Decimal("4"),
        billing_status="pending",
        billing_attempts=0,
        usage_finalized_at=datetime.now(timezone.utc),
    )
    project = SimpleNamespace(id="project-1", user_id="user-1", name="设计院项目")
    user = SimpleNamespace(id="user-1", username="sjy_user", external_user_id=2)

    def _scalar(val):
        r = MagicMock()
        r.scalar_one_or_none.return_value = val
        r.scalar_one.return_value = val
        return r

    def _one(val):
        r = MagicMock()
        r.one.return_value = val
        return r

    db = MagicMock()
    db.execute = AsyncMock(
        side_effect=[
            _scalar(task),
            _scalar(None),
            _scalar(project),
            _scalar(user),
            _scalar(Decimal("0.12")),
            _one((100, 200, 300)),
        ]
    )
    db.commit = AsyncMock()

    @asynccontextmanager
    async def factory():
        yield db

    monkeypatch.setattr(billing_service, "async_session_factory", factory)
    monkeypatch.setattr(
        billing_service,
        "get_sales_config",
        AsyncMock(return_value=SimpleNamespace(sales_multiplier=Decimal("4"))),
    )

    result = await billing_service.settle_task_consumption("review", task.id)
    assert result is None
    assert task.billing_status == "settled"
    assert task.billing_error is None
    db.commit.assert_awaited_once()

