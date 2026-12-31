import uuid

from sqlalchemy import select

from database.db import SessionLocal
from database.models import Order, Refund, Approval, AuditLog

from backend.eligibility import check_refund_eligibility
from backend.approval_service import request_approval, confirm_approval
from backend.refund_service import execute_refund


def main():
    # Find an eligible order
    with SessionLocal() as db:
        order_ids = db.scalars(
            select(Order.order_id)
        ).all()

    order_id = None

    for oid in order_ids:
        result = check_refund_eligibility(oid)

        if result.eligible:
            order_id = oid
            break

    if order_id is None:
        raise RuntimeError("No eligible order found")

    print("\n--- SELECTED ORDER ---")
    print(order_id)


    # Request approval
    approval = request_approval(order_id)

    assert approval.success
    token = approval.approval_token
    key = str(uuid.uuid4())


    # Test 1: Execute without human confirmation
    print("\n--- WITHOUT HUMAN APPROVAL ---")

    result = execute_refund(order_id, token, key)

    print(result.model_dump_json(indent=2))
    assert not result.success


    # Test 2: Human confirmation
    print("\n--- CONFIRM APPROVAL ---")

    assert confirm_approval(token, True)
    print("Approval confirmed")


    # Test 3: Execute refund
    print("\n--- EXECUTE REFUND ---")

    result = execute_refund(order_id, token, key)

    print(result.model_dump_json(indent=2))

    assert result.success
    assert not result.replayed


    # Test 4: Retry with same key
    print("\n--- IDEMPOTENCY TEST ---")

    retry = execute_refund(order_id, token, key)

    print(retry.model_dump_json(indent=2))

    assert retry.success
    assert retry.replayed
    assert retry.refund_id == result.refund_id


    # Test 5: Retry with different key
    print("\n--- DUPLICATE REFUND TEST ---")

    duplicate = execute_refund(
        order_id,
        token,
        str(uuid.uuid4())
    )

    print(duplicate.model_dump_json(indent=2))
    assert not duplicate.success


    # Test 6: Verify database state
    print("\n--- DATABASE VERIFICATION ---")

    with SessionLocal() as db:
        order = db.get(Order, order_id)
        approval_row = db.get(Approval, approval.approval_id)

        refunds = db.scalars(
            select(Refund).where(
                Refund.order_id == order_id,
                Refund.status == "success"
            )
        ).all()

        audit = db.scalar(
            select(AuditLog).where(
                AuditLog.order_id == order_id,
                AuditLog.action == "refund_executed"
            )
        )

        assert len(refunds) == 1
        assert order.status == "refunded"
        assert approval_row.status == "consumed"
        assert audit is not None

        print("Successful refunds:", len(refunds))
        print("Order status:", order.status)
        print("Approval status:", approval_row.status)
        print("Audit log:", audit.details)

    print("\nALL TESTS PASSED!")


if __name__ == "__main__":
    main()
