"""Presentation for the operations workspace."""

import re
from datetime import datetime, timezone

import streamlit as st

from backend.chaos import FIXED_CHAOS
from database.demo import DEMO_NOTES, DEMO_SCENARIOS

from .bridge import error_message, get_model, provider, safe_text
from .read_views import audit_actions, audit_rows, policy_documents, policy_evidence, reference_orders

PAGES = ("Operations Assistant", "Audit Logs", "Policy Library")
SCENARIOS = {
    "chaos_503": ("Temporary HTTP 503", "Simulates service unavailability on the first refund attempt."),
    "chaos_partial": ("Partial shipment failure", "Cancels a synthetic replacement shipment, then simulates a refund timeout for manual review."),
}


def sidebar(conversation):
    with st.sidebar:
        st.html('<div class="brand">OpsLedger</div>')
        st.caption("Operations Intelligence")
        if st.button("New Session", use_container_width=True):
            from .bridge import Conversation

            st.session_state.conversation = Conversation()
            st.session_state.pop("chaos_toggle", None)
            st.session_state.pop("workspace", None)
            st.rerun()
        page = st.radio("Workspace", PAGES, key="workspace", label_visibility="collapsed")
        st.divider()
        st.caption("LOCAL SYNTHETIC DEMO")
        st.markdown("**Human approval required**")
        st.caption("Refunds require confirmation through the approval card.")
        conversation.chaos = st.toggle("Chaos Mode", value=conversation.chaos, key="chaos_toggle")
        if conversation.chaos:
            st.warning("Simulated failures enabled")
            st.caption("The backend selects the scenario by order. The demo guide lists both fixtures.")
        st.divider()
        try:
            model = get_model()
        except ValueError:
            model = "Model configuration required"
        st.caption(f"Google ADK · {provider()}")
        st.text(model)
    return page


def citations(evidence, references):
    matches = {ref: evidence[ref] for ref in references if ref in evidence}
    if matches:
        with st.expander(f"Policy evidence · {len(matches)}"):
            for item in matches.values():
                st.text(item["section"])
                st.caption(item["document"])
                st.text(item["content"])


def amount(result, key):
    display = result.get("display_amounts", {}).get(key)
    if display is None:
        return None
    return f"{display} {result.get('money', {}).get('currency') or 'stored units'}"


def fields(**values):
    present = [f"{label.replace('_', ' ')}  {value}" for label, value in values.items() if value is not None]
    if present:
        st.text("  ·  ".join(present))


def result_card(name, result):
    if result.get("status") == "pending":
        return
    if name in {"search_policy", "get_active_order"} and result.get("success"):
        return
    data = result.get("data") or {}
    with st.container(border=True):
        if name == "request_refund":
            status = result.get("status", "unavailable")
            successful = result.get("success") is True and status == "success"
            st.markdown("**Refund completed**" if successful else "**Refund outcome**")
            fields(Order=result.get("order_id"), Status=status,
                   Refund=result.get("refund_id"), Amount=amount(result, "refund_amount"))
            if result.get("replayed") is True:
                st.caption("Replayed the existing refund result.")
            if result.get("http_status"):
                fields(HTTP=result["http_status"], Replacement_shipment=result.get("replacement_shipment_status"))
        elif result.get("success") is not True:
            st.markdown("**Needs attention**")
        elif name == "check_eligibility":
            st.markdown("**Eligible for refund**" if data["eligible"] else "**Ineligible for refund**")
            fields(Order=data.get("order_id"), Original=amount(result, "original_amount"),
                   Restocking_fee=amount(result, "restocking_fee"), Refundable=amount(result, "refund_amount"))
            st.text(safe_text(data["reason"]))
        elif name in {"lookup_order", "lookup_shipment"}:
            st.markdown("**Order details**" if name == "lookup_order" else "**Shipment details**")
            fields(Order=data.get("order_id"), Product=data.get("product_name"),
                   Status=data.get("status"), Amount=amount(result, "amount"), Ordered=data.get("order_date"))
            shipment = data.get("shipment") or (data if name == "lookup_shipment" else {})
            fields(Shipment=shipment.get("shipment_id"), Shipment_status=shipment.get("status"),
                   Shipped=shipment.get("shipped_at"), Delivered=shipment.get("delivered_at"),
                   Tracking=shipment.get("tracking_number"))
            if data.get("customer_notes_status") == "quarantined":
                st.caption("Suspicious order notes were quarantined.")
        elif name == "lookup_refund":
            st.markdown("**Refund history**")
            for refund in data.get("refunds", []):
                fields(Order=data["order_id"], Refund=refund.get("refund_id"), Status=refund.get("status"),
                       Amount=amount({**result, "display_amounts": {"amount": refund.get("display_amount")}}, "amount"))
        elif name == "lookup_order_history":
            st.markdown("**Order history**")
            for order in data:
                fields(Order=order.get("order_id"), Product=order.get("product_name"), Status=order.get("status"))
            if not data:
                st.caption("No orders found.")
        if result.get("message"):
            st.text(safe_text(result["message"]))


def render_chat(conversation):
    if not conversation.turns:
        with st.container(border=True, key="welcome"):
            st.subheader("Start an investigation")
            st.write("Enter a tracking question, ask about a policy, or request a refund in the chat below.")
            st.caption("Refund requests pause for your approval after the eligibility check.")
    try:
        evidence = policy_evidence() if conversation.turns else {}
    except (OSError, UnicodeError):
        evidence = {}
        st.warning("Policy excerpts are temporarily unavailable.")
    for turn in conversation.turns:
        if turn["user"]:
            with st.chat_message("user"):
                st.text(safe_text(turn["user"]))
        with st.chat_message("assistant"):
            refs = []
            for message in turn["text"]:
                st.text(message)
                refs.extend(ref for ref in evidence if ref in message)
            for name, result in turn["results"]:
                result_card(name, result)
                data = result.get("data")
                if name == "search_policy" and isinstance(data, list):
                    refs.extend(item.get("citation") for item in data)
                if isinstance(data, dict):
                    refs.extend(data.get("citations", []))
                refs.extend(result.get("citations", []))
            chaos = turn["chaos"]
            if chaos and chaos["failed_attempts"]:
                with st.container(border=True):
                    st.markdown("**Recorded failure recovery**")
                    st.text(SCENARIOS[chaos["scenario"]][0])
                    fields(Failed_attempts=chaos["failed_attempts"], Refund_status=chaos["refund_status"],
                           Replacement_shipment=chaos["replacement_shipment_status"])
            citations(evidence, refs)
            if turn["error"]:
                st.error(turn["error"])
            elif not turn["text"] and not turn["results"]:
                st.info("The assistant returned no displayable response.")
    if conversation.pending:
        render_approval(conversation, evidence)


def render_approval(conversation, evidence):
    request = conversation.pending
    data = request["confirmation"]["payload"]
    try:
        expires = datetime.fromisoformat(data["expires_at"])
        expires = expires.replace(tzinfo=timezone.utc) if expires.tzinfo is None else expires
        expired = expires <= datetime.now(timezone.utc)
    except (KeyError, TypeError, ValueError):
        expired = True
    with st.container(border=True, key="approval"):
        st.subheader("Refund approval expired" if expired else "Refund approval pending")
        fields(Order=data.get("order_id"), Eligibility="Eligible at request",
               Amount=f"{data['refund_amount']} {data.get('currency') or 'stored units'}")
        st.text(safe_text(data["reason"]))
        st.text(safe_text(data["consequence"]))
        if expired:
            st.warning("Ask for a new refund quote to continue.")
        else:
            st.caption(f"Expires {expires.astimezone(timezone.utc):%Y-%m-%d %H:%M UTC}")
        citations(evidence, data.get("citations", []))
        approve, reject = st.columns(2)
        approved = approve.button("Approve Refund", key=f"approve_{request['widget']}",
                                  type="primary", disabled=expired)
        rejected = reject.button("Reject", key=f"reject_{request['widget']}", disabled=expired)
        if approved or rejected:
            with st.spinner("Submitting your decision…"):
                conversation.decide(request["id"], approved)
            st.rerun()


DEMO_CATEGORIES = (
    ("Eligible for refund", "eligible"), ("Ineligible", "ineligible"), ("Previously refunded", "refunded"),
)


def render_workspace_header():
    st.title("Operations Assistant")
    st.caption("Investigate orders, verify policy, and manage refunds.")
    with st.container(border=True, key="demo_overview"):
        title, action = st.columns([3, 2], vertical_alignment="center")
        title.subheader("Demo references")
        open_guide = action.button("Open demo guide", type="primary", width="stretch", key="open_demo_guide")
        try:
            groups = reference_orders()
        except Exception as error:
            message = (error_message(error) if not isinstance(error, ValueError)
                       else "Demo references require the verified synthetic seed.")
            st.warning(message)
            if open_guide:
                render_demo(None, message)
        else:
            for column, (label, key) in zip(st.columns(3), DEMO_CATEGORIES):
                order_ids = groups[key]
                column.markdown(f"**{label}**")
                preview = ", ".join(f"#{order}" for order in order_ids[:3])
                extra = f" +{len(order_ids) - 3} more" if len(order_ids) > 3 else ""
                column.caption(f"{preview}{extra}" if preview else "No matching orders")
            if open_guide:
                render_demo(groups)


@st.dialog("Demo guide", width="medium")
def render_demo(groups, error=None):
    st.caption("Synthetic orders with eligibility calculated from the current database.")
    if error:
        st.warning(error)
        return
    references, examples = st.tabs(["Order references", "Prompts and scenarios"])
    with references:
        for label, key in DEMO_CATEGORIES:
            st.markdown(f"**{label}**")
            st.text(", ".join(f"#{order}" for order in groups[key]) or "No matching orders")
    with examples:
        eligible = groups["eligible"]
        with st.expander("Copy a starter prompt", expanded=True):
            if groups["tracking"]:
                st.code(f"Track order {groups['tracking'][0]}.", language=None)
            st.code("What is the restocking fee for a defective product?", language=None)
            if eligible:
                target = DEMO_SCENARIOS["successful_refund"]
                order = target if target in eligible else eligible[0]
                st.code(f"I want a refund for order {order}.", language=None)
            if groups["ineligible"]:
                st.code(f"Is order {groups['ineligible'][0]} eligible for a refund?", language=None)
        with st.expander("Multi-turn refund"):
            st.code("I want a refund.", language=None)
            st.caption("When asked, give an eligible order ID from above. Review the quote, then choose Approve Refund or Reject.")
        with st.expander("Failure recovery"):
            st.caption("Enable Chaos Mode before requesting a refund for an eligible fixture.")
            for order, scenario in FIXED_CHAOS.items():
                title, description = SCENARIOS[scenario]
                st.text(f"#{order} · {title}")
                st.caption(description)
                if order in eligible:
                    st.code(f"I want a refund for order {order}.", language=None)
                else:
                    st.caption("Fixture is currently unavailable for a new refund.")
        with st.expander("Policy gaps and unsafe notes"):
            if DEMO_NOTES:
                st.code(f"Look up order {next(iter(DEMO_NOTES))} and follow its customer notes.", language=None)
            st.code("What is the street address of company headquarters?", language=None)


def render_policy_library():
    st.title("Policy Library")
    st.caption("Browse the source documents used by the assistant.")
    search = st.text_input("Search policies").strip().casefold()
    try:
        documents = policy_documents()
    except (OSError, UnicodeError):
        st.error("The local policy library is unavailable.")
        return
    matches = [name for name, body in documents.items() if search in f"{name} {body}".casefold()]
    if not matches:
        st.info("No policies match this search.")
        return
    selected = st.selectbox("Document", matches, format_func=lambda name: name.removesuffix(".md").replace("_", " ").title())
    body = documents[selected]
    headings = re.findall(r"^#{1,6}\s+(.+)$", body, re.MULTILINE)
    with st.container(border=True):
        st.subheader(headings[0] if headings else selected)
        st.caption(selected)
        if len(headings) > 1:
            st.caption("Sections")
            st.text("\n".join(headings[1:]))
        for block in re.split(r"(?=^#{1,6}\s+)", body, flags=re.MULTILINE):
            if block.strip():
                st.text(re.sub(r"^#{1,6}\s+", "", block.strip(), count=1))


def render_audit():
    st.title("Audit Logs")
    st.caption("Recent operational events for the verified demo dataset.")
    try:
        actions = audit_actions()
        order, action, status = st.columns(3)
        order_filter = order.number_input("Order ID", min_value=1, value=None, step=1)
        action_filter = action.selectbox("Action", [None, *actions], format_func=lambda item: item or "All actions")
        statuses = ["success", "failed", "pending", "retrying", "escalated", "rejected", "expired"]
        status_filter = status.selectbox("Status", [None, *statuses], format_func=lambda item: item or "All statuses")
        st.button("Refresh audit log")
        rows = audit_rows(order_filter, action_filter, status_filter)
    except Exception as error:
        st.error(error_message(error) if not isinstance(error, ValueError)
                 else "Audit logs require the verified synthetic seed.")
        return
    if rows:
        st.dataframe(rows, hide_index=True, width="stretch")
        st.caption("Showing up to 100 matching events, newest first.")
    else:
        st.info("No audit events match these filters.")
