"""Offline coverage for trace scope, limits and pre-storage redaction."""

import asyncio
import json
import unittest
from unittest.mock import patch

from execution_trace import REDACTED, TurnTrace, record_trace


class ExecutionTraceTests(unittest.IsolatedAsyncioTestCase):
    async def test_concurrent_session_scopes_and_threaded_events(self):
        entered = asyncio.Event()
        finished = asyncio.Event()

        async def collect(session_id):
            trace = TurnTrace(actor_id="operator", session_id=session_id, ticket_id=session_id, turn_number=1)
            with trace.capture("operator", session_id):
                record_trace("begin", marker=session_id)
                if session_id == "one":
                    entered.set()
                    await finished.wait()
                else:
                    await entered.wait()
                await asyncio.to_thread(record_trace, "worker", marker=session_id)
                if session_id == "two":
                    finished.set()
                record_trace("end", marker=session_id)
            record_trace("outside", marker=session_id)
            return trace

        one, two = await asyncio.gather(collect("one"), collect("two"))
        for trace in (one, two):
            self.assertEqual([event["kind"] for event in trace.events], ["begin", "worker", "end"])
            self.assertEqual([event["sequence"] for event in trace.events], [1, 2, 3])
            self.assertEqual({event["details"]["marker"] for event in trace.events}, {trace.session_id})
            offsets = [event["elapsed_ms"] for event in trace.events]
            self.assertEqual(offsets, sorted(offsets))
            self.assertGreaterEqual(trace.duration_ms, offsets[-1])
            with self.assertRaises(ValueError):
                with trace.capture("operator", trace.session_id):
                    self.fail("An ended trace must not accept another turn")

    async def test_trace_rejects_wrong_actor_or_session(self):
        trace = TurnTrace(actor_id="operator", session_id="first", ticket_id="ticket", turn_number=1)
        for actor, session in (("other", "first"), ("operator", "second")):
            with self.assertRaises(ValueError):
                with trace.capture(actor, session):
                    self.fail("The trace must reject a foreign scope")
        self.assertFalse(trace.events)

    async def test_nested_redaction_and_limits(self):
        with patch.dict("os.environ", {"GEMINI_API_KEY": "offline-secret-sentinel"}):
            trace = TurnTrace(actor_id="operator", session_id="session", ticket_id="ticket", turn_number=1)
        with patch("execution_trace.MAX_EVENTS", 1), trace.capture("operator", "session"):
            record_trace("test", payload={
                "query": "return fees offline-secret-sentinel Bearer pretend.token person@example.invalid",
                "customer_notes": "private notes",
                "systemInstruction": "private instructions",
                "operation_id": "private operation",
                "nested": [{"password": "private password", "order_id": 17, "score": 0}],
            })
            record_trace("extra")
        self.assertEqual(trace.omitted, 1)
        payload = trace.events[0]["details"]["payload"]
        self.assertEqual(payload["nested"], [{"password": REDACTED, "order_id": 17, "score": 0}])
        self.assertNotIn("private", json.dumps(payload))
        self.assertNotIn("offline-secret-sentinel", json.dumps(payload))
        self.assertNotIn("pretend.token", json.dumps(payload))
        self.assertNotIn("person@example.invalid", json.dumps(payload))
