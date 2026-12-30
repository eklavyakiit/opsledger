from contextlib import nullcontext

from sqlalchemy import inspect
from sqlalchemy.orm import Session

from database.db import SessionLocal
from database.models import (
    Account,
    Order,
    OrderNote,
    Shipment,
    Refund,
    Approval,
    AuditLog
)

#to get clean dictionaries instead of python objects by SQLAlchemy
def order_to_dict(order):
    return {
        "order_id": order.order_id,
        "account_id": order.account_id,
        "product_name": order.product_name,
        "amount": order.amount,
        "order_date": order.order_date.isoformat(),
        "status": order.status,
        "is_defective": order.is_defective
    }


#order details

def get_order_details(order_id, *, session: Session | None = None):
    with (SessionLocal() if session is None else nullcontext(session)) as db:
        order = db.query(Order).filter(
            Order.order_id == order_id
        ).first()

        if not order:
            return {"error": "Order not found"}

        account = db.query(Account).filter(
            Account.account_id == order.account_id
        ).first()

        shipment = db.query(Shipment).filter(
            Shipment.order_id == order_id
        ).first()

        result = order_to_dict(order)

        result["customer"] = account.name if account else None
        result["customer_tier"] = account.tier if account else None
        if inspect(db.connection()).has_table(OrderNote.__tablename__):
            note = db.get(OrderNote, order_id)
            if note is not None:
                result["customer_notes"] = note.customer_notes

        result["shipment"] = None

        if shipment:
            result["shipment"] = {
                "shipment_id": shipment.shipment_id,
                "status": shipment.status,
                "shipped_at": (
                    shipment.shipped_at.isoformat()
                    if shipment.shipped_at else None
                ),
                "delivered_at": (
                    shipment.delivered_at.isoformat()
                    if shipment.delivered_at else None
                )
            }

        return result


#account details

def get_account_details(account_id, *, session: Session | None = None):
    with (SessionLocal() if session is None else nullcontext(session)) as db:
        account = db.query(Account).filter(
            Account.account_id == account_id
        ).first()

        if not account:
            return {"error": "Account not found"}

        return {
            "account_id": account.account_id,
            "name": account.name,
            "tier": account.tier,
            "region": account.region
        }


#get shipment status

def get_shipment_status(order_id, *, session: Session | None = None):
    with (SessionLocal() if session is None else nullcontext(session)) as db:
        shipment = db.query(Shipment).filter(
            Shipment.order_id == order_id
        ).first()

        if not shipment:
            return {"error": "Shipment not found"}

        return {
            "shipment_id": shipment.shipment_id,
            "order_id": shipment.order_id,
            "status": shipment.status,
            "shipped_at": (
                shipment.shipped_at.isoformat()
                if shipment.shipped_at else None
            ),
            "delivered_at": (
                shipment.delivered_at.isoformat()
                if shipment.delivered_at else None
            )
        }


#get refund details

def get_refund_details(order_id, *, session: Session | None = None):
    with (SessionLocal() if session is None else nullcontext(session)) as db:
        refunds = db.query(Refund).filter(
            Refund.order_id == order_id
        ).all()

        if not refunds:
            return {"error": "No refunds found"}

        return {
            "order_id": order_id,
            "refunds": [
                {
                    "refund_id": refund.refund_id,
                    "amount": refund.amount,
                    "status": refund.status,
                    "idempotency_key": refund.idempotency_key,
                    "created_at": (
                        refund.created_at.isoformat()
                        if refund.created_at else None
                    )
                }
                for refund in refunds
            ]
        }


#get pending approvals


def get_pending_approvals():
    db = SessionLocal()

    try:
        approvals = db.query(Approval).filter(
            Approval.status == "pending"
        ).all()

        return [
            {
                "approval_id": approval.approval_id,
                "order_id": approval.order_id,
                "status": approval.status,
                "expires_at": approval.expires_at.isoformat()
            }
            for approval in approvals
        ]

    finally:
        db.close()

#order history

def get_order_history(account_id, *, session: Session | None = None):
    with (SessionLocal() if session is None else nullcontext(session)) as db:
        orders = db.query(Order).filter(
            Order.account_id == account_id
        ).all()

        return [
            order_to_dict(order)
            for order in orders
        ]
