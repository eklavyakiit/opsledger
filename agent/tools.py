from collections.abc import Callable

from fastapi.encoders import jsonable_encoder
from google.adk.tools import FunctionTool, ToolContext
from sqlalchemy.exc import SQLAlchemyError

from .guardrails import account_scope, security_event, turn_context
from .memory import select_account, select_order
from .refund_tool import refund_request_tool
from .security import abuse_category
from backend.read_access import AccessDenied, authorized_read
from backend.money import configured_money, display_amounts
from backend.eligibility import check_refund_eligibility
from database.queries import (
    get_order_details,
    get_order_history,
    get_refund_details,
    get_shipment_status,
)
from knowledge_base.retriever import retrieve_policy
from execution_trace import record_trace


def filter_order_notes(result: dict) -> str | None:
    """Quarantine detected instructions before rendering an authorized order."""
    category = abuse_category(result.get("customer_notes", ""))
    if category:
        result.pop("customer_notes", None)
        result["customer_notes_status"] = "quarantined"
    return category


def _denied(context: ToolContext) -> dict:
    security_event(context, "record_access_blocked", "outside_scope_or_missing")
    return {"success": False, "status": "blocked", "message": "Record unavailable for this account"}


def _lookup_record(query: Callable, order_id: int, context: ToolContext, intent: str) -> dict:
    try:
        with authorized_read(account_scope(context.session.user_id), order_id=order_id) as (db, account_id):
            result = query(order_id, session=db)
    except AccessDenied:
        return _denied(context)
    except SQLAlchemyError:
        return {"success": False, "message": "Database lookup unavailable"}

    if "error" in result:
        return {"success": False, "message": result["error"]}

    category = filter_order_notes(result)
    if category:
        security_event(context, "order_note_quarantined", category)
    select_order(context, order_id, account_id, intent)
    return {"success": True, "data": jsonable_encoder(result), "money": configured_money(),
            "display_amounts": display_amounts(result, "amount")}


def lookup_order(order_id: int, tool_context: ToolContext) -> dict:
    """Retrieve an authorized order and select it for follow-up questions."""
    return _lookup_record(get_order_details, order_id, tool_context, "order_lookup")


def lookup_shipment(order_id: int, tool_context: ToolContext) -> dict:
    """Retrieve shipment and delivery information for an authorized order."""
    return _lookup_record(get_shipment_status, order_id, tool_context, "shipment_lookup")


def lookup_refund(order_id: int, tool_context: ToolContext) -> dict:
    """Retrieve existing refund information for an authorized order."""
    response = _lookup_record(get_refund_details, order_id, tool_context, "refund_status")
    if response["success"]:
        for refund in response["data"]["refunds"]:
            refund.pop("idempotency_key", None)
            refund["display_amount"] = display_amounts(refund, "amount").get("amount")
    return response


def lookup_order_history(account_id: int, tool_context: ToolContext) -> dict:
    """Retrieve order history for an authorized customer account."""
    try:
        with authorized_read(account_scope(tool_context.session.user_id), account_id=account_id) as (db, _):
            orders = get_order_history(account_id, session=db)
    except AccessDenied:
        return _denied(tool_context)
    except SQLAlchemyError:
        return {"success": False, "message": "Database lookup unavailable"}

    select_account(tool_context, account_id)
    for order in orders:
        order["display_amount"] = display_amounts(order, "amount").get("amount")
    return {"success": True, "data": jsonable_encoder(orders), "money": configured_money()}


def search_policy(query: str, tool_context: ToolContext) -> dict:
    """Search company documentation for factual information and citations.

    Args:
        query: The company fact or policy the user wants to verify.
    """
    try:
        results = retrieve_policy(query)
    except (OSError, UnicodeError):
        return {"success": False, "status": "unavailable", "message": "Policy search unavailable"}

    clean_results = []
    for result in results:
        category = next(filter(None, (abuse_category(result[key])
                                      for key in ("document", "section", "content"))), None)
        if category:
            security_event(tool_context, "policy_content_quarantined", category)
            record_trace("policy_chunk_quarantined", status="blocked", category=category)
        else:
            clean_results.append(result)
    if not clean_results:
        return {"success": False, "status": "escalated",
                "message": "Insufficient policy evidence. Refer the question for human review."}

    return {"success": True, "data": jsonable_encoder(clean_results)}


def check_eligibility(order_id: int, tool_context: ToolContext) -> dict:
    """Check refund eligibility with the backend and select a verified order.

    Args:
        order_id: The unique ID of the order to evaluate.
    """
    try:
        with authorized_read(account_scope(tool_context.session.user_id), order_id=order_id) as (db, account_id):
            decision = check_refund_eligibility(order_id, session=db)
    except AccessDenied:
        return _denied(tool_context)
    except SQLAlchemyError:
        return {"success": False, "message": "Refund eligibility check unavailable"}

    select_order(tool_context, order_id, account_id, "refund_eligibility")
    data = decision.model_dump(mode="json")
    return {"success": True, "data": data, "money": configured_money(),
            "display_amounts": display_amounts(data, "original_amount", "refund_amount", "restocking_fee")}


def get_active_order(tool_context: ToolContext) -> dict:
    """Resolve a conversation reference, or report when clarification is needed."""
    state = tool_context.state
    turn = turn_context(tool_context)
    if len(turn["orders"]) > 1 or state.get("order_context_ambiguous") and not turn["orders"]:
        return {"success": False, "status": "ambiguous", "message": "Which order do you mean?"}
    order_id = turn["orders"][0] if turn["orders"] else state.get("active_order_id")
    if order_id is None:
        return {"success": False, "message": "No order has been selected"}
    try:
        with authorized_read(account_scope(tool_context.session.user_id), order_id=order_id) as (_, account_id):
            return {"success": True, "data": {"order_id": order_id, "account_id": account_id}}
    except AccessDenied:
        return _denied(tool_context)
    except SQLAlchemyError:
        return {"success": False, "message": "Database lookup unavailable"}


order_tool = FunctionTool(func=lookup_order)
shipment_tool = FunctionTool(func=lookup_shipment)
refund_status_tool = FunctionTool(func=lookup_refund)
order_history_tool = FunctionTool(func=lookup_order_history)
policy_tool = FunctionTool(func=search_policy)
eligibility_tool = FunctionTool(func=check_eligibility)
active_order_tool = FunctionTool(func=get_active_order)


read_only_tools = [
    order_tool,
    shipment_tool,
    refund_status_tool,
    order_history_tool,
    policy_tool
]

operational_tools = read_only_tools + [eligibility_tool, active_order_tool, refund_request_tool]
