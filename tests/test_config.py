"""Offline checks for native Gemini configuration."""

import io
import unittest
from contextlib import redirect_stderr
from unittest.mock import patch

from google.adk.models.google_llm import Gemini

from agent.agent import root_agent
from agent.config import get_model, validate_credentials
from evals.runner import main


class ConfigurationTests(unittest.TestCase):
    def test_agent_uses_native_gemini(self):
        self.assertIsInstance(root_agent.model, str)
        self.assertEqual(root_agent.model, get_model())
        self.assertIsInstance(root_agent.canonical_model, Gemini)

    def test_invalid_model_is_rejected_without_echoing_its_value(self):
        with patch.dict("os.environ", {"GEMINI_MODEL": "invalid-model"}, clear=True):
            with self.assertRaisesRegex(ValueError, "^GEMINI_MODEL") as raised:
                get_model()
        self.assertNotIn("invalid-model", str(raised.exception))

    def test_configured_key_is_accepted_without_contacting_gemini(self):
        with patch.dict("os.environ", {"GOOGLE_API_KEY": "offline-placeholder"}, clear=True):
            validate_credentials()

    def test_eval_cli_rejects_missing_key_before_running(self):
        with (
            patch.dict("os.environ", {}, clear=True),
            patch("evals.runner.evaluate") as evaluate,
            redirect_stderr(io.StringIO()) as error,
        ):
            self.assertEqual(main(["--case", "D03"]), 2)
            self.assertIn("Set GOOGLE_API_KEY", error.getvalue())
            evaluate.assert_not_called()
