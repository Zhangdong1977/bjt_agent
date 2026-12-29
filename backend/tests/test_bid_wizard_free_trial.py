"""AI编标「未充值用户免费试用」付费墙后移（2026-11-29 用户决策）。

用户决策：未充值（可用余额 ≤ 0）的用户放开「解读招标文件 + 问卷」两步，放开到生成大纲之前。
此前零余额用户在 AI 编标第一步（解读）就被 402 拦住——近 30 天 25 个流失用户里 6 个（24%）停在这一步。

本文件覆盖四件事：
  1. action 全集与归类（services/bid_wizard_free_trial）：每个 _run_qa_task 调用点都归过类，
     大纲及之后一律付费，没归过类的 action 默认付费；
  2. 发起授权（task_lifecycle.authorize_wizard_qa_start）：零余额放行 / 付费墙 402 / 有余额照常
     计费 / 每日上限（北京时间跨日重置）/ 并发 409 / 上限配 0 关闭；
  3. 结算（billing.settle_task_consumption）：免费任务成本照记、销售点 0、不建 allocation；
     行判定是权威；别的类型传 waived=True 仍报错；
  4. 接线（api.bid_wizard._run_qa_task）：授权结果落进任务行 free_trial，发起到结算一路走通。

纯单测：假 DB（_AuthDb/_SettlementDb/_DbFactory）、SimpleNamespace、monkeypatch；不请求 conftest
的任何 fixture，不连数据库 / Redis（与 test_blind_check_cancel_reason.py 同一套手法）。
"""

from __future__ import annotations

import ast
import inspect
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from backend.api import bid_wizard as bid_wizard_module
from backend.api import open as open_module
from backend.config import Settings
from backend.models import BidWizardQaTask
from backend.services import billing as billing_module
from backend.services import task_lifecycle
from backend.services.bid_wizard_free_trial import (
    FREE_TRIAL_ACTIONS,
    FREE_TRIAL_LIMIT_CODE,
    FREE_TRIAL_LIMIT_MESSAGE,
    FREE_TRIAL_NOTE,
    PAID_ACTIONS,
    PAYWALL_MESSAGE,
    PAYWALL_MESSAGES_BY_ACTION,
    WIZARD_QA_OPERATION_NAME,
    beijing_day_start,
    is_free_trial_task,
)
from backend.services.blind_check_cancel import SESSION_CLOSED, SNAPSHOT_STALE, USER
from backend.utils.time_utils import utc_now


# ---------------------------------------------------------------------------
# 假 DB / 打桩
# ---------------------------------------------------------------------------


class _ScalarResult:
    def __init__(self, value):
        self.value = value

    def scalar_one_or_none(self):
        return self.value

    def scalar_one(self):
        return self.value


class _DbFactory:
    def __init__(self, db):
        self.db = db

    def __call__(self):
        factory = self

        class _Context:
            async def __aenter__(self):
                return factory.db

            async def __aexit__(self, *_args):
                return False

        return _Context()


def _async_value(value):
    async def _value(*_args, **_kwargs):
        return value

    return _value


def _wallet(recharge: str = "0", gift: str = "0") -> SimpleNamespace:
    total = Decimal(recharge) + Decimal(gift)
    return SimpleNamespace(
        user_id="user-1",
        recharge_balance_points=Decimal(recharge),
        gift_balance_points=Decimal(gift),
        balance_wen=int(total),
        points=0,
    )


_SALES_CONFIG = SimpleNamespace(
    sales_multiplier=Decimal("4"),
    # 各功能倍率都没单独配 → multiplier_for_task 回退全局 4（与生产默认一致）
    review_multiplier=None,
    duplicate_multiplier=None,
    blind_check_multiplier=None,
    bid_draft_multiplier=None,
    polish_multiplier=None,
    bid_wizard_qa_multiplier=None,
    bid_wizard_index_multiplier=None,
    bid_wizard_write_multiplier=None,
    ocr_multiplier=None,
)

# 固定「现在」：UTC 08:00 = 北京时间 16:00，所在自然日零点 = 前一天 UTC 16:00
_NOW = datetime(2026, 11, 29, 8, 0, 0, tzinfo=timezone.utc)
_TODAY_START = datetime(2026, 11, 28, 16, 0, 0, tzinfo=timezone.utc)
_YESTERDAY_LAST = datetime(2026, 11, 28, 15, 59, 59, tzinfo=timezone.utc)
_TOMORROW_START = datetime(2026, 11, 29, 16, 0, 0, tzinfo=timezone.utc)
_BEIJING = timezone(timedelta(hours=8))


def _minutes(count: int) -> timedelta:
    return timedelta(minutes=count)


def _free_row(started_at: datetime, *, user_id: str = "user-1", free_trial: bool = True) -> SimpleNamespace:
    return SimpleNamespace(user_id=user_id, free_trial=free_trial, started_at=started_at, created_at=started_at)


class _AuthDb:
    """授权路径的查询：今日免费次数按语句里的真实下界现算；7 张表的未结算计数里只有
    bid_wizard_qa_tasks 那一查返回 unsettled（其余为 0）；_run_qa_task 的去重查询返回 running_id。"""

    def __init__(self, *, free_rows=(), unsettled: int = 0, running_id: str | None = None) -> None:
        self.free_rows = list(free_rows)
        self.unsettled = unsettled
        self.running_id = running_id
        self.queries: list[str] = []
        self.added: list = []
        self.commits = 0

    async def execute(self, statement):
        text = str(statement).lower()
        self.queries.append(text)
        if "free_trial" in text:
            params = statement.compile().params
            day_start = next(value for value in params.values() if isinstance(value, datetime))
            user_id = next(value for value in params.values() if isinstance(value, str))
            used = sum(
                1
                for row in self.free_rows
                if row.user_id == user_id
                and row.free_trial is True
                and (row.started_at or row.created_at) >= day_start
            )
            return _ScalarResult(used)
        if "from bid_wizard_qa_tasks" in text and "count(" not in text:
            return _ScalarResult(self.running_id)
        return _ScalarResult(self.unsettled if "bid_wizard_qa_tasks" in text else 0)

    def add(self, value) -> None:
        self.added.append(value)

    async def commit(self) -> None:
        self.commits += 1
        # 真实会话里由 INSERT 带上的列默认值：id 与 billing_attempts
        for index, item in enumerate(self.added, start=1):
            if getattr(item, "id", None) is None:
                item.id = f"qa-{index}"
            if getattr(item, "billing_attempts", None) is None:
                item.billing_attempts = 0

    async def refresh(self, _value) -> None:
        return None


def _stub_lifecycle(monkeypatch, *, wallet: SimpleNamespace, daily_limit: int = 5, max_active: int = 3):
    """authorize_* 依赖的外部全部打桩：钱包行锁 / 额度过期 / 配置 / 销售配置 / 时钟。返回行锁调用记录。"""
    lock_calls: list[tuple] = []

    async def _ensure_wallet(_db, user_id, for_update=False):
        lock_calls.append((user_id, for_update))
        return wallet

    monkeypatch.setattr(task_lifecycle, "ensure_wallet", _ensure_wallet)
    monkeypatch.setattr(task_lifecycle, "expire_user_lots", _async_value(0))
    monkeypatch.setattr(
        task_lifecycle,
        "get_settings",
        lambda: SimpleNamespace(
            billing_max_active_tasks_per_user=max_active, bid_wizard_free_trial_daily_limit=daily_limit
        ),
    )
    monkeypatch.setattr(task_lifecycle, "get_sales_config", _async_value(_SALES_CONFIG))
    monkeypatch.setattr(task_lifecycle, "utc_now", lambda: _NOW)
    return lock_calls


def _paid_authorize_spy(monkeypatch) -> list[dict]:
    """把付费授权函数换成记录调用的替身（改前的 authorize_billable_task_start 在向导里的角色）。"""
    calls: list[dict] = []

    async def _spy(_db, *, user_id, operation_name, max_active_tasks=None):
        calls.append(
            {"user_id": user_id, "operation_name": operation_name, "max_active_tasks": max_active_tasks}
        )
        return _SALES_CONFIG

    monkeypatch.setattr(task_lifecycle, "authorize_billable_task_start", _spy)
    return calls


# ---------------------------------------------------------------------------
# 1. action 全集与归类
# ---------------------------------------------------------------------------


def _api_tree() -> ast.AST:
    return ast.parse(Path(bid_wizard_module.__file__).read_text(encoding="utf-8"))


def _endpoint_actions() -> dict[str, list[str]]:
    """路由 → 该处理函数里 _run_qa_task 传的 action 列表（按源码解析，不靠正则数行号）。"""
    out: dict[str, list[str]] = {}
    for node in ast.walk(_api_tree()):
        if not isinstance(node, (ast.AsyncFunctionDef, ast.FunctionDef)):
            continue
        route = None
        for decorator in node.decorator_list:
            if (
                isinstance(decorator, ast.Call)
                and isinstance(decorator.func, ast.Attribute)
                and decorator.func.attr in ("post", "put", "get", "delete")
                and decorator.args
                and isinstance(decorator.args[0], ast.Constant)
            ):
                route = f"{decorator.func.attr.upper()} {decorator.args[0].value}"
        if route is None:
            continue
        actions = [
            keyword.value.value
            for call in ast.walk(node)
            if isinstance(call, ast.Call) and isinstance(call.func, ast.Name) and call.func.id == "_run_qa_task"
            for keyword in call.keywords
            if keyword.arg == "action" and isinstance(keyword.value, ast.Constant)
        ]
        if actions:
            out[route] = actions
    return out


@pytest.mark.unit
def test_every_qa_endpoint_and_its_action_is_pinned_here():
    """_run_qa_task 的调用点全集。新增调用点会让这里失败——必须同时在 bid_wizard_free_trial 里归类。"""
    assert _endpoint_actions() == {
        "POST /wizards/{wizard_id}/analysis": ["tender_analysis"],
        "POST /wizards/{wizard_id}/questionnaire": ["questionnaire"],
        "POST /wizards/{wizard_id}/questionnaire/round": ["questionnaire"],
        "POST /wizards/{wizard_id}/qa/ask": ["qa_ask"],
        "POST /wizards/{wizard_id}/capability": ["capability"],
        "POST /wizards/{wizard_id}/spec": ["spec_generate"],
        "POST /wizards/{wizard_id}/spec/revise": ["spec_revise"],
    }


@pytest.mark.unit
def test_actions_are_classified_exactly_once_and_outline_is_paid():
    used = {action for actions in _endpoint_actions().values() for action in actions}
    # 归类是全集的一个划分：不漏、不重叠
    assert used == set(FREE_TRIAL_ACTIONS) | set(PAID_ACTIONS)
    assert not (FREE_TRIAL_ACTIONS & PAID_ACTIONS)
    # 生成大纲之前用户必需的步骤免费（侧栏追问服务于需求确认阶段，靠每日上限兜底）
    assert FREE_TRIAL_ACTIONS == {"tender_analysis", "questionnaire", "qa_ask"}
    # 大纲及之后、以及拿不准的 action 付费
    assert PAID_ACTIONS == {"spec_generate", "spec_revise", "capability"}


@pytest.mark.unit
def test_paid_wall_copy_and_limit_copy():
    assert PAYWALL_MESSAGE == "解读与问卷免费试用，生成大纲起需要点数，请先充值"
    assert FREE_TRIAL_LIMIT_MESSAGE == "今日免费试用次数已用完，充值后可继续"
    assert WIZARD_QA_OPERATION_NAME == "标书生成问答"
    # capability 在大纲之前但不在免费范围：文案单列，不能说成「生成大纲起」
    assert PAYWALL_MESSAGES_BY_ACTION["capability"] != PAYWALL_MESSAGE
    # 两类减免的 note 都以「不计费」结尾：note LIKE '%不计费' 可一并筛出
    assert FREE_TRIAL_NOTE.endswith("不计费") and billing_module.WAIVED_NOTE.endswith("不计费")
    assert FREE_TRIAL_NOTE != billing_module.WAIVED_NOTE


@pytest.mark.unit
def test_beijing_day_start_resets_at_beijing_midnight():
    # 北京时间 2026-11-29 23:59:59 → 当日零点 = UTC 11-28 16:00
    assert beijing_day_start(datetime(2026, 11, 29, 15, 59, 59, tzinfo=timezone.utc)) == _TODAY_START
    # 再过 1 秒进入北京时间 11-30 → 当日零点 = UTC 11-29 16:00
    assert beijing_day_start(_TOMORROW_START) == _TOMORROW_START
    # 零点整点属于当天
    assert beijing_day_start(_TODAY_START) == _TODAY_START
    # 非 UTC 时区输入也能换算（北京时间 11-30 09:00）
    assert beijing_day_start(datetime(2026, 11, 30, 9, 0, tzinfo=_BEIJING)) == _TOMORROW_START
    # 返回值带 UTC 时区，可直接与 TIMESTAMPTZ 列比较
    assert beijing_day_start(_NOW).tzinfo == timezone.utc


@pytest.mark.unit
def test_free_trial_flag_is_read_from_the_row_only():
    assert is_free_trial_task(SimpleNamespace(free_trial=True)) is True
    assert is_free_trial_task(SimpleNamespace(free_trial=False)) is False
    # 迁移前的历史行 / 测试替身：没有该属性 → 按付费处理
    assert is_free_trial_task(SimpleNamespace(id="legacy")) is False
    # 真 ORM 行未 flush 时列默认值还没落上去（None）→ 也按付费
    assert is_free_trial_task(BidWizardQaTask(action="questionnaire")) is False


@pytest.mark.unit
def test_daily_limit_setting_defaults_to_five_and_is_env_overridable(monkeypatch):
    assert Settings.model_fields["bid_wizard_free_trial_daily_limit"].default == 5
    monkeypatch.setenv("BID_WIZARD_FREE_TRIAL_DAILY_LIMIT", "2")
    assert Settings().bid_wizard_free_trial_daily_limit == 2


@pytest.mark.unit
def test_paid_authorization_signature_is_untouched_and_open_api_stays_on_it():
    """开放 API 通道（open.py）与其它 7 处付费入口仍走 authorize_billable_task_start，入参没变；
    免费试用只经 authorize_wizard_qa_start 这一个入口、只服务 AI 编标。"""
    params = list(inspect.signature(task_lifecycle.authorize_billable_task_start).parameters)
    # xajf：末尾多一个 quota_usage（parse_task 独立配额池，2026-11-09 私有云定制），公有云 wallet 下无效；
    # 本测试的意图是"免费试用没动付费授权的入参"，所以只核前四个参数没变、且 quota_usage 带默认值。
    assert params[:4] == ["db", "user_id", "operation_name", "max_active_tasks"]
    assert params[4:] == ["quota_usage"]
    assert (
        inspect.signature(task_lifecycle.authorize_billable_task_start).parameters["quota_usage"].default
        == "ai_task"
    )
    open_source = inspect.getsource(open_module)
    assert "authorize_billable_task_start" in open_source
    assert "authorize_wizard_qa_start" not in open_source
    assert "bid_wizard" not in open_source and "bid-wizard" not in open_source


@pytest.mark.unit
def test_interior_user_plays_no_part_in_the_wizard_authorization():
    """内部用户没有专门分支：与改前一样只看余额——有余额照常计费，零余额同样是免费试用 + 每日上限。"""
    for function in (task_lifecycle.authorize_billable_task_start, task_lifecycle.authorize_wizard_qa_start):
        assert "interior" not in inspect.getsource(function)


# ---------------------------------------------------------------------------
# 2. 发起授权
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.unit
async def test_zero_balance_user_is_granted_a_free_trial_for_analysis_and_questionnaire(monkeypatch):
    for action in ("tender_analysis", "questionnaire", "qa_ask"):
        wallet = _wallet()  # 零余额：连钱包都是刚建的空钱包
        lock_calls = _stub_lifecycle(monkeypatch, wallet=wallet)
        paid_calls = _paid_authorize_spy(monkeypatch)
        db = _AuthDb()

        sales_config, free_trial = await task_lifecycle.authorize_wizard_qa_start(
            db, user_id="user-1", action=action
        )

        assert (sales_config, free_trial) == (_SALES_CONFIG, True)
        # 不走付费授权（那条路零余额必 402）；钱包是锁着判定的
        assert paid_calls == []
        assert lock_calls == [("user-1", True)]
        # 免费也过了并发闸门（未结算计数把所有计费任务表都查过；今日免费次数那一查另算）
        # xajf 比 sales 多一张 tender_parse_records（招标文件解析，2026-10-14 私有云定制）→ 8 张
        unsettled_queries = [text for text in db.queries if "count(" in text and "free_trial" not in text]
        assert len(unsettled_queries) == 8
        assert any("tender_parse_records" in text for text in unsettled_queries)
        assert sum(1 for text in db.queries if "free_trial" in text) == 1


@pytest.mark.asyncio
@pytest.mark.unit
async def test_zero_balance_user_is_stopped_at_outline_with_the_paywall_copy(monkeypatch):
    """spec_generate / spec_revise / 未归类的 action：零余额一律 402，code 不变、文案换成付费墙说明。"""
    for action, message in (
        ("spec_generate", PAYWALL_MESSAGE),
        ("spec_revise", PAYWALL_MESSAGE),
        ("some_action_added_later", PAYWALL_MESSAGE),
        ("capability", PAYWALL_MESSAGES_BY_ACTION["capability"]),
    ):
        _stub_lifecycle(monkeypatch, wallet=_wallet())  # 付费授权函数用真的：它才是 402 的来源
        db = _AuthDb()

        with pytest.raises(HTTPException) as exc:
            await task_lifecycle.authorize_wizard_qa_start(db, user_id="user-1", action=action)

        detail = exc.value.detail
        assert exc.value.status_code == 402
        assert detail["code"] == "INSUFFICIENT_BALANCE"
        assert detail["message"] == message, action
        # 原有字段原样保留（前端 / E2E 按它们取数）
        assert detail["balance_wen"] == 0 and detail["available_points"] == 0.0
        # 没走到免费次数那一步
        assert not any("free_trial" in text for text in db.queries)


@pytest.mark.asyncio
@pytest.mark.unit
async def test_user_with_balance_keeps_the_paid_path_unchanged(monkeypatch):
    """有余额（充值点或赠送点都算）：解读 / 问卷照常走付费授权，与改前一致。"""
    for wallet in (_wallet(recharge="88.5"), _wallet(gift="3")):
        _stub_lifecycle(monkeypatch, wallet=wallet)
        paid_calls = _paid_authorize_spy(monkeypatch)
        db = _AuthDb()

        sales_config, free_trial = await task_lifecycle.authorize_wizard_qa_start(
            db, user_id="user-1", action="tender_analysis"
        )

        assert (sales_config, free_trial) == (_SALES_CONFIG, False)
        # 入参与改前 _run_qa_task 的调用一字不差
        assert paid_calls == [
            {"user_id": "user-1", "operation_name": "标书生成问答", "max_active_tasks": None}
        ]
        assert not any("free_trial" in text for text in db.queries)


@pytest.mark.asyncio
@pytest.mark.unit
async def test_sixth_free_task_of_the_day_is_rejected(monkeypatch):
    _stub_lifecycle(monkeypatch, wallet=_wallet())
    _paid_authorize_spy(monkeypatch)
    today = [_free_row(_TODAY_START + _minutes(index)) for index in range(5)]
    db = _AuthDb(free_rows=today)

    with pytest.raises(HTTPException) as exc:
        await task_lifecycle.authorize_wizard_qa_start(db, user_id="user-1", action="tender_analysis")

    detail = exc.value.detail
    assert exc.value.status_code == 402
    assert detail["code"] == FREE_TRIAL_LIMIT_CODE
    assert detail["message"] == FREE_TRIAL_LIMIT_MESSAGE
    assert detail["free_trial_used"] == 5 and detail["free_trial_limit"] == 5
    assert detail["balance_wen"] == 0 and detail["available_points"] == 0.0
    # 超限时不查并发闸门，也不会走到付费授权
    assert not any("count(" in text and "free_trial" not in text for text in db.queries)


@pytest.mark.asyncio
@pytest.mark.unit
async def test_daily_free_count_resets_at_beijing_midnight(monkeypatch):
    """北京时间跨日重置：23:59:59 时第 6 次被拦，1 秒后同一批记录算作昨天、重新放行。"""
    _stub_lifecycle(monkeypatch, wallet=_wallet())
    _paid_authorize_spy(monkeypatch)
    # 五条都落在北京时间 11-29 晚 19:00 之后
    rows = [
        _free_row(datetime(2026, 11, 29, 11, 0, 0, tzinfo=timezone.utc) + _minutes(index))
        for index in range(5)
    ]

    late_night = datetime(2026, 11, 29, 15, 59, 59, tzinfo=timezone.utc)  # 北京 23:59:59
    monkeypatch.setattr(task_lifecycle, "utc_now", lambda: late_night)
    with pytest.raises(HTTPException) as exc:
        await task_lifecycle.authorize_wizard_qa_start(
            _AuthDb(free_rows=rows), user_id="user-1", action="questionnaire"
        )
    assert exc.value.detail["code"] == FREE_TRIAL_LIMIT_CODE

    monkeypatch.setattr(task_lifecycle, "utc_now", lambda: _TOMORROW_START)  # 北京次日 00:00:00
    sales_config, free_trial = await task_lifecycle.authorize_wizard_qa_start(
        _AuthDb(free_rows=rows), user_id="user-1", action="questionnaire"
    )
    assert (sales_config, free_trial) == (_SALES_CONFIG, True)


@pytest.mark.asyncio
@pytest.mark.unit
async def test_daily_free_count_only_counts_this_users_free_tasks_of_today(monkeypatch):
    """别人的、昨天的、付费的行都不占我的今日额度；边界：零点整点的行算今天。"""
    _stub_lifecycle(monkeypatch, wallet=_wallet())
    _paid_authorize_spy(monkeypatch)
    rows = [
        _free_row(_TODAY_START, user_id="user-2"),  # 别的用户
        _free_row(_YESTERDAY_LAST),  # 昨天（北京时间）最后一秒
        _free_row(_NOW, free_trial=False),  # 付费任务
    ] + [_free_row(_TODAY_START + _minutes(index)) for index in range(4)]  # 今天已用 4 次
    assert await task_lifecycle.count_today_free_trial_tasks(_AuthDb(free_rows=rows), user_id="user-1") == 4

    # 第 5 次放行
    sales_config, free_trial = await task_lifecycle.authorize_wizard_qa_start(
        _AuthDb(free_rows=rows), user_id="user-1", action="qa_ask"
    )
    assert (sales_config, free_trial) == (_SALES_CONFIG, True)

    rows.append(_free_row(_NOW))  # 第 5 次用掉
    with pytest.raises(HTTPException) as exc:
        await task_lifecycle.authorize_wizard_qa_start(_AuthDb(free_rows=rows), user_id="user-1", action="qa_ask")
    assert exc.value.detail["free_trial_used"] == 5


@pytest.mark.asyncio
@pytest.mark.unit
async def test_free_trial_still_hits_the_active_task_gate(monkeypatch):
    """并发保护保留：免费任务同样受「未结算任务数」上限约束，超限 409 而不是放行。"""
    _stub_lifecycle(monkeypatch, wallet=_wallet(), max_active=3)
    _paid_authorize_spy(monkeypatch)
    db = _AuthDb(unsettled=3)

    with pytest.raises(HTTPException) as exc:
        await task_lifecycle.authorize_wizard_qa_start(db, user_id="user-1", action="tender_analysis")

    assert exc.value.status_code == 409
    assert exc.value.detail["code"] == "ACTIVE_BILLING_TASK_EXISTS"
    assert exc.value.detail["active_tasks"] == 3 and exc.value.detail["max_active_tasks"] == 3


@pytest.mark.asyncio
@pytest.mark.unit
async def test_limit_of_zero_switches_the_free_trial_off(monkeypatch):
    """上限配成 0 = 关闭免费试用：零余额用户回到改前的一律 402，文案也是原文案。"""
    _stub_lifecycle(monkeypatch, wallet=_wallet(), daily_limit=0)
    db = _AuthDb()

    with pytest.raises(HTTPException) as exc:
        await task_lifecycle.authorize_wizard_qa_start(db, user_id="user-1", action="tender_analysis")

    assert exc.value.status_code == 402
    assert exc.value.detail["code"] == "INSUFFICIENT_BALANCE"
    assert exc.value.detail["message"] == f"余额不足，请先充值后再发起{WIZARD_QA_OPERATION_NAME}"
    assert not any("free_trial" in text for text in db.queries)


@pytest.mark.asyncio
@pytest.mark.unit
async def test_daily_limit_follows_the_configured_value(monkeypatch):
    _stub_lifecycle(monkeypatch, wallet=_wallet(), daily_limit=2)
    _paid_authorize_spy(monkeypatch)
    rows = [_free_row(_TODAY_START + _minutes(index)) for index in range(2)]
    db = _AuthDb(free_rows=rows)

    with pytest.raises(HTTPException) as exc:
        await task_lifecycle.authorize_wizard_qa_start(db, user_id="user-1", action="tender_analysis")

    assert exc.value.detail["code"] == FREE_TRIAL_LIMIT_CODE
    assert exc.value.detail["free_trial_limit"] == 2 and exc.value.detail["free_trial_used"] == 2


# ---------------------------------------------------------------------------
# 3. 结算
# ---------------------------------------------------------------------------


def _qa_row(**overrides) -> SimpleNamespace:
    values = {
        "id": "qa-1",
        "user_id": "user-1",
        "action": "tender_analysis",
        "status": "completed",
        "billing_status": "pending",
        "billing_attempts": 0,
        "billing_error": None,
        "billing_settled_at": None,
        "billing_multiplier": Decimal("4"),
        "ocr_billing_multiplier": None,
        "usage_finalized_at": utc_now(),
        "free_trial": True,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


class _SettlementDb:
    """settle_task_consumption 用到的全部查询，按表给出答案（任务表 = bid_wizard_qa_tasks）。"""

    def __init__(self, *, task, cost_yuan: str = "2.000000") -> None:
        self.task = task
        self.cost_yuan = Decimal(cost_yuan)
        self.commits = 0
        self.added: list = []

    async def execute(self, statement):
        text = str(statement).lower()
        if "bid_wizard_qa_tasks" in text:
            return _ScalarResult(self.task)
        if "consumption_records" in text:
            return _ScalarResult(None)  # 尚无结算行
        if "ai_usage_records" in text:
            return _ScalarResult(Decimal("0") if "usage_type" in text else self.cost_yuan)
        if "user_wallets" in text:
            return _ScalarResult(_wallet(recharge="100"))
        if "from users" in text:
            return _ScalarResult(SimpleNamespace(username="tester"))
        raise AssertionError(f"_SettlementDb 没有为这条查询准备结果: {text[:160]}")

    def add(self, value) -> None:
        self.added.append(value)

    async def commit(self) -> None:
        self.commits += 1

    async def flush(self) -> None:
        return None


def _settlement_stubs(monkeypatch, *, task, cost_yuan: str = "2.000000"):
    allocate_calls: list = []
    db = _SettlementDb(task=task, cost_yuan=cost_yuan)

    async def _fake_allocate(_db, _wallet, **kwargs):
        allocate_calls.append(kwargs)
        return {
            "gift_used": Decimal("0"),
            "recharge_used": Decimal("80"),
            "earned_loyalty": 80,
            "before_recharge": Decimal("100"),
            "before_gift": Decimal("0"),
            "after_recharge": Decimal("20"),
            "after_gift": Decimal("0"),
            "folded_income": Decimal("80"),
            "weighted_unit_value": Decimal("1"),
        }

    monkeypatch.setattr(billing_module, "async_session_factory", _DbFactory(db))
    monkeypatch.setattr(billing_module, "allocate_consumption", _fake_allocate)
    monkeypatch.setattr(billing_module, "get_sales_config", _async_value(_SALES_CONFIG))
    return db, allocate_calls, db.added


def _added_types(added: list) -> list[str]:
    return [type(item).__name__ for item in added]


@pytest.mark.asyncio
@pytest.mark.unit
async def test_free_task_settles_with_cost_but_no_charge_and_no_allocation(monkeypatch):
    """零余额用户免费跑的解读 / 问卷：两条结算入口都不传入参（waived=None），行标记自动减免。"""
    for action in ("tender_analysis", "questionnaire"):
        db, allocate_calls, added = _settlement_stubs(monkeypatch, task=_qa_row(action=action))

        record = await billing_module.settle_task_consumption("bid_wizard_qa", "qa-1")

        assert record is not None
        # 成本照记、销售点为 0
        assert record.cost_cny == Decimal("2.000000")
        assert record.cost_points == Decimal("20.000000") and record.cost_points > 0
        assert record.sales_points == Decimal("0")
        assert record.consumed_wen == 0
        # 账目上可辨识，且与暗标减免的文案分开
        assert record.note == FREE_TRIAL_NOTE
        assert record.task_type == "bid_wizard_qa" and record.task_status == "completed"
        # 倍率快照照常落真实值（不是靠 0 倍率表达的免费）
        assert record.sales_multiplier == Decimal("4")
        # 不扣钱包：无 allocation、无钱包流水、无豆
        assert allocate_calls == []
        assert "WalletTransaction" not in _added_types(added)
        assert "ConsumptionAllocation" not in _added_types(added)
        assert record.gift_points_used == 0 and record.recharge_points_used == 0 and record.earned_points == 0
        assert record.recharge_balance_after == record.recharge_balance_before == Decimal("100")
        # 成本计入：这笔是净成本
        assert record.folded_income_yuan == 0 and record.profit_yuan == Decimal("-2.000000")
        assert db.task.billing_status == "settled" and db.commits >= 1


@pytest.mark.asyncio
@pytest.mark.unit
async def test_paid_qa_task_is_billed_as_before(monkeypatch):
    """有余额用户（行上 free_trial 为假）：成本 × 倍率照常扣点，与改前一致。"""
    for overrides in ({"free_trial": False}, {}):
        row = _qa_row(**overrides)
        if not overrides:
            del row.free_trial  # 迁移前的历史行：没有这一列
        db, allocate_calls, added = _settlement_stubs(monkeypatch, task=row)

        record = await billing_module.settle_task_consumption("bid_wizard_qa", "qa-1")

        assert record.sales_points == Decimal("80.00")  # 2 元 → 20 成本点 × 4
        assert record.consumed_wen == 80
        assert record.cost_points == Decimal("20.000000")
        assert record.note is None
        assert len(allocate_calls) == 1 and allocate_calls[0]["task_kind"] == "bid_wizard_qa"
        assert "WalletTransaction" in _added_types(added)
        assert db.task.billing_status == "settled"


@pytest.mark.asyncio
@pytest.mark.unit
async def test_waiver_is_decided_by_the_row_not_by_the_caller(monkeypatch):
    # 调用方传 True：行不是免费任务 → 不能强行减免
    db, allocate_calls, _ = _settlement_stubs(monkeypatch, task=_qa_row(free_trial=False))
    record = await billing_module.settle_task_consumption("bid_wizard_qa", "qa-1", waived=True)
    assert record.sales_points > 0 and len(allocate_calls) == 1 and record.note is None

    # 调用方显式关闭：行是免费任务 → 照常计费（显式 opt-out）
    db, allocate_calls, _ = _settlement_stubs(monkeypatch, task=_qa_row(free_trial=True))
    record = await billing_module.settle_task_consumption("bid_wizard_qa", "qa-1", waived=False)
    assert record.sales_points > 0 and len(allocate_calls) == 1 and record.note is None


@pytest.mark.asyncio
@pytest.mark.unit
async def test_failed_free_task_is_not_charged_either(monkeypatch):
    """免费的解读跑失败了：标记在发起时落定，零余额用户不会被扣成负数。"""
    for status in ("failed", "cancelled"):
        db, allocate_calls, added = _settlement_stubs(
            monkeypatch, task=_qa_row(status=status, free_trial=True)
        )

        record = await billing_module.settle_task_consumption("bid_wizard_qa", "qa-1")

        assert record.sales_points == Decimal("0") and record.note == FREE_TRIAL_NOTE
        assert record.task_status == status and allocate_calls == []
        assert "WalletTransaction" not in _added_types(added)
        assert db.task.billing_status == "settled"


@pytest.mark.asyncio
@pytest.mark.unit
async def test_waived_is_still_rejected_for_every_other_task_kind():
    """扩展到 bid_wizard_qa 之后，原有防御不变：其它类型传 waived=True 仍报错。"""
    for task_kind in ("review", "duplicate", "bid_draft", "polish", "bid_wizard_index", "bid_wizard_write"):
        with pytest.raises(ValueError, match="not supported for task kind"):
            await billing_module.settle_task_consumption(task_kind, "task-1", waived=True)


@pytest.mark.unit
def test_blind_check_waiver_rule_is_unchanged():
    """暗标减免仍只认「非用户原因取消」：与 AI 编标免费试用各走各的行判定。"""
    def _blind(status, reason):
        return SimpleNamespace(status=status, cancel_reason=reason)

    assert billing_module._waiver_note("blind_check", _blind("cancelled", SNAPSHOT_STALE)) == billing_module.WAIVED_NOTE
    assert billing_module._waiver_note("blind_check", _blind("cancelled", SESSION_CLOSED)) == billing_module.WAIVED_NOTE
    assert billing_module._waiver_note("blind_check", _blind("cancelled", USER)) is None
    assert billing_module._waiver_note("blind_check", _blind("cancelled", None)) is None
    assert billing_module._waiver_note("blind_check", _blind("failed", SNAPSHOT_STALE)) is None
    # 反过来：免费试用标记只对 AI 编标问答成立，暗标行上即使有也不认
    assert billing_module._waiver_note("blind_check", SimpleNamespace(status="completed", free_trial=True)) is None
    assert billing_module._waiver_note("bid_wizard_index", _qa_row(free_trial=True)) is None


@pytest.mark.unit
def test_settlement_entry_points_pass_no_waiver_argument():
    """两条结算入口（celery settle_task_billing / reconcile_task_billing）都不传 waived——
    免费任务靠行标记自动减免，三条路径一致靠的是这一条。"""
    from backend.tasks import billing_tasks as billing_tasks_module

    source = inspect.getsource(billing_tasks_module)
    assert "waived" not in source
    assert source.count("settle_task_consumption(") == 2


# ---------------------------------------------------------------------------
# 4. 接线：_run_qa_task 把授权结果落进任务行
# ---------------------------------------------------------------------------

_WIZARD = SimpleNamespace(id="wiz-1", project_id="proj-1")
_USER = SimpleNamespace(id="user-1", external_user_id=7, username="tester", enterprise_name=None, interior_user=False)


def _stub_finalize(monkeypatch) -> list[tuple]:
    finalized: list[tuple] = []

    async def _finalize(task_kind, task_id):
        finalized.append((task_kind, task_id))

    monkeypatch.setattr(task_lifecycle, "finalize_task_usage", _finalize)
    return finalized


async def _runner_ok():
    return {"ok": True}


@pytest.mark.asyncio
@pytest.mark.unit
async def test_free_analysis_and_questionnaire_run_from_start_to_settlement_without_charge(monkeypatch):
    """零余额用户：解读、问卷放行 → 任务行 free_trial=True → 结算 cost_points>0、sales_points=0、无分配记录。"""
    _stub_lifecycle(monkeypatch, wallet=_wallet())
    finalized = _stub_finalize(monkeypatch)
    db = _AuthDb()

    analysis = await bid_wizard_module._run_qa_task(db, _WIZARD, _USER, action="tender_analysis", runner=_runner_ok)
    questionnaire = await bid_wizard_module._run_qa_task(db, _WIZARD, _USER, action="questionnaire", runner=_runner_ok)

    assert analysis == {"ok": True} and questionnaire == {"ok": True}
    assert [(row.action, row.status, row.free_trial) for row in db.added] == [
        ("tender_analysis", "completed", True),
        ("questionnaire", "completed", True),
    ]
    # 免费任务同样以 pending 进入未结算集合（计入并发闸门）；倍率快照照常
    assert all(row.billing_status == "pending" for row in db.added)
    assert all(row.billing_multiplier == Decimal("4") for row in db.added)
    assert finalized == [("bid_wizard_qa", "qa-1"), ("bid_wizard_qa", "qa-2")]

    for row in db.added:
        row.usage_finalized_at = utc_now()  # 真实流程里由 finalize_task_usage 写
        sdb, allocate_calls, added = _settlement_stubs(monkeypatch, task=row)
        record = await billing_module.settle_task_consumption("bid_wizard_qa", row.id)
        assert record.cost_points > 0 and record.sales_points == Decimal("0")
        assert record.note == FREE_TRIAL_NOTE
        assert allocate_calls == [] and "ConsumptionAllocation" not in _added_types(added)
        assert sdb.task.billing_status == "settled"


@pytest.mark.asyncio
@pytest.mark.unit
async def test_zero_balance_user_gets_402_at_outline_and_no_task_row_is_created(monkeypatch):
    _stub_lifecycle(monkeypatch, wallet=_wallet())
    _stub_finalize(monkeypatch)
    db = _AuthDb()
    ran: list[str] = []

    async def _runner():
        ran.append("spec")
        return []

    for action in ("spec_generate", "spec_revise", "capability"):
        with pytest.raises(HTTPException) as exc:
            await bid_wizard_module._run_qa_task(db, _WIZARD, _USER, action=action, runner=_runner)

        assert exc.value.status_code == 402
        assert exc.value.detail["code"] == "INSUFFICIENT_BALANCE"
        assert "免费试用" in exc.value.detail["message"]

    # 拦在建任务行、调模型之前：没花一分钱，也没有需要回收的行
    assert ran == [] and db.added == [] and db.commits == 0


@pytest.mark.asyncio
@pytest.mark.unit
async def test_user_with_balance_is_billed_for_analysis_as_before(monkeypatch):
    """有余额用户：解读照常扣点——任务行 free_trial=False，结算走原付费路径。"""
    _stub_lifecycle(monkeypatch, wallet=_wallet(recharge="100"))
    _stub_finalize(monkeypatch)
    db = _AuthDb()

    await bid_wizard_module._run_qa_task(db, _WIZARD, _USER, action="tender_analysis", runner=_runner_ok)

    row = db.added[0]
    assert row.free_trial is False and row.status == "completed"
    row.usage_finalized_at = utc_now()
    _db, allocate_calls, added = _settlement_stubs(monkeypatch, task=row)
    record = await billing_module.settle_task_consumption("bid_wizard_qa", row.id)

    assert record.sales_points > 0 and record.note is None
    assert len(allocate_calls) == 1 and "WalletTransaction" in _added_types(added)


@pytest.mark.asyncio
@pytest.mark.unit
async def test_same_action_dedupe_still_returns_409_for_free_tasks(monkeypatch):
    _stub_lifecycle(monkeypatch, wallet=_wallet())
    _stub_finalize(monkeypatch)
    db = _AuthDb(running_id="qa-running")

    with pytest.raises(HTTPException) as exc:
        await bid_wizard_module._run_qa_task(db, _WIZARD, _USER, action="questionnaire", runner=_runner_ok)

    assert exc.value.status_code == 409
    assert db.added == []


# ---------------------------------------------------------------------------
# 5. 迁移与模型一致
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_free_trial_column_has_an_idempotent_migration_matching_the_model():
    """新代码引用的每一列都必须有对应迁移（同族教训 023/040/041/043/044）。"""
    migration = Path(billing_module.__file__).resolve().parents[1] / "migrations" / "053_bid_wizard_qa_free_trial.sql"
    sql = migration.read_text(encoding="utf-8")
    assert "ALTER TABLE bid_wizard_qa_tasks ADD COLUMN IF NOT EXISTS free_trial BOOLEAN NOT NULL DEFAULT FALSE;" in sql
    assert "COMMENT ON COLUMN bid_wizard_qa_tasks.free_trial" in sql

    column = BidWizardQaTask.__table__.c.free_trial
    assert column.nullable is False
    assert str(column.server_default.arg) == "false"
    assert column.default is not None and column.default.arg is False


# ---------------------------------------------------------------------------
# xajf 私有云（billing_mode=private_cloud）：没有钱包，计费走企业次数配额池
# ---------------------------------------------------------------------------


@pytest.mark.unit
@pytest.mark.parametrize("action", sorted(FREE_TRIAL_ACTIONS))
async def test_private_cloud_never_enters_free_trial_and_goes_through_quota_gate(monkeypatch, action):
    """私有云下钱包恒为 0——若不短路，解读/问卷/追问会被判成「免费试用」：
    既绕过 check_ai_quota() 配额预检，任务行又落 free_trial=True，而结算仍照常扣次。
    必须改走 authorize_billable_task_start（私有云下 = 配额预检 + 并发闸门），且不读钱包、不查免费次数。"""
    from backend.services import quota_client

    empty_wallet = SimpleNamespace(
        recharge_balance_points=Decimal("0"), gift_balance_points=Decimal("0"), balance_wen=0
    )
    lock_calls = _stub_lifecycle(monkeypatch, wallet=empty_wallet)
    paid_calls = _paid_authorize_spy(monkeypatch)
    monkeypatch.setattr(quota_client, "is_private_cloud", lambda: True)
    db = _AuthDb()

    sales_config, free_trial = await task_lifecycle.authorize_wizard_qa_start(
        db, user_id="user-1", action=action
    )

    assert (sales_config, free_trial) == (_SALES_CONFIG, False)
    assert paid_calls == [
        {"user_id": "user-1", "operation_name": WIZARD_QA_OPERATION_NAME, "max_active_tasks": None}
    ]
    assert lock_calls == []
    assert not any("free_trial" in text for text in db.queries)


@pytest.mark.unit
async def test_private_cloud_short_circuit_precedes_the_paid_action_branch(monkeypatch):
    """没归入免费试用的 action（付费 action）在私有云下同样只经 authorize_billable_task_start 一次，
    且不会被 paywall_message_for 改写文案——私有云 402 的 code 是配额码，不是 INSUFFICIENT_BALANCE。"""
    from backend.services import quota_client

    lock_calls = _stub_lifecycle(
        monkeypatch, wallet=SimpleNamespace(recharge_balance_points=Decimal("0"), gift_balance_points=Decimal("0"), balance_wen=0)
    )
    paid_calls = _paid_authorize_spy(monkeypatch)
    monkeypatch.setattr(quota_client, "is_private_cloud", lambda: True)
    db = _AuthDb()

    sales_config, free_trial = await task_lifecycle.authorize_wizard_qa_start(
        db, user_id="user-1", action="some_paid_action"
    )

    assert (sales_config, free_trial) == (_SALES_CONFIG, False)
    assert len(paid_calls) == 1
    assert lock_calls == []


@pytest.mark.unit
async def test_wallet_mode_still_grants_free_trial_after_private_cloud_guard(monkeypatch):
    """回归：wallet 模式（公有云）的免费试用路径不受私有云短路影响。"""
    from backend.services import quota_client

    zero_wallet = SimpleNamespace(
        recharge_balance_points=Decimal("0"), gift_balance_points=Decimal("0"), balance_wen=0
    )
    lock_calls = _stub_lifecycle(monkeypatch, wallet=zero_wallet)
    paid_calls = _paid_authorize_spy(monkeypatch)
    monkeypatch.setattr(quota_client, "is_private_cloud", lambda: False)
    db = _AuthDb()

    sales_config, free_trial = await task_lifecycle.authorize_wizard_qa_start(
        db, user_id="user-1", action=sorted(FREE_TRIAL_ACTIONS)[0]
    )

    assert (sales_config, free_trial) == (_SALES_CONFIG, True)
    assert paid_calls == []
    assert lock_calls == [("user-1", True)]
