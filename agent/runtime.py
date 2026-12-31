"""Programmatic ADK entry point for a future authenticated application."""

import asyncio
import json
import logging
from collections.abc import AsyncIterator, Collection
from contextlib import aclosing

from google.adk.agents.run_config import RunConfig
from google.adk.apps import App
from google.adk.events import Event
from google.adk.events.event_actions import EventActions
from google.adk.runners import Runner
from google.adk.sessions import BaseSessionService, InMemorySessionService, Session
from google.genai import types
from fastapi.encoders import jsonable_encoder
from sqlalchemy import inspect, select

from .agent import root_agent
from .guardrails import MAX_MODELS, MAX_SECONDS, actor_scope, chaos_enabled
from .refund_tool import CONFIRMATION_NAME, current_refund_confirmation
from .tools import filter_order_notes
from .trace_plugin import ExecutionTracePlugin
from backend.chaos import FIXED_CHAOS
from backend.eligibility import check_refund_eligibility
from backend.read_access import authorized_read
from backend.money import configured_money, display_amounts
from database.db import SessionLocal
from database.demo import DEMO_NOTES, DEMO_SCENARIOS, demo_accounts
from database.models import AuditLog, ChaosOperation, DemoReplacementShipment, Refund, RefundOperation
from database.queries import get_order_details, get_order_history, get_refund_details
from execution_trace import TurnTrace, record_trace, trace_scope

logger = logging.getLogger(__name__)


class OpsLedgerRuntime:
    """The caller must authenticate actor_id and authorize its account IDs."""

    def __init__(self, sessions: BaseSessionService | None = None, *, synthetic_demo: bool = False):
        self.sessions = sessions if sessions is not None else InMemorySessionService()
        self.synthetic_accounts: frozenset[int] = frozenset()
        if synthetic_demo:
            with SessionLocal() as db:
                self.synthetic_accounts = demo_accounts(db, local_only=False)
        self.app_name = "opsledger"
        self.runner = Runner(
            app=App(name=self.app_name, root_agent=root_agent, plugins=[ExecutionTracePlugin()]),
            session_service=self.sessions,
        )

    async def session(self, actor_id: str, session_id: str | None = None) -> Session:
        if not actor_id:
            raise ValueError("An authenticated actor is required")
        if session_id is None:
            return await self.sessions.create_session(app_name=self.app_name, user_id=actor_id)
        session = await self.sessions.get_session(
            app_name=self.app_name, user_id=actor_id, session_id=session_id,
        )
        if session is None:
            logger.warning("security_event=session_access_blocked category=out_of_scope")
            raise ValueError("Session unavailable")
        return session

    async def _events(
        self, actor_id: str, accounts: Collection[int], session_id: str, message: types.Content,
        trace: TurnTrace | None = None, *, human_decision: bool | None = None,
    ) -> AsyncIterator[Event]:
        session = await self.session(actor_id, session_id)
        scope = actor_scope.set((actor_id, self._accounts(accounts)))
        selected = session.state.get("opsledger_chaos_scenario")
        chaos = chaos_enabled.set(
            (selected or True) if self.synthetic_accounts and session.state.get("opsledger_chaos") else False
        )
        try:
            with trace.capture(actor_id, session_id) if trace is not None else trace_scope():
                if trace is not None and human_decision is not None:
                    record_trace("human_confirmation", status="approved" if human_decision else "rejected")
                try:
                    async with asyncio.timeout(MAX_SECONDS), aclosing(self.runner.run_async(
                        user_id=actor_id, session_id=session_id, new_message=message,
                        run_config=RunConfig(max_llm_calls=MAX_MODELS),
                    )) as events:
                        async for event in events:
                            if trace is not None:
                                if event.error_code or event.interrupted:
                                    trace.failed = True
                                for response in event.get_function_responses():
                                    trace.observe_error_response(response.id, response.name, response.response)
                                for _ in self.confirmation_requests(event):
                                    record_trace("confirmation_requested", status="pending")
                            with trace_scope():
                                yield event
                except (Exception, asyncio.CancelledError) as error:
                    if trace is not None:
                        trace.failed = True
                    record_trace("turn_interrupted", status="interrupted", error_type=type(error).__name__)
                    raise
        finally:
            chaos_enabled.reset(chaos)
            actor_scope.reset(scope)

    def _accounts(self, accounts: Collection[int]) -> frozenset[int]:
        scope = frozenset(accounts)
        return scope & self.synthetic_accounts if self.synthetic_accounts else scope

    async def set_chaos_mode(
        self, actor_id: str, session_id: str, enabled: bool, *, scenario: str | None = None,
    ) -> bool:
        """Set the demo mode for one authenticated session and future operations."""
        if not self.synthetic_accounts or type(enabled) is not bool:
            raise ValueError("Chaos Mode requires a verified synthetic demo")
        if scenario is not None and scenario not in FIXED_CHAOS.values():
            raise ValueError("Unknown synthetic failure scenario")
        session = await self.session(actor_id, session_id)
        await self.sessions.append_event(session, Event(
            author=root_agent.name, actions=EventActions(state_delta={
                "opsledger_chaos": enabled,
                "opsledger_chaos_scenario": scenario if enabled else None,
            }),
        ))
        return enabled

    async def chaos_mode(self, actor_id: str, session_id: str) -> bool:
        session = await self.session(actor_id, session_id)
        return bool(self.synthetic_accounts and session.state.get("opsledger_chaos"))

    async def list_orders(
        self, actor_id: str, accounts: Collection[int], session_id: str, account_id: int,
    ) -> list[dict]:
        """List an authorized account's orders with current deterministic decisions."""
        await self.session(actor_id, session_id)
        with authorized_read(self._accounts(accounts), account_id=account_id) as (db, _):
            return jsonable_encoder([
                {**order, "money": configured_money(), "display_amount": display_amounts(order, "amount").get("amount"),
                 "eligibility": check_refund_eligibility(order["order_id"], session=db).model_dump(mode="json")}
                for order in get_order_history(account_id, session=db)
            ])

    async def inspect_order(
        self, actor_id: str, accounts: Collection[int], session_id: str, order_id: int,
    ) -> dict:
        """Read an authorized order, refunds and this session's synthetic outcome."""
        await self.session(actor_id, session_id)
        with authorized_read(self._accounts(accounts), order_id=order_id) as (db, _):
            order = get_order_details(order_id, session=db)
            category = filter_order_notes(order)
            if category:
                logger.warning("security_event=order_note_quarantined category=%s session=%s", category, session_id)
            refunds = get_refund_details(order_id, session=db).get("refunds", [])
            for refund in refunds:
                refund.pop("idempotency_key", None)
                refund["display_amount"] = display_amounts(refund, "amount").get("amount")
            decision = check_refund_eligibility(order_id, session=db)
            scenario = next((name for name, value in DEMO_SCENARIOS.items() if value == order_id), None)
            chaos = None
            if self.synthetic_accounts and inspect(db.connection()).has_table(ChaosOperation.__tablename__):
                row = db.execute(select(ChaosOperation, RefundOperation).join(RefundOperation).where(
                    RefundOperation.app_name == self.app_name, RefundOperation.actor_id == actor_id,
                    RefundOperation.session_id == session_id, RefundOperation.order_id == order_id,
                ).order_by(RefundOperation.approval_id.desc()).limit(1)).one_or_none()
                if row is not None:
                    record, operation = row
                    shipment = db.get(DemoReplacementShipment, operation.operation_id) if record.scenario == "chaos_partial" else None
                    committed = db.scalar(select(Refund.refund_id).where(
                        Refund.idempotency_key == operation.operation_id, Refund.status == "success",
                    )) is not None
                    events = self._chaos_events(db, operation)
                    status = record.refund_status
                    if committed:
                        status = "success"
                    elif any(event["action"] == "refund_escalated" for event in events):
                        status = "escalated"
                    chaos = {
                        "scenario": record.scenario,
                        "replacement_shipment_status": shipment.status if shipment else None,
                        "refund_status": status,
                        "failed_attempts": record.failed_attempts,
                        "events": events,
                    }
            return jsonable_encoder({
                "order": order, "refunds": refunds, "eligibility": decision.model_dump(mode="json"),
                "money": configured_money(),
                "display_amount": display_amounts(order, "amount").get("amount"),
                "demo_scenario": (
                    scenario or ("seeded_injection" if order_id in DEMO_NOTES else None)
                ) if self.synthetic_accounts else None,
                "chaos": chaos,
            })

    @staticmethod
    def _chaos_events(db, operation: RefundOperation) -> list[dict]:
        actions = (
            "refund_execution_attempt", "chaos_refund_unavailable",
            "chaos_shipment_cancelled_refund_timed_out", "refund_attempt_interrupted",
            "refund_retry_exhausted", "refund_execution_finished", "refund_escalated",
        )
        rows = db.scalars(select(AuditLog).where(
            AuditLog.order_id == operation.order_id, AuditLog.action.in_(actions),
        ).order_by(AuditLog.log_id))
        events = []
        for row in rows:
            try:
                details = json.loads(row.details or "{}")
            except (ValueError, TypeError):
                continue
            if (not isinstance(details, dict) or details.get("operation_id") != operation.operation_id
                    or details.get("session_id") != operation.session_id):
                continue
            events.append({
                "action": row.action,
                **{key: details[key] for key in ("attempt", "http_status") if type(details.get(key)) is int},
            })
        return events

    @staticmethod
    def confirmation_requests(event: Event) -> list[dict]:
        """Return ADK-issued confirmation IDs and their display data."""
        if event.author != root_agent.name:
            return []
        return [
            {"id": call.id, "confirmation": (call.args or {}).get("toolConfirmation", {})}
            for call in event.get_function_calls()
            if call.name == CONFIRMATION_NAME and call.id in (event.long_running_tool_ids or ())
        ]

    async def message(
        self, actor_id: str, accounts: Collection[int], session_id: str, message: str,
        *, trace: TurnTrace | None = None,
    ) -> AsyncIterator[Event]:
        await self.session(actor_id, session_id)
        if not isinstance(message, str) or not message.strip():
            raise ValueError("A text message is required")
        content = types.Content(role="user", parts=[types.Part(text=message)])
        async with aclosing(self._events(actor_id, accounts, session_id, content, trace)) as events:
            async for event in events:
                yield event

    async def confirm(
        self, actor_id: str, accounts: Collection[int], session_id: str,
        confirmation_id: str, approved: bool, *, trace: TurnTrace | None = None,
    ) -> AsyncIterator[Event]:
        session = await self.session(actor_id, session_id)
        if type(approved) is not bool or not confirmation_id:
            raise ValueError("A valid confirmation ID and decision are required")
        current = current_refund_confirmation(session, root_agent.name)
        if current is None or current[0] != confirmation_id:
            logger.warning("security_event=confirmation_access_blocked category=outside_session")
            raise ValueError("Confirmation is unavailable for this session")
        content = types.Content(role="user", parts=[types.Part(
            function_response=types.FunctionResponse(
                id=confirmation_id, name=CONFIRMATION_NAME, response={"confirmed": approved},
            )
        )])
        async with aclosing(self._events(
            actor_id, accounts, session_id, content, trace, human_decision=approved,
        )) as events:
            async for event in events:
                yield event
