
from database.db import SessionLocal
from database.models import Account, Order, Shipment, Refund, Approval, AuditLog

db = SessionLocal()

try:
    print("\n--- DATABASE SUMMARY ---")

    print("Accounts:", db.query(Account).count())
    print("Orders:", db.query(Order).count())
    print("Shipments:", db.query(Shipment).count())
    print("Refunds:", db.query(Refund).count())
    print("Approvals:", db.query(Approval).count())
    print("Audit Logs:", db.query(AuditLog).count())

    print("\n--- IMPORTANT ORDERS ---")

    for order in db.query(Order).filter(
        Order.status == "shipped"
    ).all():
        print(
            f"Order #{order.order_id} | "
            f"{order.product_name} | "
            f"Status: {order.status}"
        )

    print("\n--- PENDING REFUNDS ---")

    for refund in db.query(Refund).filter(
        Refund.status == "pending"
    ).all():
        print(
            f"Refund #{refund.refund_id} | "
            f"Order #{refund.order_id} | "
            f"Amount: {refund.amount}"
        )

finally:
    db.close()
