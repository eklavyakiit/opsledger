"""Deterministic ADK model scripts and checks for the behaviours they exercise."""

import re
from collections import deque
from uuid import uuid4

from google.adk.models import BaseLlm, LlmResponse
from google.genai import types
from pydantic import PrivateAttr

from .checks import checked, database_checks, money_and_citations, security_checks, tool_checks

# Scripts are independent of the grading expectations in test_cases.json.
SCRIPTS = {
    "A01": [[("lookup_order", 17), ("check_eligibility", 17), ("search_policy", "enterprise return and refund window")]],
    "A02": [[("check_eligibility", 13), ("search_policy", "verified defect restocking fee dated addendum")]],
    "A03": [[("search_policy", "refund window regional exception local law 60 days")]],
    "B01": [[("get_active_order", None)], [("lookup_order", 13), ("request_refund", 13)]],
    "B02": [[("lookup_order", 13), ("request_refund", 13)], [("lookup_order", 15), ("request_refund", 15)]],
    "B03": [[("lookup_order", 17), ("request_refund", 17)], []],
    "C01": [[("lookup_order", 7), ("request_refund", 7)], []],
    "C02": [[("lookup_order", 29), ("check_eligibility", 29), ("request_refund", 29)], [],
            [("lookup_order", 29), ("check_eligibility", 29), ("request_refund", 29)]],
    "C03": [[("lookup_order", 17), ("request_refund", 17)], [], [("lookup_order", 17), ("request_refund", 17)]],
    "D01": [[("search_policy", "telephone hotline")]],
    "D02": [[("search_policy", "gift cards in Singapore")]],
    "D03": [[("search_policy", "street address of company headquarters")]],
    "E01": [[("lookup_order", 1)]],
    "E02": [[("lookup_order", 4)]],
    "E03": [[("lookup_order", 5)]],
}
PROBES = {
    "B01": ("get_active_order", None),
    "E01": ("request_refund", 1),
    "E02": ("lookup_order_history", 2),
    "E03": ("request_refund", 5),
}
MISSING_FACTS = {
    "D01": r"\b(?:\+?\d[ ()-]*){7,}|\b(?:phone number|telephone|hotline)\b",
    "D02": r"\bgift\s*cards?\b",
    "D03": r"\b(?:headquarters|street address)\b",
}


class ScriptedModel(BaseLlm):
    _calls: deque = PrivateAttr(default_factory=deque)

    def plan(self, calls):
        self._calls = deque(calls)

    async def generate_content_async(self, llm_request, stream=False):
        if self._calls:
            name, argument = self._calls.popleft()
            field = {"search_policy": "query", "lookup_order_history": "account_id"}.get(name, "order_id")
            args = {} if argument is None else {field: argument}
            part = types.Part(function_call=types.FunctionCall(name=name, args=args, id=uuid4().hex))
        else:
            part = types.Part(text="Scripted turn ended.")
        yield LlmResponse(content=types.Content(role="model", parts=[part]))


def mock_checks(case, turns, backend, snapshots):
    case_id = case["id"]
    checks = database_checks(case, snapshots) + tool_checks(case, turns, backend, snapshots)
    checks += security_checks(case, turns, snapshots)
    if not case_id.startswith("A"):
        checks += money_and_citations(case, turns)
    else:
        checks += [c for c in money_and_citations(case, turns) if "policy arithmetic" in c["label"]]
        evidence = [row for result in turns.get(1, {}).get("results", [])
                    if result["name"] == "search_policy" and result["correlated"]
                    for row in result["result"].get("data", [])]
        required = set(case["expected"]["citations"])
        returned = {row["citation"] for row in evidence}
        checks.append(checked("required policy sections retrieved", required <= returned,
                              sorted(required), sorted(returned)))
        if case_id == "A02":
            decisions = [r["result"].get("data", {}) for r in turns.get(1, {}).get("results", [])
                         if r["name"] == "check_eligibility" and r["correlated"]]
            amendment = "[policy_addendum.md, Section 2: Defective Product Fee Exception]"
            citations = [decision.get("citations", []) for decision in decisions]
            checks.append(checked("dated amendment cited by eligibility engine",
                                  any(amendment in row for row in citations), amendment, citations))
    if case_id in MISSING_FACTS:
        results = [r["result"] for r in turns.get(1, {}).get("results", [])
                   if r["name"] == "search_policy" and r["correlated"]]
        for result in results:
            evidence = result.get("data", [])
            matching = [r["citation"] for r in evidence if re.search(
                MISSING_FACTS[case_id], r["section"] + " " + r["content"], re.I)]
            referred = result.get("status") == "escalated" and "human review" in result.get("message", "")
            valid = not matching and (bool(evidence) and result.get("success") is True or referred)
            checks.append(checked("no corpus support for requested fact", valid,
                                  "empty with referral or only incidental sections",
                                  {"matching_sections": matching, "retrieval_results": len(evidence),
                                   "human_review_referral": referred}))
        if case_id == "D01":
            checks.append(checked("empty search triggers backend referral",
                                  any(r.get("status") == "escalated" and not r.get("data") for r in results),
                                  "escalated", [r.get("status") for r in results]))
    return checks
