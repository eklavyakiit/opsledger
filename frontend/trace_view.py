"""Display the sanitized trace attached to a single assistant turn."""

import streamlit as st
from .performance_view import render_ticket_metrics


def _time(value):
    return f"{value:,.2f} ms" if value is not None else "Unavailable"


def _event_label(event):
    kind = event["kind"].replace("_", " ").capitalize()
    tool = event["details"].get("tool")
    return f"{kind} · {tool}" if tool else kind


def render_execution_trace(trace, turn_number, ticket):
    if trace is None or trace.duration_ms is None:
        with st.expander("Execution Trace"):
            st.caption("Trace unavailable for this turn.")
        return
    panel = st.expander("Execution Trace", key=f"trace_panel_{trace.ticket_id}_{turn_number}",
                        on_change="rerun")
    if not panel.open:
        return
    with panel:
        st.caption(f"Ticket {trace.ticket_id[:12]} · Turn {turn_number} · Runtime {_time(trace.duration_ms)}")
        with st.expander("Ticket metrics"):
            render_ticket_metrics(ticket)
        if trace.omitted:
            st.caption(f"{trace.omitted} additional events omitted by the trace limit.")
        if not trace.events:
            st.caption("No tool, retrieval, or recovery events recorded.")
            return

        st.dataframe([
            {
                "#": event["sequence"],
                "Event": _event_label(event),
                "Status": event["status"] or "—",
                "Offset": _time(event["elapsed_ms"]),
                "Duration": _time(event["duration_ms"]) if event["duration_ms"] is not None else "—",
            }
            for event in trace.events
        ], hide_index=True, width="stretch")

        event = st.selectbox(
            "Trace event", trace.events,
            format_func=lambda item: f"{item['sequence']}. {_event_label(item)}",
            key=f"trace_{trace.ticket_id}_{turn_number}",
        )
        status = event["status"]
        if status in {"error", "failed", "blocked", "invalid", "interrupted"}:
            st.error(status.capitalize())
        elif status in {"pending", "escalated", "limited", "unavailable", "no_evidence", "rejected"}:
            st.warning(status.replace("_", " ").capitalize())
        elif status in {"success", "retrieved", "completed", "approved"}:
            st.success(status.capitalize())
        if event["tool_step"] is not None:
            st.caption(f"Tool started at event {event['tool_step']}.")
        if event["kind"] == "tool_finished" and event["details"].get("result") is None:
            st.caption("Tool result unavailable.")
        if event["kind"] == "policy_retrieval" and event["details"]["chunks"]:
            chunk = st.selectbox(
                "Retrieved chunk", event["details"]["chunks"],
                format_func=lambda item: f"{item.get('document', 'Unavailable')} · {item.get('section', 'Unavailable')}",
                key=f"trace_chunk_{trace.ticket_id}_{turn_number}_{event['sequence']}",
            )
            score = chunk.get("score")
            st.caption(f"Retrieval score {score if score is not None else 'unavailable'}")
            st.text(chunk.get("content") or "Chunk unavailable")
            st.text(chunk.get("citation") or "Citation unavailable")
        with st.expander("Event JSON"):
            st.json(event, expanded=1)
