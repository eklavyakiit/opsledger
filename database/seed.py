
import random
from datetime import datetime, timedelta

from database.db import SessionLocal
from database.models import Account, Order, Shipment, Refund, Approval, AuditLog

random.seed(42)

def seed_database():
    db = SessionLocal()

    try:
        # Clear existing data
        db.query(AuditLog).delete()
        db.query(Approval).delete()
        db.query(Refund).delete()
        db.query(Shipment).delete()
        db.query(Order).delete()
        db.query(Account).delete()

        # -------------------------
        # 1. ACCOUNTS
        # -------------------------

        accounts = [
            Account(name="Rahul Sharma", tier="premium", region="India"),
            Account(name="Priya Mehta", tier="standard", region="India"),
            Account(name="Amit Verma", tier="enterprise", region="India"),
            Account(name="Sneha Das", tier="premium", region="India"),
            Account(name="Arjun Patel", tier="standard", region="India"),
            Account(name="Neha Gupta", tier="premium", region="India"),
            Account(name="Rohan Singh", tier="standard", region="India"),
            Account(name="Ananya Roy", tier="enterprise", region="India"),
            Account(name="Karan Malhotra", tier="standard", region="India"),
            Account(name="Ishita Bose", tier="premium", region="India"),
        ]

        db.add_all(accounts)
        db.flush()

        # -------------------------
        # 2. ORDERS
        # -------------------------

        products = [
            "Laptop",
            "Smartphone",
            "Wireless Headphones",
            "Mechanical Keyboard",
            "Monitor",
            "Smartwatch",
            "Tablet",
            "Gaming Mouse",
        ]

        orders = []

        for i in range(30):
            account = random.choice(accounts)

            order = Order(
                account_id=account.account_id,
                product_name=random.choice(products),
                amount=random.choice([
                    2500000,
                    7500000,
                    15000000,
                    4500000,
                    12000000,
                    8500000
                ]),
                order_date=datetime.utcnow() - timedelta(days=random.randint(1, 60)),
                status="delivered",
                is_defective=False
            )

            orders.append(order)

        # Special operational scenarios
        orders[0].status = "shipped"
        orders[1].status = "delivered"
        orders[1].is_defective = True
        orders[2].status = "delivered"
        orders[3].status = "processing"
        orders[4].status = "shipped"
        orders[5].status = "delivered"

        db.add_all(orders)
        db.flush()

        # -------------------------
        # 3. SHIPMENTS
        # -------------------------

        shipments = []

        for order in orders:
            shipped_at = order.order_date + timedelta(days=1)

            if order.status == "shipped":
                shipment_status = "delayed" if order == orders[0] else "in_transit"
                delivered_at = None
            elif order.status == "delivered":
                shipment_status = "delivered"
                delivered_at = shipped_at + timedelta(days=random.randint(2, 5))
            else:
                shipment_status = "pending"
                shipped_at = None
                delivered_at = None

            shipments.append(
                Shipment(
                    order_id=order.order_id,
                    status=shipment_status,
                    shipped_at=shipped_at,
                    delivered_at=delivered_at
                )
            )

        db.add_all(shipments)
        db.flush()

        # -------------------------
        # 4. REFUNDS
        # -------------------------

        refund_statuses = [
            "success",
            "success",
            "pending",
            "rejected",
            "success",
            "pending",
            "failed",
            "success",
        ]

        refundable_orders = [
            orders[1],
            orders[5],
            orders[7],
            orders[9],
            orders[11],
            orders[13],
            orders[15],
            orders[17],
        ]

        for i, order in enumerate(refundable_orders):
            db.add(
                Refund(
                    order_id=order.order_id,
                    amount=order.amount,
                    status=refund_statuses[i],
                    idempotency_key=f"refund-{order.order_id}"
                )
            )

        db.flush()

        # -------------------------
        # 5. APPROVALS
        # -------------------------

        for order in [orders[7], orders[13], orders[19], orders[23], orders[27]]:
            db.add(
                Approval(
                    order_id=order.order_id,
                    token_hash=f"approval-hash-{order.order_id}",
                    status="pending",
                    expires_at=datetime.utcnow() + timedelta(hours=24)
                )
            )

        db.flush()

        # -------------------------
        # 6. AUDIT LOGS
        # -------------------------

        actions = [
            "order_created",
            "payment_confirmed",
            "shipment_created",
            "refund_requested",
            "refund_processed",
            "approval_requested"
        ]

        for order in orders:
            for _ in range(random.randint(1, 2)):
                db.add(
                    AuditLog(
                        order_id=order.order_id,
                        action=random.choice(actions),
                        details=f"Operation recorded for order {order.order_id}"
                    )
                )

        db.commit()

        print("Database seeded successfully!")
        print(f"Accounts: {db.query(Account).count()}")
        print(f"Orders: {db.query(Order).count()}")
        print(f"Shipments: {db.query(Shipment).count()}")
        print(f"Refunds: {db.query(Refund).count()}")
        print(f"Approvals: {db.query(Approval).count()}")
        print(f"Audit Logs: {db.query(AuditLog).count()}")

    except Exception as e:
        db.rollback()
        print(f"Seeding failed: {e}")
        raise

    finally:
        db.close()


if __name__ == "__main__":
    seed_database()
