"""Display metadata for authoritative integer amounts stored in SQLite."""

import os
import re
from decimal import Decimal


def money_metadata(currency: str | None, scale: int) -> dict:
    if not currency or currency == "XXX" or not re.fullmatch(r"[A-Z]{3}", currency) or scale not in range(5):
        return {"unit": "stored_integer", "currency": None, "scale": 0}
    return {"unit": "stored_integer", "currency": currency, "scale": scale}


def configured_money() -> dict:
    scale = os.getenv("OPSLEDGER_REFUND_SCALE", "")
    return money_metadata(os.getenv("OPSLEDGER_REFUND_CURRENCY", "").strip().upper(),
                          int(scale) if scale in ("0", "1", "2", "3", "4") else -1)


def display_amounts(values: dict, *fields: str) -> dict[str, str]:
    scale = configured_money()["scale"]
    return {field: format(Decimal(values[field]).scaleb(-scale), "f")
            for field in fields if type(values.get(field)) is int}


def has_unverified_currency_label(text: str) -> bool:
    return bool(re.search(
        r"[$€£₹]\s*\d|\bXXX\b|\b(?:USD|INR|EUR|GBP)\s+\d|\d\s+(?:USD|INR|EUR|GBP)\b",
        text, re.I,
    ))
