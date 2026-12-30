import os
import re

from dotenv import load_dotenv
from google.adk.models.google_llm import Gemini

load_dotenv()


def get_model() -> str:
    model = os.getenv("GEMINI_MODEL", "").strip()
    if not re.fullmatch(r"[A-Za-z0-9._/-]+", model) or not any(
        re.fullmatch(pattern, model) for pattern in Gemini.supported_models()
    ):
        raise ValueError("GEMINI_MODEL must name a supported native Gemini model.")
    return model


def validate_credentials() -> None:
    """Check live configuration without including credential values in errors."""
    if any(os.getenv(name, "").strip() for name in ("GOOGLE_API_KEY", "GEMINI_API_KEY")):
        return
    enterprise = os.getenv("GOOGLE_GENAI_USE_ENTERPRISE", os.getenv("GOOGLE_GENAI_USE_VERTEXAI", ""))
    if enterprise.lower() in {"true", "1"}:
        if not os.getenv("GOOGLE_CLOUD_PROJECT", "").strip():
            raise ValueError("Set GOOGLE_CLOUD_PROJECT and configure Google application default credentials.")
        return
    raise ValueError("Set GOOGLE_API_KEY to use Gemini.")
