"""Offline ticket latency, provider usage and pricing regressions."""

import unittest
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

from execution_trace import TurnTrace
from ticket_metrics import ModelPrice, ModelUsage, TicketMetrics, model_prices, percentile


class TicketMetricsTests(unittest.TestCase):
    def test_percentiles(self):
        self.assertIsNone(percentile([], 0.95))
        self.assertEqual(percentile([12], 0.50), 12)
        self.assertEqual(percentile([50, 10, 30, 20, 40], 0.50), 30)
        self.assertAlmostEqual(percentile([50, 10, 30, 20, 40], 0.95), 48)

    def test_stream_snapshots_and_ticket_aggregation(self):
        prices = {"model": ModelPrice(Decimal("0.30"), Decimal("2.50"), Decimal("0.03"))}
        ticket = TicketMetrics("ticket")
        for turn in (1, 2):
            trace = TurnTrace(actor_id="actor", session_id="session", ticket_id="ticket", turn_number=turn)
            with trace.capture("actor", "session"):
                trace.model_started("model")
                trace.model_response(SimpleNamespace(
                    usage_metadata=SimpleNamespace(prompt_token_count=100, candidates_token_count=2),
                    partial=True, error_code=None, interrupted=False,
                ))
                final = SimpleNamespace(
                    usage_metadata=SimpleNamespace(
                        prompt_token_count=100, candidates_token_count=10, total_token_count=115,
                        cached_content_token_count=20, thoughts_token_count=5,
                    ), partial=False, error_code=None, interrupted=False,
                )
                trace.model_response(final)
                trace.model_response(final)
            self.assertTrue(ticket.add_turn(trace, prices, approval_wait_ms=500 if turn == 2 else None))
            self.assertFalse(ticket.add_turn(trace, prices, approval_wait_ms=500))
        self.assertEqual(ticket.turn_count, 2)
        self.assertEqual(ticket.calls, 2)
        self.assertEqual(ticket.tokens["prompt_token_count"], 200)
        self.assertEqual(ticket.tokens["candidates_token_count"], 20)
        self.assertEqual(ticket.tokens["total_token_count"], 230)
        self.assertEqual(ticket.estimated_usd, Decimal("0.0001242"))
        self.assertEqual(ticket.approval_wait_ms, 500)

    def test_missing_failed_and_unknown_pricing(self):
        ticket = TicketMetrics("ticket")
        trace = TurnTrace(actor_id="actor", session_id="session", ticket_id="ticket", turn_number=1)
        with trace.capture("actor", "session"):
            trace.model_started("unknown")
            trace.model_calls[-1].observe(SimpleNamespace(prompt_token_count=8), final=False)
            trace.model_started("unknown")
            trace.model_calls[-1].observe(SimpleNamespace(prompt_token_count=4, candidates_token_count=0), final=True)
        self.assertTrue(ticket.add_turn(trace, {}, failed=True))
        self.assertEqual(ticket.incomplete_calls, 1)
        self.assertEqual(ticket.failed_turns, 1)
        self.assertEqual(ticket.coverage["candidates_token_count"], 1)
        self.assertEqual(ticket.tokens["candidates_token_count"], 0)
        self.assertNotIn("total_token_count", ticket.tokens)
        self.assertIsNone(ticket.estimated_usd)
        self.assertFalse(TicketMetrics("other").add_turn(trace, {}))

    def test_configured_prices_and_tool_input(self):
        raw = '{"custom":{"input":"1.00","output":"2.00"},"gemini-3.5-flash-lite":{"input":"bad","output":1}}'
        with patch.dict("os.environ", {"OPSLEDGER_MODEL_PRICES": raw}):
            prices = model_prices(developer_api=True)
        self.assertNotIn("gemini-3.5-flash-lite", prices)
        usage = ModelUsage("custom")
        usage.observe(SimpleNamespace(prompt_token_count=50, candidates_token_count=10,
                                      tool_use_prompt_token_count=20, thoughts_token_count=5), final=True)
        self.assertEqual(usage.estimate(prices), Decimal("0.0001"))
        usage.tokens["cached_content_token_count"] = 5
        self.assertIsNone(usage.estimate(prices))
        with patch.dict("os.environ", {"OPSLEDGER_MODEL_PRICES": "{}"}):
            self.assertEqual(model_prices(developer_api=True)["gemini-3.5-flash-lite"].output, Decimal("2.50"))
            self.assertEqual(model_prices(developer_api=False), {})
