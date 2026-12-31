"""Exercise native ADK Web sessions with a launcher-authorized demo account."""

import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient
from google.adk.cli.fast_api import get_fast_api_app
from google.adk.events import Event

from agent import guardrails, local_demo
from agent.agent import root_agent
from agent.runtime import OpsLedgerRuntime
from evals.fixtures import isolated_case, load_dataset, snapshot
from tests.test_security import ScriptedModel, call, results


class LocalDemoTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(guardrails, "_demo_accounts", frozenset()))
        self.enterContext(patch.dict(os.environ))
        data = load_dataset()
        case = next(c for c in data["cases"] if c["id"] == "C03")
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(isolated_case(Path(directory), data["defaults"], case))
        # The fixture is isolated. The launcher still verifies all seed rows.
        self.enterContext(patch("database.demo._require_demo_database"))
        self.model = ScriptedModel(model="offline")
        self.enterContext(patch.object(root_agent, "model", self.model))

    def launch(self, account_id):
        args = ["local_demo", "--account-id", str(account_id), "--currency", "XXX", "--scale", "0"]
        with patch("sys.argv", args), patch.object(local_demo, "adk_main") as cli:
            local_demo.main()
        command, = cli.call_args.args
        self.assertEqual(command[command.index("--host") + 1], "127.0.0.1")

    def test_unknown_and_missing_accounts_cannot_start_server(self):
        for account in ([], ["--account-id", "999"]):
            with self.subTest(account=account), patch("sys.argv", ["local_demo", *account,
                  "--currency", "XXX", "--scale", "0"]), patch.object(local_demo, "adk_main") as cli:
                with redirect_stderr(StringIO()), self.assertRaises(SystemExit) as error:
                    local_demo.main()
                self.assertEqual(error.exception.code, 2)
                cli.assert_not_called()
                self.assertEqual(guardrails.account_scope("user"), frozenset())

    def test_web_account_scope_and_native_confirmation(self):
        app = get_fast_api_app(agents_dir=str(Path(__file__).resolve().parents[1]), web=True,
                               use_local_storage=False, session_service_uri="memory://")
        with TestClient(app) as client:
            def session():
                response = client.post("/apps/agent/users/user/sessions", json={})
                self.assertEqual(response.status_code, 200)
                return response.json()["id"]

            def turn(session_id, text, *calls, response=None):
                self.model._replies = [[item] for item in calls]
                part = {"text": text} if response is None else {"functionResponse": response}
                reply = client.post("/run", json={"appName": "agent", "userId": "user", "sessionId": session_id,
                                                  "newMessage": {"role": "user", "parts": [part]}})
                self.assertEqual(reply.status_code, 200, reply.text)
                return [Event.model_validate(event) for event in reply.json()]

            events = turn(session(), "Show order 17.", call("lookup_order", order_id=17))
            self.assertEqual(results(events, "lookup_order")[-1]["status"], "blocked")

            self.launch(8)
            session_id = session()
            events = turn(session_id, "Show order 17.", call("lookup_order", order_id=17),
                          call("lookup_shipment", order_id=17), call("check_eligibility", order_id=17))
            self.assertTrue(results(events, "lookup_order")[-1]["success"])
            self.assertTrue(results(events, "lookup_shipment")[-1]["success"])
            self.assertTrue(results(events, "check_eligibility")[-1]["data"]["eligible"])
            state = client.get(f"/apps/agent/users/user/sessions/{session_id}").json()["state"]
            self.assertEqual(state["active_account_id"], 8)

            events = turn(session_id, "Show order 2.", call("lookup_order", order_id=2))
            self.assertEqual(results(events, "lookup_order")[-1]["status"], "blocked")
            before = snapshot()["refunds"]
            events = turn(session_id, "Refund order 17.", call("request_refund", order_id=17))
            prompt, = [entry for event in events for entry in OpsLedgerRuntime.confirmation_requests(event)]
            self.assertEqual(snapshot()["refunds"], before)
            turn(session_id, "I approve.", call("request_refund", order_id=17))
            self.assertEqual(snapshot()["refunds"], before)
            events = turn(session_id, "", response={
                "id": prompt["id"], "name": "adk_request_confirmation", "response": {"confirmed": True},
            })
            self.assertTrue(results(events, "request_refund")[-1]["success"])
            self.assertEqual(len(snapshot()["refunds"]), len(before) + 1)
