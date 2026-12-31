"""Bounded, redacted telemetry for one explicitly scoped runtime turn."""

import asyncio
import math
import os
import re
from contextlib import contextmanager
from contextvars import ContextVar
from itertools import islice
from threading import Lock
from time import monotonic_ns
from ticket_metrics import ModelUsage

MAX_EVENTS = 200
REDACTED = "[redacted]"
_SENSITIVE = re.compile(
    r"token|secret|password|credential|apikey|authorization|cookie|privatekey|"
    r"idempotencykey|operationid|approvalid|confirmationid|sessionid|actorid|userid|accountid|"
    r"customer(?!tier$|notesstatus$)|email|phone|address|trackingnumber|"
    r"instruction|prompt|reasoning|thought|cardnumber|(^name$)"
)
_SECRET_NAME = re.compile(r"API_?KEY|TOKEN|SECRET|PASSWORD|CREDENTIAL|PRIVATE_?KEY", re.I)
_INLINE_SECRET = re.compile(
    r"AIza[\w-]{35}|(?:github_pat_|gh[pousr]_|sk-(?:proj-)?)[\w-]{20,}|"
    r"\bBearer\s+[\w./+=~-]+|https?://[^\s/@]+:[^\s/@]+@|"
    r"\b(?:api[_ -]?key|token|secret|password|credential)\s*[:=]\s*"
    r"(?:\"[^\"]*\"|'[^']*'|[^\s,;]+)", re.I,
)
_PRIVATE_KEY = re.compile(r"-----BEGIN [^-]*PRIVATE KEY-----[\s\S]*?(?:-----END [^-]*PRIVATE KEY-----|$)")
_EMAIL = re.compile(r"[\w.+-]+@[\w.-]+\.[a-z]{2,}", re.I)

_active = ContextVar("opsledger_execution_trace", default=None)
_tool = ContextVar("opsledger_execution_trace_tool", default=None)


def elapsed_ms(start_ns):
    return (monotonic_ns() - start_ns) / 1_000_000


class TurnTrace:
    def __init__(self, *, actor_id, session_id, ticket_id, turn_number):
        self.actor_id = actor_id
        self.session_id = session_id
        self.ticket_id = ticket_id
        self.turn_number = turn_number
        self.events = []
        self.omitted = 0
        self.duration_ms = None
        self.model_calls = []
        self.failed = False
        self._model_call = None
        self._started = None
        self._closed = False
        self._lock = Lock()
        self._secrets = sorted(
            {value.strip() for key, value in os.environ.items() if _SECRET_NAME.search(key) and value.strip()},
            key=len, reverse=True,
        )
        self._calls = {}
        self._errors = {}

    def model_started(self, model):
        self._model_call = ModelUsage(model.removeprefix("models/") if model else None)
        self.model_calls.append(self._model_call)

    def model_boundary(self):
        self._model_call = None

    def model_response(self, response):
        if self._model_call is not None:
            self._model_call.observe(
                response.usage_metadata, final=not response.partial,
                failed=bool(response.error_code or response.interrupted),
            )

    def model_error(self):
        if self._model_call is not None:
            self._model_call.complete = False

    def _text(self, value):
        for secret in self._secrets:
            value = value.replace(secret, REDACTED)
        value = _EMAIL.sub(REDACTED, _INLINE_SECRET.sub(REDACTED, _PRIVATE_KEY.sub(REDACTED, value)))
        return value if len(value) <= 4096 else value[:4096] + " [truncated]"

    def sanitize(self, value, depth=0):
        if depth >= 10:
            return "[truncated]"
        if isinstance(value, dict):
            clean = {}
            for key, item in islice(value.items(), 60):
                if not isinstance(key, str):
                    continue
                normalized = re.sub(r"[^a-z0-9]", "", key.lower())
                clean[self._text(key)] = REDACTED if _SENSITIVE.search(normalized) else self.sanitize(item, depth + 1)
            if len(value) > 60:
                clean["__omitted_fields__"] = len(value) - 60
            return clean
        if isinstance(value, (list, tuple)):
            clean = [self.sanitize(item, depth + 1) for item in value[:60]]
            if len(value) > 60:
                clean.append({"__omitted_items__": len(value) - 60})
            return clean
        if isinstance(value, str):
            return self._text(value)
        if type(value) in (bool, int) or value is None:
            return value
        if type(value) is float and math.isfinite(value):
            return value
        return "[unavailable]"

    def record(self, kind, *, status=None, duration_ms=None, tool_step=None, **details):
        with self._lock:
            if self._closed or self._started is None:
                return None
            if len(self.events) >= MAX_EVENTS:
                self.omitted += 1
                return None
            sequence = len(self.events) + 1
            self.events.append({
                "sequence": sequence,
                "elapsed_ms": elapsed_ms(self._started),
                "kind": kind,
                "status": self._text(status) if status else None,
                "duration_ms": duration_ms,
                "tool_step": tool_step,
                "details": self.sanitize(details),
            })
            return sequence

    def tool_started(self, identity, name, args, confirmed):
        started = monotonic_ns()
        step = self.record("tool_started", status="started", tool=name, arguments=args,
                           adk_confirmation_value=confirmed)
        self._calls[identity] = (started, step, name)
        return step

    def tool_finished(self, identity, *, result=None, error=None, call_id=None):
        entry = self._calls.pop(identity, None)
        if entry is None:
            return
        started, step, name = entry
        duration = elapsed_ms(started)
        status = "interrupted" if isinstance(error, asyncio.CancelledError) else "error" if error else None
        if isinstance(result, dict) and status is None:
            explicit = result.get("status")
            if isinstance(explicit, str):
                status = explicit
            elif result.get("success") is True:
                status = "success"
            elif result.get("success") is False or "error" in result:
                status = "failed"
        self.record("tool_finished", status=status, duration_ms=duration, tool_step=step,
                    tool=name, result=result, error_type=type(error).__name__ if error else None)
        if error is not None and call_id:
            self._errors[call_id] = (name, step)

    def observe_error_response(self, call_id, name, result):
        entry = self._errors.get(call_id)
        if entry is not None and entry[0] == name:
            self._errors.pop(call_id)
            self.record("tool_error_response", status="error", tool_step=entry[1], tool=name, result=result)

    @contextmanager
    def capture(self, actor_id, session_id):
        if (actor_id, session_id) != (self.actor_id, self.session_id) or self._started is not None:
            raise ValueError("Trace must match the session and be used for one turn")
        self._started = monotonic_ns()
        with trace_scope(self):
            try:
                yield
            finally:
                for _, step, name in self._calls.values():
                    self.record("tool_finished", status="interrupted", tool_step=step, tool=name, result=None)
                with self._lock:
                    self.duration_ms = elapsed_ms(self._started)
                    self._closed = True
                    self._secrets.clear()
                self._calls.clear()
                self._errors.clear()


@contextmanager
def trace_scope(trace=None):
    active = _active.set(trace)
    tool = _tool.set(None)
    try:
        yield
    finally:
        _tool.reset(tool)
        _active.reset(active)


def record_trace(kind, **details):
    trace = _active.get()
    if trace is not None:
        trace.record(kind, tool_step=_tool.get(), **details)


def trace_for_session(session):
    trace = _active.get()
    if trace is not None and (session.user_id, session.id) == (trace.actor_id, trace.session_id):
        return trace
    return None
