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

    # 依次对应 settle_task_consumption 的查询：任务行 → 已有消费记录 → 项目 → 用户 →
    # cost_cny 合计 → 其中 OCR 流水成本小计（sales 迁移 051 拆分计价，私有云分支只算不扣）→
    # token 三项合计（私有云分支上报用量用）。
    db = MagicMock()
    db.execute = AsyncMock(
        side_effect=[
            _scalar(task),
            _scalar(None),
            _scalar(project),
            _scalar(user),
            _scalar(Decimal("0.12")),
            _scalar(Decimal("0.03")),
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
        AsyncMock(return_value=SimpleNamespace(sales_multiplier=Decimal("4"), ocr_multiplier=None)),
    )

    result = await billing_service.settle_task_consumption("review", task.id)
    assert result is None
    assert task.billing_status == "settled"
    assert task.billing_error is None
    db.commit.assert_awaited_once()


@pytest.mark.asyncio
async def test_wizard_qa_start_bypasses_free_trial_paywall_when_unlimited(monkeypatch):
    """sales 的「零余额免费试用 + 每日上限」读的是本地钱包；私有云没有本地钱包余额，
    不旁路的话无限额用户每天只能发起 5 次解读/问卷/追问。"""
    from backend.services import bid_wizard_free_trial

    s = _make_settings(billing_mode="private_cloud", private_cloud_quota_enabled=False)
    monkeypatch.setattr(quota_client, "get_settings", lambda: s)
    fake_config = SimpleNamespace(sales_multiplier=4)
    ensure_wallet = AsyncMock()
    count_free = AsyncMock(return_value=999)  # 今日免费次数早已用完
    count_unsettled = AsyncMock(return_value=99)  # 并发闸门也早已超限
    monkeypatch.setattr(task_lifecycle, "get_sales_config", AsyncMock(return_value=fake_config))
    monkeypatch.setattr(task_lifecycle, "ensure_wallet", ensure_wallet)
    monkeypatch.setattr(task_lifecycle, "count_today_free_trial_tasks", count_free)
    monkeypatch.setattr(task_lifecycle, "count_unsettled_tasks", count_unsettled)

    for action in sorted(bid_wizard_free_trial.FREE_TRIAL_ACTIONS | bid_wizard_free_trial.PAID_ACTIONS):
        sales_config, free_trial = await task_lifecycle.authorize_wizard_qa_start(
            None, user_id="u-1", action=action
        )
        assert sales_config is fake_config, action
        assert free_trial is False, action

    ensure_wallet.assert_not_awaited()
    count_free.assert_not_awaited()
    count_unsettled.assert_not_awaited()


@pytest.mark.asyncio
async def test_wizard_qa_start_still_checks_quota_when_private_cloud_quota_enabled(monkeypatch):
    """按配额池计费的私有云（如西安经发）：同样不走免费试用，额度预检仍在。"""
    from backend.services import bid_wizard_free_trial

    s = _make_settings(billing_mode="private_cloud", private_cloud_quota_enabled=True)
    monkeypatch.setattr(quota_client, "get_settings", lambda: s)
    monkeypatch.setattr(task_lifecycle, "get_settings", lambda: s)
    check_ai = AsyncMock()
    monkeypatch.setattr(quota_client, "check_ai_quota", check_ai)
    ensure_wallet = AsyncMock()
    monkeypatch.setattr(task_lifecycle, "ensure_wallet", ensure_wallet)
    monkeypatch.setattr(task_lifecycle, "count_unsettled_tasks", AsyncMock(return_value=0))
    fake_config = SimpleNamespace(sales_multiplier=4)
    monkeypatch.setattr(task_lifecycle, "get_sales_config", AsyncMock(return_value=fake_config))

    sales_config, free_trial = await task_lifecycle.authorize_wizard_qa_start(
        None, user_id="u-1", action="tender_analysis"
    )

    assert (sales_config, free_trial) == (fake_config, False)
    check_ai.assert_awaited_once()
    ensure_wallet.assert_not_awaited()

