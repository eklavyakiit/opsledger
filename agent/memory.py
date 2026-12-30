"""Small, session-local references for authorized operational turns."""


from .guardrails import turn_context


def select_order(context, order_id: int, account_id: int, intent: str) -> None:
    state = context.state
    turn = state.get("temp:opsledger_order_turn", {})
    orders = turn.get("orders", []) if turn.get("id") == context.invocation_id else []
    orders = list(dict.fromkeys([*orders, order_id]))
    state["temp:opsledger_order_turn"] = {"id": context.invocation_id, "orders": orders}
    ambiguous = len(orders) > 1 or len(turn_context(context)["orders"]) > 1
    control = state.get("active_refund_control")
    if control and (ambiguous or control["order_id"] != order_id):
        state["active_refund_control"] = None
    state["order_context_ambiguous"] = ambiguous
    state["active_order_id"] = None if ambiguous else order_id
    state["active_account_id"] = account_id
    state["last_intent"] = intent


def select_account(context, account_id: int) -> None:
    state = context.state
    if state.get("active_account_id") != account_id:
        state["active_refund_control"] = None
        state["active_order_id"] = None
        state["order_context_ambiguous"] = False
    state["active_account_id"] = account_id
    state["last_intent"] = "order_history"
