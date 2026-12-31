"""Run with uv run streamlit run app.py."""

from pathlib import Path

import streamlit as st

from frontend.bridge import Conversation
from frontend.components import PAGES, render_audit, render_chaos_lab, render_chat, render_workspace_header, sidebar
from frontend.performance_view import render_performance_metrics

st.set_page_config(page_title="OpsLedger", layout="wide", initial_sidebar_state="auto")
st.html(Path(__file__).parent / "frontend" / "assets" / "styles.css")

if "conversation" not in st.session_state:
    st.session_state.conversation = Conversation()
conversation = st.session_state.conversation
page = sidebar(conversation)

if page == PAGES[1]:
    render_chaos_lab(conversation)
elif page == PAGES[2]:
    render_audit(conversation)
else:
    with st.container(key="assistant_workspace"):
        render_workspace_header()
        render_performance_metrics(conversation.ticket_history, conversation.ticket_id)
        render_chat(conversation)
    prompt = st.chat_input("Ask about an order, policy, or refund")
    if prompt and prompt.strip():
        with st.spinner("Consulting OpsLedger…"):
            conversation.send(prompt.strip())
        st.rerun()
