
import argparse
import random
from datetime import datetime, timedelta, timezone

from sqlalchemy import text

from database.db import Base, SessionLocal
from database.demo import ACCOUNT_PLAN, add_demo_notes, order_plan
from database.models import Account, Order, Shipment, Refund, Approval, AuditLog, RefundOperation

def seed_database(*, if_empty: bool = False):
    db = SessionLocal()
    rng = random.Random(42)
    now = datetime.now(timezone.utc).replace(tzinfo=None)

    try:
        # Existing demo databases use the targeted date repair instead.
        db.execute(text("BEGIN IMMEDIATE"))
        if if_empty:
            Base.metadata.create_all(bind=db.connection())
            tables = Base.metadata.sorted_tables
        else:
            RefundOperation.__table__.create(db.connection(), checkfirst=True)
            tables = [model.__table__ for model in (
                Account, Order, Shipment, Refund, Approval, AuditLog, RefundOperation
            )]
        for table in tables:
            if db.execute(table.select().limit(1)).first() is not None:
                if if_empty:
                    db.commit()
                    return
                raise ValueError("Seeding requires an empty database. Use database.demo for date repair.")

        # -------------------------
        # 1. ACCOUNTS
        # -------------------------

        accounts = [
            Account(name=name, tier=tier, region="India")
            for name, tier in ACCOUNT_PLAN
        ]

        db.add_all(accounts)
        db.flush()

        # -------------------------
        # 2. ORDERS
        # -------------------------

        orders = []

        for i, (account_index, product, amount, offset) in enumerate(order_plan(rng), 1):
            # Keep policy-denial examples beyond both refund windows.
            order_age = 41 + offset % 8 if i in (10, 22, 27) else 8 + offset % 5
            order = Order(
                account_id=accounts[account_index].account_id,
                product_name=product,
                amount=amount,
                order_date=now - timedelta(days=order_age),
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
        add_demo_notes(db)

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
                delivered_at = shipped_at + timedelta(days=rng.randint(2, 5))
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
                    expires_at=now + timedelta(hours=24)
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
            for _ in range(rng.randint(1, 2)):
                db.add(
                    AuditLog(
                        order_id=order.order_id,
                        action=rng.choice(actions),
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
    parser = argparse.ArgumentParser(description="Seed the synthetic OpsLedger database.")
    parser.add_argument("--if-empty", action="store_true",
                        help="Create missing tables and seed only if all tables are empty.")
    seed_database(if_empty=parser.parse_args().if_empty)
