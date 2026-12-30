"""Start the native ADK Web UI with a verified local demo actor."""

import argparse
import os
import re

from google.adk.cli import main as adk_main
from sqlalchemy.exc import SQLAlchemyError

from database.db import SessionLocal
from database.demo import demo_accounts
from .guardrails import MAX_MODELS, configure_local_demo


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--account-id", required=True, type=int,
                        help="Synthetic account ID to authorize for this loopback server")
    parser.add_argument("--currency", default=os.getenv("OPSLEDGER_REFUND_CURRENCY"),
                        help="Currency code for the demo's stored amounts")
    parser.add_argument("--scale", default=os.getenv("OPSLEDGER_REFUND_SCALE"),
                        choices=("0", "1", "2", "3", "4"),
                        help="Number of decimal places represented by stored integer amounts")
    parser.add_argument("--port", type=int, default=8000, help="Loopback port for ADK Web")
    parser.add_argument("--simulation", choices=("503", "timeout", "lost_response", "unavailable", "permanent"))
    args = parser.parse_args()

    currency = (args.currency or "").strip().upper()
    if not re.fullmatch(r"[A-Z]{3}", currency) or args.scale is None:
        parser.error("Supply --currency and --scale for the stored amounts or set OPSLEDGER_REFUND_CURRENCY and OPSLEDGER_REFUND_SCALE.")

    try:
        with SessionLocal() as db:
            accounts = demo_accounts(db)
    except ValueError as error:
        parser.error(str(error))
    except SQLAlchemyError:
        parser.error("Could not read the local demo database. Start from the repository root with the original seeded opsledger.db.")
    if args.account_id not in accounts:
        parser.error("Select an account ID from the verified synthetic demo database.")
    configure_local_demo(frozenset({args.account_id}))
    os.environ["OPSLEDGER_REFUND_CURRENCY"] = currency
    os.environ["OPSLEDGER_REFUND_SCALE"] = args.scale
    os.environ["OPSLEDGER_REFUND_SIMULATION"] = args.simulation or ""

    # ADK runs in this process, so the scope cannot be enabled by environment
    # flags on a separately launched Web server.
    adk_main(["web", "--host", "127.0.0.1", "--port", str(args.port), "--no-reload",
              "--max_llm_calls", str(MAX_MODELS), "."])


if __name__ == "__main__":
    main()
