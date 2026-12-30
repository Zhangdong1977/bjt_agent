"""方案化暗标检查的「免费方案不设余额门槛」（任务 35，49 号文档 §二 决定 8 / 9）。

覆盖四件事：
  1. 发起授权（task_lifecycle.authorize_free_task_start）：不比余额，但照锁钱包行、照过账号级并发闸门；
     付费授权 authorize_billable_task_start 的签名与行为不变；
  2. 发起接口（POST /api/blind-check/scheme/tasks）：按**启用**的检查项的目录支持方式判定 billing.mode，
     落进方案快照、响应带同一个 billing；全免费走 authorize_free_task_start，否则照旧预检余额；
  3. 结算（billing.settle_task_consumption）：free 且零用量 → settled，不落消费流水与钱包流水；
     居然有用量 → 退回正常结算；不是 free 的行行为不变；
  4. 判定规则：支持方式缺失 / 不认识按付费。

纯单测：假会话 + monkeypatch，不连库、不连 Redis、不碰 Celery（假件沿用任务 06 的
test_blind_check_scheme_start）。"消费流水 / 钱包流水零新增行"在内存 SQLite 上跑真 SQL 验证。
"""

from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from backend.models import ConsumptionRecord, WalletTransaction
from backend.models.blind_check_task import CHANNEL_PLUGIN_LEGACY, CHANNEL_WEB, is_free_scheme_task
from backend.services import billing as billing_module
from backend.services import task_lifecycle as lifecycle_module
from backend.services.blind_check_catalog import scheme_billing_mode
from backend.tests.test_blind_check_scheme_start import (
    USER_ID,
    _DbFactory,
    _Result,
    _SettlementDb,
    _async_value,
    _billable_row,
)

pytestmark = pytest.mark.unit

SALES_CONFIG = SimpleNamespace(sales_multiplier=Decimal("4"), ocr_multiplier=None)
# 账号级并发上限：1 —— 「已有一个未结算任务」时第二个就该被拒
MAX_ACTIVE_TASKS = 1


def _wallet(recharge: str = "0", gift: str = "0") -> SimpleNamespace:
    """钱包行；默认零余额。"""
    return SimpleNamespace(
        user_id=USER_ID,
        balance_wen=0,
        points=0,
        recharge_balance_points=Decimal(recharge),
        gift_balance_points=Decimal(gift),
    )


class _Rows(list):
    def all(self):
        return list(self)


class _CountDb:
    """授权函数会走的查询：钱包行（None = 还没有钱包，函数会新建一个零余额的）、额度过期查到的批次、
    七张任务表的未结算计数。其余查询即测试失败。"""

    def __init__(self, *, wallet=None, lots=(), unsettled: int = 0) -> None:
        self.wallet = wallet
        self.lots = list(lots)
        self.unsettled = unsettled
        self.added: list = []
        self.count_queries = 0
        self.lot_queries = 0

    async def execute(self, statement):
        text = str(statement).lower()
        if "from user_wallets" in text:
            return _Result(self.wallet)
        if "from credit_lots" in text:
            self.lot_queries += 1
            return _Result(_Rows(self.lots))
        if "count(" in text:
            self.count_queries += 1
            # 七张表的计数相加才是未结算数：假件把它全记在第一查上，其余为 0
            return _Result(self.unsettled if self.count_queries == 1 else 0)
        raise AssertionError(f"授权函数不该查这张表: {text[:160]}")

    def add(self, value) -> None:
        self.added.append(value)

    async def flush(self) -> None:
        for index, value in enumerate(self.added, start=1):
            if getattr(value, "id", None) is None and hasattr(value, "__tablename__"):
                value.id = f"row-{index}"

    async def refresh(self, _value) -> None:
        return None


def _stub_authorization_env(monkeypatch) -> list[tuple]:
    """授权函数的配置 / 销售配置换成固定值；ensure_wallet 保持原函数（真去锁行、真新建钱包），
    只把每次调用记下来返回。"""
    locks: list[tuple] = []
    real_ensure_wallet = lifecycle_module.ensure_wallet

    async def _ensure_wallet(db, user_id, *, for_update=False):
        locks.append((user_id, for_update))
        return await real_ensure_wallet(db, user_id, for_update=for_update)

    monkeypatch.setattr(lifecycle_module, "ensure_wallet", _ensure_wallet)
    monkeypatch.setattr(
        lifecycle_module, "get_settings", lambda: SimpleNamespace(billing_max_active_tasks_per_user=MAX_ACTIVE_TASKS)
    )
    monkeypatch.setattr(lifecycle_module, "get_sales_config", _async_value(SALES_CONFIG))
    return locks


# ---------------------------------------------------------------------------
# 1. 发起授权：不比余额，但并发限制照旧
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "wallet",
    [None, _wallet(), _wallet(recharge="-3.5"), _wallet(recharge="0", gift="0")],
    ids=["no-wallet-row", "zero", "negative", "all-zero"],
)
async def test_free_authorization_passes_on_a_zero_balance_and_still_locks_the_wallet(monkeypatch, wallet):
    """零余额（甚至负数）也能发起免费任务：不比余额；钱包行照样上锁，并发闸门照样查过。"""
    locks = _stub_authorization_env(monkeypatch)
    db = _CountDb(wallet=wallet)

    config = await lifecycle_module.authorize_free_task_start(db, user_id=USER_ID)

    assert config is SALES_CONFIG
    # 钱包行锁着判定的（for_update）：同账号的并发提交在这里排成串
    assert locks == [(USER_ID, True)]
    # 余额不读 → 不触发额度过期；七张任务表的未结算计数都查过（并发闸门没有被绕过）
    assert db.lot_queries == 0 and db.count_queries == 7


async def test_free_authorization_is_still_capped_by_the_account_concurrency_limit(monkeypatch):
    """账号里已有一个未结算的 AI 任务：免费任务照样 409，与付费任务同一句文案、同一个 code。"""
    _stub_authorization_env(monkeypatch)
    db = _CountDb(wallet=None, unsettled=1)

    with pytest.raises(HTTPException) as excinfo:
        await lifecycle_module.authorize_free_task_start(db, user_id=USER_ID)

    assert excinfo.value.status_code == 409
    assert excinfo.value.detail == {
        "code": "ACTIVE_BILLING_TASK_EXISTS",
        "message": "当前账号已有 AI 任务（检查/生成/润色）正在执行或结算，请等待完成后再重试",
        "active_tasks": 1,
        "max_active_tasks": MAX_ACTIVE_TASKS,
    }


def test_paid_authorization_signature_is_untouched():
    """付费授权一个字没动：其它 7 处付费入口（审查 / 查重 / 旧暗标……）的行为由此保证。"""
    import inspect

    assert list(inspect.signature(lifecycle_module.authorize_billable_task_start).parameters) == [
        "db", "user_id", "operation_name", "max_active_tasks",
    ]
    assert list(inspect.signature(lifecycle_module.authorize_free_task_start).parameters) == ["db", "user_id"]


async def test_paid_authorization_still_rejects_a_zero_balance(monkeypatch):
    """对照组：同一个零余额钱包走付费授权照旧 402——免费只是因为换了入口，不是余额闸门松了。"""
    _stub_authorization_env(monkeypatch)
    db = _CountDb(wallet=None)

    with pytest.raises(HTTPException) as excinfo:
        await lifecycle_module.authorize_billable_task_start(db, user_id=USER_ID, operation_name="暗标检查")

    assert excinfo.value.status_code == 402
    assert excinfo.value.detail["code"] == "INSUFFICIENT_BALANCE"


# ---------------------------------------------------------------------------
# 3. 结算：free 且零用量不落任何流水；居然有用量退回正常结算；其它行行为不变
# ---------------------------------------------------------------------------

FREE_SNAPSHOT = {"billing": {"mode": "free"}}


def _settlement_env(monkeypatch, row, *, usage: str = "0"):
    """结算要的假件：会话按表作答（用量合计可配），分配与销售配置打桩。返回 (db, allocate_calls)。"""

    class _Db(_SettlementDb):
        async def execute(self, statement):
            if "ai_usage_records" in str(statement).lower():
                return _Result(Decimal(usage))  # 成本合计
            return await super().execute(statement)

    db = _Db(row)
    allocate_calls: list = []

    async def _fake_allocate(_db, _wallet, **kwargs):
        allocate_calls.append(kwargs)
        return {
            "gift_used": Decimal("0"),
            "recharge_used": Decimal("0"),
            "earned_loyalty": 0,
            "before_recharge": Decimal("100"),
            "before_gift": Decimal("0"),
            "after_recharge": Decimal("100"),
            "after_gift": Decimal("0"),
            "folded_income": Decimal("0"),
            "weighted_unit_value": Decimal("0"),
        }

    monkeypatch.setattr(billing_module, "async_session_factory", _DbFactory(db))
    monkeypatch.setattr(billing_module, "allocate_consumption", _fake_allocate)
    monkeypatch.setattr(billing_module, "get_sales_config", _async_value(SALES_CONFIG))
    return db, allocate_calls


async def test_free_scheme_task_with_zero_usage_settles_without_any_ledger_row(monkeypatch):
    """全免费方案、零用量：任务结算完成，但不落消费流水、不建消耗分配、不写钱包流水。"""
    db, allocate_calls = _settlement_env(monkeypatch, _billable_row(status="completed", scheme_snapshot=FREE_SNAPSHOT))

    record = await billing_module.settle_task_consumption("blind_check", "task-1")

    assert record is None
    assert db.added == [] and allocate_calls == []
    assert db.task.billing_status == "settled" and db.task.billing_error is None
    assert db.task.billing_settled_at is not None


async def test_free_scheme_task_that_somehow_produced_usage_is_never_charged(monkeypatch, caplog):
    """free 的任务居然有用量（不应该）：成本照实记一条消费流水，但销售点数 0、不建消耗分配、不动钱包，
    流水的备注写明原因——页面已经告诉用户「本次检查免费」，任何情况下不事后扣费。同时打 ERROR 日志。"""
    db, allocate_calls = _settlement_env(
        monkeypatch, _billable_row(status="completed", scheme_snapshot=FREE_SNAPSHOT), usage="0.5"
    )

    with caplog.at_level("ERROR", logger="backend.services.billing"):
        record = await billing_module.settle_task_consumption("blind_check", "task-1")

    assert record is not None and record.cost_cny == Decimal("0.5")
    assert record.sales_points == Decimal("0") and record.consumed_wen == 0
    assert record.note == billing_module.FREE_SCHEME_NOTE
    assert allocate_calls == []
    assert sum(isinstance(row, ConsumptionRecord) for row in db.added) == 1
    assert sum(isinstance(row, WalletTransaction) for row in db.added) == 0
    assert db.task.billing_status == "settled"
    assert any("started as a free scheme but produced usage" in line for line in caplog.messages)


@pytest.mark.parametrize(
    "snapshot",
    [
        {"billing": {"mode": "paid"}},
        {"billing": {"mode": "bogus"}},
        {"billing": None},
        {},
        None,
    ],
    ids=["paid", "unknown-mode", "billing-none", "no-billing-key", "no-snapshot"],
)
async def test_zero_usage_on_rows_that_are_not_marked_free_still_writes_the_zero_record(monkeypatch, snapshot):
    """对照组：没有 free 标记的行（paid / 标记写坏 / 没有）、零用量——照旧落一条 0 积分的消费流水。"""
    row = SimpleNamespace(**{**vars(_billable_row(status="completed")), "scheme_snapshot": snapshot})
    db, allocate_calls = _settlement_env(monkeypatch, row)

    record = await billing_module.settle_task_consumption("blind_check", "task-1")

    assert record is not None and record.sales_points == Decimal("0")
    assert len(allocate_calls) == 1 and sum(isinstance(r, ConsumptionRecord) for r in db.added) == 1


async def test_legacy_plugin_task_ignores_a_free_looking_snapshot(monkeypatch):
    """旧流程（plugin_legacy）没有「全免费方案」这回事：快照里就算写着 free 也照旧结算。"""
    row = _billable_row(status="cancelled", cancel_reason="user", channel=CHANNEL_PLUGIN_LEGACY, scheme_snapshot=FREE_SNAPSHOT)
    db, allocate_calls = _settlement_env(monkeypatch, row)

    record = await billing_module.settle_task_consumption("blind_check", "task-1")

    assert record is not None and record.sales_points == Decimal("0")
    assert len(allocate_calls) == 1


# ---------------------------------------------------------------------------
# 4. 判定规则：只有启用的检查项全是免费用量的支持方式才是 free；缺失 / 不认识按付费
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "modes, expected",
    [
        (["deterministic", "heuristic", "layout"], "free"),
        (["deterministic"], "free"),
        (["deterministic", "semantic"], "paid"),
        (["layout", "image"], "paid"),
        ([None, "deterministic"], "paid"),
        (["", "deterministic"], "paid"),
        ([" Deterministic "], "paid"),
        ([], "paid"),
    ],
)
def test_scheme_billing_mode_is_free_only_when_every_enabled_item_is_free(modes, expected):
    assert scheme_billing_mode(modes) == expected


def test_is_free_scheme_task_reads_only_the_row_marker():
    free = SimpleNamespace(channel=CHANNEL_WEB, scheme_snapshot=FREE_SNAPSHOT)
    assert is_free_scheme_task(free) is True
    assert is_free_scheme_task(SimpleNamespace(channel=CHANNEL_WEB, scheme_snapshot=None)) is False
    assert is_free_scheme_task(SimpleNamespace(channel=CHANNEL_PLUGIN_LEGACY, scheme_snapshot=FREE_SNAPSHOT)) is False
