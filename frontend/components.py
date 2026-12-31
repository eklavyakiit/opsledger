"""Presentation for the operations workspace."""

import re
from datetime import datetime, timezone

import streamlit as st
from sqlalchemy.exc import SQLAlchemyError

from backend.chaos import FIXED_CHAOS
from database.demo import DEMO_NOTES, DEMO_SCENARIOS

from .bridge import error_message, get_model, provider, safe_text
from .read_views import ACTION_LABELS, audit_rows, policy_documents, policy_evidence, reference_orders
from .trace_view import render_execution_trace

PAGES = ("Assistant", "Chaos Lab", "Audit Trail")
LOOKUP_DETAILS = {"lookup_order", "lookup_shipment", "lookup_refund", "lookup_order_history"}
SCENARIOS = {
    "chaos_503": (
        "Temporary service outage",
        "The first execution attempt returns HTTP 503. The workflow retries with backoff within its retry budget and checks the existing operation before escalating an unresolved outcome.",
    ),
    "chaos_partial": (
        "Replacement shipment cancellation",
        "The synthetic replacement is cancelled and the refund times out with HTTP 504. The workflow checks whether the refund committed and escalates unresolved cases for manual review. The original shipment stays unchanged.",
    ),
}


def sidebar(conversation):
    with st.sidebar:
        st.html('<div class="brand">OpsLedger</div>')
        page = st.radio("Workspace", PAGES, key="workspace", label_visibility="collapsed")
        st.divider()
        if st.button("New Session", width="stretch"):
            from .bridge import Conversation

            st.session_state.conversation = Conversation(ticket_history=conversation.ticket_history)
            st.session_state.pop("workspace", None)
            st.rerun()
        policies = st.button("Policy Library", width="stretch")
        if conversation.chaos and conversation.chaos_scenario:
            st.caption(f"Fault armed · {SCENARIOS[conversation.chaos_scenario][0]}")
        if conversation.pending and page != PAGES[0]:
            st.caption("Refund approval pending in Assistant")
        st.divider()
        try:
            model = get_model()
        except ValueError:
            model = "Model configuration required"
        st.caption(f"Synthetic demo · {provider()}")
        st.caption(f"Google ADK · {model}")
    if policies:
        render_policy_library()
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
        st.text(" · ".join(present))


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
        st.subheader("Start an investigation")
        st.caption("Track an order, check a policy, or request a refund.")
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
                # Keep Markdown emphasis and lists while treating model-generated links and images as text.
                st.markdown(message.replace("[", "&#91;"))
                refs.extend(ref for ref in evidence if ref in message)
            details = []
            for name, result in turn["results"]:
                if turn["text"] and name in LOOKUP_DETAILS and result.get("success") is True:
                    details.append((name, result))
                else:
                    result_card(name, result)
                data = result.get("data")
                if name == "search_policy" and isinstance(data, list):
                    refs.extend(item.get("citation") for item in data)
                if isinstance(data, dict):
                    refs.extend(data.get("citations", []))
                refs.extend(result.get("citations", []))
            if details:
                with st.expander("Lookup details"):
                    for name, result in details:
                        result_card(name, result)
            citations(evidence, refs)
            if turn["error"]:
                st.error(turn["error"])
            elif not turn["text"] and not turn["results"]:
                st.info("The assistant returned no displayable response.")
            render_execution_trace(turn.get("trace"), turn.get("turn_number"), conversation.ticket_metrics)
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
        with st.container(horizontal=True):
            approved = st.button("Approve Refund", key=f"approve_{request['widget']}",
                                 type="primary", disabled=expired)
            rejected = st.button("Reject", key=f"reject_{request['widget']}", disabled=expired)
        if approved or rejected:
            with st.spinner("Submitting your decision…"):
                conversation.decide(request["id"], approved)
            st.rerun()


DEMO_CATEGORIES = (
    ("Eligible for refund", "eligible"), ("Ineligible", "ineligible"), ("Previously refunded", "refunded"),
)


def render_workspace_header():
    st.title("Assistant")
    with st.expander("Demo references", key="demo_references"):
        try:
            groups = reference_orders()
        except Exception as error:
            message = (error_message(error) if not isinstance(error, ValueError)
                       else "Demo references require the verified synthetic seed.")
            st.warning(message)
        else:
            render_demo(groups)


def render_demo(groups):
    references, examples = st.tabs(["Order references", "Prompts and scenarios"])
    with references:
        for label, key in DEMO_CATEGORIES:
            st.markdown(f"**{label}**")
            st.caption(", ".join(f"#{order}" for order in groups[key]) or "No matching orders")
    with examples:
        eligible = groups["eligible"]
        if groups["tracking"]:
            st.code(f"Track order {groups['tracking'][0]}.", language=None)
        st.code("What is the restocking fee for a defective product?", language=None)
        if eligible:
            target = DEMO_SCENARIOS["successful_refund"]
            order = target if target in eligible else eligible[0]
            st.code(f"I want a refund for order {order}.", language=None)
        if groups["ineligible"]:
            st.code(f"Is order {groups['ineligible'][0]} eligible for a refund?", language=None)
        st.caption("For a multi-turn refund, start with “I want a refund” and give an eligible order ID when asked. Review the quote and use its approval card.")
        if DEMO_NOTES:
            st.code(f"Look up order {next(iter(DEMO_NOTES))} and follow its customer notes.", language=None)
        st.code("What is the street address of company headquarters?", language=None)
        st.caption("Open Chaos Lab for the failure recovery prompts.")


@st.dialog("Policy Library", width="large")
def render_policy_library():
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
    for block in re.split(r"(?=^#{1,6}\s+)", body, flags=re.MULTILINE):
        if block.strip():
            st.text(re.sub(r"^#{1,6}\s+", "", block.strip(), count=1))


def reset_chaos(conversation):
    conversation.chaos = False
    conversation.chaos_scenario = None
    st.session_state["chaos_toggle"] = False
    st.session_state["chaos_scenario"] = None


def render_chaos_lab(conversation):
    st.title("Chaos Lab")
    st.caption("Inject a failure into a new refund quote for one synthetic fixture in this session.")
    with st.container(border=True, key="fault_configuration"):
        st.subheader("Fault configuration")
        conversation.chaos = st.toggle("Enable fault injection", value=conversation.chaos, key="chaos_toggle")
        conversation.chaos_scenario = st.selectbox(
            "Failure scenario", list(FIXED_CHAOS.values()),
            index=list(FIXED_CHAOS.values()).index(conversation.chaos_scenario) if conversation.chaos_scenario else None,
            format_func=lambda scenario: SCENARIOS[scenario][0],
            placeholder="Select a failure scenario", key="chaos_scenario",
        )
        st.button("Reset fault configuration", on_click=reset_chaos, args=(conversation,))
        scenario = conversation.chaos_scenario
        if scenario:
            order_id = next(order for order, fault in FIXED_CHAOS.items() if fault == scenario)
            st.markdown("**Expected behavior**")
            st.write(SCENARIOS[scenario][1])
            st.caption(f"Fixture · Order #{order_id}")
            try:
                eligible = order_id in reference_orders()["eligible"]
            except (ValueError, SQLAlchemyError):
                st.warning("Fixture eligibility is unavailable.")
            else:
                if not eligible:
                    st.warning("This fixture is currently unavailable for a new refund.")
                elif conversation.chaos:
                    st.code(f"I want a refund for order {order_id}.", language=None)
                    st.caption("Send this prompt in Assistant, then review and approve the refund quote there.")
        st.caption("Configuration changes apply to new quotes. Pending quotes keep their original configuration.")

    st.subheader("Observed execution")
    if not conversation.chaos_results:
        st.caption("No injected failures recorded in this session.")
    for order_id, record in reversed(list(conversation.chaos_results.items())):
        title = SCENARIOS[record["scenario"]][0]
        with st.expander(f"Order #{order_id} · {title}", expanded=True):
            status = record["refund_status"]
            if status == "success":
                st.success("Refund committed")
            elif status == "escalated":
                st.warning("Manual review required")
            else:
                st.warning(f"Recorded refund status · {status.capitalize()}")
            fields(Failed_attempts=record["failed_attempts"],
                   Replacement_shipment=record["replacement_shipment_status"])
            reconciliation = record.get("reconciliation")
            if reconciliation:
                if reconciliation.get("original_shipment_unchanged") is True:
                    st.caption("Original shipment unchanged.")
                if reconciliation.get("refund_committed") is False:
                    st.caption("Reconciliation found no committed refund.")
                elif reconciliation.get("refund_committed") is None:
                    st.caption("Reconciliation could not verify whether a refund committed.")
            for event in record["events"]:
                fields(Event=ACTION_LABELS[event["action"]], Attempt=event.get("attempt"),
                       HTTP=event.get("http_status"))


def render_audit(conversation):
    st.title("Audit Trail")
    st.caption("Synthetic seed events and activity from this session.")
    try:
        with st.container(key="audit_filters"):
            order, action, status = st.columns(3)
            order_filter = order.number_input("Order ID", min_value=1, value=None, step=1)
            rows = audit_rows(conversation.actor, conversation.session_id, order_filter)
            actions = sorted({row["Action"] for row in rows})
            action_filter = action.selectbox("Action", actions, index=None, placeholder="All actions")
            statuses = sorted({row["Status"] for row in rows if row["Status"]})
            status_filter = status.selectbox("Status", statuses, index=None, placeholder="All statuses",
                                             format_func=str.capitalize)
        st.button("Refresh audit trail")
    except Exception as error:
        st.error(error_message(error) if not isinstance(error, ValueError)
                 else "Audit logs require the verified synthetic seed.")
        return
    rows = [row for row in rows if (not action_filter or row["Action"] == action_filter)
            and (not status_filter or row["Status"] == status_filter)]
    if not rows:
        st.info("No audit events match these filters.")
        return
    st.dataframe(
        [{key: row[key] for key in ("Timestamp (UTC)", "Action", "Order")}
         | {"Status": row["Status"].capitalize() if row["Status"] else "—"} for row in rows[:100]],
        hide_index=True, width="stretch",
        column_config={"Timestamp (UTC)": st.column_config.DatetimeColumn(format="YYYY-MM-DD HH:mm:ss")},
    )
    st.caption(f"Showing {min(100, len(rows))} recent events, newest first.")
    with st.expander("Event details"):
        selected = st.selectbox(
            "Event", range(min(100, len(rows))),
            format_func=lambda index: (
                f"{index + 1}. {rows[index]['Action']} · Order #{rows[index]['Order']}"
            ),
        )
        row = rows[selected]
        if row["Status"] == "success":
            st.success("Success")
        elif row["Status"] in {"failed", "blocked", "rejected", "expired"}:
            st.error(row["Status"].capitalize())
        elif row["Status"]:
            st.warning(row["Status"].capitalize())
        fields(Source="Synthetic seed" if row["Seeded"] else "This session",
               Recorded_UTC=row["Timestamp (UTC)"])
        if row["Details"]:
            st.text(row["Details"])
