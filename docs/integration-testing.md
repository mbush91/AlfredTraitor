# Credentialed integration tests

Ordinary CI runs mocked tests and Docker smoke checks without credentials or paid API calls. The separate **API integration smoke** workflow is manual-only and restricted to the main branch. It reads an Alpaca paper account once, then submits one minimal OpenAI Responses API request. No brokerage mutations are performed.

Repository Actions secrets: ALPACA_PAPER_KEY, ALPACA_PAPER_SECRET, OPENAI_API_KEY. Never add live credentials. Secret values are passed only to the corresponding workflow step. Use a dedicated low-limit OpenAI API key; no secret values are printed. Restrict repository write access and main merges because trusted workflow code can access repository secrets.

The OpenAI test uses gpt-6-luna, reasoning effort none, at most 32 output tokens, a fixed short prompt, no tools, store false, no retries or fallback. At published standard rates on 2026-11-30 ($0.10/M input and $0.50/M output), the raw token cost should be a small fraction of one cent per invocation. Actual billing and model access depend on the API account. This is not a project-wide hard spend cap. Review https://developers.openai.com/api/docs/models/gpt-6-luna before model changes.

Run via Actions > API integration smoke > Run workflow > main. Missing credentials, unexpected responses, unavailable models or exhausted quota fail the check. No automatic dispatch is configured. These smoke checks validate connectivity only, not production strategy or model quality.


Troubleshooting: the smoke check reports only HTTP status and a fixed allowlist of provider error codes. HTTP 401 suggests authentication, 403/404 can indicate access or model availability, 429 can indicate quota/credit exhaustion or rate limits, and 400 suggests request validation. A completed response with nonempty text is sufficient for this connectivity-only check; empty, refused (without text), malformed, or incomplete responses fail. Do not print response bodies or retry automatically. Resolve account or request problems before manually dispatching again.

## Operator paper portfolio probe

For a broader read-only check of the deployment's Alpaca paper credentials
and portfolio response compatibility, run the following from the application's
Compose directory:

```sh
docker compose run --rm --no-deps \
  -e TRADING_MODE=test -e PAPER_EXECUTION_ENABLED=false \
  -e ALPACA_LIVE_WRITES_ENABLED=false \
  --entrypoint python alfred -m alfred.paper_probe
```

This explicit command makes up to four GET requests to the fixed paper
endpoint: account, positions, open orders and market clock. It uses the
scheduler's actual portfolio parsing rules, rejects potentially truncated
open-order lists, validates the clock timestamp format, and makes no retries.
No database is opened, no model is invoked, and no order is created, changed
or canceled. It returns only fixed flags: validated reads, whether the account
reported ACTIVE and unblocked, whether the market was reported open, and
execution readiness (always false). It exits nonzero if configuration,
transport or response validation fails. A blocked account or closed market
can still yield successful reads; inspect the flags independently.

The four reads are not an atomic snapshot. The clock's freshness, market data
entitlements, account identity binding, order-journal reconciliation, and
execution behavior are not established by this probe. Use the existing
scheduler, risk controls and recovery checks independently. The ordinary CI
suite tests this probe exclusively with mocked transport. This command is
not included in the paid/manual API integration workflow, and has no
automatic dispatch.
