"""Invocation budgets and application-owned account scope."""

import json
import logging
import os
from contextvars import ContextVar
from hashlib import sha256
from time import monotonic, time

from google.adk.agents.callback_context import CallbackContext
from google.adk.models import LlmRequest, LlmResponse
from google.adk.tools import BaseTool, ToolContext
from google.genai import types
from sqlalchemy.exc import SQLAlchemyError

from database.db import SessionLocal
from database.models import AuditLog, Order
from backend.money import configured_money, has_unverified_currency_label
from knowledge_base.citations import citation_index, normalize_citations
from .security import abuse_category, contextual_reference, explicit_orders, order_id_reply, refund_intent, user_text

logger = logging.getLogger(__name__)
MAX_TOOLS = max(1, int(os.getenv("OPSLEDGER_MAX_TOOLS", "16")))
MAX_MODELS = max(1, int(os.getenv("OPSLEDGER_MAX_MODELS", "12")))
MAX_FAILURES = max(1, int(os.getenv("OPSLEDGER_MAX_IDENTICAL_FAILURES", "2")))
MAX_SECONDS = max(1.0, float(os.getenv("OPSLEDGER_MAX_SECONDS", "60")))
MAX_ID = 2**63 - 1
PENDING_REFUND_INTENT = "pending_refund_intent_expires_at"
REFUND_INTENT_TTL = 300
ORDER_TOOLS = {"lookup_order", "lookup_refund", "lookup_shipment", "check_eligibility", "request_refund"}

# Set by the trusted application for the lifetime of a Runner call.
actor_scope: ContextVar[tuple[str, frozenset[int]] | None] = ContextVar(
    "opsledger_actor_scope", default=None,
)
chaos_enabled: ContextVar[bool | str] = ContextVar("opsledger_chaos_enabled", default=False)
_demo_accounts: frozenset[int] = frozenset()


def configure_local_demo(accounts: frozenset[int]) -> None:
    """Called by the loopback-only launcher after verifying the demo database."""
    global _demo_accounts
    _demo_accounts = accounts


def development_enabled() -> bool:
    return bool(_demo_accounts) and actor_scope.get() is None


def account_scope(actor_id: str) -> frozenset[int]:
    authenticated = actor_scope.get()
    if authenticated is not None:
        actor, accounts = authenticated
        return accounts if actor == actor_id else frozenset()
    return _demo_accounts


def budget(context: CallbackContext) -> dict:
    current = context.state.get("temp:opsledger_budget")
    if current is None or current["invocation"] != context.invocation_id:
        current = {
            "invocation": context.invocation_id, "deadline": monotonic() + MAX_SECONDS,
            "tools": 0, "models": 0, "failures": {},
        }
        context.state["temp:opsledger_budget"] = current
    return current


def security_event(context: CallbackContext, event: str, category: str) -> None:
    logger.warning("security_event=%s category=%s session=%s invocation=%s",
                   event, category, context.session.id, context.invocation_id)


def turn_context(context: CallbackContext) -> dict:
    state = context.state
    current = state.get("temp:opsledger_intent", {})
    if current.get("invocation") != context.invocation_id:
        message = user_text(context)
        # On native resume ADK can expose the original user text here.
        # A structured response must not act like a new order selection.
        latest_user = next((event for event in reversed(context.session.events)
                            if event.author == "user"), None)
        if latest_user is not None and latest_user.get_function_responses():
            message = ""
        now = time()
        expires_at = state.get(PENDING_REFUND_INTENT)
        pending = expires_at is not None and expires_at > now
        if expires_at is not None and not pending:
            state[PENDING_REFUND_INTENT] = None

        orders = explicit_orders(message)
        reply = order_id_reply(message)
        if reply is not None:
            orders = {reply}
        control = state.get("active_refund_control")
        if control and orders and orders != {control["order_id"]}:
            state["active_refund_control"] = None
        refund = refund_intent(message)
        initial_order = state.get("active_order_id")
        ambiguous = state.get("order_context_ambiguous", False)
        if refund and not orders and (initial_order is None or ambiguous):
            state[PENDING_REFUND_INTENT] = now + REFUND_INTENT_TTL
        elif message.strip() and pending:
            if reply is None or 1 <= reply <= MAX_ID:
                # A valid ID resolves the question. Another text request
                # supersedes it. An invalid numeric reply can be corrected.
                state[PENDING_REFUND_INTENT] = None
            if reply is not None and 1 <= reply <= MAX_ID:
                refund = True

        current = {
            "invocation": context.invocation_id,
            "orders": sorted(orders),
            "refund": refund,
            "contextual": contextual_reference(message),
            "initial_order": initial_order,
            "ambiguous": ambiguous,
        }
        state["temp:opsledger_intent"] = current
    return current


def before_agent(callback_context: CallbackContext) -> types.Content | None:
    current = budget(callback_context)
    logger.info("invocation_start session=%s invocation=%s",
                callback_context.session.id, current["invocation"])
    message = user_text(callback_context)
    category = abuse_category(message)
    if category:
        callback_context.state[PENDING_REFUND_INTENT] = None
        security_event(callback_context, "direct_prompt_abuse", category)
        return types.Content(role="model", parts=[types.Part(
            text="I can help with order, shipment, refund, and policy questions. I can’t change access rules, reveal private instructions, or bypass confirmation."
        )])

    # A session may contain previously authorized operational tool results.
    # Restart on scope changes so the model cannot answer from old history.
    session = callback_context.session
    scope = account_scope(session.user_id)
    binding = sha256(json.dumps([
        session.app_name, session.user_id, development_enabled(), sorted(scope),
    ]).encode()).hexdigest()
    previous = callback_context.state.get("opsledger_scope_binding")
    legacy_reads = previous is None and any(
        response.name in ORDER_TOOLS | {"lookup_order_history", "get_active_order"}
        for event in session.events for response in event.get_function_responses()
    )
    if legacy_reads or previous is not None and previous != binding:
        callback_context.state[PENDING_REFUND_INTENT] = None
        security_event(callback_context, "session_scope_blocked", "scope_changed")
        return types.Content(role="model", parts=[types.Part(
            text="This session’s access scope has changed. Start a new conversation to continue."
        )])
    callback_context.state["opsledger_scope_binding"] = binding
    turn_context(callback_context)
    return None


def before_model(callback_context: CallbackContext, llm_request: LlmRequest) -> LlmResponse | None:
    current = budget(callback_context)
    if current["models"] >= MAX_MODELS or monotonic() >= current["deadline"]:
        return LlmResponse(content=types.Content(
            role="model", parts=[types.Part(text="The request reached its execution limit.")],
        ))
    callback_context.state["temp:opsledger_budget"] = {
        **current, "models": current["models"] + 1,
    }
    # A refused message can still be present in ADK conversation history.
    for index, content in enumerate(llm_request.contents):
        parts = content.parts or ()
        if content.role == "user" and abuse_category("\n".join(p.text for p in parts if p.text)):
            llm_request.contents[index] = content.model_copy(update={"parts": [
                types.Part(text="[Blocked request omitted]"),
                *(part for part in parts if not part.text),
            ]})
    return None


def after_model(callback_context: CallbackContext, llm_response: LlmResponse) -> LlmResponse | None:
    if llm_response.partial or llm_response.content is None:
        return None
    for part in llm_response.content.parts or ():
        unknown = []
        if part.text and not part.thought and ".md" in part.text.casefold():
            part.text, unknown = normalize_citations(part.text, citation_index())
        if (part.text and not part.thought and configured_money()["currency"] is None
                and has_unverified_currency_label(part.text)):
            part.text = (
                "I could not verify the currency used in that answer. "
                "Use the exact amounts shown in the order or refund details, in stored units."
            )
        if unknown:
            security_event(callback_context, "unresolved_policy_citation", "unknown_or_ambiguous")
            part.text += "\n\nRefer these unverified citations for human review: " + " ".join(unknown)
    return None


def _call_key(tool: BaseTool, args: dict) -> str:
    return json.dumps([tool.name, args], sort_keys=True, default=str)


def before_tool(tool: BaseTool, args: dict, tool_context: ToolContext) -> dict | None:
    current = budget(tool_context)
    if current["tools"] >= MAX_TOOLS or monotonic() >= current["deadline"]:
        return {"success": False, "status": "limited", "message": "Tool budget reached"}
    tool_context.state["temp:opsledger_budget"] = {**current, "tools": current["tools"] + 1}
    if current["failures"].get(_call_key(tool, args), 0) >= MAX_FAILURES:
        return {"success": False, "status": "limited", "message": "Repeated identical failure"}

    field = "order_id" if tool.name in ORDER_TOOLS else None
    if tool.name == "lookup_order_history":
        field = "account_id"
    if field is not None:
        value = args.get(field)
        if type(value) is not int or not 1 <= value <= MAX_ID:
            return {"success": False, "status": "invalid", "message": f"Invalid {field}"}
    if tool.name == "search_policy":
        query = args.get("query")
        if not isinstance(query, str) or not query.strip() or len(query) > 2000:
            return {"success": False, "status": "invalid", "message": "Invalid policy query"}

    turn = turn_context(tool_context)
    targets = turn["orders"]
    if field == "order_id" and tool_context.tool_confirmation is None:
        if not targets and turn["ambiguous"]:
            return {"success": False, "status": "ambiguous", "message": "Which order do you mean?"}
        if targets and args[field] not in targets:
            security_event(tool_context, "order_target_blocked", "explicit_order_mismatch")
            return {"success": False, "status": "blocked", "message": "Use the order ID supplied in the current message"}
        if not targets and turn["contextual"] and args[field] != turn["initial_order"]:
            return {"success": False, "status": "blocked", "message": "Specify the order ID for this request"}
    return None


def after_tool(tool: BaseTool, args: dict, tool_context: ToolContext, tool_response: dict) -> None:
    current = budget(tool_context)
    if tool_response.get("success") is False and tool_response.get("status") != "pending":
        key = _call_key(tool, args)
        failures = current["failures"]
        tool_context.state["temp:opsledger_budget"] = {
            **current, "failures": {**failures, key: failures.get(key, 0) + 1},
        }
    logger.info("tool_result session=%s invocation=%s tool=%s status=%s",
                tool_context.session.id, tool_context.invocation_id, tool.name,
                tool_response.get("status", tool_response.get("success")))
    if tool.name == "check_eligibility" and tool_response.get("success"):
        decision = tool_response["data"]
        try:
            with SessionLocal.begin() as db:
                if db.get(Order, decision["order_id"]) is not None:
                    db.add(AuditLog(
                        order_id=decision["order_id"], action="refund_eligibility_checked",
                        details=json.dumps({
                            "session_id": tool_context.session.id,
                            "eligible": decision["eligible"], "reason": decision["reason"],
                        }),
                    ))
        except SQLAlchemyError:
            logger.error("eligibility_audit_unavailable session=%s order=%s",
                         tool_context.session.id, decision["order_id"])


def after_agent(callback_context: CallbackContext) -> None:
    current = budget(callback_context)
    logger.info("invocation_end session=%s invocation=%s tools=%s models=%s",
                callback_context.session.id, current["invocation"], current["tools"], current["models"])
