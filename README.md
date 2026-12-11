# AlfredTraitor

Containerized trading research and simulation platform, developed through tests-first PRs.

## Current scope
The default service runs scheduled HOLD cycles and persists an audit trail in SQLite. Optional paper portfolio monitoring captures account, positions and open orders. Explicitly enabled AI research uses the OpenAI adapter and read-only Alpaca tools on each scheduled cycle. The scheduler submits paper orders only when separately authorized and independently risk-approved. Live mode fails closed. See [architecture](docs/architecture.md), [first-release requirements](docs/requirements.md), and [brokerage](docs/brokerage.md).

## Run
```sh
cp .env.example .env
docker compose up -d --build
docker compose logs -f alfred
```

Settings: TRADING_MODE=test (live is rejected), CYCLE_INTERVAL_SECONDS=7200, AI_MODEL=disabled and AI_AGENT_ENABLED=false (offline defaults), DATABASE_PATH=/data/alfred.db in the container. Keep the named volume for persistent history. Only one service replica is supported. Cycles align to UTC epoch interval boundaries; the first cycle runs immediately on startup if not previously recorded.

## Paper portfolio monitoring

Set `ALPACA_MONITOR_ENABLED=true` and supply paper credentials in the local .env file (never commit it). Recreate the container. The default remains offline for credential-free smoke tests. A failed or incomplete snapshot records HOLD; it does not create a partial snapshot. Each database is bound to one paper account, so use a new volume when changing accounts. See [brokerage](docs/brokerage.md) for limits.

## Scheduled AI research

Set `AI_AGENT_ENABLED=true`, choose a compatible Responses API model in `AI_MODEL`, provide the OpenAI and Alpaca paper credentials, and fill in all AI token, pricing, reasoning and per-cycle budget settings in .env.example. Verify current model pricing and compatibility before enabling. Recreate the container. The agent chooses its own research calls (equity discovery, quotes, bars and portfolio snapshots) and records results and its final summary in SQLite. By default no orders are submitted or cancelled. Optional ALPACA_MONITOR_ENABLED remains an independent snapshot/reconciliation path; it does not authorize or control research calls. Research uses the IEX feed by default. Missing configuration fails at startup; provider failures are recorded without logging raw model output. A fresh adapter is created for each new cycle; a restart does not retry an already reserved cycle. The scheduler also enforces a persistent UTC daily estimated generation cap (`AI_DAILY_BUDGET_USD`, blank defaults to ten times the cycle budget). Reservations survive restarts and uncertain responses; set an external provider limit as well because local estimates are not a billing guarantee.

## Optional autonomous paper execution

Only with a dedicated paper account, set `PAPER_EXECUTION_ENABLED=true` in addition to `AI_AGENT_ENABLED=true` and configure every `RISK_*` setting in .env.example. Invalid or incomplete authorization fails at startup. Choose an absolute persistent kill-switch path such as `/data/paper-halt` (inside the container). Creating that file blocks subsequent submissions; for example `docker compose exec alfred touch /data/paper-halt`. Remove the file only after reviewing unresolved orders and explicitly deciding to resume. The file is checked before submission, not a cancellation command. Whole-share US equity day limit orders only; no live orders, replacement, cancellation or short selling via the agent. The gateway conservatively permits no new orders while open or unresolved intents exist. See [brokerage](docs/brokerage.md) for constraints, emergency handling and recovery. Real paper execution and model compatibility have not been verified by CI.

## Tests
```sh
python -m unittest discover -s tests -v
python -m alfred --once
```

GitHub Actions runs tests and a container smoke test on PRs. Never expose brokerage credentials to CI.

## Optional SEC filing discovery

Set `SEC_USER_AGENT` to your application name and valid contact email (for example, `AlfredTraitor ops@example.com`, replacing the email) in the local .env, with AI research enabled. The agent may discover recent SEC filings by ticker; it receives metadata and source links, not financial statement contents. No SEC API key is needed. Leave blank to disable. See architecture for access limits and limitations.

With the same SEC_USER_AGENT setting, the agent can also retrieve exact US-GAAP financial facts (revenue, earnings, cash flow, balance sheet and debt components), including reporting periods and source provenance. Coverage varies by issuer and concept; missing data is not zero.

## Financial news research

The scheduled agent can request recent ticker-specific or market-wide financial news through the existing Alpaca data API. No new API key is required; access, delay and permitted use depend on the account and provider terms. The journal retains bounded headlines and summaries, source links and creation/update times, not full articles. Verify data licensing before enabling AI research. News is untrusted evidence and does not bypass independent risk checks.

## Technical analysis

The agent may compute moving averages, RSI, MACD, per-bar return volatility and volume ratios from completed raw historical bars. It chooses symbols, intervals and lookbacks; indicators do not prescribe a strategy or authorize trades. Incomplete pages are rejected and insufficient history is explicit.

When paper execution is explicitly enabled, the agent may also request cancellation of its own journaled paper limit orders. Cancellation is a single durable attempt with broker readback, not proof of a terminal canceled state. The existing kill switch blocks all automated writes. No automatic replacement or live trading is enabled.

## Historical paper portfolio analysis

The agent can request a bounded report from the latest persisted paper equity snapshots with observed equity change and sampled maximum drawdown. This does not account for deposits, withdrawals, missed intraperiod peaks/troughs or execution costs separately, and is not a verified strategy return. Enable paper monitoring for consistent scheduled snapshots; research may also capture on demand.

The agent can also inspect up to ten previously recorded owned paper orders and cancellation attempts, including partial fills and local client IDs, even with writes disabled. This is historical journal evidence, not a refreshed broker view.

An explicitly enabled paper agent may reprice a confirmed canceled owned order through a separate staged replacement: only its unfilled whole-share remainder can be submitted, and the usual fresh risk checks apply. This is not an atomic broker replacement.

## Historical research memory

The agent can inspect recent terminal cycle summaries and retrieve successful historical research observations in bounded pages. `cycle_research_evidence` starts with `after_sequence=-1`; continue using `next_after_sequence` with the same cycle and tool filter until it is null. Individually oversized payloads are explicitly omitted. This is historical evidence, not current market data or execution authorization.

## Historical replay

The agent can optionally evaluate a bounded moving-average long/cash hypothesis against cash and buy-and-hold using completed raw bars, next-open simulated fills, configurable per-side costs and close-sampled drawdown. This is hypothetical analysis only; it does not configure a production trading strategy. See [architecture](docs/architecture.md) for limitations.

## Strategy hypothesis memory

The scheduled research agent can create and revise named hypotheses with a testable statement and evaluation plan. Versions are retained in SQLite across restarts, with originating model and tool-call provenance. The agent can discover and retrieve them without enabling broker execution. These are unvalidated research notes, not production strategies or permission to change risk controls.

The `sma_holdout` analysis tool also selects between two SMA periods on earlier bars and evaluates only the selected period on a disjoint later segment against passive benchmarks. This is bounded hypothetical research, not proof of future returns or automatic strategy approval.

## Operations

See the [backup and recovery runbook](docs/operations.md) for consistent SQLite exports and isolated recovery drills. Restoring a historical journal does not restore brokerage state; automated execution must remain disabled pending independent reconciliation.

The `sma_walk_forward` analysis tool repeats chronological selection over rolling training windows, scoring 2–5 disjoint later test windows with matched transaction-cost assumptions and segmented passive benchmarks. Compounded test returns are hypothetical research, not an approved strategy.

## Operator dashboard

Generate a private, self-contained HTML snapshot of the local journal (no web server or external assets):

```sh
umask 077
report_dir=$(mktemp -d "$HOME/alfred-report.XXXXXXXX")
docker compose exec -T alfred python -m alfred.dashboard > "$report_dir/dashboard.html"
```

Open the report locally in a browser. It displays operational health, historical equity, local estimated AI spending, recent owned orders, research tasks, cycle summaries and adaptive scheduling. It does not refresh providers or authorize execution. Regenerate for updated observations. Reports contain confidential portfolio and model-authored research; never publish them or commit them. See [operations](docs/operations.md).

## Optional authenticated web dashboard

The dashboard profile serves the historical report with automatic 30-second browser refreshes. It uses HTTP Basic authentication (username `operator`) and publishes only on host loopback port 8089. Do not expose its plaintext HTTP port to the internet or LAN.

From the project directory on the Docker host, using the normal host Docker authorization:

```sh
# Create once; do not overwrite an existing password during ordinary deployment.
(umask 077; set -C; python3 -c 'import secrets; print(secrets.token_urlsafe(32))' > .dashboard-password)
# The non-root container needs read access to the bind-mounted secret.
sudo chown 10001:10001 .dashboard-password
sudo chmod 0400 .dashboard-password
docker compose --profile dashboard up -d --build dashboard
```

Keep the scheduler running. Access from your workstation using an SSH tunnel to the Docker host (substitute your actual SSH destination): `ssh -N -L 8089:127.0.0.1:8089 user@server`, then open `http://127.0.0.1:8089/` in your local browser. Use the password in the private file (read it locally with appropriate authorization). Alternatively route a dedicated authenticated HTTPS virtual host through a trusted reverse proxy such as Traefik; see operations documentation before exposing it. No public router is provisioned. The web container does not receive trading API keys, cannot write the journal, and has no trading controls.
The HTML export and authenticated web dashboard both include a historical equity chart and signed portfolio allocation, with cash and gross/net exposure. Charts use committed paper snapshots only; no extra brokerage or AI requests are needed.

The dashboard now reports bounded local owned paper FIFO gross P&L by symbol and prospective hypothesis version. Missing or ambiguous evidence is explicit; the aggregate is withheld when any local cohort is incomplete or omitted. This is historical gross local accounting, not verified account profit, net returns, or strategy validation. See architecture for coverage limits.

Strategy research effectiveness displays recent simulated replays with benchmark returns and assumptions, recent hypothesis versions, linked held-out results, local gross paper FIFO outcomes and historical model conclusions. Coverage is bounded; invalid evidence is marked unavailable. No cross-strategy ranking or validation claim is made. See architecture for exact limits.
