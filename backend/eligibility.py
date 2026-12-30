
from datetime import datetime, timezone, date
from sqlalchemy import select
from database.db import SessionLocal
from database.models import Account, Order, Shipment, Refund
from backend.models import EligibilityResult
from contextlib import nullcontext
from sqlalchemy.orm import Session

STANDARD_REFUND_WINDOW = 14
ENTERPRISE_REFUND_WINDOW = 30
DEFECTIVE_REFUND_WINDOW = 30
RESTOCKING_FEE_PERCENT = 10
ADDENDUM_DATE = date(2026, 12, 15)


def get_refund_window(tier: str, is_defective: bool, policy_date: date):
    if is_defective and policy_date >= ADDENDUM_DATE:
        return DEFECTIVE_REFUND_WINDOW

    if tier.lower() == "enterprise":
        return ENTERPRISE_REFUND_WINDOW

    return STANDARD_REFUND_WINDOW


def calculate_refund(amount: int, is_defective: bool):
    if is_defective:
        return amount, 0

    fee = amount * RESTOCKING_FEE_PERCENT // 100
    refund_amount = amount - fee

    return refund_amount, fee


def calculate_days_elapsed(start_date: datetime, now: datetime):
    return (now.date() - start_date.date()).days


def check_refund_eligibility(
    order_id: int,
    session: Session | None = None
) -> EligibilityResult:
    with (
        SessionLocal()
        if session is None
        else nullcontext(session)
    ) as db:
        order = db.get(Order, order_id)

        if order is None:
            return EligibilityResult(
                order_id=order_id,
                eligible=False,
                reason="Order not found"
            )

        account = db.get(Account, order.account_id)

        if account is None:
            return EligibilityResult(
                order_id=order_id,
                eligible=False,
                reason="Account not found"
            )

        if order.status.lower() == "fraud_hold":
            return EligibilityResult(
                order_id=order_id,
                eligible=False,
                reason="Order is under fraud hold"
            )

        existing_refunds = db.scalars(
            select(Refund).where(Refund.order_id == order_id)
        ).all()

        for refund in existing_refunds:
            if refund.status.lower() in ("success", "successful", "completed", "pending"):
                return EligibilityResult(
                    order_id=order_id,
                    eligible=False,
                    reason="A successful or pending refund already exists"
                )

        now = datetime.now(timezone.utc)

        shipment = db.scalar(
            select(Shipment).where(Shipment.order_id == order_id)
        )

        if shipment is None or shipment.delivered_at is None:
            return EligibilityResult(
                order_id=order_id,
                eligible=False,
                reason="Delivery date unavailable for return eligibility"
            )

        days_elapsed = calculate_days_elapsed(
            shipment.delivered_at, now
        )

        refund_window = get_refund_window(
            account.tier,
            order.is_defective,
            now.date()
        )

        citations = []

        if order.is_defective and now.date() >= ADDENDUM_DATE:
            citations.append("policy_addendum.md")

        elif account.tier.lower() == "enterprise":
            citations.append("account_tiers.md")

        else:
            citations.append("refund_policy.md - Section 1")

        if days_elapsed < 0 or days_elapsed > refund_window:
            return EligibilityResult(
                order_id=order_id,
                eligible=False,
                reason="Order is outside the applicable refund window",
                original_amount=order.amount,
                refund_window=refund_window,
                days_elapsed=days_elapsed,
                citations=citations
            )

        refund_amount, fee = calculate_refund(
            order.amount,
            order.is_defective
        )

        if order.is_defective:
            citations.append("warranty_policy.md - Section 3")
        else:
            citations.append("refund_policy.md - Section 2")

        return EligibilityResult(
            order_id=order_id,
            eligible=True,
            reason="Order satisfies refund eligibility rules",
            original_amount=order.amount,
            refund_amount=refund_amount,
            restocking_fee=fee,
            refund_window=refund_window,
            days_elapsed=days_elapsed,
            citations=citations
        )
