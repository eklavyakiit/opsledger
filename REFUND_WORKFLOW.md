# OpsLedger refund operations

Start the native ADK Web demo from the repository root using the existing uv environment. Enter the currency and decimal scale for your data when prompted.

```powershell
$currency = Read-Host 'Enter the currency code for the seeded amounts (three letters)'
$scale = Read-Host 'Enter the stored amount decimal scale (0-4)'
uv run --no-sync python -m agent.local_demo --account-id 4 --currency $currency --scale $scale
```

The launcher verifies the original SQLite seed, authorizes only the selected synthetic account for local Web sessions, and binds the server to `127.0.0.1`. Account 4 owns orders 2, 5, 16, 20 and 24. Use a new Web session after changing accounts. The durable operation stays bound to its ADK session. A plain `adk web` process has no trusted demo account scope and cannot access account records.

SQLite stores authoritative integer amounts. The repository does not declare their currency or scale. For synthetic data use `XXX` and scale `0` to display exact stored units. `XXX` is a configuration sentinel and is never a currency label. The additive `money` metadata exposes `unit: "stored_integer"`, `currency: null`, and `scale: 0` in this mode. With an explicitly verified currency and scale, use the provided display values and append the currency code once. Scale 2 displays 100 stored units as 1.00. Never rescale integer fields in SQLite or automatically infer a currency. The confirmation payload includes integer `refund_amount_units` and `restocking_fee_units` alongside the existing display strings.

Set `OPSLEDGER_REFUND_CURRENCY` and `OPSLEDGER_REFUND_SCALE` as launcher defaults if desired. Use the native approval control when the tool pauses. Approval creates a refund record in local SQLite. Ordinary chat cannot approve a refund. Changing orders invalidates the previous control. If a control was issued before this update, re-request the refund to obtain a current control.

Sensitive tools require an account scope from the launcher or authenticated Runner. A new session starts without a selected order. Select an order or account through a successful lookup before using a contextual reference. If multiple orders are active in the discussion, provide an explicit order ID. Start a new session when your account scope changes, or when reopening an older conversation that contains operational history from before this security update.

Run `uv run --no-sync python -m database.demo` to explicitly refresh eligible-for-repair expired orders in the original local seed. The repair changes only order, shipment and delivery timestamps on the designated unrefunded demo orders. Launching the web server never runs the repair. For a new empty database, use `python -m database.init_db` followed by `python -m database.seed` in the intended database directory.

For an authenticated application, create an `OpsLedgerRuntime` with a shared ADK session service if conversation and confirmation history must survive process restarts. Pass the authenticated actor ID and its authorized account IDs from trusted server code. Use `message` for chat and `confirm` for a structured decision on a confirmation event from the same session. The underlying financial records always use the existing OpsLedger SQLite database. The first refund request adds the `refund_operations` table in place.

## Failure simulation

Append `--simulation VALUE` to the demo launch command to enable a scenario. The launcher sets `OPSLEDGER_REFUND_SIMULATION` for its own process, clearing any inherited value by default. Real validation and native approval still apply.

| Value | Behavior |
| --- | --- |
| `503` | The initial execution attempt sees simulated service unavailability. |
| `timeout` | The initial attempt sees a known pre-execution timeout. |
| `lost_response` | A successful commit loses its response. The workflow reconciles using the original operation ID. |
| `unavailable` | Every execution attempt sees service unavailability, exercising retry exhaustion. |
| `permanent` | Execution stops after the first attempt, then reconciles and escalates if needed. |

Select the account that owns the scenario's order when launching. Omit `--simulation` on the next launch to disable simulation.

## Execution limits

| Setting | Default |
| --- | --- |
| `OPSLEDGER_MAX_TOOLS` | 16 per invocation |
| `OPSLEDGER_MAX_MODELS` | 12 per invocation |
| `OPSLEDGER_MAX_IDENTICAL_FAILURES` | 2 per invocation |
| `OPSLEDGER_MAX_SECONDS` | 60 seconds |
| `OPSLEDGER_REFUND_RETRIES` | 3 retries after the first attempt |
| `OPSLEDGER_RETRY_DELAY` | 1 second, doubled for each retry |

Web UI callbacks block new work when the budget is reached. The programmatic Runner adds ADK's model-call cap and an async stream timeout. An in-flight SQLite transaction may finish after the caller stops waiting. The same durable operation is used to check whether it committed. Audit events that cannot be written while the database is unavailable are reported in application logs.

## Streamlit integration contract

Create one `OpsLedgerRuntime(sessions=None, synthetic_demo=False)` per application runtime. Set `synthetic_demo=True` only for the isolated synthetic dataset. The constructor verifies the seed signature. Supply a shared ADK session service if session state must survive a restart. The server must derive `actor_id` and allowed `accounts` from trusted authentication and authorization. Keep both out of the model and browser control inputs.

| Method | Result |
| --- | --- |
| `await session(actor_id, session_id=None)` | Creates an independent ADK session or fetches one for the same actor. |
| `message(actor_id, accounts, session_id, message)` | Async iterator of ADK events for one user text turn. |
| `confirmation_requests(event)` | Confirmation IDs and trusted display data from a native ADK confirmation event. |
| `confirm(actor_id, accounts, session_id, confirmation_id, approved)` | Async iterator that submits an ADK structured confirmation response. Call only from an authenticated approve/reject UI action. |
| `await set_chaos_mode(actor_id, session_id, enabled)` | Sets Chaos Mode for subsequent operations in one verified synthetic session. |
| `await chaos_mode(actor_id, session_id)` | Reads the session's current toggle. |
| `await list_orders(actor_id, accounts, session_id, account_id)` | Authorized read-only order table with current deterministic eligibility for each row. |
| `await inspect_order(actor_id, accounts, session_id, order_id)` | Authorized order, current eligibility, refunds, scenario label and this session's durable Chaos outcome. |

Render assistant text from model-authored event content. Tool responses are available from `event.get_function_responses()`. Use their structured status, messages and citations for quotes, denials, errors and escalations. Render a confirmation panel from `confirmation_requests(event)` and preserve its ADK confirmation ID. Submit that ID using `confirm`, and render the resulting execution or rejection events. Do not translate chat text into a confirmation. Treat access errors as unavailable and keep raw service exceptions out of the UI.

Keep the CLI simulations for development. The session toggle selects fixed order 7 for one simulated HTTP 503 and order 29 for a replacement shipment cancellation followed by a simulated refund timeout. Both require native approval. A scenario is bound when the operation is created, so toggling it off after confirmation is requested leaves the pending operation unchanged. For order 29, the synthetic pending replacement shipment is cancelled, reconciliation checks for a committed refund, and the order is marked for manual review. The original delivered shipment is preserved. Demo presets are order 15 for success, order 8 for denial, and orders 1, 4 and 5 for quarantined customer notes. Eligibility changes with dates and refunds.

## Deployment boundaries

Use `uv sync --locked` with Python 3.13 or later. The lockfile pins direct and transitive packages. The legacy empty requirements.txt is not the dependency source. Configure the model and credentials as deployment secrets. Set `OPSLEDGER_DB_PATH` in the process environment before running `uv run --locked python -m database.init_db` and `uv run --locked python -m database.seed` for a new, isolated demo database. The default SQLite path is relative to the working directory. The local ADK launcher remains bound to loopback.

A public app must supply authentication and tenant-scoped session storage, and use isolated synthetic data with no production or administrative credentials. This repository does not connect to payment or fulfillment providers. Real payment verification, original-method refunds, and real shipment cancellation are outside the synthetic backend. Keep public demo environments isolated so visitor refunds do not consume another visitor's presets.

## Gemini configuration

Use `.env.example` as a reference for your local `.env`. Set `GEMINI_MODEL` and `GOOGLE_API_KEY` for native Gemini through Google ADK. Keep `GOOGLE_GENAI_USE_ENTERPRISE=0` for the Gemini Developer API. Store real keys only in local or deployment secrets. An exported PowerShell environment variable takes precedence over its `.env` value. Restart OpsLedger after changing the model.

Offline dry runs validate the model configuration and isolated fixtures without using credentials. Live evaluation reports include the provider and model.

```powershell
uv run --locked python -m evals.runner --dry-run
```

After authorizing live calls, run `uv run --locked python -m evals.runner --case D03` for a read-only policy case or `uv run --locked python -m evals.runner --case B03` for the scripted native-confirmation fixture in an isolated synthetic database. Run `uv run --locked python -m evals.runner` for the complete suite.

The scripted fixture tests the ADK confirmation handoff. For a manual browser check, use the local demo with an isolated synthetic database and click the native confirmation control. Typing approval into the conversation must leave the refund uncommitted.
