"""Read-only views over the verified synthetic dataset and local policies."""

import json

from sqlalchemy import select

from backend.eligibility import check_refund_eligibility
from database.db import SessionLocal
from database.demo import demo_accounts
from database.models import AuditLog, Order, Refund, RefundOperation, Shipment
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


SEED_ACTIONS = {
    "order_created", "payment_confirmed", "shipment_created",
    "refund_requested", "refund_processed", "approval_requested",
}
ACTION_LABELS = {
    **{action: action.replace("_", " ").capitalize() for action in SEED_ACTIONS},
    "refund_approval_requested": "Refund approval requested",
    "refund_approval_approved": "Refund approved",
    "refund_approval_rejected": "Refund rejected",
    "refund_approval_expired": "Refund approval expired",
    "refund_approval_invalidated": "Refund approval invalidated",
    "refund_authorization_blocked": "Refund authorization blocked",
    "refund_confirmation_blocked": "Refund confirmation blocked",
    "refund_eligibility_checked": "Refund eligibility checked",
    "refund_execution_attempt": "Refund execution attempt",
    "refund_execution_finished": "Refund execution finished",
    "refund_attempt_interrupted": "Refund attempt interrupted",
    "refund_retry_exhausted": "Refund retry budget exhausted",
    "refund_executed": "Refund committed",
    "refund_replayed": "Existing refund replayed",
    "refund_escalated": "Refund escalated for review",
    "chaos_refund_unavailable": "Refund service unavailable",
    "chaos_shipment_cancelled_refund_timed_out": "Replacement cancelled and refund timed out",
}
ACTION_STATUSES = {
    "refund_approval_requested": "pending", "refund_approval_approved": "approved",
    "refund_approval_rejected": "rejected", "refund_approval_expired": "expired",
    "refund_approval_invalidated": "blocked", "refund_authorization_blocked": "blocked",
    "refund_confirmation_blocked": "blocked", "refund_executed": "success",
    "refund_attempt_interrupted": "failed", "refund_retry_exhausted": "failed",
    "refund_escalated": "escalated",
}


def audit_rows(actor_id, session_id, order_id=None):
    with SessionLocal() as db:
        accounts = demo_accounts(db, local_only=False)
        orders = select(Order.order_id).where(Order.account_id.in_(accounts))
        query = select(AuditLog).where(AuditLog.order_id.in_(orders))
        if order_id is not None:
            query = query.where(AuditLog.order_id == order_id)
        operations = set(db.scalars(select(RefundOperation.operation_id).where(
            RefundOperation.app_name == "opsledger", RefundOperation.actor_id == actor_id,
            RefundOperation.session_id == session_id,
        ))) if session_id else set()
        rows = []
        query = query.where(AuditLog.action.in_(ACTION_LABELS))
        for log in db.scalars(query.order_by(AuditLog.timestamp.desc(), AuditLog.log_id.desc())
                              .execution_options(yield_per=100)):
            try:
                details = json.loads(log.details or "{}")
            except (ValueError, TypeError):
                details = {}
            if not isinstance(details, dict):
                details = {}
            seeded = (log.action in SEED_ACTIONS
                      and log.details == f"Operation recorded for order {log.order_id}")
            owned_operation = details.get("idempotency_key")
            own_commit = isinstance(owned_operation, str) and owned_operation in operations
            if not seeded and not own_commit and (not session_id or details.get("session_id") != session_id):
                continue
            result = ACTION_STATUSES.get(log.action)
            if details.get("refund_status") in ("retrying", "escalated"):
                result = details["refund_status"]
            elif type(details.get("success")) is bool:
                result = "success" if details["success"] else "failed"
            fields = [
                f"{label} {details[key]}" for key, label in (("attempt", "Attempt"), ("http_status", "HTTP"))
                if type(details.get(key)) is int
            ]
            if type(details.get("eligible")) is bool:
                fields.append("Eligible" if details["eligible"] else "Ineligible")
            if details.get("replacement_shipment_status") == "cancelled":
                fields.append("Synthetic replacement shipment cancelled")
            rows.append({
                "Timestamp (UTC)": log.timestamp, "Action": ACTION_LABELS[log.action], "Order": log.order_id,
                "Status": result, "Details": " · ".join(fields), "Seeded": seeded,
            })
            if len(rows) == 250:
                break
        return rows
