"""Compact browser-session and ticket metrics for the Streamlit dashboard."""

import streamlit as st

from ticket_metrics import percentile

TOKEN_LABELS = {
    "prompt_token_count": "Input",
    "candidates_token_count": "Output",
    "total_token_count": "Total",
    "cached_content_token_count": "Cached",
    "thoughts_token_count": "Thinking",
}


def _duration(value):
    if value is None:
        return "Unavailable"
    return f"{value / 1000:,.2f} s" if value >= 1000 else f"{value:,.1f} ms"


def _token(ticket, field):
    count = ticket.tokens.get(field)
    if count is None:
        return "Unavailable"
    observed = ticket.coverage[field]
    return f"{count:,}" + (f" ({observed}/{ticket.calls} calls)" if observed < ticket.calls else "")


def render_ticket_metrics(ticket):
    if ticket is None or not ticket.turn_count:
        st.caption("Ticket metrics unavailable.")
        return
    st.caption(f"{ticket.turn_count} processed turns · {ticket.failed_turns} failed · {ticket.calls} model calls")
    st.text(f"Active processing {_duration(ticket.active_ms)} · Approval wait {_duration(ticket.approval_wait_ms)}")
    values = [f"{label} {_token(ticket, field)}" for field, label in TOKEN_LABELS.items()]
    st.text(" · ".join(values[:3]))
    st.caption(" · ".join(values[3:]))
    if ticket.incomplete_calls:
        st.caption(f"{ticket.incomplete_calls} model calls had no completed response. Observed token counts can be partial.")
    estimate = ticket.estimated_usd
    price = f"${estimate:,.8f}" if estimate is not None else "Unavailable"
    st.text(f"Estimated API cost {price} USD")
    st.caption(f"{ticket.priced_calls}/{ticket.calls} model calls priced · Paid-rate estimate; actual billing can differ.")


def render_performance_metrics(history, active_ticket_id):
    panel = st.expander("Performance Metrics", key="performance_metrics", on_change="rerun")
    if not panel.open:
        return
    with panel:
        samples = [ticket.active_ms for ticket in history.values() if ticket.active_ms is not None]
        p50, p95, count = st.columns(3)
        p50.metric("p50 active", _duration(percentile(samples, 0.50)))
        p95.metric("p95 active", _duration(percentile(samples, 0.95)))
        count.metric("Tickets processed", len(history))
        st.caption(f"Latency sample size {len(samples)} · This browser session · Approval wait excluded")
        if not history:
            st.caption("Send a message to collect ticket metrics.")
            return
        tickets = list(reversed(history))
        if active_ticket_id in history:
            tickets.remove(active_ticket_id)
            tickets.insert(0, active_ticket_id)
        selected = st.selectbox("Ticket", tickets, format_func=lambda item: item[:12],
                                key=f"performance_ticket_{active_ticket_id}")
        render_ticket_metrics(history[selected])
