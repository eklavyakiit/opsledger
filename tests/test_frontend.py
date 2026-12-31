"""Offline Streamlit smoke tests with native ADK and temporary SQLite."""

import io
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from google.genai import types
from sqlalchemy import create_engine, select
from streamlit.testing.v1 import AppTest

from agent.agent import root_agent
from database.db import Base, SessionLocal
from database.demo import DEMO_SCENARIOS
from database.models import Approval, ChaosOperation, DemoReplacementShipment, Refund, Shipment
from database.seed import seed_database
from frontend.read_views import reference_orders
from tests.test_security import ScriptedModel, call

APP_PATH = Path(__file__).resolve().parents[1] / "app.py"


class FrontendTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        engine = create_engine("sqlite:///" + (Path(directory) / "demo.db").as_posix())
        self.addCleanup(engine.dispose)
        self.addCleanup(SessionLocal.configure, bind=SessionLocal.kw["bind"])
        SessionLocal.configure(bind=engine)
        Base.metadata.create_all(engine)
        with redirect_stdout(io.StringIO()):
            seed_database()
        self.target = DEMO_SCENARIOS["temporary_503"]
        with SessionLocal.begin() as db:
            shipment = db.scalar(select(Shipment).where(Shipment.order_id == self.target))
            now = datetime.now(timezone.utc).replace(tzinfo=None)
            shipment.shipped_at = now - timedelta(days=2)
            shipment.delivered_at = now - timedelta(days=1)
        self.model = ScriptedModel(model="offline")
        self.enterContext(patch.object(root_agent, "model", self.model))
        self.enterContext(patch.dict("os.environ", {
            "OPSLEDGER_REFUND_CURRENCY": "XXX", "OPSLEDGER_REFUND_SCALE": "0",
        }))
        self.enterContext(patch("backend.refund_workflow.RETRY_DELAY", 0))
        self.app = AppTest.from_file(str(APP_PATH), default_timeout=20).run()
        self.assertFalse(self.app.exception)

    def send(self, text, *calls):
        self.model._replies = [[item] for item in calls]
        self.app.chat_input[0].set_value(text).run()
        self.assertFalse(self.app.exception)

    def button(self, label):
        return next(item for item in self.app.button if item.label == label)

    def navigate(self, page):
        self.app.radio(key="workspace").set_value(page).run()
        self.assertFalse(self.app.exception)

    def arm(self, scenario):
        self.navigate("Chaos Lab")
        self.app.selectbox(key="chaos_scenario").set_value(scenario).run()
        self.app.toggle(key="chaos_toggle").set_value(True).run()
        self.assertFalse(self.app.exception)

    def assert_text(self, fragment):
        values = [element.value for kind in ("text", "caption", "markdown", "subheader")
                  for element in self.app.get(kind)]
        self.assertTrue(any(fragment in value for value in values), values)

    def test_assistant_markdown_and_collapsed_lookup_details(self):
        self.send(
            "**Track order 22**",
            call("lookup_order", order_id=22),
            types.Part(text="Order 22 is **delivered**.\n\n- Shipment complete\n\n![image](https://example.invalid/pixel)"),
        )
        reply = self.app.chat_message[1]
        self.assertIn("**delivered**.\n\n- Shipment complete", reply.markdown[0].value)
        self.assertIn("!&#91;image]", reply.markdown[0].value)
        self.assertEqual(self.app.chat_message[0].text[0].value, "**Track order 22**")
        self.assertEqual(reply.expander[0].label, "Lookup details")
        self.assertIn("**Order details**", [item.value for item in reply.expander[0].markdown])

    def test_read_views_and_configuration_error(self):
        self.assert_text("Start an investigation")
        self.assertEqual(self.app.radio(key="workspace").options, ["Assistant", "Chaos Lab", "Audit Trail"])
        self.assertTrue(any(item.label == "Demo references" for item in self.app.expander))
        self.assert_text("Eligible for refund")
        self.assert_text(f"#{self.target}")
        self.assertEqual(len(self.app.get("dialog")), 0)
        self.button("Policy Library").click().run()
        self.assertFalse(self.app.exception)
        self.assertEqual(len(self.app.get("dialog")), 1)
        self.assertEqual(len(self.model._requests), 0)
        self.app.text_input[0].set_value("restocking").run()
        self.assertFalse(self.app.exception)
        self.assert_text("restocking fee")
        self.navigate("Audit Trail")
        self.assertEqual(len(self.app.get("dialog")), 0)
        self.button("Refresh audit trail").click().run()
        self.assertFalse(self.app.exception)
        self.navigate("Assistant")
        with patch.dict("os.environ", {"GEMINI_MODEL": ""}):
            self.send("Where is my order?")
        self.assertIn("GEMINI_MODEL", self.app.error[0].value)
        self.assertEqual(len(self.model._requests), 0)

    def test_multi_turn_approval_chaos_and_reruns(self):
        self.arm("chaos_503")
        self.assert_text("Expected behavior")
        self.navigate("Assistant")
        self.send("I want a refund.")
        conversation = self.app.session_state.conversation
        session_id = conversation.session_id
        self.send(str(self.target), call("lookup_order", order_id=self.target),
                  call("check_eligibility", order_id=self.target), call("request_refund", order_id=self.target))
        self.assertEqual(session_id, conversation.session_id)
        self.assert_text("Order details")
        self.assert_text("Eligible for refund")
        self.assert_text("Refund approval pending")
        self.assertTrue(any(item.label.startswith("Policy evidence") for item in self.app.expander))
        pending = conversation.pending["id"]
        count = len(self.model._requests)
        self.app.run()
        self.assertEqual(len(self.model._requests), count)
        self.button("Approve Refund").click().run()
        self.assertFalse(self.app.exception)
        self.assert_text("Refund completed")
        self.assertIn(self.target, reference_orders()["refunded"])
        self.assertNotIn(self.target, reference_orders()["eligible"])
        conversation.decide(pending, True)
        self.app.run()
        with SessionLocal() as db:
            self.assertEqual(len(db.scalars(select(Refund).where(Refund.order_id == self.target)).all()), 1)
        self.navigate("Chaos Lab")
        events = conversation.chaos_results[self.target]["events"]
        self.assertEqual([e["attempt"] for e in events if e["action"] == "refund_execution_attempt"], [1, 2])
        self.assertIn(503, [e.get("http_status") for e in events])
        self.assertEqual(self.app.success[0].value, "Refund committed")
        self.button("Reset fault configuration").click().run()
        self.assertFalse(self.app.toggle(key="chaos_toggle").value)
        self.assertIsNone(self.app.selectbox(key="chaos_scenario").value)
        self.assertEqual(self.app.success[0].value, "Refund committed")
        self.navigate("Audit Trail")
        self.assertTrue(self.app.dataframe)
        self.assertIn("Refund committed", set(self.app.dataframe[0].value["Action"]))
        self.button("New Session").click().run()
        self.assertFalse(self.app.exception)
        self.assert_text("Start an investigation")
        self.assertNotEqual(self.app.session_state.conversation.actor, conversation.actor)
        self.navigate("Chaos Lab")
        self.assertFalse(self.app.toggle(key="chaos_toggle").value)
        self.assert_text("No injected failures recorded")

    def test_partial_failure_is_bound_to_quote_and_session(self):
        target = DEMO_SCENARIOS["partial_shipment_refund"]
        self.arm("chaos_partial")
        self.navigate("Assistant")
        self.send(f"Refund order {target}", call("request_refund", order_id=target))
        with SessionLocal() as db:
            self.assertIsNone(db.scalar(select(Refund).where(Refund.order_id == target)))
            self.assertEqual(db.scalar(select(DemoReplacementShipment.status)), "pending")
        self.navigate("Chaos Lab")
        self.button("Reset fault configuration").click().run()
        self.navigate("Assistant")
        self.button("Approve Refund").click().run()
        self.assertFalse(self.app.exception)
        self.navigate("Chaos Lab")
        self.assertEqual(self.app.warning[0].value, "Manual review required")
        observed = self.app.session_state.conversation.chaos_results[target]
        self.assertEqual(observed["replacement_shipment_status"], "cancelled")
        self.assertIn(504, [event.get("http_status") for event in observed["events"]])
        with SessionLocal() as db:
            self.assertIsNone(db.scalar(select(Refund).where(Refund.order_id == target)))
        other = AppTest.from_file(str(APP_PATH), default_timeout=20).run()
        other.radio(key="workspace").set_value("Chaos Lab").run()
        self.assertFalse(other.toggle(key="chaos_toggle").value)
        self.assertFalse(other.session_state.conversation.chaos_results)
        other.radio(key="workspace").set_value("Audit Trail").run()
        self.assertNotIn("Replacement cancelled and refund timed out", set(other.dataframe[0].value["Action"]))

    def test_only_selected_fixture_is_armed(self):
        self.arm("chaos_partial")
        self.navigate("Assistant")
        self.send(f"Refund order {self.target}", call("request_refund", order_id=self.target))
        self.assert_text("Refund approval pending")
        with SessionLocal() as db:
            self.assertIsNone(db.scalar(select(ChaosOperation)))
        self.button("Approve Refund").click().run()
        self.assert_text("Refund completed")
        self.assertFalse(self.app.session_state.conversation.chaos_results)

    def test_rejection_expiry_and_session_isolation(self):
        denied = DEMO_SCENARIOS["denied_refund"]
        self.send(f"Is order {denied} eligible for a refund?", call("check_eligibility", order_id=denied))
        self.assert_text("Ineligible for refund")
        self.send(f"Refund order {self.target}", call("request_refund", order_id=self.target))
        other = AppTest.from_file(str(APP_PATH), default_timeout=20).run()
        self.assertNotEqual(other.session_state.conversation.actor, self.app.session_state.conversation.actor)
        self.assertFalse(other.session_state.conversation.pending)
        self.button("Reject").click().run()
        self.assertFalse(self.app.exception)
        self.assert_text("Refund approval rejected")
        self.button("New Session").click().run()
        self.send(f"Refund order {self.target}", call("request_refund", order_id=self.target))
        with SessionLocal.begin() as db:
            approval = db.scalars(select(Approval).where(Approval.order_id == self.target)
                                  .order_by(Approval.approval_id.desc())).first()
            approval.expires_at = datetime.now(timezone.utc) - timedelta(minutes=1)
        self.button("Approve Refund").click().run()
        self.assertFalse(self.app.exception)
        self.assert_text("Refund approval expired")
        with SessionLocal() as db:
            self.assertIsNone(db.scalar(select(Refund).where(Refund.order_id == self.target)))
