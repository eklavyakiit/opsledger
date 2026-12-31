"""Read-only views over the verified synthetic dataset and local policies."""

import json

from sqlalchemy import select

from backend.eligibility import check_refund_eligibility
from database.db import SessionLocal
from database.demo import demo_accounts
from database.models import AuditLog, Order, Refund, Shipment
from knowledge_base.retriever import POLICY_DIR, load_policies


def reference_orders():
    with SessionLocal() as db:
        accounts = demo_accounts(db, local_only=False)
        orders = db.scalars(select(Order).where(Order.account_id.in_(accounts)).order_by(Order.order_id))
        shipped = set(db.scalars(select(Shipment.order_id)))
        refunded = set(db.scalars(select(Refund.order_id).where(Refund.status == "success")))
        groups = {"eligible": [], "ineligible": [], "refunded": [], "tracking": []}
        for order in orders:
            order_id = order.order_id
            if order_id in shipped:
                groups["tracking"].append(order_id)
            if order_id in refunded:
                groups["refunded"].append(order_id)
            elif check_refund_eligibility(order_id, session=db).eligible:
                groups["eligible"].append(order_id)
            else:
                groups["ineligible"].append(order_id)
        return groups


def policy_documents():
    directory = POLICY_DIR.resolve()
    return {
        path.name: path.read_text(encoding="utf-8")
        for path in sorted(directory.glob("*.md"))
        if path.resolve().parent == directory and path.is_file()
    }


def policy_evidence():
    directory = POLICY_DIR.resolve()
    if any(path.resolve().parent != directory for path in directory.glob("*.md")):
        return {}
    return {
        f"[{item['document']}, {item['section']}]": item for item in load_policies()
    }


def audit_actions():
    with SessionLocal() as db:
        accounts = demo_accounts(db, local_only=False)
        orders = select(Order.order_id).where(Order.account_id.in_(accounts))
        return db.scalars(select(AuditLog.action).where(AuditLog.order_id.in_(orders))
                          .distinct().order_by(AuditLog.action)).all()


def audit_rows(order_id=None, action=None, status=None):
    with SessionLocal() as db:
        accounts = demo_accounts(db, local_only=False)
        orders = select(Order.order_id).where(Order.account_id.in_(accounts))
        query = select(AuditLog).where(AuditLog.order_id.in_(orders))
        if order_id is not None:
            query = query.where(AuditLog.order_id == order_id)
        if action:
            query = query.where(AuditLog.action == action)
        rows = []
        for log in db.scalars(query.order_by(AuditLog.timestamp.desc(), AuditLog.log_id.desc())):
            try:
                details = json.loads(log.details or "{}")
            except (ValueError, TypeError):
                details = {}
            if not isinstance(details, dict):
                details = {}
            result = details.get("refund_status") or details.get("status")
            if result not in ("pending", "success", "retrying", "escalated", "rejected", "expired", "failed"):
                result = "success" if details.get("success") is True else (
                    "failed" if details.get("success") is False else None
                )
            if status and status != result:
                continue
            operation = details.get("operation_id")
            correlation = operation if (
                isinstance(operation, str) and len(operation) == 32
                and all(char in "0123456789abcdef" for char in operation)
            ) else None
            fields = [
                f"{label} {details[key]}" for key, label in (("attempt", "Attempt"), ("http_status", "HTTP"))
                if type(details.get(key)) is int
            ]
            if type(details.get("eligible")) is bool:
                fields.append("Eligible" if details["eligible"] else "Ineligible")
            rows.append({
                "Timestamp (UTC)": log.timestamp, "Action": log.action, "Order": log.order_id,
                "Status": result, "Operation": correlation, "Details": " · ".join(fields),
            })
            if len(rows) == 100:
                break
        return rows
