"""Billing domain services."""

import logging
import secrets
from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal, ROUND_HALF_UP
from typing import Any

from fastapi import HTTPException, status
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.config import get_settings
from backend.models import (
    AiUsageRecord,
    BillingOrder,
    BlindCheckTask,
    ConsumptionRecord,
    Project,
    ReviewTask,
    TASK_MODEL_BY_KIND,
    User,
    UserWallet,
    WalletTransaction,
    SalesPackage,
    async_session_factory,
)
from backend.schemas.billing import OrderPreviewResponse, PackageResponse
from backend.services.bid_wizard_free_trial import FREE_TRIAL_NOTE, is_free_trial_task
from backend.services.blind_check_cancel import waived_cancel_reason
from backend.services.operate_coupons import consume_coupon, release_coupon, reserve_coupon, validate_coupon
from backend.services.sales import (
    MONEY_QUANT,
    add_credit_lot,
    add_months,
    allocate_consumption,
    decimal_value,
    get_sales_config,
    get_sales_package,
    list_sales_packages,
    point_value,
    sync_legacy_balance,
)
from backend.utils.time_utils import utc_now

logger = logging.getLogger(__name__)

POINT_CENT_VALUE = 1  # 1 point = 1 cent = 0.01 CNY（充值时 1 积分抵 1 分钱）


@dataclass(frozen=True)
class RechargePackage:
    code: str
    name: str
    amount_cents: int
    balance_wen: int
    caution: str | None = None
    recharge_points: Decimal = Decimal("0")
    gift_points: Decimal = Decimal("0")
    validity_months: int = 12
    loyalty_deduction_limit: int | None = None
    icon_url: str | None = None


PACKAGES: dict[str, RechargePackage] = {
    # 测试套餐：1 分钱 / 200 点，仍走真实交行；prod 由 billing_hidden_package_codes 隐藏
    "test": RechargePackage("test", "测试套餐", 1, 200, "真实交行支付·0.01元"),
    "experience": RechargePackage("experience", "体验套餐", 3000, 350, "500页以上标书谨慎使用", Decimal("300"), Decimal("50")),
    "basic": RechargePackage("basic", "基础套餐", 10000, 1200, None, Decimal("1000"), Decimal("200")),
    "premium": RechargePackage("premium", "尊享套餐", 30000, 4000, None, Decimal("3000"), Decimal("1000")),
    "luxury": RechargePackage("luxury", "豪华套餐", 100000, 15000, None, Decimal("10000"), Decimal("5000")),
}


def _parse_codes(value: str) -> set[str]:
    return {part.strip() for part in value.split(",") if part.strip()}


def _is_package_visible(code: str, settings) -> bool:
    """套餐是否对终端用户可见。

    两道闸门，任一命中即隐藏：
    1. fail-closed：测试套餐（code="test"）默认隐藏，仅在 billing_test_package_enabled=true 时显示。
       这样即使漏配 BILLING_HIDDEN_PACKAGE_CODES，prod 也不会暴露 1 分钱测试套餐。
    2. 显式隐藏清单 billing_hidden_package_codes（逗号分隔），用于运维按需下架任意套餐。
    """
    if code == "test" and not settings.billing_test_package_enabled:
        return False
    if code in _parse_codes(settings.billing_hidden_package_codes):
        return False
    return True


def list_packages() -> list[PackageResponse]:
    settings = get_settings()
    return [
        PackageResponse(
            code=item.code,
            name=item.name,
            amount_cents=item.amount_cents,
            balance_wen=item.balance_wen,
            caution=item.caution,
            recharge_points=float(item.recharge_points or item.balance_wen),
            gift_points=float(item.gift_points),
            total_points=float(item.recharge_points + item.gift_points) if item.recharge_points else float(item.balance_wen),
            validity_months=item.validity_months,
            loyalty_deduction_limit=item.loyalty_deduction_limit,
            icon_url=item.icon_url,
        )
        for item in PACKAGES.values()
        if _is_package_visible(item.code, settings)
    ]


def get_package(package_code: str) -> RechargePackage:
    package = PACKAGES.get(package_code)
    if not package:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="套餐不存在")
    return package


async def ensure_wallet(db: AsyncSession, user_id: str, *, for_update: bool = False) -> UserWallet:
    stmt = select(UserWallet).where(UserWallet.user_id == user_id)
    if for_update:
        stmt = stmt.with_for_update().execution_options(populate_existing=True)
    result = await db.execute(stmt)
    wallet = result.scalar_one_or_none()
    if wallet:
        # Expand/contract compatibility: before migration legacy rows only have
        # balance_wen. Conservatively classify that balance as recharge points.
        if (
            decimal_value(wallet.recharge_balance_points) == 0
            and decimal_value(wallet.gift_balance_points) == 0
            and wallet.balance_wen != 0
        ):
            wallet.recharge_balance_points = point_value(wallet.balance_wen)
        return wallet
    wallet = UserWallet(
        user_id=user_id,
        balance_wen=0,
        points=0,
        recharge_balance_points=Decimal("0"),
        gift_balance_points=Decimal("0"),
    )
    db.add(wallet)
    await db.flush()
    await db.refresh(wallet)
    return wallet


def cost_to_points(cost_cny: Decimal | float | str | None) -> Decimal:
    if cost_cny is None:
        return Decimal("0.000000")
    cost = Decimal(str(cost_cny))
    if cost <= 0:
        return Decimal("0.000000")
    # Cost comes from the six-decimal AI usage ledger. Preserve that precision
    # until the final sales-points calculation; only sales points are rounded
    # to two decimals by the product rule.
    return (cost * Decimal("10")).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)


def sales_points_for(cost_cny: Decimal | float | str | None, multiplier: Decimal | float | str) -> Decimal:
    return point_value(cost_to_points(cost_cny) * Decimal(str(multiplier)))


def split_sales_points(
    cost_total: Decimal | float | str | None,
    cost_ocr: Decimal | float | str | None,
    multiplier: Decimal | float | str,
    ocr_multiplier: Decimal | float | str | None,
) -> Decimal:
    """OCR 拆分计价（迁移 051）。

    ``ocr_multiplier`` 为 None 时不拆分：全额按功能倍率（与历史口径逐字节一致）；
    非 None（含 0 = OCR 部分免费）时，OCR 成本小计按 OCR 倍率、其余成本按功能
    倍率，分段各自舍入（ROUND_HALF_UP 2 位）后相加。
    """
    total = decimal_value(cost_total)
    ocr = decimal_value(cost_ocr)
    if ocr_multiplier is None:
        return sales_points_for(total, multiplier)
    return sales_points_for(total - ocr, multiplier) + sales_points_for(ocr, ocr_multiplier)


def cost_to_wen(cost_cny: Decimal | float | str | None) -> int:
    """Legacy alias using the default 4x multiplier, rounded half-up."""
    return int(sales_points_for(cost_cny, Decimal("4")).to_integral_value(rounding=ROUND_HALF_UP))


async def list_runtime_packages(db: AsyncSession) -> list[PackageResponse]:
    rows = await list_sales_packages(db, online_only=True)
    settings = get_settings()
    return [_package_response(row) for row in rows if _is_package_visible(row.code, settings)]


async def get_runtime_package(db: AsyncSession, package_code: str) -> SalesPackage:
    settings = get_settings()
    if not _is_package_visible(package_code, settings):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="套餐不存在或已下线")
    return await get_sales_package(db, package_code, require_online=True)


def _package_response(item: SalesPackage) -> PackageResponse:
    recharge = point_value(item.recharge_points)
    gift = point_value(item.gift_points)
    total = recharge + gift
    return PackageResponse(
        code=item.code,
        name=item.name,
        amount_cents=item.amount_cents,
        balance_wen=int(total.to_integral_value(rounding=ROUND_HALF_UP)),
        caution=item.caution,
        icon_url=item.icon_url,
        recharge_points=float(recharge),
        gift_points=float(gift),
        total_points=float(total),
        validity_months=item.validity_months,
        loyalty_deduction_limit=item.loyalty_deduction_limit,
    )


def generate_order_no() -> str:
    return f"BJT{utc_now().strftime('%Y%m%d%H%M%S')}{secrets.token_hex(3).upper()}"


async def preview_order(
    db: AsyncSession,
    current_user: User,
    *,
    package_code: str,
    coupon_id: int | None,
    use_points: int,
) -> OrderPreviewResponse:
    package = await get_runtime_package(db, package_code)
    wallet = await ensure_wallet(db, current_user.id)

    coupon_amount_cents = 0
    coupon_benefit_type = None
    coupon_gift_points = Decimal("0")
    if coupon_id is not None:
        coupon = await validate_coupon(
            current_user.username,
            coupon_id,
            order_amount_cents=package.amount_cents,
        )
        coupon_benefit_type = coupon.benefit_type
        if coupon.benefit_type == "gift":
            coupon_gift_points = point_value(coupon.gift_points)
        else:
            coupon_amount_cents = min(coupon.amount_cents, package.amount_cents)

    remaining_after_coupon = max(0, package.amount_cents - coupon_amount_cents)
    max_points_by_amount = remaining_after_coupon // POINT_CENT_VALUE
    requested_points = max(0, use_points)
    package_limit = package.loyalty_deduction_limit
    points_used = min(
        requested_points,
        wallet.points,
        max_points_by_amount,
        package_limit if package_limit is not None else max_points_by_amount,
    )
    points_amount_cents = points_used * POINT_CENT_VALUE
    actual_payment_cents = max(0, remaining_after_coupon - points_amount_cents)

    return OrderPreviewResponse(
        package_code=package.code,
        product_name=package.name,
        order_amount_cents=package.amount_cents,
        coupon_amount_cents=coupon_amount_cents,
        points_used=points_used,
        points_amount_cents=points_amount_cents,
        actual_payment_cents=actual_payment_cents,
        package_balance_wen=int(
            (decimal_value(package.recharge_points) + decimal_value(package.gift_points) + coupon_gift_points).to_integral_value(
                rounding=ROUND_HALF_UP
            )
        ),
        current_balance_wen=wallet.balance_wen,
        current_points=wallet.points,
        recharge_points=float(package.recharge_points),
        gift_points=float(decimal_value(package.gift_points) + coupon_gift_points),
        total_points=float(decimal_value(package.recharge_points) + decimal_value(package.gift_points) + coupon_gift_points),
        validity_months=package.validity_months,
        loyalty_deduction_limit=package.loyalty_deduction_limit,
        current_recharge_points=float(wallet.recharge_balance_points),
        current_gift_points=float(wallet.gift_balance_points),
        coupon_benefit_type=coupon_benefit_type,
        coupon_gift_points=float(coupon_gift_points),
    )


async def create_order(
    db: AsyncSession,
    current_user: User,
    *,
    package_code: str,
    coupon_id: int | None,
    use_points: int,
) -> BillingOrder:
    package = await get_runtime_package(db, package_code)
    wallet = await ensure_wallet(db, current_user.id)
    preview = await preview_order(
        db,
        current_user,
        package_code=package_code,
        coupon_id=coupon_id,
        use_points=use_points,
    )

    coupon_code = None
    order_no = generate_order_no()
    if coupon_id is not None:
        coupon = await reserve_coupon(
            current_user.username,
            coupon_id,
            order_amount_cents=package.amount_cents,
            order_no=order_no,
        )
        coupon_code = coupon.code

    order = BillingOrder(
        order_no=order_no,
        user_id=current_user.id,
        product_code=package.code,
        product_name=package.name,
        status="pending",
        order_amount_cents=preview.order_amount_cents,
        actual_payment_cents=preview.actual_payment_cents,
        package_balance_wen=preview.package_balance_wen,
        recharge_points=point_value(package.recharge_points),
        gift_points=point_value(decimal_value(package.gift_points) + decimal_value(preview.coupon_gift_points)),
        total_points=point_value(decimal_value(package.recharge_points) + decimal_value(package.gift_points) + decimal_value(preview.coupon_gift_points)),
        validity_months=package.validity_months,
        recharge_balance_before=point_value(wallet.recharge_balance_points),
        gift_balance_before=point_value(wallet.gift_balance_points),
        coupon_id=coupon_id,
        coupon_code=coupon_code,
        coupon_amount_cents=preview.coupon_amount_cents,
        coupon_benefit_type=preview.coupon_benefit_type,
        coupon_gift_points=point_value(preview.coupon_gift_points),
        points_used=preview.points_used,
        points_amount_cents=preview.points_amount_cents,
        expires_at=utc_now() + timedelta(minutes=30),
    )
    try:
        db.add(order)
        await db.flush()
        if order.actual_payment_cents == 0:
            # complete_order owns the lock order: order row first, wallet row
            # second. Do not pass the previously read, unlocked wallet here.
            await complete_order(db, current_user, order)
    except Exception:
        if coupon_id is not None:
            try:
                await release_coupon(coupon_id, order_no)
            except Exception:
                logger.exception("[billing] failed to release coupon reservation for order %s", order_no)
        raise
    return order


async def complete_order(
    db: AsyncSession,
    current_user: User,
    order: BillingOrder,
    *,
    wallet: UserWallet | None = None,
    allow_expired_if_paid: bool = False,
) -> BillingOrder:
    """Complete a recharge order: deduct loyalty points, add balance units, write the wallet transaction.

    Args:
        allow_expired_if_paid: 设为 True 时跳过 expires_at 过期校验。
            场景：交行真实付款回调晚于订单 30 分钟过期（用户离开页面、回调未及时接收等），
            定时任务扫到交行 SUCCESS 后必须强制入账——钱已收就必须给点，否则吞钱。
            默认 False 保持 API 端点（get_order_status 等）的原有行为：过期即拒绝。
    """
    # Serialize every completion path (poller, status endpoint and zero-pay
    # checkout) on the order row. A wallet lock alone does not prevent two
    # requests that both loaded the order as pending from crediting twice.
    locked_order = (
        await db.execute(
            select(BillingOrder)
            .where(BillingOrder.id == order.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if locked_order is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="订单不存在")
    order = locked_order
    if order.user_id != current_user.id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="订单不存在")
    if order.status == "completed":
        return order
    if order.status != "pending":
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="订单状态不可支付")
    if order.expires_at < utc_now() and not allow_expired_if_paid:
        order.status = "cancelled"
        await db.flush()
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="订单已过期")

    if wallet is None:
        result = await db.execute(
            select(UserWallet)
            .where(UserWallet.user_id == current_user.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        wallet = result.scalar_one_or_none()
        if wallet is None:
            wallet = await ensure_wallet(db, current_user.id)

    if wallet.points < order.points_used:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="积分余额不足")

    if order.coupon_id is not None:
        try:
            await consume_coupon(order.coupon_id, order.order_no)
        except HTTPException:
            if not allow_expired_if_paid:
                raise
            # A genuinely paid, late callback must never be turned into a
            # swallowed payment because its 30-minute coupon reservation was
            # already released or reused. Preserve the recharge and leave an
            # ERROR audit trail for manual coupon reconciliation.
            logger.error(
                "[billing] paid expired order %s could not consume coupon %s; "
                "continuing credit to avoid swallowing payment",
                order.order_no,
                order.coupon_id,
                exc_info=True,
            )

    order.recharge_balance_before = point_value(wallet.recharge_balance_points)
    order.gift_balance_before = point_value(wallet.gift_balance_points)
    wallet.points -= order.points_used
    order.status = "completed"
    order.paid_at = utc_now()
    total_points = point_value(decimal_value(order.recharge_points) + decimal_value(order.gift_points))
    order.total_points = total_points
    order.unit_value_yuan = (
        (Decimal(order.actual_payment_cents) / Decimal("100") / total_points).quantize(
            Decimal("0.00000001"), rounding=ROUND_HALF_UP
        )
        if total_points > 0
        else Decimal("0")
    )
    expires_at = add_months(order.paid_at, order.validity_months)
    await add_credit_lot(
        db,
        wallet,
        lot_type="recharge",
        source_type="billing_order",
        source_id=order.id,
        points=point_value(order.recharge_points),
        unit_value_yuan=decimal_value(order.unit_value_yuan),
        expires_at=expires_at,
        external_user_id=current_user.external_user_id,
        description=f"{order.product_name}充值点数",
    )
    await add_credit_lot(
        db,
        wallet,
        lot_type="gift",
        source_type="billing_order",
        source_id=order.id,
        points=point_value(order.gift_points),
        unit_value_yuan=decimal_value(order.unit_value_yuan),
        expires_at=expires_at,
        external_user_id=current_user.external_user_id,
        description=f"{order.product_name}赠送点数",
    )
    sync_legacy_balance(wallet)
    order.recharge_balance_after = point_value(wallet.recharge_balance_points)
    order.gift_balance_after = point_value(wallet.gift_balance_points)
    order.balance_after_wen = wallet.balance_wen

    db.add(
        WalletTransaction(
            user_id=current_user.id,
            transaction_type="recharge",
            balance_delta_wen=int(total_points.to_integral_value(rounding=ROUND_HALF_UP)),
            balance_after_wen=wallet.balance_wen,
            points_delta=-order.points_used,
            points_after=wallet.points,
            reference_type="order",
            reference_id=order.id,
            description=f"{order.product_name}充值",
        )
    )
    await db.flush()

    return order


class BillingNotReady(RuntimeError):
    """The task is not yet safe to settle from its durable usage ledger."""


async def _mark_settlement_retry(task_kind: str, task_id: str, exc: Exception) -> None:
    model = TASK_MODEL_BY_KIND.get(task_kind, ReviewTask)
    async with async_session_factory() as db:
        task = (
            await db.execute(select(model).where(model.id == task_id).with_for_update())
        ).scalar_one_or_none()
        if task is None or task.billing_status in {"legacy", "settled"}:
            return
        task.billing_attempts += 1
        task.billing_status = "retry"
        task.billing_error = str(exc)[:2_000]
        await db.commit()


# 减免流水在 consumption_records.note 上的标记：对账、巡检按它筛出「零扣点但有成本」的行。
WAIVED_NOTE = "系统原因中止，不计费"

# 允许减免的任务类型：暗标检查（非用户原因取消，迁移 052）、AI 编标问答（未充值用户免费试用，
# 迁移 053）。对别的类型显式传 waived=True 是调用错误——settle_task_consumption 直接报错。
_WAIVER_CAPABLE_KINDS = frozenset({"blind_check", "bid_wizard_qa"})


def _waiver_note(task_kind: str, task: Any) -> str | None:
    """任务行若符合减免条件，返回要写进 consumption_records.note 的标记，否则 None。

    只看行上**发起时落定**的标记，不看钱包现值（钱包在任务发起到结算之间会变）：
      * blind_check：status == "cancelled" 且 cancel_reason 是非用户原因（迁移 052）。
        completed / failed 不减免——看门狗把悬挂任务扫成 failed 时必须照常计费。
      * bid_wizard_qa：free_trial 列为真（迁移 053）。任何终态都减免——免费的解读 / 问卷
        跑失败了，也不能向发起时就没有余额的用户扣点。
    """
    if task_kind == "blind_check":
        return WAIVED_NOTE if waived_cancel_reason(task) is not None else None
    if task_kind == "bid_wizard_qa" and is_free_trial_task(task):
        return FREE_TRIAL_NOTE
    return None


def _waived_allocation(wallet: UserWallet) -> dict[str, Decimal | int]:
    """``allocate_consumption`` 的零扣点替身：同样的返回结构，但不碰钱包、额度与台账。"""
    zero = Decimal("0")
    before_recharge = point_value(wallet.recharge_balance_points)
    before_gift = point_value(wallet.gift_balance_points)
    return {
        "gift_used": zero,
        "recharge_used": zero,
        "earned_loyalty": 0,
        "before_recharge": before_recharge,
        "before_gift": before_gift,
        "after_recharge": before_recharge,
        "after_gift": before_gift,
        "folded_income": zero,
        "weighted_unit_value": zero,
    }


async def settle_task_consumption(
    task_kind: str, task_id: str, *, waived: bool | None = None
) -> ConsumptionRecord | None:
    """Settle any terminal billable task exactly once from durable usage rows.

    Failed and cancelled tasks are intentionally billable: provider cost may
    have been incurred before the terminal business status was reached.

    ``waived`` — the explicit exceptions, two kinds, both decided by the
    database row and never by the wallet's current balance:

    * ``blind_check`` (2026-11-28, 批次一 1.1): a check the *system* stopped
      (Word panel closed, document snapshot went stale, active document
      switched) did not deliver a result the user chose to abandon.
    * ``bid_wizard_qa`` (2026-11-29 用户决策): a micro task granted as a
      **free trial** at start because the user had no balance (解读 / 问卷 /
      追问).  The row carries ``free_trial = True`` (migration 053).

    In both cases the consumption row is still written with the real
    ``cost_cny``/``cost_points`` so cost accounting stays complete, but
    ``sales_points`` is 0, the wallet is untouched and no
    ``ConsumptionAllocation`` is created.  The row's ``note`` tells the two
    apart (``WAIVED_NOTE`` / ``FREE_TRIAL_NOTE``).

    Three states, all subject to the same row check under the task row lock
    (``_waiver_note``)::

        None (default)  waive automatically when the database row qualifies
        True            caller proposes waiving; the row must still qualify
        False           never waive this settlement (explicit opt-out)

    The row check is authoritative: a caller cannot force a waiver onto a
    row that does not qualify (a user-cancelled check, a paid wizard task, a
    task the watchdog turned into ``failed``), and with the default every
    settlement entry point (``settle_task_billing``, ``reconcile_task_billing``)
    behaves identically without each having to repeat the rule.
    """

    if task_kind not in {
        "review",
        "duplicate",
        "blind_check",
        "bid_draft",
        "polish",
        "bid_wizard_qa",
        "bid_wizard_index",
        "bid_wizard_write",
        "tender_parse",
    }:
        raise ValueError(f"unsupported task kind: {task_kind}")
    # 减免只对 _WAIVER_CAPABLE_KINDS 成立（其它 kind 的行上没有可判定的标记）。对别的 kind 显式
    # 传 waived=True 属于调用错误：报错，不要静默忽略——那会让调用方以为减免生效了。
    # 默认值 None 与 False 都不会触发减免，不需要拦。
    if waived is True and task_kind not in _WAIVER_CAPABLE_KINDS:
        raise ValueError(f"waived settlement is not supported for task kind: {task_kind}")
    model = TASK_MODEL_BY_KIND.get(task_kind, ReviewTask)
    try:
        async with async_session_factory() as db:
            task = (
                await db.execute(select(model).where(model.id == task_id).with_for_update())
            ).scalar_one_or_none()
            if task is None:
                return None
            if isinstance(task, ReviewTask) and task.task_type != task_kind:
                return None
            if task.billing_status == "legacy":
                return None

            existing = (
                await db.execute(
                    select(ConsumptionRecord).where(ConsumptionRecord.task_id == task_id)
                )
            ).scalar_one_or_none()
            if existing is not None:
                task.billing_status = "settled"
                task.billing_error = None
                task.billing_settled_at = task.billing_settled_at or utc_now()
                await db.commit()
                return existing
            if task.status not in {"completed", "failed", "cancelled"}:
                return None
            if task.usage_finalized_at is None:
                raise BillingNotReady("任务用量尚未完成持久化，暂不结算")

            # 减免生效 = 调用方没有显式关闭（waived is not False）且 数据库里的行确实符合减免条件
            # （_waiver_note：暗标=非用户原因取消；AI 编标问答=发起时落的 free_trial 标记）。
            # 行判定是权威：调用方传 True 也不能让不符合的行被减免；默认值 None 下两条结算入口
            # （settle_task_billing / reconcile_task_billing）自动一致，不需要各写一遍规则。
            # 看门狗把悬挂的暗标任务扫成 failed 的行因为不是 cancelled，永远进不了减免。
            waiver_note = _waiver_note(task_kind, task)
            waived = waived is not False and waiver_note is not None

            task.billing_status = "processing"
            task.billing_attempts += 1

            if task_kind == "blind_check":
                project = None
                user_id = task.user_id
                project_id = None
                project_name = task.document_name or "暗标检查"
            elif task_kind == "polish":
                project = None
                user_id = task.user_id
                project_id = None
                project_name = "AI 润色"
            elif task_kind == "bid_wizard_qa":
                project = None
                user_id = task.user_id
                project_id = None
                project_name = "AI编标问答"
            elif task_kind == "bid_wizard_index":
                project = None
                user_id = task.user_id
                project_id = None
                project_name = "AI编标素材索引"
            elif task_kind == "tender_parse":
                # 招标文件解析：独立记录不挂 Project（需求 §8 Q10 默认）
                project = None
                user_id = task.user_id
                project_id = None
                project_name = "招标文件解析"
            else:
                project = (
                    await db.execute(select(Project).where(Project.id == task.project_id))
                ).scalar_one_or_none()
                if project is None:
                    raise BillingNotReady("计费任务关联项目不存在")
                user_id = project.user_id
                project_id = project.id
                project_name = project.name

            user = (
                await db.execute(select(User).where(User.id == user_id))
            ).scalar_one_or_none()
            config = await get_sales_config(db)
            # Use an explicit None/empty check instead of `or`: a multiplier of 0
            # (free feature) is falsy and would otherwise fall back to the global
            # multiplier, silently re-enabling billing on a free task.
            effective_multiplier = (
                task.billing_multiplier
                if task.billing_multiplier not in (None, "")
                else config.sales_multiplier
            )
            multiplier = decimal_value(effective_multiplier)
            cost_yuan = decimal_value(
                (
                    await db.execute(
                        select(func.coalesce(func.sum(AiUsageRecord.cost_cny), 0)).where(
                            AiUsageRecord.task_id == task_id
                        )
                    )
                ).scalar_one()
            )
            cost_points = cost_to_points(cost_yuan)
            # OCR 拆分计价（迁移 051）：usage_type='ocr' 的成本小计按独立 OCR 倍率
            # 计价。任务行快照优先（与 billing_multiplier 同原则），NULL 回退当下
            # config.ocr_multiplier；仍为 NULL = 不拆分，全额按功能倍率——与历史
            # 行为逐字节一致。baidu_seal 印章流水成本恒 0，计入小计不影响金额。
            ocr_cost_yuan = decimal_value(
                (
                    await db.execute(
                        select(func.coalesce(func.sum(AiUsageRecord.cost_cny), 0)).where(
                            AiUsageRecord.task_id == task_id,
                            AiUsageRecord.usage_type == "ocr",
                        )
                    )
                ).scalar_one()
            )
            effective_ocr_multiplier = (
                task.ocr_billing_multiplier
                if task.ocr_billing_multiplier not in (None, "")
                else config.ocr_multiplier
            )
            if effective_ocr_multiplier not in (None, ""):
                ocr_multiplier = decimal_value(effective_ocr_multiplier)
            else:
                ocr_multiplier = None
            sales_points = split_sales_points(cost_yuan, ocr_cost_yuan, multiplier, ocr_multiplier)

            # ============ 私有云模式：结算改为向私有云后台上报次数消耗 ============
            # 不写本地钱包/消费记录（ConsumptionRecord 保持空表）；幂等由
            # 私有云侧 ref_id(=task_id) 唯一约束 + 本地 billing_status 状态机保证。
            # 招标文件解析（tender_parse）2026-11-09 起走独立配额池 parse_task，
            # 与标书检查等 AI 任务（ai_task）分开扣减。
            from backend.services.quota_client import (
                consume_ai_task,
                is_private_cloud,
                is_quota_enabled,
            )

            if is_private_cloud():
                if task.billing_status == "settled":
                    return None
                usage_type = "parse_task" if task_kind == "tender_parse" else "ai_task"
                prompt_t, comp_t, total_t = (
                    await db.execute(
                        select(
                            func.coalesce(func.sum(AiUsageRecord.prompt_tokens), 0),
                            func.coalesce(func.sum(AiUsageRecord.completion_tokens), 0),
                            func.coalesce(func.sum(AiUsageRecord.total_tokens), 0),
                        ).where(AiUsageRecord.task_id == task_id)
                    )
                ).one()
                report_kwargs = dict(
                    ref_id=str(task_id),
                    service_type=task_kind,
                    usage_type=usage_type,
                    prompt_tokens=int(prompt_t or 0),
                    completion_tokens=int(comp_t or 0),
                    total_tokens=int(total_t or 0),
                    cost_cny=float(cost_yuan),
                    user_id=str(getattr(user, "external_user_id", "") or "") or None,
                    user_name=(user.username if user else None),
                )
                if is_quota_enabled():
                    await consume_ai_task(**report_kwargs)
                else:
                    # 自有算力无限额模式：最佳努力上报本地统计看板，失败仅告警不阻塞结算
                    try:
                        await consume_ai_task(**report_kwargs)
                    except Exception as exc:  # noqa: BLE001
                        logger.warning(
                            "[quota] unlimited mode usage report failed (ignored): task_id=%s err=%s",
                            task_id,
                            exc,
                        )
                task.billing_status = "settled"
                task.billing_error = None
                task.billing_settled_at = task.billing_settled_at or utc_now()
                await db.commit()
                return None
            # ==================== 私有云分支结束（以下为公有云钱包结算） ====================

            wallet = (
                await db.execute(
                    select(UserWallet).where(UserWallet.user_id == user_id).with_for_update()
                )
            ).scalar_one_or_none()
            if wallet is None:
                wallet = UserWallet(
                    user_id=user_id,
                    balance_wen=0,
                    points=0,
                    recharge_balance_points=Decimal("0"),
                    gift_balance_points=Decimal("0"),
                )
                db.add(wallet)
                await db.flush()

            record = ConsumptionRecord(
                user_id=user_id,
                task_id=task_id,
                task_type=task_kind,
                task_status=task.status,
                project_id=project_id,
                project_name=project_name,
                consumed_wen=0 if waived else int(sales_points.to_integral_value(rounding=ROUND_HALF_UP)),
                earned_points=0,
                used_by=user.username if user else user_id,
                cost_cny=cost_yuan,
                balance_after_wen=wallet.balance_wen,
                cost_points=cost_points,
                sales_multiplier=multiplier,
                # 减免：用户侧零扣点；成本两列（cost_cny/cost_points）照常落真实值。
                sales_points=Decimal("0") if waived else sales_points,
                # 减免原因落在 note 上，对账 / 巡检据此区分「系统原因中止」与「免费试用」；
                # 只有减免真的生效才写（调用方显式 waived=False 时行符合条件也照常计费，不能留标记）
                note=waiver_note if waived else None,
                # 拆分审计（迁移 051）：仅实际拆分时落值；NULL=旧口径（全额×单倍率）
                ocr_cost_cny=ocr_cost_yuan if ocr_multiplier is not None else None,
                ocr_multiplier=ocr_multiplier,
            )
            db.add(record)
            await db.flush()
            if waived:
                # 不扣钱包、不建 consumption_allocations、不写消费台账；余额快照记现值。
                allocation = _waived_allocation(wallet)
            else:
                allocation = await allocate_consumption(
                    db,
                    wallet,
                    consumption_id=record.id,
                    sales_points=sales_points,
                    cost_yuan=cost_yuan,
                    task_id=task_id,
                    task_kind=task_kind,
                )
            income = decimal_value(allocation["folded_income"])
            profit = (income - cost_yuan).quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP)
            margin = (
                (profit / income).quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP)
                if income > 0
                else None
            )
            record.earned_points = int(allocation["earned_loyalty"])
            record.gift_points_used = allocation["gift_used"]
            record.recharge_points_used = allocation["recharge_used"]
            record.recharge_balance_before = allocation["before_recharge"]
            record.gift_balance_before = allocation["before_gift"]
            record.recharge_balance_after = allocation["after_recharge"]
            record.gift_balance_after = allocation["after_gift"]
            record.weighted_unit_value_yuan = allocation["weighted_unit_value"]
            record.folded_income_yuan = income
            record.profit_yuan = profit
            record.profit_margin = margin
            record.balance_after_wen = wallet.balance_wen
            # delta 与 after 同口径：均按 sync_legacy_balance 的 HALF_UP 快照差计算。
            # 之前 delta 独立对 sales_points 舍入，与 after-before 可能各差 1
            # （2026-09-11 复盘发现流水 delta 与余额变化不链式自洽）。
            if not waived:
                # 减免不记钱包流水：余额、积分都没动，没有可记的变化。
                before_wen = int(
                    (
                        decimal_value(allocation["before_recharge"])
                        + decimal_value(allocation["before_gift"])
                    ).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
                )
                db.add(
                    WalletTransaction(
                        user_id=user_id,
                        transaction_type="ai_check",
                        balance_delta_wen=wallet.balance_wen - before_wen,
                        balance_after_wen=wallet.balance_wen,
                        points_delta=record.earned_points,
                        points_after=wallet.points,
                        reference_type=f"{task_kind}_task",
                        reference_id=task_id,
                        description=f"{project_name} AI检查",
                    )
                )
            task.billing_status = "settled"
            task.billing_error = None
            task.billing_settled_at = utc_now()
            await db.commit()
            logger.info(
                "[billing] settled %s task %s: status=%s cost=%s multiplier=%s sales_points=%s%s%s%s%s",
                task_kind,
                task_id,
                task.status,
                cost_yuan,
                multiplier,
                record.sales_points,
                " [waived] no charge" if waived else "",
                " [free-trial]" if waived and waiver_note == FREE_TRIAL_NOTE else "",
                " [free-task] zero-multiplier" if multiplier == 0 else "",
                f" [ocr-split] ocr_cost={ocr_cost_yuan} ocr_multiplier={ocr_multiplier}"
                if ocr_multiplier is not None
                else "",
            )
            return record
    except Exception as exc:
        await _mark_settlement_retry(task_kind, task_id, exc)
        raise


async def settle_review_consumption(task_id: str) -> ConsumptionRecord | None:
    """Compatibility wrapper for existing callers."""

    async with async_session_factory() as db:
        task_type = (
            await db.execute(select(ReviewTask.task_type).where(ReviewTask.id == task_id))
        ).scalar_one_or_none()
    if task_type not in {"review", "duplicate"}:
        return None
    return await settle_task_consumption(task_type, task_id)
