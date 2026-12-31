"""Run the existing ADK interface and retain only displayable events."""

import asyncio
import logging
import os
from contextlib import aclosing
from uuid import uuid4

from google.genai.errors import APIError
from sqlalchemy.exc import SQLAlchemyError

from agent.config import get_model, validate_credentials

logger = logging.getLogger(__name__)

RESULT_TOOLS = {
    "lookup_order", "lookup_shipment", "lookup_refund", "lookup_order_history",
    "check_eligibility", "request_refund", "search_policy", "get_active_order",
}


def provider():
    enterprise = os.getenv("GOOGLE_GENAI_USE_ENTERPRISE", os.getenv("GOOGLE_GENAI_USE_VERTEXAI", ""))
    return "Vertex AI" if enterprise.lower() in {"true", "1"} else "Gemini Developer API"


def safe_text(text):
    for name in ("GOOGLE_API_KEY", "GEMINI_API_KEY"):
        secret = os.getenv(name, "").strip()
        if secret:
            text = text.replace(secret, "[redacted]")
    return text


def error_message(error):
    status = getattr(error, "code", None) if isinstance(error, APIError) else None
    logger.warning("Frontend operation interrupted type=%s status=%s", type(error).__name__, status)
    if isinstance(error, SQLAlchemyError):
        return "The demo database is unavailable. Check the local SQLite setup."
    if status == 429:
        return "Gemini rate limit or quota reached. Check the provider quota or try again later."
    if status in (400, 401, 403, 404):
        return "Gemini rejected the request. Check credentials, model access, and configuration."
    if isinstance(error, TimeoutError) or (status is not None and status >= 500):
        return "The request timed out or Gemini is temporarily unavailable. Check the order before retrying a refund."
    return "The request was interrupted. Check the order or audit log before retrying a refund."


class Conversation:
    def __init__(self):
        self.actor = uuid4().hex
        self.session_id = None
        self.runtime = None
        self.turns = []
        self.pending = None
        self.chaos = False
        self.chaos_scenario = None
        self.chaos_results = {}
        self._applied_chaos = (False, None)

    async def _connect(self):
        if self.runtime is None:
            from agent.runtime import OpsLedgerRuntime

            self.runtime = OpsLedgerRuntime(synthetic_demo=True)
        if self.session_id is None:
            self.session_id = (await self.runtime.session(self.actor)).id
        return self.actor, self.runtime.synthetic_accounts, self.session_id

    def send(self, message):
        self._run(message=message)

    def decide(self, reference, approved):
        if self.pending is None or self.pending["id"] != reference:
            return
        order_id = self.pending["confirmation"]["payload"]["order_id"]
        self.pending = None
        self._run(decision=(reference, approved, order_id))

    def _run(self, *, message=None, decision=None):
        turn = {"user": message, "text": [], "results": [], "error": None}
        self.turns.append(turn)
        try:
            get_model()
        except ValueError:
            turn["error"] = "Set a supported GEMINI_MODEL and restart the app."
            return
        try:
            asyncio.run(self._collect(turn, decision))
        except Exception as error:
            turn["error"] = error_message(error)

    async def _collect(self, turn, decision):
        from agent.agent import root_agent
        from agent.refund_tool import current_refund_confirmation

        scope = await self._connect()
        configuration = (bool(self.chaos and self.chaos_scenario), self.chaos_scenario if self.chaos else None)
        if configuration != self._applied_chaos:
            await self.runtime.set_chaos_mode(self.actor, self.session_id, configuration[0],
                                              scenario=configuration[1])
            self._applied_chaos = configuration
        stream = (
            self.runtime.confirm(*scope, *decision[:2]) if decision is not None
            else self.runtime.message(*scope, turn["user"])
        )
        candidates = {}
        if self.pending:
            candidates[self.pending["id"]] = self.pending
        try:
            async with aclosing(stream):
                async for event in stream:
                    if event.author != root_agent.name or event.partial:
                        continue
                    parts = (event.content.parts or []) if event.content else []
                    for part in parts:
                        if part.text and not part.thought:
                            turn["text"].append(safe_text(part.text))
                    for response in event.get_function_responses():
                        if response.name in RESULT_TOOLS and isinstance(response.response, dict):
                            turn["results"].append((response.name, response.response))
                    for request in self.runtime.confirmation_requests(event):
                        candidates.setdefault(request["id"], {**request, "widget": uuid4().hex})
        except ValueError:
            try:
                validate_credentials()
            except ValueError:
                turn["error"] = "Set Gemini credentials and restart the app."
            else:
                raise
        finally:
            session = await self.runtime.session(self.actor, self.session_id)
            current = current_refund_confirmation(session, root_agent.name)
            pending = candidates.get(current[0]) if current else None
            if pending and decision is not None and pending["id"] == decision[0]:
                pending = None
            self.pending = pending
            if decision and decision[1]:
                try:
                    order = await self.runtime.inspect_order(*scope, decision[2])
                    recorded = order["chaos"]
                    if recorded and recorded["failed_attempts"]:
                        for name, result in turn["results"]:
                            reconciliation = result.get("reconciliation")
                            if name == "request_refund" and result.get("order_id") == decision[2] and reconciliation:
                                recorded["reconciliation"] = reconciliation
                        self.chaos_results[decision[2]] = recorded
                except SQLAlchemyError:
                    logger.warning("Frontend could not load the recorded Chaos Mode outcome")
