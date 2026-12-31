"""Aggregate measured turn latency and provider-reported usage by ticket."""

import json
import os
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from math import ceil, floor

TOKEN_FIELDS = ("prompt_token_count", "candidates_token_count", "total_token_count",
                "cached_content_token_count", "thoughts_token_count")
_BILLING_FIELDS = (*TOKEN_FIELDS, "tool_use_prompt_token_count")
_MILLION = Decimal(1_000_000)


@dataclass(frozen=True)
class ModelPrice:
    input: Decimal
    output: Decimal
    cached_input: Decimal | None = None


def model_prices(*, developer_api):
    """Standard USD per million tokens. Explicit overrides apply to the configured provider."""
    prices = {}
    if developer_api:
        # https://aistudio.google.com/docs/pricing#gemini-3.5-flash-lite
        prices["gemini-3.5-flash-lite"] = ModelPrice(Decimal("0.30"), Decimal("2.50"), Decimal("0.03"))
    try:
        raw = json.loads(os.getenv("OPSLEDGER_MODEL_PRICES", "{}"), parse_float=Decimal)
    except ValueError:
        return prices
    if not isinstance(raw, dict):
        return prices
    for model, rates in raw.items():
        try:
            if not isinstance(rates, dict):
                raise ValueError
            values = [Decimal(str(rates[key])) for key in ("input", "output")]
            cache = Decimal(str(rates["cached_input"])) if "cached_input" in rates else None
            if any(not value.is_finite() or not 0 <= value <= 1_000_000
                   for value in [*values, *([] if cache is None else [cache])]):
                raise ValueError
            prices[model] = ModelPrice(*values, cached_input=cache)
        except (InvalidOperation, KeyError, ValueError):
            # An invalid explicit override must not silently price the model at another rate.
            prices.pop(model, None)
    return prices


@dataclass
class ModelUsage:
    model: str | None
    tokens: dict[str, int] = field(default_factory=dict)
    complete: bool = False

    def observe(self, metadata, *, final, failed=False):
        if final or not self.complete:
            for name in _BILLING_FIELDS:
                count = getattr(metadata, name, None)
                if type(count) is int and count >= 0:
                    self.tokens[name] = count
        self.complete = self.complete or (final and not failed)

    def estimate(self, prices):
        price = prices.get(self.model)
        prompt = self.tokens.get("prompt_token_count")
        output = self.tokens.get("candidates_token_count")
        if price is None or prompt is None or output is None or not self.complete:
            return None
        cached = self.tokens.get("cached_content_token_count", 0)
        if cached > prompt or (cached and price.cached_input is None):
            return None
        tool_input = self.tokens.get("tool_use_prompt_token_count", 0)
        thinking = self.tokens.get("thoughts_token_count", 0)
        return ((prompt - cached + tool_input) * price.input
                + (cached * price.cached_input if cached else 0)
                + (output + thinking) * price.output) / _MILLION


def percentile(samples, fraction):
    """Linear interpolation between adjacent ranks over the observed samples."""
    ordered = sorted(samples)
    if not ordered:
        return None
    rank = (len(ordered) - 1) * fraction
    lower, upper = floor(rank), ceil(rank)
    return ordered[lower] + (ordered[upper] - ordered[lower]) * (rank - lower)


class TicketMetrics:
    def __init__(self, ticket_id):
        self.ticket_id = ticket_id
        self._turns = set()
        self.active_ms = None
        self.approval_wait_ms = None
        self.failed_turns = 0
        self.calls = 0
        self.incomplete_calls = 0
        self.tokens = {}
        self.coverage = {}
        self.estimated_usd = None
        self.priced_calls = 0

    @property
    def turn_count(self):
        return len(self._turns)

    def add_turn(self, trace, prices, *, failed=False, approval_wait_ms=None):
        if trace.ticket_id != self.ticket_id or trace.duration_ms is None or trace.turn_number in self._turns:
            return False
        self._turns.add(trace.turn_number)
        self.active_ms = (self.active_ms or 0) + trace.duration_ms
        if approval_wait_ms is not None:
            self.approval_wait_ms = (self.approval_wait_ms or 0) + approval_wait_ms
        self.failed_turns += int(failed)
        for usage in trace.model_calls:
            self.calls += 1
            self.incomplete_calls += int(not usage.complete)
            for key, count in usage.tokens.items():
                self.tokens[key] = self.tokens.get(key, 0) + count
                self.coverage[key] = self.coverage.get(key, 0) + 1
            estimate = usage.estimate(prices)
            if estimate is not None:
                self.estimated_usd = (self.estimated_usd or Decimal(0)) + estimate
                self.priced_calls += 1
        return True
