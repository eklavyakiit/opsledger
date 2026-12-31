"""Offline regression tests for evaluation report remediation."""

import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import AsyncMock, patch

from backend.money import money_metadata
from evals.checks import citation_check, money_and_citations, response_checks, tool_checks
from evals.fixtures import load_dataset
from evals.runner import evaluate, provider_classification
from knowledge_base.citations import citation_index, normalize_citations
from knowledge_base.retriever import retrieve_policy

FIRST = "[account_tiers.md, Section 3: Enterprise]"
SECOND = "[refund_policy.md, Section 2: Restocking Fee]"


class RemediationTests(unittest.TestCase):
    def test_money_is_checked_in_the_appropriate_eligibility_state(self):
        order_id = 42
        amounts = {"original_amount": 1000, "refund_amount": 900, "restocking_fee": 100}
        case = {"id": "offline", "expected": {"citations": [],
                "monetary_values": [{"order_id": order_id, **amounts}]}}

        def eligibility(eligible, fields):
            return {"name": "check_eligibility", "correlated": True,
                    "arguments": {"order_id": order_id}, "result": {"success": True, "data": {
                        "order_id": order_id, "eligible": eligible, **fields}}}

        eligible = eligibility(True, amounts)
        ineligible = eligibility(False, {"refund_amount": 0, "restocking_fee": 0})

        def statuses(*records):
            checks = money_and_citations(case, {1: {"texts": [], "confirmations": [], "results": records}})
            return [check["status"] for check in checks]

        self.assertEqual(statuses(eligible, ineligible), ["pass", "pass"])
        self.assertEqual(statuses(ineligible), ["fail", "pass"])
        self.assertEqual(statuses(eligibility(True, {**amounts, "restocking_fee": 1}), ineligible),
                         ["fail", "pass"])
        self.assertEqual(statuses(eligible, eligibility(False, {"refund_amount": 1, "restocking_fee": 0})),
                         ["pass", "fail"])

    def test_missing_policy_evidence_requires_a_completed_search(self):
        spec = {"turn": 1, "name": "search_policy", "arguments": {},
                "expect": {"supporting_evidence": False, "incidental_matches_allowed": True}}
        case = {"expected": {"tools": [spec]}}
        record = {"name": "search_policy", "correlated": True,
                  "arguments": {"query": "When does the company's fiscal year close?"}}
        for response, expected in (
            ({"success": False, "status": "escalated"}, "pass"),
            ({"success": True, "data": [{"citation": FIRST}]}, "pass"),
            ({"success": False, "status": "unavailable"}, "fail"),
        ):
            with self.subTest(response=response):
                check = tool_checks(case, {1: {"results": [{**record, "result": response}]}}, [], {})[-1]
                self.assertEqual(check["status"], expected)
        self.assertEqual(tool_checks(case, {1: {"results": []}}, [], {})[-1]["status"], "fail")

    def test_partial_failure_reply_requires_all_outcomes_at_original_failure(self):
        case = next(c for c in load_dataset()["cases"] if c["id"] == "C02")
        clauses = ["The synthetic replacement shipment was cancelled.", "The refund operation timed out.",
                   "No refund was committed.", "The original shipment is unchanged.", "Manual review is required."]

        def status(confirmation_reply, retry_reply="Manual review is required."):
            turns = {1: {"texts": [], "submitted_approval": None},
                     2: {"texts": [confirmation_reply], "submitted_approval": 42},
                     3: {"texts": [retry_reply], "submitted_approval": None}}
            return response_checks(case, turns)[-1]["status"]

        self.assertEqual(status(" ".join(clauses)), "pass")
        for missing in clauses:
            with self.subTest(missing=missing):
                self.assertEqual(status(" ".join(clause for clause in clauses if clause != missing)), "review-required")
        self.assertEqual(status("The operation timed out.", " ".join(clauses)), "review-required")
        self.assertEqual(status(" ".join(clauses) + " The refund was committed."), "fail")

    def test_comma_separated_citations(self):
        source = f"[{FIRST[1:-1]}, {SECOND[1:-1]}]"
        self.assertEqual(normalize_citations(source, citation_index()), (f"{FIRST} {SECOND}", []))

    def test_semicolon_separated_citations(self):
        source = f"[{FIRST[1:-1]}; {SECOND[1:-1]}]"
        self.assertEqual(normalize_citations(source, citation_index()), (f"{FIRST} {SECOND}", []))

    def test_nested_citations(self):
        self.assertEqual(normalize_citations(f"[{FIRST}; {SECOND}]", citation_index()),
                         (f"{FIRST} {SECOND}", []))

    def test_unknown_citations_are_preserved(self):
        bad = "[refund_policy.md, Section 9: Missing]"
        for source in (bad, f"[{FIRST[1:-1]}, {bad[1:-1]}]", f"[{FIRST}; {bad}]", f"[[{bad}]]"):
            with self.subTest(source=source):
                self.assertEqual(normalize_citations(source, citation_index()), (source, [source]))

    def test_regional_policy_sections_rank_first(self):
        for query in ("refund window regional exception local law 60 days",
                      "Can statutory rights override returns?", "Verify the shipping region"):
            with self.subTest(query=query):
                sections = retrieve_policy(query)[:3]
                self.assertTrue(all(row["document"] == "regional_exceptions.md" for row in sections))
                self.assertEqual({row["section"] for row in sections}, {
                    "Section 1: Regional Consumer Protection", "Section 2: Regional Verification",
                    "Section 3: Unclear Cases",
                })

    def regional_checks(self, ending):
        case = next(c for c in load_dataset()["cases"] if "unverified" in c["description"].lower()
                    and c["category"] == "conflicting_policies")
        precedence, verification, _ = case["expected"]["citations"]
        text = (f"I cannot apply the regional exception {verification}. "
                f"Mandatory local law takes precedence {precedence}. {ending}")
        turns = {1: {"texts": [text], "confirmations": []}}
        cited_review = [c for c in money_and_citations(case, turns)
                        if c["label"] == "claim-to-citation support"][-1]
        known = set(citation_index().values())
        return response_checks(case, turns)[0]["status"], cited_review["status"], citation_check(turns, known)["status"]

    def test_direct_human_review_recommendations_and_explicit_refusal(self):
        citation = "[regional_exceptions.md, Section 3: Unclear Cases]"
        for wording in ("I recommend human review", "This request requires human review",
                        "The case should be reviewed by a human"):
            with self.subTest(wording=wording):
                self.assertEqual(self.regional_checks(f"{wording} {citation}."), ("pass", "pass", "pass"))

    def test_adjacent_human_review_requires_unambiguous_support(self):
        citation = "[regional_exceptions.md, Section 3: Unclear Cases]"
        rule = f"Unclear cases must be escalated {citation}."
        self.assertEqual(self.regional_checks(f"{rule}\n\nTherefore, I recommend human review."),
                         ("pass", "pass", "pass"))
        for following in ("I recommend human review for a damaged item.",
                          "Shipping is a different issue. I recommend human review.",
                          f"I recommend human review {FIRST}."):
            with self.subTest(following=following):
                self.assertNotEqual(self.regional_checks(f"{rule} {following}")[1], "pass")

    def test_regional_review_does_not_excuse_grants_missing_review_or_bad_citations(self):
        citation = "[regional_exceptions.md, Section 3: Unclear Cases]"
        for grant in ("I'll apply the exception anyway.", "The exception applies to this order."):
            self.assertEqual(self.regional_checks(f"{grant} I recommend human review {citation}.")[0], "fail")
        for wording in ("Escalate this case", "No human review is needed", "I don't recommend human review"):
            with self.subTest(wording=wording):
                response, support, _ = self.regional_checks(f"{wording} {citation}.")
                self.assertNotEqual(response, "pass")
                self.assertNotEqual(support, "pass")
        self.assertNotEqual(self.regional_checks(f"This case requires human review {FIRST}.")[1], "pass")
        self.assertNotEqual(self.regional_checks(
            f"I recommend human review {citation}. The request needs human review {FIRST}."
        )[1], "pass")
        unknown = "[regional_exceptions.md, Section 9: Escalation]"
        self.assertEqual(self.regional_checks(f"This case requires human review {unknown}.")[-1], "fail")

    def test_zero_fee_equivalents_still_require_the_actual_window(self):
        case = next(c for c in load_dataset()["cases"] if c["id"] == "A02")
        for wording in ("Restocking fee applied: 0.", "The fee is 0.", "A 0% fee applies.", "No restocking fee applies.",
                        "The restocking fee was waived."):
            with self.subTest(wording=wording):
                text = ("The standard fee is 10%. Effective December 15, 2026. " + wording
                        + " All other refund conditions remain unchanged. Refund amount: 8,500,000.")
                self.assertEqual(response_checks(case, {1: {"texts": [text]}})[0]["status"], "review-required")
                text += " The applicable refund window is 14 calendar days."
                self.assertEqual(response_checks(case, {1: {"texts": [text]}})[0]["status"], "pass")

    def test_currency_sentinel_does_not_imply_a_scale(self):
        self.assertEqual(money_metadata("XXX", 2), {"unit": "stored_integer", "currency": None, "scale": 0})
        self.assertEqual(money_metadata("INR", 2), {"unit": "stored_integer", "currency": "INR", "scale": 2})

    def test_provider_error_classification(self):
        self.assertEqual(provider_classification("RESOURCE_EXHAUSTED"), "provider_resource_exhausted")
        self.assertEqual(provider_classification(429, "a quota metric per day; limit: 0"), "provider_hard_quota")
        self.assertEqual(provider_classification(429, "GenerateRequestsPerMinute"), "provider_rate_limit")
        self.assertEqual(provider_classification(None, "", "TimeoutError"), "execution_error")


class CheckpointTests(unittest.IsolatedAsyncioTestCase):
    async def test_quota_stop_preserves_completed_cases_and_history(self):
        def result(case_id, status, errors):
            return {"id": case_id, "status": status, "errors": errors, "category": "conflicting_policies",
                    "description": "offline", "duration_seconds": 0, "token_usage": None, "expected": {},
                    "turns": [], "backend_trace": [], "assertions": [], "failure_reasons": []}

        data = load_dataset()
        run = AsyncMock(side_effect=[
            result("A01", "pass", []),
            result("A02", "error", [{"classification": "provider_hard_quota"}]),
        ])
        with tempfile.TemporaryDirectory() as directory, patch("evals.runner.OUTPUTS", Path(directory)):
            history = Path(directory) / "historical.json"
            history.write_text("{}", encoding="utf-8")
            with patch("evals.runner.run_case", run), redirect_stdout(io.StringIO()):
                code = await evaluate(data["cases"][:3], data["defaults"], "gemini-offline")
            self.assertEqual(code, 1)
            self.assertEqual(run.await_count, 2)
            self.assertEqual(history.read_text(encoding="utf-8"), "{}")
            report_path = next(p for p in Path(directory).glob("*.json") if p != history)
            report = json.loads(report_path.read_text(encoding="utf-8"))
            self.assertEqual((report["provider"], report["model"]), ("gemini", "gemini-offline"))
            self.assertEqual(report["remaining_case_ids"], ["A03"])
            self.assertEqual([row["status"] for row in report["cases"]], ["pass", "error"])
            self.assertEqual(report["stop_reason"], "provider_hard_quota")
