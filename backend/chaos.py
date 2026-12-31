"""Durable, offline failure scenarios for the verified synthetic demo."""

import json
from datetime import datetime, timezone
from http import HTTPStatus

from sqlalchemy import inspect, select, text

from database.db import SessionLocal
from database.demo import DEMO_SCENARIOS
from database.models import Approval, AuditLog, ChaosOperation, DemoReplacementShipment, Order, RefundOperation
from backend.eligibility import check_refund_eligibility
from execution_trace import record_trace

FIXED_CHAOS = {
    DEMO_SCENARIOS["temporary_503"]: "chaos_503",
    DEMO_SCENARIOS["partial_shipment_refund"]: "chaos_partial",
}


def attach_chaos(db, operation, simulation: str) -> None:
    if simulation not in FIXED_CHAOS.values() or FIXED_CHAOS.get(operation.order_id) != simulation:
        return
    ChaosOperation.__table__.create(db.connection(), checkfirst=True)
    db.add(ChaosOperation(
        operation_id=operation.operation_id, scenario=simulation, refund_status="pending",
    ))
    if simulation == "chaos_partial":
        DemoReplacementShipment.__table__.create(db.connection(), checkfirst=True)
        db.add(DemoReplacementShipment(
            operation_id=operation.operation_id, order_id=operation.order_id, status="pending",
        ))


def chaos_checkpoint(
    operation_id: str, order_id: int, *, app_name: str, actor_id: str,
    session_id: str, account_ids: frozenset[int],
) -> dict | None:
    """Persist simulated transport failure and any shipment side effect before returning."""
    with SessionLocal.begin() as db:
        db.execute(text("BEGIN IMMEDIATE"))
        if not inspect(db.connection()).has_table(ChaosOperation.__tablename__):
            return None
        row = db.execute(select(ChaosOperation, RefundOperation).join(RefundOperation).where(
            ChaosOperation.operation_id == operation_id, RefundOperation.app_name == app_name,
            RefundOperation.actor_id == actor_id, RefundOperation.session_id == session_id,
            RefundOperation.order_id == order_id,
        )).one_or_none()
        if row is None:
            return None
        chaos, operation = row
        order = db.get(Order, order_id)
        approval = db.get(Approval, operation.approval_id)
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        if (order is None or order.account_id != operation.account_id or order.account_id not in account_ids
                or approval is None or approval.status != "approved" or approval.expires_at <= now):
            return None
        shipment_status = None
        if chaos.scenario == "chaos_503":
            if chaos.failed_attempts:
                return None
            chaos.failed_attempts = 1
            chaos.refund_status = "retrying"
            action = "chaos_refund_unavailable"
            status = HTTPStatus.SERVICE_UNAVAILABLE
        else:
            status = HTTPStatus.GATEWAY_TIMEOUT
            shipment = db.get(DemoReplacementShipment, operation_id)
            if shipment.status != "cancelled":
                decision = check_refund_eligibility(order_id, session=db)
                if not decision.eligible or decision.refund_amount != operation.amount:
                    return None
                shipment.status = "cancelled"
                shipment.cancelled_at = now
                chaos.failed_attempts = 1
                # A durable review marker commits with the shipment cancellation.
                chaos.refund_status = "escalated"
                action = "chaos_shipment_cancelled_refund_timed_out"
            else:
                return {"http_status": int(status), "replacement_shipment_status": "cancelled"}
            shipment_status = shipment.status
        db.add(AuditLog(order_id=operation.order_id, action=action, details=json.dumps({
            "operation_id": operation_id, "session_id": session_id, "http_status": int(status),
            "replacement_shipment_status": shipment_status,
            "refund_status": chaos.refund_status,
        })))
    if shipment_status == "cancelled":
        record_trace("compensation", status="completed", order_id=order_id,
                     action="synthetic_replacement_shipment_cancelled")
    return {"http_status": int(status), "replacement_shipment_status": shipment_status}
