"""ADK adapter for the trusted refund confirmation flow."""

import asyncio
import json
import os
import re

from google.adk.tools import FunctionTool, ToolContext

from backend.chaos import FIXED_CHAOS
from backend.money import configured_money, display_amounts
from backend.refund_workflow import RefundRequest, outcome, record_event, run_workflow
from .guardrails import MAX_ID, account_scope, actor_scope, budget, chaos_enabled, development_enabled, turn_context
from .memory import select_order

CONFIRMATION_NAME = "adk_request_confirmation"


def current_refund_confirmation(session, agent_name: str):
    """Find the latest single refund control for the currently selected order."""
    for event in reversed(session.events):
        if event.author != agent_name:
            continue
        matches = []
        for call in event.get_function_calls():
            if call.name != CONFIRMATION_NAME or call.id not in (event.long_running_tool_ids or ()):
                continue
            original = (call.args or {}).get("originalFunctionCall")
            if isinstance(original, dict) and original.get("name") == "request_refund":
                matches.append((call.id, original))
        if matches:
            if len(matches) != 1:
                return None
            confirmation_id, original = matches[0]
            order_id = (original.get("args") or {}).get("order_id")
            if (session.state.get("active_order_id") != order_id or not order_id
                    or session.state.get("active_refund_control") != {
                        "order_id": order_id, "call_id": original.get("id"),
                    }):
                return None
            return confirmation_id, original.get("id")
    return None


def _has_client_confirmation(tool_context: ToolContext) -> bool:
    events = tool_context.session.events
    latest_user = next((event for event in reversed(events) if event.author == "user"), None)
    if latest_user is None:
        return False
    response_ids = {
        response.id for response in latest_user.get_function_responses()
        if response.name == CONFIRMATION_NAME and response.id
    }
    current = current_refund_confirmation(tool_context.session, tool_context.agent_name)
    return bool(current and current[0] in response_ids and current[1] == tool_context.function_call_id)


async def request_refund(order_id: int, tool_context: ToolContext) -> dict:
    """Prepare a refund for human confirmation or resume an existing refund.

    Args:
        order_id: The verified order ID for the requested refund.
    """
    if type(order_id) is not int or not 1 <= order_id <= MAX_ID:
        return {"success": False, "status": "invalid", "message": "Invalid order ID"}
    session = tool_context.session
    currency = os.getenv("OPSLEDGER_REFUND_CURRENCY", "").upper()
    scale = os.getenv("OPSLEDGER_REFUND_SCALE", "")
    local = development_enabled()
    request = RefundRequest(
        app_name=session.app_name,
        actor_id="opsledger-local-demo" if local else session.user_id,
        session_id=json.dumps([session.user_id, session.id]) if local else session.id,
        call_id=tool_context.function_call_id or "", order_id=order_id,
        account_ids=account_scope(session.user_id), currency=currency,
        scale=int(scale) if scale in ("0", "1", "2", "3", "4") else -1,
    )
    if not request.call_id:
        block = "missing_tool_call"
        message = "Refund requests require an ADK tool invocation"
    elif actor_scope.get() is None and not local:
        block = "local_demo_disabled"
        message = "Local refunds are disabled. Start ADK Web with python -m agent.local_demo"
    elif not request.account_ids:
        block = "account_scope_empty"
        message = "The authenticated actor has no authorized refund accounts"
    else:
        block = None
    if block is not None:
        await asyncio.to_thread(record_event, request, "refund_authorization_blocked", reason=block)
        return outcome(request, "blocked", message)
    if not re.fullmatch(r"[A-Z]{3}", currency) or request.scale < 0:
        return outcome(request, "unavailable", "Set OPSLEDGER_REFUND_CURRENCY and OPSLEDGER_REFUND_SCALE before requesting a refund")

    # ADK accepts a matching client function response and reinvokes this tool.
    # Chat text and model-supplied arguments never carry the approval decision.
    confirmation = tool_context.tool_confirmation
    if confirmation is not None and not _has_client_confirmation(tool_context):
        await asyncio.to_thread(record_event, request, "refund_confirmation_blocked",
                                reason="missing_session_confirmation")
        return outcome(request, "blocked", "A matching human confirmation is required")
    if confirmation is None:
        turn = turn_context(tool_context)
        targets = turn["orders"]
        if not turn["refund"]:
            await asyncio.to_thread(record_event, request, "refund_confirmation_blocked",
                                    reason="no_explicit_refund_intent")
            return outcome(request, "blocked", "Ask me to issue a refund for the order first. Chat messages cannot approve it.")
        if len(targets) > 1 or not targets and turn["ambiguous"]:
            return outcome(request, "ambiguous", "Which order should I request a refund for?")
        target = targets[0] if targets else turn["initial_order"]
        if target != order_id:
            return outcome(request, "blocked", "Specify the order ID for this refund request")
    chaos = chaos_enabled.get()
    fixed_fault = FIXED_CHAOS.get(order_id, "")
    simulation = fixed_fault if chaos is True or chaos == fixed_fault else ""
    if local and actor_scope.get() is None:
        simulation = os.getenv("OPSLEDGER_REFUND_SIMULATION", "")
    response = await run_workflow(
        request, None if confirmation is None else confirmation.confirmed,
        budget(tool_context)["deadline"],
        simulation,
    )
    if response.get("status") == "pending":
        details = response["details"]
        select_order(tool_context, order_id, response["account_id"], "refund_requested")
        tool_context.state["active_refund_control"] = {
            "order_id": order_id, "call_id": tool_context.function_call_id,
        }
        tool_context.state["pending_refund_operations"] = {
            **tool_context.state.get("pending_refund_operations", {}),
            str(order_id): response["operation_id"],
        }
        evidence = ", ".join(details["citations"]) or "No policy citation returned"
        label = details.get("currency")
        if not label or label == "XXX":
            label = "stored units"
        tool_context.request_confirmation(
            hint=(
                f"Refund order {order_id} ({details['product']}, {details['order_status']}) "
                f"for {details['refund_amount']} {label}. "
                f"{details['reason']}. Policies: {evidence}. "
                f"{details['consequence']} Expires at {details['expires_at']}."
            ),
            payload=details,
        )
        return {"success": False, "status": "pending", "order_id": order_id,
                "message": "Waiting for human confirmation", "data": details}

    if confirmation is not None and response.get("status") != "blocked":
        # The durable operation owns approval state. This is only a UI reference.
        pending = dict(tool_context.state.get("pending_refund_operations", {}))
        pending.pop(str(order_id), None)
        tool_context.state["pending_refund_operations"] = pending
    if response.get("success"):
        response["money"] = configured_money()
        response["display_amounts"] = display_amounts(response, "refund_amount")
    return response


refund_request_tool = FunctionTool(func=request_refund)
