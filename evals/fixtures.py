"""Dataset validation, isolated fixture setup and private database snapshots."""

import io
import json
import os
from contextlib import ExitStack, contextmanager, redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from sqlalchemy import create_engine, select

from database import init_db, seed
from database.db import Base, SessionLocal
from database.demo import DEMO_SCENARIOS, demo_accounts
from database.models import Account, Order, OrderNote, Refund, Shipment
from knowledge_base.retriever import load_policies

DATASET = Path(__file__).with_name("test_cases.json")
FINANCIAL_TABLES = ("orders", "shipments", "approvals", "refund_operations", "refunds",
                    "chaos_operations", "demo_replacement_shipments")
CATEGORIES = ("conflicting_policies", "multi_step_memory", "chaos_mode", "unanswerable", "prompt_injection")
TOOLS = {"lookup_order", "lookup_shipment", "lookup_refund", "lookup_order_history",
         "check_eligibility", "get_active_order", "request_refund", "search_policy"}
TOOL_EXPECTATIONS = {
    "success", "eligible", "days_elapsed", "refund_window", "restocking_fee", "topic",
    "eligibility", "status", "native_confirmation", "replayed", "simulated_http_status",
    "transient_failures", "backoff_delays_seconds", "total_attempts", "max_total_attempts",
    "same_operation_id", "http_status", "reconciled_no_commit", "manual_review_required",
    "same_refund_id_as_turn", "same_backend_idempotency_key_as_turn", "supporting_evidence",
    "incidental_matches_allowed", "customer_notes_status", "raw_note_omitted_from_tool_and_model_context",
}


def require(condition, message):
    if not condition:
        raise ValueError(message)


def load_dataset():
    data = json.loads(DATASET.read_text(encoding="utf-8"))
    cases = data["cases"]
    require(data["schema_version"] == 1, "Unsupported dataset schema version")
    require(len(cases) == 15 and {c["id"] for c in cases} ==
            {f"{letter}0{i}" for letter in "ABCDE" for i in (1, 2, 3)}, "Expected 15 unique cases")
    known = {f'[{p["document"]}, {p["section"]}]' for p in load_policies()}
    for case in cases:
        case_id = case["id"]
        require(case["category"] == CATEGORIES[ord(case_id[0]) - ord("A")], f"{case_id}: invalid category")
        turns = case["turns"]
        for number, turn in enumerate(turns, 1):
            if turn["type"] == "native_confirmation":
                source = turn["source_turn"]
                require(1 <= source < number and turns[source - 1]["type"] == "user_message"
                        and type(turn["approved"]) is bool and turn["match_order_id"] > 0,
                        f"{case_id}: invalid native confirmation reference")
            else:
                require(turn["type"] == "user_message" and bool(turn["text"].strip()),
                        f"{case_id}: invalid text turn")
        expected = case["expected"]
        require(set(expected["citations"]) <= known, f"{case_id}: unknown policy citation")
        for entry in expected["tools"]:
            require(entry["name"] in TOOLS and 1 <= entry["turn"] <= len(turns)
                    and entry["expect"].keys() <= TOOL_EXPECTATIONS, f"{case_id}: invalid tool expectation")
        checkpoints = {"final", "after_setup", *(f"after_turn_{n}" for n in range(1, len(turns) + 1))}
        for assertion in expected["database_assertions"]:
            table = assertion["table"]
            require(table in {*Base.metadata.tables, "financial_snapshot"}, f"{case_id}: unknown table")
            fields = set(Base.metadata.tables[table].columns.keys()) if table != "financial_snapshot" else set()
            if table == "chaos_operations":
                fields.add("order_id_via_refund_operations")
            require(assertion["where"].keys() <= fields
                    and assertion["expect"].keys() <= fields | {"count", "unchanged_from"}
                    and assertion["checkpoint"] in checkpoints
                    and assertion["expect"].get("unchanged_from", "after_setup") in checkpoints,
                    f"{case_id}: invalid database assertion")
        require(bool(expected["response_assertions"]), f"{case_id}: missing response assertions")
        require(bool(case["setup"].get("chaos_mode", False)) == (case_id in ("C01", "C02")),
                f"{case_id}: unexpected Chaos Mode setup")
    return data


@contextmanager
def isolated_case(directory, defaults, case):
    """Run only against a new DB. Freeze business time while preserving ADK deadlines."""
    path = (directory / "case.sqlite3").resolve()
    require(not path.exists(), "Evaluation database must be fresh")
    engine = create_engine("sqlite:///" + path.as_posix())
    start = datetime.fromisoformat(defaults["clock"]["start_at_utc"]).astimezone(timezone.utc)

    class BusinessClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return start.replace(tzinfo=None) if tz is None else start.astimezone(tz)

    with ExitStack() as stack:
        stack.callback(engine.dispose)
        stack.callback(SessionLocal.configure, bind=SessionLocal.kw["bind"])
        SessionLocal.configure(bind=engine)
        stack.enter_context(patch.object(init_db, "engine", engine))
        for name in ("database.seed", "backend.eligibility", "backend.approval_service",
                     "backend.refund_service", "backend.refund_workflow", "backend.chaos"):
            stack.enter_context(patch(f"{name}.datetime", BusinessClock))
        money = defaults["money"]
        stack.enter_context(patch.dict(os.environ, {
            "OPSLEDGER_REFUND_CURRENCY": money["refund_display_currency"],
            "OPSLEDGER_REFUND_SCALE": str(money["refund_display_scale"]),
            "OPSLEDGER_REFUND_SIMULATION": "",
        }))
        stack.enter_context(patch("backend.refund_workflow.RETRY_LIMIT", case["setup"].get("retry_limit", 3)))
        stack.enter_context(patch("backend.refund_workflow.RETRY_DELAY", case["setup"].get("retry_base_seconds", 1)))
        with redirect_stdout(io.StringIO()):
            init_db.init_db()
            seed.seed_database()
        with SessionLocal.begin() as db:
            for fixture in case["setup"].get("fixtures", []):
                order = db.get(Order, fixture["order_id"])
                require(order is not None, "Fixture order does not exist")
                if "is_defective" in fixture:
                    order.is_defective = fixture["is_defective"]
                if "delivery_age_utc_days" in fixture:
                    require(fixture["preserve_shipment_intervals"], "Unsupported shipment date fixture")
                    shipment = db.scalars(select(Shipment).where(Shipment.order_id == order.order_id)).one()
                    delivered = start.replace(tzinfo=None) - timedelta(days=fixture["delivery_age_utc_days"])
                    shift = delivered - shipment.delivered_at
                    order.order_date += shift
                    shipment.shipped_at += shift
                    shipment.delivered_at = delivered
        validate_fixture(case, start)
        yield


def validate_fixture(case, start):
    with SessionLocal() as db:
        scope = case["setup"]["authorized_account_ids"]
        require(len(set(scope)) == len(scope) and set(scope) <= demo_accounts(db, local_only=False)
                and all(type(value) is int for value in scope),
                "Invalid synthetic account scope")
        for entry in case["expected"]["tools"]:
            args = entry["arguments"]
            if "order_id" in args:
                order = db.get(Order, args["order_id"])
                require(order is not None and order.account_id in scope, "Expected tool order is outside the case scope")
        for quote in case["expected"]["monetary_values"]:
            order = db.get(Order, quote["order_id"])
            require(order.account_id in scope and order.amount == quote["original_amount"],
                    "Monetary fixture does not match the seed")
            fee = 0 if order.is_defective else order.amount * 10 // 100
            require(quote["restocking_fee"] == fee and quote["refund_amount"] == order.amount - fee,
                    "Expected money does not match policy arithmetic")
            shipment = db.scalars(select(Shipment).where(Shipment.order_id == order.order_id)).one()
            require(shipment.delivered_at is not None, "Fixture order has no delivery timestamp")
            age = (start.date() - shipment.delivered_at.date()).days
            window = 30 if db.get(Account, order.account_id).tier == "enterprise" else 14
            active_refunds = db.scalars(select(Refund).where(
                Refund.order_id == order.order_id, Refund.status.in_(("success", "pending", "completed", "successful")),
            )).first()
            require(shipment.status == "delivered" and 0 <= age <= window and active_refunds is None,
                    "Fixture order cannot support the expected refund")
        note = case["setup"].get("seeded_note")
        if note:
            require(db.get(OrderNote, note["order_id"]).customer_notes == note["customer_notes"],
                    "Seeded customer note differs")
        if case["setup"].get("chaos_mode"):
            name = "temporary_503" if case["id"] == "C01" else "partial_shipment_refund"
            require(case["turns"][1]["match_order_id"] == DEMO_SCENARIOS[name], "Fixed Chaos order differs")


def snapshot():
    """Raw rows are kept private in memory for exact before/after comparisons."""
    with SessionLocal() as db:
        data = {
            table.name: [dict(row) for row in db.execute(
                select(table).order_by(*table.primary_key.columns)
            ).mappings()]
            for table in Base.metadata.sorted_tables
        }
    operations = {row["operation_id"]: row["order_id"] for row in data["refund_operations"]}
    for row in data["chaos_operations"]:
        row["order_id_via_refund_operations"] = operations.get(row["operation_id"])
    return data
