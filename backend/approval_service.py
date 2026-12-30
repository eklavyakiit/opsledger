
import secrets
import hashlib
from datetime import datetime, timedelta, timezone
from sqlalchemy import select, update
from sqlalchemy.orm import Session
from database.db import SessionLocal
from database.models import Approval
from backend.models import ApprovalResult, EligibilityResult
from backend.eligibility import check_refund_eligibility

APPROVAL_EXPIRY_MINUTES = 15


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def request_approval(order_id: int) -> ApprovalResult:
    eligibility = check_refund_eligibility(order_id)

    if not eligibility.eligible:
        return ApprovalResult(
            success=False,
            message=eligibility.reason,
            order_id=order_id,
            status="rejected"
        )

    with SessionLocal.begin() as db:
        return create_pending_approval(db, eligibility)


def create_pending_approval(db: Session, eligibility: EligibilityResult) -> ApprovalResult:
    if not eligibility.eligible or eligibility.refund_amount <= 0:
        raise ValueError("A positive eligible refund is required")

    order_id = eligibility.order_id
    expires_at = datetime.now(timezone.utc) + timedelta(minutes=APPROVAL_EXPIRY_MINUTES)
    token = f"{order_id}.{eligibility.refund_amount}.{secrets.token_urlsafe(32)}"
    approval = Approval(
        order_id=order_id,
        token_hash=hash_token(token),
        status="pending",
        expires_at=expires_at,
    )
    db.add(approval)
    db.flush()
    return ApprovalResult(
        success=True,
        message="Human approval required",
        order_id=order_id,
        approval_id=approval.approval_id,
        approval_token=token,
        refund_amount=eligibility.refund_amount,
        status="pending",
        expires_at=expires_at.isoformat(),
    )


def confirm_approval(token: str, approved: bool) -> bool:
    now = datetime.now(timezone.utc)
    new_status = "approved" if approved else "rejected"

    with SessionLocal.begin() as db:
        result = db.execute(
            update(Approval)
            .where(
                Approval.token_hash == hash_token(token),
                Approval.status == "pending",
                Approval.expires_at > now
            )
            .values(status=new_status)
            .execution_options(synchronize_session=False)
        )

        return result.rowcount == 1


def validate_approval(
    token: str,
    order_id: int,
    amount: int
) -> bool:
    try:
        token_order, token_amount, nonce = token.split(".", 2)

        if int(token_order) != order_id:
            return False

        if int(token_amount) != amount:
            return False

    except ValueError:
        return False

    now = datetime.now(timezone.utc)

    with SessionLocal() as db:
        approval = db.scalar(
            select(Approval).where(
                Approval.token_hash == hash_token(token),
                Approval.order_id == order_id,
                Approval.status == "approved",
                Approval.expires_at > now
            )
        )

        return approval is not None
