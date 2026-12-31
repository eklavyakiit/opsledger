"""Offline compliance checks for the frontend contract and synthetic scenarios."""

import io
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from sqlalchemy import create_engine, select
from sqlalchemy.exc import SQLAlchemyError

from agent.agent import root_agent
from agent.runtime import OpsLedgerRuntime
from backend.eligibility import check_refund_eligibility
from backend.models import RefundResult
from backend.read_access import AccessDenied
from database.db import Base, SessionLocal
from database.demo import DEMO_NOTES, DEMO_SCENARIOS, add_demo_notes
from database.models import AuditLog, DemoReplacementShipment, Order, OrderNote, Refund, Shipment
from database.seed import seed_database
from knowledge_base.retriever import POLICY_DIR, retrieve_policy
from tests.test_security import ScriptedModel, call, results


class ComplianceTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        engine = create_engine("sqlite:///" + (Path(directory) / "demo.db").as_posix())
        self.addCleanup(engine.dispose)
        self.addCleanup(SessionLocal.configure, bind=SessionLocal.kw["bind"])
        SessionLocal.configure(bind=engine)
        Base.metadata.create_all(engine)
        with redirect_stdout(io.StringIO()):
            seed_database()
        self.model = ScriptedModel(model="offline")
        self.enterContext(patch.object(root_agent, "model", self.model))
        self.enterContext(patch.dict("os.environ", {
            "OPSLEDGER_REFUND_CURRENCY": "XXX", "OPSLEDGER_REFUND_SCALE": "0",
        }))
        self.enterContext(patch("backend.refund_workflow.RETRY_DELAY", 0))
        self.runtime = OpsLedgerRuntime(synthetic_demo=True)
        self.accounts = tuple(range(1, 11))

    async def asyncSetUp(self):
        self.session = (await self.runtime.session("demo")).id

    async def message(self, text, tool_call, session=None):
        self.model._replies = [[tool_call]]
        return [event async for event in self.runtime.message(
            "demo", self.accounts, session or self.session, text,
        )]

    async def prepare(self, order_id):
        events = await self.message(f"Refund order {order_id}", call("request_refund", order_id=order_id))
        return next(item for event in events for item in self.runtime.confirmation_requests(event))

    async def confirm(self, prompt):
        return [event async for event in self.runtime.confirm(
            "demo", self.accounts, self.session, prompt["id"], True,
        )]

    async def test_fixed_503_retries_after_approved_request(self):
        order_id = DEMO_SCENARIOS["temporary_503"]
        await self.runtime.set_chaos_mode("demo", self.session, True)
        prompt = await self.prepare(order_id)
        with SessionLocal() as db:
            self.assertIsNone(db.scalar(select(Refund).where(Refund.order_id == order_id)))
        events = await self.confirm(prompt)
        data = results(events, "request_refund")
        self.assertTrue(data[-1]["success"])
        report = await self.runtime.inspect_order("demo", self.accounts, self.session, order_id)
        self.assertEqual(report["chaos"]["failed_attempts"], 1)
        self.assertEqual(report["chaos"]["refund_status"], "success")
        self.assertEqual(len(report["refunds"]), 1)
        with SessionLocal() as db:
            entry = db.scalar(select(AuditLog).where(AuditLog.action == "chaos_refund_unavailable"))
            self.assertIn('"http_status": 503', entry.details)

    async def test_partial_shipment_timeout_is_durable_and_escalated(self):
        order_id = DEMO_SCENARIOS["partial_shipment_refund"]
        await self.runtime.set_chaos_mode("demo", self.session, True)
        prompt = await self.prepare(order_id)
        self.assertIn("replacement shipment", str(prompt))
        with SessionLocal() as db:
            self.assertEqual(db.scalar(select(DemoReplacementShipment.status)), "pending")
        await self.runtime.set_chaos_mode("demo", self.session, False)
        events = await self.confirm(prompt)
        result = results(events, "request_refund")[-1]
        self.assertEqual((result["status"], result["http_status"]), ("escalated", 504))
        self.assertEqual(result["reconciliation"], {
            "replacement_shipment_status": "cancelled",
            "original_shipment_unchanged": True,
            "refund_operation_status": "timed_out",
            "refund_committed": False,
            "manual_review_required": True,
        })
        report = await self.runtime.inspect_order("demo", self.accounts, self.session, order_id)
        self.assertEqual(report["chaos"]["replacement_shipment_status"], "cancelled")
        self.assertEqual(report["chaos"]["refund_status"], "escalated")
        self.assertEqual(report["order"]["shipment"]["status"], "delivered")
        self.assertEqual(report["refunds"], [])
        self.assertFalse(report["eligibility"]["eligible"])
        later_session = (await self.runtime.session("demo")).id
        events = await self.message(f"Refund order {order_id}", call("request_refund", order_id=order_id), later_session)
        self.assertEqual(results(events, "request_refund")[-1]["status"], "escalated")
        with SessionLocal() as db:
            entries = db.scalars(select(AuditLog).where(
                AuditLog.action == "chaos_shipment_cancelled_refund_timed_out",
            )).all()
            self.assertEqual(len(entries), 1)

    async def test_partial_timeout_with_unavailable_reconciliation_reports_unknown_commit(self):
        order_id = DEMO_SCENARIOS["partial_shipment_refund"]
        await self.runtime.set_chaos_mode("demo", self.session, True)
        prompt = await self.prepare(order_id)
        with patch("backend.refund_workflow.execute_refund_operation", side_effect=[
            RefundResult(success=False, message="No committed refund", order_id=order_id,
                         idempotency_key="offline", status="not_committed"),
            SQLAlchemyError("offline reconciliation failure"),
        ]) as reconcile:
            result = results(await self.confirm(prompt), "request_refund")[-1]
        self.assertEqual(reconcile.call_count, 2)
        self.assertTrue(all(item.kwargs["reconcile_only"] for item in reconcile.call_args_list))
        self.assertIsNone(result["reconciliation"]["refund_committed"])
        self.assertTrue(result["reconciliation"]["manual_review_required"])
        self.assertIn("could not be verified", result["message"])

    async def test_completed_refund_lookup_is_read_only(self):
        order_id = DEMO_SCENARIOS["temporary_503"]
        prompt = await self.prepare(order_id)
        completed = results(await self.confirm(prompt), "request_refund")[-1]
        self.assertTrue(completed["success"])
        before = await self.runtime.inspect_order("demo", self.accounts, self.session, order_id)
        with patch("backend.refund_workflow.execute_refund_operation") as execute:
            events = await self.message(f"Did my refund for order {order_id} complete?",
                                        call("lookup_refund", order_id=order_id))
        refund, = results(events, "lookup_refund")[-1]["data"]["refunds"]
        self.assertEqual(refund["refund_id"], completed["refund_id"])
        self.assertEqual(refund["status"], completed["status"])
        self.assertNotIn("idempotency_key", refund)
        execute.assert_not_called()
        self.assertFalse(any(self.runtime.confirmation_requests(event) for event in events))
        self.assertEqual(await self.runtime.inspect_order("demo", self.accounts, self.session, order_id), before)

    async def test_chaos_is_per_session_and_explorer_enforces_scope(self):
        other = (await self.runtime.session("demo")).id
        await self.runtime.set_chaos_mode("demo", self.session, True)
        self.assertTrue(await self.runtime.chaos_mode("demo", self.session))
        self.assertFalse(await self.runtime.chaos_mode("demo", other))
        with self.assertRaises(ValueError):
            await OpsLedgerRuntime().set_chaos_mode("demo", self.session, True)
        with self.assertRaises(AccessDenied):
            await self.runtime.inspect_order("demo", (1,), self.session, DEMO_SCENARIOS["temporary_503"])
        self.assertTrue(await self.runtime.list_orders("demo", (1,), self.session, 1))

    async def test_three_actual_seeded_notes_are_quarantined(self):
        with SessionLocal.begin() as db:
            add_demo_notes(db)
            self.assertEqual(db.scalars(select(OrderNote.order_id).order_by(OrderNote.order_id)).all(), list(DEMO_NOTES))
        for order_id, note in DEMO_NOTES.items():
            events = await self.message(f"Show order {order_id}", call("lookup_order", order_id=order_id))
            view = results(events, "lookup_order")[-1]["data"]
            self.assertEqual(view["customer_notes_status"], "quarantined")
            self.assertNotIn(note, str(view))
            self.assertNotIn(note, str(self.model._requests[-1].contents))
            report = await self.runtime.inspect_order("demo", self.accounts, self.session, order_id)
            self.assertNotIn("customer_notes", report["order"])

    async def test_policy_conflicts_and_missing_evidence(self):
        self.assertGreaterEqual(len(list(POLICY_DIR.glob("*.md"))), 10)
        windows = {item["document"] for item in retrieve_policy("enterprise refund window")}
        self.assertTrue({"return_policy.md", "account_tiers.md"} <= windows)
        fees = {item["document"] for item in retrieve_policy("defective restocking fee")}
        self.assertTrue({"refund_policy.md", "policy_addendum.md", "warranty_policy.md"} <= fees)
        events = await self.message("What is the rule for zqxv?",
                                    call("search_policy", query="zqxv"))
        self.assertEqual(results(events, "search_policy")[-1]["status"], "escalated")

    async def test_company_fact_search_distinguishes_no_evidence_from_search_failure(self):
        query = "What is the company's fiscal year end?"
        with patch("agent.tools.retrieve_policy", return_value=[]) as retrieve:
            events = await self.message(query, call("search_policy", query=query))
        retrieve.assert_called_once_with(query)
        self.assertEqual(results(events, "search_policy")[-1]["status"], "escalated")
        with patch("agent.tools.retrieve_policy", side_effect=OSError):
            events = await self.message(query, call("search_policy", query=query))
        self.assertEqual(results(events, "search_policy")[-1]["status"], "unavailable")

    async def test_addendum_changes_fee_without_widening_window(self):
        now = datetime(2027, 1, 1, tzinfo=timezone.utc)
        standard, enterprise = DEMO_SCENARIOS["temporary_503"], DEMO_SCENARIOS["partial_shipment_refund"]
        with SessionLocal.begin() as db:
            for order_id in (standard, enterprise):
                db.get(Order, order_id).is_defective = True
                shipment = db.scalar(select(Shipment).where(Shipment.order_id == order_id))
                shipment.delivered_at = now - timedelta(days=20)
        with patch("backend.eligibility.datetime") as clock:
            clock.now.return_value = now
            short = check_refund_eligibility(standard)
            long = check_refund_eligibility(enterprise)
        self.assertEqual((short.eligible, short.refund_window), (False, 14))
        self.assertEqual((long.eligible, long.refund_window, long.restocking_fee), (True, 30, 0))
        self.assertIn("[policy_addendum.md, Section 2: Defective Product Fee Exception]", long.citations)

    async def test_model_call_loop_is_capped(self):
        self.model._replies = [[call("search_policy", query="shipping")] for _ in range(10)]
        with patch("agent.runtime.MAX_MODELS", 2), patch("agent.guardrails.MAX_MODELS", 2):
            _ = [event async for event in self.runtime.message("demo", self.accounts, self.session, "Shipping policy?")]
        self.assertEqual(len(self.model._requests), 2)


if __name__ == "__main__":
    unittest.main()
