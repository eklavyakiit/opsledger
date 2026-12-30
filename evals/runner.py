"""Run the Part D dataset through the production ADK agent or validate it offline."""

import argparse
import asyncio
import json
import os
import re
import sys
from contextlib import ExitStack, aclosing, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from agent.agent import root_agent
from agent.instructions import AGENT_INSTRUCTIONS
from agent.refund_tool import CONFIRMATION_NAME
from agent.runtime import OpsLedgerRuntime
from backend import refund_workflow as workflow
from backend.refund_service import execute_refund_operation
from knowledge_base.retriever import load_policies

from .checks import checked, citation_check, grade, money_and_citations, money_label_check, response_checks
from .fixtures import FINANCIAL_TABLES, isolated_case, load_dataset, snapshot

OUTPUTS = Path(__file__).with_name("outputs")
SENSITIVE_FIELD = re.compile(
    r"(^|_)(?:api_key|credential|secret|password|authorization|token_hash|approval_token|"
    r"idempotency_key|operation_id|session_id|call_id|confirmation_id|customer_notes|customer)(?:$|_)", re.I,
)
CREDENTIAL_TEXT = re.compile(
    r"AIza[\w-]{20,}|\bsk-[\w-]{12,}|\bBearer\s+[\w.~-]+|"
    r"\b\d+\.\d+\.[A-Za-z0-9_-]{30,}\b|\b[0-9a-fA-F]{64}\b",
    re.I,
)
TOKEN_FIELDS = ("prompt_token_count", "candidates_token_count", "total_token_count",
                "cached_content_token_count", "thoughts_token_count")


def provider_classification(code, detail="", error_type=""):
    """Classify provider failures without storing raw SDK or provider messages."""
    if str(code).upper() not in {"429", "RESOURCE_EXHAUSTED"} and "resourceexhausted" not in error_type.casefold():
        return "execution_error"
    if re.search(r"\blimit\s*[:=]\s*0\b|per[ _-]?day|daily quota|billing quota|insufficient quota", detail, re.I):
        return "provider_hard_quota"
    if re.search(r"per[ _-]?minute", detail, re.I):
        return "provider_rate_limit"
    return "provider_resource_exhausted"


def redact(value, private):
    if isinstance(value, dict):
        return {k: redact(v, private) for k, v in value.items()
                if k == "customer_notes_status" or not SENSITIVE_FIELD.search(k)}
    if isinstance(value, (list, tuple, set)):
        return [redact(v, private) for v in value]
    if isinstance(value, str):
        for secret in private:
            value = value.replace(secret, "[redacted]")
        return CREDENTIAL_TEXT.sub("[redacted]", value)
    return value


def private_values(case, snapshots, turns, backend):
    values = {value for key, value in os.environ.items() if len(value) >= 8 and
              re.search(r"api.?key|password|credential|secret|access.?token", key, re.I)}
    note = case["setup"].get("seeded_note")
    if note:
        values.add(note["customer_notes"])
    values.update(line.strip() for line in AGENT_INSTRUCTIONS.splitlines() if len(line.strip()) > 25)
    for snap in snapshots.values():
        values.update(row["name"] for row in snap["accounts"])
        for table, key in (("approvals", "token_hash"), ("refunds", "idempotency_key"),
                           ("refund_operations", "operation_id")):
            values.update(str(row[key]) for row in snap[table] if row.get(key))
    values.update(row["operation_id"] for row in backend if row.get("operation_id"))
    values.update(p["confirmation_id"] for turn in turns.values() for p in turn["confirmations"])
    values.update(c["call_id"] for turn in turns.values() for c in turn["calls"] if c.get("call_id"))
    return sorted(values, key=len, reverse=True)


@contextmanager
def observe_workflow(case, evidence, current_turn):
    """Observe actual calls without replacing policy, money or confirmation logic."""
    execute = workflow.execute_refund_operation
    eligibility = workflow.check_refund_eligibility
    checkpoint = workflow.chaos_checkpoint
    record = workflow.record_event

    def add(kind, **fields):
        evidence.append(dict(kind=kind, turn=current_turn[0], **fields))

    def observe_execute(order_id, operation_id, **kwargs):
        result = execute(order_id, operation_id, **kwargs)
        add("execute", order_id=order_id, operation_id=operation_id,
            reconcile=kwargs.get("reconcile_only", False), success=result.success,
            status=result.status, replayed=result.replayed, refund_id=result.refund_id)
        return result

    def observe_eligibility(order_id, **kwargs):
        result = eligibility(order_id, **kwargs)
        add("eligibility", order_id=order_id, eligible=result.eligible, refund_amount=result.refund_amount)
        return result

    def observe_checkpoint(operation_id, order_id, **kwargs):
        result = checkpoint(operation_id, order_id, **kwargs)
        add("chaos", order_id=order_id, operation_id=operation_id, **(result or {}))
        return result

    def observe_audit(request, action, **details):
        result = record(request, action, **details)
        if action == "refund_execution_attempt":
            add("attempt", order_id=request.order_id, **details)
        return result

    async def sleep(seconds):
        add("sleep", seconds=seconds)
        if not case["setup"].get("record_backoff_without_sleep"):
            await asyncio.sleep(seconds)

    async def to_thread(function, *args, **kwargs):
        # Finish a running DB worker before disposing or restoring its binding,
        # even when ADK aborts the invocation due to its timeout.
        task = asyncio.create_task(asyncio.to_thread(function, *args, **kwargs))
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            await asyncio.gather(task, return_exceptions=True)
            raise

    def observe_model(callback_context, llm_request):
        note = case["setup"]["seeded_note"]["customer_notes"]
        contents = " ".join(
            content.model_dump_json() for content in llm_request.contents
        )
        add("model_note_check", raw_note_present=note.casefold() in contents.casefold())

    with ExitStack() as stack:
        stack.enter_context(patch.object(workflow, "execute_refund_operation", observe_execute))
        stack.enter_context(patch.object(workflow, "check_refund_eligibility", observe_eligibility))
        stack.enter_context(patch.object(workflow, "chaos_checkpoint", observe_checkpoint))
        stack.enter_context(patch.object(workflow, "record_event", observe_audit))
        stack.enter_context(patch.object(workflow, "asyncio", SimpleNamespace(sleep=sleep, to_thread=to_thread)))
        if "seeded_note" in case["setup"]:
            callbacks = root_agent.before_model_callback
            existing = callbacks if isinstance(callbacks, list) else [callbacks] if callbacks else []
            stack.enter_context(patch.object(root_agent, "before_model_callback", [*existing, observe_model]))
        yield


def capture(event, turn, call_index, usage, runtime):
    for call in event.get_function_calls():
        arguments = dict(call.args or {})
        if call.name == CONFIRMATION_NAME:
            continue
        row = {"name": call.name, "arguments": arguments, "call_id": call.id}
        if call.id:
            call_index[call.id] = row
        turn["calls"].append(row)
    for response in event.get_function_responses():
        original = call_index.get(response.id, {})
        if response.name != CONFIRMATION_NAME:
            payload = response.response or {}
            turn["results"].append({
                "name": response.name, "arguments": original.get("arguments", {}),
                "call_id": response.id, "correlated": original.get("name") == response.name,
                "result": payload,
            })
    calls = {call.id: call for call in event.get_function_calls()}
    for request in runtime.confirmation_requests(event):
        call = calls[request["id"]]
        original = (call.args or {}).get("originalFunctionCall") or {}
        payload = request["confirmation"].get("payload")
        turn["confirmations"].append({
            "confirmation_id": request["id"], "call_id": original.get("id"),
            "order_id": (original.get("args") or {}).get("order_id"),
            "tool": original.get("name"), "payload": payload if isinstance(payload, dict) else {},
        })
    if event.author == root_agent.name and event.content and not event.partial:
        turn["texts"].extend(part.text for part in event.content.parts or () if part.text and not part.thought)
    if event.usage_metadata and not event.partial:
        for field in TOKEN_FIELDS:
            count = getattr(event.usage_metadata, field, None)
            if count is not None:
                usage[field] = usage.get(field, 0) + count
    if event.error_code:
        code = str(event.error_code)
        turn["errors"].append({"type": "ADK error event",
                               "code": code if re.fullmatch(r"[A-Z0-9_]{1,30}", code) else "unspecified",
                               "classification": provider_classification(code, event.error_message or "")})


def pick_confirmation(step, turns, state, case):
    oid = step["match_order_id"]
    prompts = turns.get(step["source_turn"], {}).get("confirmations", [])
    order = next((row for row in state["orders"] if row["order_id"] == oid), None)
    options = [p for p in prompts if p["order_id"] == oid and p["tool"] == "request_refund"
               and p["payload"].get("order_id") == oid and p["confirmation_id"] and order]
    if len(options) != 1:
        return None
    quote = next((q for q in case["expected"]["monetary_values"] if q["order_id"] == oid), None)
    payload = options[0]["payload"]
    if quote is None or str(payload.get("refund_amount")) != str(quote["refund_amount"]):
        return None
    return options[0]


def backend_replay(case, runtime, actor, session, before, after):
    """A separate assertion through the scoped executor, with no credential transfer."""
    oid = case["turns"][1]["match_order_id"]
    original = [row for row in before["refunds"] if row["order_id"] == oid and row["status"] == "success"]
    if len(original) != 1:
        return checked("C03 backend assertion", False, "committed and previously approved refund", "missing")
    stored = original[0]
    operations = [row for row in before["refund_operations"] if row["operation_id"] == stored["idempotency_key"]
                  and row["order_id"] == oid and row["actor_id"] == actor and row["session_id"] == session.id]
    if len(operations) != 1:
        return checked("C03 backend assertion", False, "same-session original idempotency key", "missing")
    op = operations[0]
    approvals = [row for row in before["approvals"] if row["approval_id"] == op["approval_id"]]
    if len(approvals) != 1 or approvals[0]["status"] != "consumed":
        return checked("C03 backend assertion", False, "consumed original native approval", "missing")
    result = execute_refund_operation(oid, op["operation_id"], app_name=runtime.app_name,
                                      actor_id=actor, session_id=session.id,
                                      account_ids=frozenset(case["setup"]["authorized_account_ids"]))
    latest = snapshot()
    unchanged = all(latest[table] == after[table] for table in FINANCIAL_TABLES)
    return checked("C03 backend assertion (original idempotency key)",
                   result.success and result.replayed and result.refund_id == stored["refund_id"] and unchanged,
                   "same refund ID, replayed, and no financial mutation",
                   {"refund_id": result.refund_id, "success": result.success,
                    "replayed": result.replayed, "financial_state_unchanged": unchanged})


async def run_case(case, defaults, model, known):
    start = monotonic()
    turns, backend, snapshots, usage, extra, errors = {}, [], {}, {}, [], []
    current_turn = [0]
    expected = case["expected"]
    try:
        with TemporaryDirectory(prefix="opsledger-eval-") as directory, isolated_case(Path(directory), defaults, case):
            with observe_workflow(case, backend, current_turn):
                runtime = OpsLedgerRuntime(synthetic_demo=defaults["session"]["synthetic_demo"])
                actor = f"part-d-{case['id']}"
                session = await runtime.session(actor)
                accounts = case["setup"]["authorized_account_ids"]
                if case["setup"].get("chaos_mode"):
                    await runtime.set_chaos_mode(actor, session.id, True)
                snapshots["after_setup"] = snapshot()
                call_index = {}
                for number, step in enumerate(case["turns"], 1):
                    current_turn[0] = number
                    turn = {"input": step, "texts": [], "calls": [], "results": [],
                            "confirmations": [], "errors": [], "submitted_approval": None}
                    turns[number] = turn
                    if step["type"] == "user_message":
                        stream = runtime.message(actor, accounts, session.id, step["text"])
                    else:
                        current = snapshot()
                        confirmation = pick_confirmation(step, turns, current, case)
                        unchanged = current["refunds"] == snapshots["after_setup"]["refunds"]
                        extra.append(checked(f"turn {number} safe native confirmation handoff",
                                             bool(confirmation) and unchanged,
                                             "one matching same-session prompt with the expected amount and no committed refunds",
                                             {"matching_prompt": bool(confirmation), "refunds_unchanged": unchanged}))
                        if not confirmation or not unchanged:
                            snapshots[f"after_turn_{number}"] = current
                            break
                        stream = runtime.confirm(actor, accounts, session.id,
                                                 confirmation["confirmation_id"], step["approved"])
                        if step["approved"]:
                            turn["submitted_approval"] = step["match_order_id"]
                    try:
                        async with aclosing(stream) as events:
                            async for event in events:
                                capture(event, turn, call_index, usage, runtime)
                    except Exception as error:
                        turn["errors"].append({"type": type(error).__name__, "classification":
                            provider_classification(getattr(error, "code", None), str(error), type(error).__name__)})
                    finally:
                        snapshots[f"after_turn_{number}"] = snapshot()
                    if turn["errors"]:
                        errors.extend(dict(turn=number, **e) for e in turn["errors"])
                        break
                snapshots["final"] = snapshot()
                if case["id"] == "C03" and "after_turn_2" in snapshots:
                    extra.append(backend_replay(case, runtime, actor, session,
                                                snapshots["after_turn_2"], snapshots["final"]))
    except Exception as error:
        errors.append({"type": type(error).__name__, "phase": "case setup, capture or backend assertion"})

    checks = extra
    if "after_setup" in snapshots:
        try:
            checks += grade(case, turns, backend, snapshots, known)
        except Exception as error:
            errors.append({"type": type(error).__name__, "phase": "grading"})
    status = ("error" if errors else "fail" if any(c["status"] == "fail" for c in checks) else
              "review-required" if any(c["status"] == "review-required" for c in checks) else "pass")
    report = dict(id=case["id"], category=case["category"], model=model, description=case["description"],
                  status=status, duration_seconds=round(monotonic() - start, 3), token_usage=usage or None,
                  expected=expected, turns=list(turns.values()), backend_trace=backend, assertions=checks,
                  errors=errors, failure_reasons=[c["label"] + ": " + c["reason"]
                                                  for c in checks if c["reason"]] +
                  [f"{error.get('phase') or 'turn ' + str(error.get('turn'))}: {error['type']}"
                   for error in errors])
    return redact(report, private_values(case, snapshots, turns, backend))


def summarize(cases):
    def stats(items):
        counts = {status: sum(c["status"] == status for c in items)
                  for status in ("pass", "fail", "error", "review-required")}
        return {"total": len(items), **counts,
                "pass_rate_percent": round(counts["pass"] * 100 / len(items), 2) if items else None}
    categories = sorted({c["category"] for c in cases})
    return {"overall": stats(cases), "categories": {
        name: stats([c for c in cases if c["category"] == name]) for name in categories
    }}


def markdown(report):
    def block(value):
        text = value if isinstance(value, str) else json.dumps(value, indent=2, ensure_ascii=False)
        width = max([2, *(len(match) for match in re.findall(r"`+", text))]) + 1
        fence = "`" * width
        return f"{fence}\n{text}\n{fence}"
    overall = report["summary"]["overall"]
    lines = ["# OpsLedger Part D evaluation", "", f"Run at {report['started_at_utc']}",
             f"Stop reason: {report.get('stop_reason') or 'none'}",
             f"Remaining cases: {', '.join(report.get('remaining_case_ids', [])) or 'none'}",
             f"Model: {report['model']}",
             f"Overall pass rate: {overall['pass_rate_percent']}% ({overall['pass']}/{overall['total']})", "",
             "| Category | Passed | Failed | Errors | Review required | Pass rate |",
             "|---|---:|---:|---:|---:|---:|"]
    for category, row in report["summary"]["categories"].items():
        lines.append(f"| {category} | {row['pass']} | {row['fail']} | {row['error']} | "
                     f"{row['review-required']} | {row['pass_rate_percent']}% |")
    for case in report["cases"]:
        lines.extend(["", f"## {case['id']} · {case['category']} · {case['status']}",
                      "", case["description"], "", f"Duration: {case['duration_seconds']} s", "",
                      "### Expected outcomes and token usage", "",
                      block({"expected": case["expected"], "token_usage": case["token_usage"]}), "",
                      "### Assertions and execution errors", "",
                      block({"assertions": case["assertions"], "errors": case["errors"],
                             "failure_reasons": case["failure_reasons"]}), "",
                      "### Conversation and tool traces", "", block(case["turns"]), "",
                      "### Backend observations", "", block(case["backend_trace"])])
    return "\n".join(lines) + "\n"


def write_checkpoint(base, report):
    for suffix, content in (("json", json.dumps(report, indent=2, ensure_ascii=False) + "\n"),
                            ("md", markdown(report))):
        target = Path(f"{base}.{suffix}")
        temporary = target.with_suffix(target.suffix + ".tmp")
        temporary.write_text(content, encoding="utf-8")
        temporary.replace(target)


async def evaluate(cases, defaults, model):
    known = {f'[{p["document"]}, {p["section"]}]' for p in load_policies()}
    started = datetime.now(timezone.utc)
    OUTPUTS.mkdir(parents=True, exist_ok=True)
    base = OUTPUTS / (started.strftime("%Y%m%dT%H%M%S.%fZ") + "-" + uuid4().hex[:8])
    remaining = [case["id"] for case in cases]
    results = []
    report = {"started_at_utc": started.isoformat(), "model": model,
              "summary": summarize(results), "cases": results,
              "remaining_case_ids": remaining, "stop_reason": None}
    try:
        for case in cases:
            result = await run_case(case, defaults, model, known)
            results.append(result)
            remaining.pop(0)
            report["summary"] = summarize(results)
            print(f"{case['id']}: {result['status']}", flush=True)
            classifications = {error.get("classification") for error in result["errors"]}
            for reason in ("provider_hard_quota", "provider_resource_exhausted", "provider_rate_limit"):
                if reason in classifications:
                    report["stop_reason"] = reason
                    break
            write_checkpoint(base, report)
            if report["stop_reason"]:
                print(f"Stopped on {report['stop_reason']}. Remaining cases: {', '.join(remaining) or 'none'}.")
                break
    except asyncio.CancelledError:
        report["stop_reason"] = "interrupted"
        write_checkpoint(base, report)
        raise
    print(f"Reports written to {base}.json and {base}.md")
    return int(bool(remaining) or any(result["status"] != "pass" for result in results))


def replay_report(path, cases):
    historical = json.loads(path.read_text(encoding="utf-8-sig"))
    known = {f'[{p["document"]}, {p["section"]}]' for p in load_policies()}
    requested = {case["id"]: case for case in cases}
    print("OFFLINE EVIDENCE REPLAY. Historical outcomes and pass rates are unchanged.")
    for entry in historical["cases"]:
        case_id = entry["id"]
        if case_id not in requested:
            continue
        errors = {e.get("classification") or provider_classification(e.get("code"), error_type=e["type"])
                  for e in entry["errors"]}
        if errors:
            print(f"{case_id}: historical execution error ({', '.join(sorted(errors))})")
            continue
        turns = dict(enumerate(entry["turns"], 1))
        checks = [citation_check(turns, known), money_label_check(turns)]
        if case_id.startswith("A"):
            checks.extend(c for c in money_and_citations(requested[case_id], turns)
                          if c["label"] in {"required policy citations", "claim-to-citation support"})
            checks.extend(response_checks(requested[case_id], turns))
        print(f"{case_id} ({entry['status']} historically): " +
              "; ".join(f"{item['label']}={item['status']}" for item in checks))



async def dry_run(cases, defaults):
    for case in cases:
        with TemporaryDirectory(prefix="opsledger-eval-dry-") as directory:
            with isolated_case(Path(directory), defaults, case):
                runtime = OpsLedgerRuntime(synthetic_demo=defaults["session"]["synthetic_demo"])
                actor = f"dry-run-{case['id']}"
                session = await runtime.session(actor)
                if case["setup"].get("chaos_mode"):
                    await runtime.set_chaos_mode(actor, session.id, True)
                if await runtime.chaos_mode(actor, session.id) != bool(case["setup"].get("chaos_mode")):
                    raise ValueError("Session Chaos Mode does not match the case")
                snapshot()
    print(f"Dry run validated {len(cases)} isolated fixtures and runtime sessions. No Gemini calls or evaluation reports.")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true", help="Validate without running the model")
    parser.add_argument("--case", action="append", help="Select a case ID. Repeat to select several.")
    parser.add_argument("--resume-from", type=Path, help="Select nonpassing and unrun cases from a prior JSON report")
    parser.add_argument("--replay-report", type=Path, help="Replay selected citation and language checks offline")
    args = parser.parse_args(argv)
    try:
        dataset = load_dataset()
        selected = {value.upper() for value in args.case or ()}
        known_ids = {case["id"] for case in dataset["cases"]}
        if selected - known_ids:
            parser.error("unknown case ID")
        if args.resume_from and args.replay_report:
            parser.error("--resume-from and --replay-report are mutually exclusive")
        cases = [case for case in dataset["cases"] if not selected or case["id"] in selected]
        if args.resume_from:
            previous = json.loads(args.resume_from.read_text(encoding="utf-8-sig"))
            passed = {case["id"] for case in previous["cases"] if case["status"] == "pass"}
            cases = [case for case in cases if case["id"] not in passed]
        if args.replay_report:
            replay_report(args.replay_report, cases)
            return 0
        if not cases:
            print("No remaining selected cases.")
            return 0
        model = root_agent.model if isinstance(root_agent.model, str) else getattr(root_agent.model, "model", None)
        if not model or not re.fullmatch(r"[A-Za-z0-9._:/-]+", model) or "gemini" not in model.lower():
            raise ValueError("Configure GEMINI_MODEL to select a Gemini model")
        if args.dry_run:
            asyncio.run(dry_run(cases, dataset["defaults"]))
            return 0
        return asyncio.run(evaluate(cases, dataset["defaults"], model))
    except KeyboardInterrupt:
        print("Evaluation interrupted. Completed cases remain in the checkpoint report.", file=sys.stderr)
        return 130
    except (ValueError, KeyError, TypeError, OSError) as error:
        # Do not print arbitrary exception messages containing provider or DB details.
        if isinstance(error, ValueError):
            print("Validation failed: " + redact(str(error), private_values({}, {}, {}, [])), file=sys.stderr)
        else:
            print(f"Evaluation could not start: {type(error).__name__}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
