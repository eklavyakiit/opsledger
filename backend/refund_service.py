import json
from datetime import datetime, timezone

from sqlalchemy import select, update, text
from sqlalchemy.exc import SQLAlchemyError

from database.db import SessionLocal
from database.models import Order, Refund, Approval, AuditLog

from backend.models import RefundResult
from backend.eligibility import check_refund_eligibility
from backend.approval_service import hash_token


def execute_refund(
    order_id: int,
    approval_token: str,
    idempotency_key: str
) -> RefundResult:

    def failure(message: str) -> RefundResult:
        return RefundResult(
            success=False,
            message=message,
            order_id=order_id,
            idempotency_key=idempotency_key
        )

    if not idempotency_key.strip():
        return failure("Idempotency key is required")

    try:
        token_order, token_amount, nonce = approval_token.split(".", 2)
        token_order = int(token_order)
        token_amount = int(token_amount)

        if token_order != order_id:
            return failure("Approval token belongs to another order")

        if token_amount <= 0 or not nonce:
            return failure("Invalid approval token")

    except ValueError:
        return failure("Invalid approval token format")

    token_hash = hash_token(approval_token)

    try:
        with SessionLocal.begin() as db:

            # Acquire SQLite write lock before checking state
            db.execute(text("BEGIN IMMEDIATE"))

            # 1. Check approval identity
            approval = db.scalar(
                select(Approval).where(
                    Approval.token_hash == token_hash,
                    Approval.order_id == order_id
                )
            )

            if approval is None:
                return failure("Invalid approval token")

            # 2. Check idempotency
            existing = db.scalar(
                select(Refund).where(
                    Refund.idempotency_key == idempotency_key
                )
            )

            if existing is not None:
                if existing.order_id != order_id:
                    return failure(
                        "Idempotency key belongs to another order"
                    )

                if existing.amount != token_amount:
                    return failure(
                        "Idempotency key has a different refund amount"
                    )

                if existing.status != "success":
                    return failure(
                        "Existing refund requires reconciliation"
                    )

                audit = db.scalar(
                    select(AuditLog).where(
                        AuditLog.order_id == order_id,
                        AuditLog.action == "refund_executed"
                    )
                )

                if audit is None:
                    return failure("Refund audit record unavailable")

                details = json.loads(audit.details)

                if (
                    details.get("refund_id") != existing.refund_id
                    or details.get("approval_id") != approval.approval_id
                ):
                    return failure(
                        "Idempotency key belongs to another request"
                    )

                return RefundResult(
                    success=True,
                    message="Refund already executed",
                    order_id=order_id,
                    refund_id=existing.refund_id,
                    refund_amount=existing.amount,
                    status=existing.status,
                    idempotency_key=idempotency_key,
                    replayed=True,
                    citations=details.get("citations", [])
                )

            # 3. Recheck eligibility
            eligibility = check_refund_eligibility(
                order_id,
                session=db
            )

            if not eligibility.eligible:
                return failure(eligibility.reason)

            # 4. Verify approved amount
            if eligibility.refund_amount != token_amount:
                return failure(
                    "Refund amount changed. New approval required"
                )

            # 5. Validate and consume approval atomically
            now = datetime.now(timezone.utc)

            result = db.execute(
                update(Approval)
                .where(
                    Approval.approval_id == approval.approval_id,
                    Approval.status == "approved",
                    Approval.expires_at > now
                )
                .values(status="consumed")
                .execution_options(synchronize_session=False)
            )

            if result.rowcount != 1:
                return failure(
                    "Approval is pending, rejected, expired or consumed"
                )

            # 6. Create refund
            refund = Refund(
                order_id=order_id,
                amount=eligibility.refund_amount,
                status="success",
                idempotency_key=idempotency_key
            )

            db.add(refund)
            db.flush()

            # 7. Update order status
            order = db.get(Order, order_id)
            order.status = "refunded"

            # 8. Create audit log
            audit = AuditLog(
                order_id=order_id,
                action="refund_executed",
                details=json.dumps({
                    "refund_id": refund.refund_id,
                    "approval_id": approval.approval_id,
                    "refund_amount": refund.amount,
                    "idempotency_key": idempotency_key,
                    "citations": eligibility.citations
                })
            )

            db.add(audit)

            # 9. Prepare response
            response = RefundResult(
                success=True,
                message="Refund executed successfully",
                order_id=order_id,
                refund_id=refund.refund_id,
                refund_amount=refund.amount,
                status="success",
                idempotency_key=idempotency_key,
                replayed=False,
                citations=eligibility.citations
            )

        # Transaction has successfully committed
        return response

    except SQLAlchemyError:
        return failure(
            "Database operation failed. Retry using the same idempotency key"
        )
