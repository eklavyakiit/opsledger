"""Durable refund requests used by the ADK confirmation flow."""

import asyncio
import json
import logging
import os
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from time import monotonic, monotonic_ns
from uuid import uuid4

from sqlalchemy import select, text
from sqlalchemy.exc import SQLAlchemyError

from backend.approval_service import create_pending_approval
from backend.chaos import FIXED_CHAOS, attach_chaos, chaos_checkpoint
from backend.eligibility import check_refund_eligibility, requires_shipment_review
from backend.money import money_metadata
from backend.refund_service import execute_refund_operation
from database.db import SessionLocal
from database.models import Approval, AuditLog, Order, RefundOperation
from execution_trace import elapsed_ms, record_trace

logger = logging.getLogger(__name__)
RETRY_LIMIT = max(0, min(5, int(os.getenv("OPSLEDGER_REFUND_RETRIES", "3"))))
RETRY_DELAY = max(0.0, min(5.0, float(os.getenv("OPSLEDGER_RETRY_DELAY", "1"))))


@dataclass(frozen=True)
class RefundRequest:
    app_name: str
    actor_id: str
    session_id: str
    call_id: str
    order_id: int
    account_ids: frozenset[int]
    currency: str
    scale: int


def outcome(request: RefundRequest, status: str, message: str) -> dict:
    return {
        "success": False, "status": status, "message": message,
        "order_id": request.order_id,
    }


def audit(db, request: RefundRequest, action: str, **details) -> None:
    db.add(AuditLog(
        order_id=request.order_id,
        action=action,
        details=json.dumps({"session_id": request.session_id, **details}),
    ))


def record_event(request: RefundRequest, action: str, **details) -> None:
    try:
        with SessionLocal.begin() as db:
            order = db.get(Order, request.order_id)
            if order is None:
                db.add(AuditLog(action=action, details=json.dumps({
                    "session_id": request.session_id, "requested_order_id": request.order_id,
                    **details,
                })))
            else:
                audit(db, request, action, **details)
    except SQLAlchemyError:
        logger.error("audit_unavailable action=%s session=%s order=%s",
                     action, request.session_id, request.order_id)
    logger.info("%s session=%s order=%s details=%s",
                action, request.session_id, request.order_id, details)
    if action != "refund_execution_attempt":
        status = ("escalated" if action == "refund_escalated" else
                  "failed" if action in {"refund_attempt_interrupted", "refund_preparation_failed",
                                         "refund_retry_exhausted"} else None)
        if type(details.get("success")) is bool:
            status = "success" if details["success"] else "failed"
        record_trace(action, order_id=request.order_id, status=status, **details)


def invalidate_approval(request: RefundRequest, operation_id: str, reason: str) -> None:
    with SessionLocal.begin() as db:
        db.execute(text("BEGIN IMMEDIATE"))
        operation = db.get(RefundOperation, operation_id)
        approval = db.get(Approval, operation.approval_id)
        if approval.status == "approved":
            approval.status = "invalidated"
            audit(db, request, "refund_approval_invalidated", operation_id=operation_id, reason=reason)


def prepare(request: RefundRequest, confirmed: bool | None, simulation: str = "") -> dict:
    # Create only the additive table on first use. Existing data is untouched.
    with SessionLocal.begin() as db:
        db.execute(text("BEGIN IMMEDIATE"))
        RefundOperation.__table__.create(db.connection(), checkfirst=True)
        order = db.get(Order, request.order_id)
        if order is None:
            return outcome(request, "not_found", "Order not found")
        if order.account_id not in request.account_ids:
            audit(db, request, "refund_authorization_blocked", reason="account_out_of_scope")
            return outcome(request, "blocked", "This session is not authorized for the order's account")

        scope = select(RefundOperation).where(
            RefundOperation.app_name == request.app_name,
            RefundOperation.actor_id == request.actor_id,
            RefundOperation.session_id == request.session_id,
        )
        operation = db.scalar(scope.where(RefundOperation.call_id == request.call_id))
        if operation is None and confirmed is None:
            operation = db.scalar(
                scope.where(RefundOperation.order_id == request.order_id)
                .order_by(RefundOperation.approval_id.desc()).limit(1)
            )

        if operation is None and confirmed is not None:
            audit(db, request, "refund_confirmation_blocked", reason="operation_outside_session")
            return outcome(request, "blocked", "Confirmation does not match a refund request")

        if operation is not None:
            if operation.order_id != order.order_id or operation.account_id != order.account_id:
                audit(db, request, "refund_authorization_blocked")
                return outcome(request, "blocked", "Confirmation does not match this order")
            approval = db.get(Approval, operation.approval_id)
            if approval is None:
                return outcome(request, "escalated", "Refund approval record is unavailable")
            operation_id = operation.operation_id
            expires_at = approval.expires_at.replace(tzinfo=timezone.utc)
            now = datetime.now(timezone.utc)
            if approval.status in ("pending", "approved") and expires_at <= now:
                approval.status = "expired"
                audit(db, request, "refund_approval_expired", operation_id=operation_id)
            if approval.status in ("expired", "rejected", "invalidated"):
                if confirmed is not None or operation.call_id == request.call_id or expires_at > now:
                    return outcome(request, approval.status, f"Refund approval {approval.status}")
                operation = None
            elif approval.status == "pending":
                if confirmed is None:
                    # A fresh tool call can reissue a lost confirmation. The old
                    # call can no longer authorize the updated pending request.
                    operation.call_id = request.call_id
                else:
                    approval.status = "approved" if confirmed else "rejected"
                    audit(db, request, f"refund_approval_{approval.status}",
                          operation_id=operation_id)
                    if not confirmed:
                        return outcome(request, "rejected", "Refund approval rejected")
            elif approval.status not in ("approved", "consumed") or confirmed is False:
                return outcome(request, "blocked", "Confirmation is no longer actionable")

        if operation is None:
            if requires_shipment_review(db, order.order_id):
                return outcome(request, "escalated", "Shipment cancellation requires manual review before refund")
            decision = check_refund_eligibility(order.order_id, session=db)
            audit(db, request, "refund_eligibility_checked",
                  eligible=decision.eligible, reason=decision.reason)
            if not decision.eligible or decision.refund_amount <= 0:
                status = "ineligible"
                if decision.reason == "A successful or pending refund already exists":
                    status = "existing_refund"
                return {**outcome(request, status, decision.reason),
                        "citations": decision.citations}

            approval_result = create_pending_approval(db, decision)
            money = money_metadata(request.currency, request.scale)
            display_amount = format(Decimal(decision.refund_amount).scaleb(-money["scale"]), "f")
            details = {
                "order_id": order.order_id,
                "product": order.product_name,
                "order_status": order.status,
                "refund_amount": display_amount,
                "currency": money["currency"],
                "money": money,
                "refund_amount_units": decision.refund_amount,
                "restocking_fee_units": decision.restocking_fee,
                "reason": decision.reason,
                "restocking_fee": format(Decimal(decision.restocking_fee).scaleb(-money["scale"]), "f"),
                "citations": decision.citations,
                "consequence": "Approval authorizes one refund if backend checks still pass.",
                "expires_at": approval_result.expires_at,
            }
            if simulation == "chaos_partial" and FIXED_CHAOS.get(order.order_id) == simulation:
                details["consequence"] = (
                    "In this demo, approval cancels a synthetic pending replacement shipment "
                    "and attempts the refund. The original delivered shipment is unchanged."
                )
            operation = RefundOperation(
                operation_id=uuid4().hex, app_name=request.app_name,
                actor_id=request.actor_id, session_id=request.session_id,
                call_id=request.call_id, order_id=order.order_id,
                account_id=order.account_id, approval_id=approval_result.approval_id,
                amount=decision.refund_amount,
                confirmation_details=json.dumps(details),
            )
            db.add(operation)
            attach_chaos(db, operation, simulation)
            audit(db, request, "refund_approval_requested", operation_id=operation.operation_id)
            return {"status": "pending", "operation_id": operation.operation_id,
                    "account_id": operation.account_id, "details": details}

        if approval.status == "pending":
            return {"status": "pending", "operation_id": operation.operation_id,
                    "account_id": operation.account_id,
                    "details": json.loads(operation.confirmation_details)}

        return {"status": "ready", "operation_id": operation.operation_id}


class TransientFailure(Exception):
    """A known-before-execution simulated transport failure."""


class LostResponse(Exception):
    """The commit may already have succeeded."""


class PartialShipmentTimeout(TimeoutError):
    """The refund transport timed out after the replacement shipment was cancelled."""


def transient(error: Exception) -> bool:
    if isinstance(error, (TransientFailure, LostResponse)):
        return True
    if isinstance(error, SQLAlchemyError):
        original = getattr(error, "orig", None)
        return (
            getattr(error, "connection_invalidated", False)
            or isinstance(original, sqlite3.OperationalError)
            and (getattr(original, "sqlite_errorcode", 0) & 255)
            in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)
        )
    return False


async def backoff(attempt: int, deadline: float) -> bool:
    delay = RETRY_DELAY * 2 ** attempt
    if attempt >= RETRY_LIMIT or monotonic() + delay >= deadline:
        return False
    started = monotonic_ns()
    completed = False
    try:
        await asyncio.sleep(delay)
        completed = True
    finally:
        record_trace("refund_backoff", status="completed" if completed else "interrupted",
                     duration_ms=elapsed_ms(started), after_attempt=attempt + 1, scheduled_ms=delay * 1000)
    return True


async def run_workflow(
    request: RefundRequest, confirmed: bool | None, deadline: float, simulation: str,
) -> dict:
    for attempt in range(RETRY_LIMIT + 1):
        if monotonic() >= deadline:
            return outcome(request, "unavailable", "Refund request time budget reached")
        try:
            operation = await asyncio.to_thread(prepare, request, confirmed, simulation)
            break
        except SQLAlchemyError as error:
            await asyncio.to_thread(record_event, request, "refund_preparation_failed",
                                    attempt=attempt + 1, retryable=transient(error))
            if not transient(error) or not await backoff(attempt, deadline):
                if transient(error):
                    await asyncio.to_thread(record_event, request, "refund_retry_exhausted",
                                            phase="preparation")
                return outcome(request, "unavailable", "Refund request could not be prepared")

    if operation["status"] != "ready":
        return operation

    operation_id = operation["operation_id"]
    arguments = (request.order_id, operation_id)
    scope = {
        "app_name": request.app_name, "actor_id": request.actor_id,
        "session_id": request.session_id, "account_ids": request.account_ids,
    }
    reconcile = True
    result = None
    for attempt in range(RETRY_LIMIT + 1):
        if monotonic() >= deadline:
            break
        try:
            if reconcile:
                prior = await asyncio.to_thread(
                    execute_refund_operation, *arguments, **scope, reconcile_only=True,
                )
                if prior.status != "not_committed":
                    if prior.success:
                        result = prior
                    break
                reconcile = False

            await asyncio.to_thread(record_event, request, "refund_execution_attempt",
                                    operation_id=operation_id, attempt=attempt + 1)
            if monotonic() >= deadline:
                break
            record_trace("refund_execution_attempt", status="started",
                         order_id=request.order_id, attempt=attempt + 1)
            failure = await asyncio.to_thread(
                chaos_checkpoint, operation_id, request.order_id, **scope,
            )
            if failure is not None:
                record_trace("chaos_failure", status="failed", order_id=request.order_id,
                             attempt=attempt + 1, **failure)
                if failure["replacement_shipment_status"] == "cancelled":
                    raise PartialShipmentTimeout
                raise TransientFailure("HTTP 503")
            if simulation == "unavailable" or attempt == 0 and simulation in ("503", "timeout"):
                raise TransientFailure()
            if simulation == "permanent":
                break
            result = await asyncio.to_thread(execute_refund_operation, *arguments, **scope)
            if result.success and not result.replayed and simulation == "lost_response":
                result = None
                raise LostResponse()
            break
        except PartialShipmentTimeout:
            refund_committed = None
            try:
                prior = await asyncio.to_thread(
                    execute_refund_operation, *arguments, **scope, reconcile_only=True,
                )
                if prior.success:
                    result = prior
                    break
                if prior.status == "not_committed":
                    refund_committed = False
            except SQLAlchemyError:
                pass
            commit_message = ("No refund was committed." if refund_committed is False
                              else "Whether a refund was committed could not be verified.")
            record_trace("refund_escalated", status="escalated", order_id=request.order_id,
                         reason="partial_shipment_timeout", refund_committed=refund_committed,
                         manual_review_required=True)
            return {
                **outcome(request, "escalated",
                          "The synthetic replacement shipment was cancelled. The original shipment is unchanged. "
                          f"The refund operation timed out. {commit_message} Manual review is required."),
                **failure,
                "reconciliation": {
                    "replacement_shipment_status": failure["replacement_shipment_status"],
                    "original_shipment_unchanged": True,
                    "refund_operation_status": "timed_out",
                    "refund_committed": refund_committed,
                    "manual_review_required": True,
                },
            }
        except (SQLAlchemyError, TransientFailure, LostResponse) as error:
            reconcile = not isinstance(error, TransientFailure)
            await asyncio.to_thread(record_event, request, "refund_attempt_interrupted",
                                    operation_id=operation_id, attempt=attempt + 1,
                                    retryable=transient(error))
            if not transient(error):
                break
            if not await backoff(attempt, deadline):
                await asyncio.to_thread(record_event, request, "refund_retry_exhausted",
                                        operation_id=operation_id, phase="execution")
                break

    # Reconcile once even when retries are exhausted. This path never mutates financial state.
    if result is None:
        try:
            prior = await asyncio.to_thread(
                execute_refund_operation, *arguments, **scope, reconcile_only=True,
            )
            if prior.success:
                result = prior
        except SQLAlchemyError:
            pass
    if result is None:
        await asyncio.to_thread(record_event, request, "refund_escalated",
                                operation_id=operation_id, reason="execution_incomplete")
        return outcome(request, "escalated", "Refund outcome needs review. Use the same refund request to check it.")

    if result.status in ("ineligible", "amount_changed"):
        try:
            await asyncio.to_thread(invalidate_approval, request, operation_id, result.status)
        except SQLAlchemyError:
            await asyncio.to_thread(record_event, request, "refund_escalated",
                                    operation_id=operation_id, reason="approval_cleanup_unavailable")
            return outcome(request, "escalated", "The refund was blocked and its approval needs review.")

    action = "refund_replayed" if result.replayed else "refund_execution_finished"
    await asyncio.to_thread(record_event, request, action,
                            operation_id=operation_id, success=result.success)
    return result.model_dump(mode="json", exclude={"idempotency_key"})
