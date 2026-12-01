# Alpaca brokerage

The initial adapter uses the official Trading API endpoints, with separate paper and live credentials. It implements account, positions, open orders (up to 500; reconciliation must detect incomplete results), market clock, active assets, order lookup by client ID, paper equity day-limit orders and paper cancellation. It has no automatic retries for ambiguous writes. The scheduler optionally calls account, positions and open orders for read-only paper monitoring.

Live mutations are unconditionally blocked even if a future authorization flag is set. The existing scheduler rejects live mode entirely. A configured maximum notional is a basic input bound, not a portfolio risk engine. Do not expose the adapter directly to agents or run its paper write methods as a trading strategy.

Credentials are supplied only through environment variables; test mode never selects live credentials. HTTP redirects are denied, request timeouts are bounded, and errors omit response bodies and credentials.

Next: #2 deterministic policy checks, guarded submission, and paper integration/recovery. #3 data and AI proposals. #4 performance and learning. #5 live readiness. Crypto and additional order types remain first-release work.

API references:
- https://docs.alpaca.markets/us/docs/trading-api
- https://docs.alpaca.markets/us/reference/postorder
- https://docs.alpaca.markets/us/reference/getorderbyclientorderid
- https://docs.alpaca.markets/us/docs/getting-started-with-trading-api

## Portfolio monitoring (first slice of #2)

Enable ALPACA_MONITOR_ENABLED=true with paper credentials. Each scheduled cycle captures allowlisted account values, positions and open orders (including cumulative filled quantities), bound to a hashed account identity. A snapshot is saved in one SQLite transaction only after all reads and validation succeed. Full 500-order pages are rejected rather than treated as complete; pagination and closed-order reconciliation are follow-up work. Snapshot capture times bound a sequence of REST reads, not an atomic broker view or certified fresh quote. A failed cycle records HOLD and retries at the next scheduled cycle. No actual orders are submitted by the scheduler. Keep the database private; balances, holdings and order identifiers are sensitive even without account numbers.

## Durable order intent reconciliation (second slice of #2)

The paper order journal reserves stable client order IDs against the database's bound paper account. Repeated registrations with identical parameters are idempotent; conflicting IDs fail. Nonterminal intents are checked by client ID on each new monitored cycle, including the first new cycle after restart. Broker ID, symbol, side, type, quantity, limit price, status and cumulative fills must agree with the local intent. Reconciliation is atomic across outstanding intents; unknown/missing orders, changed accounts, conflicting broker IDs, unsupported states and regressed fills block execution. A 404 is not proof that an order never existed. Terminal filled, canceled, expired and rejected orders are retained without polling. Replacements and later broker corrections are not yet supported; investigate ambiguous states rather than blindly resubmitting.

The scheduler still records HOLD only. The journal exposes registration and read-only reconciliation, not a submission gateway. A restarted process may skip an already-recorded scheduler time bucket; the next new monitored cycle reconciles. Future execution must explicitly reconcile before each write, distinguish never-attempted intents from ambiguous attempts, implement independent risk checks, enforce a single writer, and never retry ambiguous writes. A live broker is rejected by the journal. All tests use synthetic data.

## Independent paper risk policy (third slice of #2)

The standalone risk evaluator never writes to a broker. It defaults to disabled; enabling it requires explicit positive order notional (USD), position and gross exposure percentages, daily loss percentage, quote and snapshot freshness limits (1–300 seconds), price deviation percentage, and an absolute kill-switch file path. Percentages use percentage points (e.g. 2 means 2%). No recommended capital allocations are implied. See .env.example for variable names. A present file (including a dangling symlink), missing parent directory or filesystem error blocks approvals. The operator must maintain a protected, persistent directory; the future gateway must check immediately before submission.

The policy accepts only whole-share, long-only paper equity limit proposals, an active unrestricted account, a fresh open market clock, a matching fresh bid/ask, and a tradable asset. It blocks all orders if reconciliation is uncertain or any broker open order/local pending intent exists. Buy orders require cash AND buying power; gross and symbol exposure use current reported market values and a conservative quote/limit estimate for the candidate symbol. Sells cannot exceed existing shares. The daily loss check compares current equity to broker last_equity (prior trading-day equity); it blocks both sides at the configured threshold. This is not a realized P&L or intraday peak drawdown calculation and does not adjust for deposits/withdrawals. Exposure checks for buys do not prevent reductions of existing long positions below the loss threshold. No shorting, leverage, fractional orders or concurrent open orders are supported by this policy.

The caller must construct RiskContext exclusively from trusted, current brokerage/data reads, not model output, and use operator-owned RiskSettings.from_env. Existing persisted snapshots do not include last_equity, quotes or clock evidence; the execution gateway must obtain and validate these separately, verify the security is an eligible equity, bind context to account identity and serialize the check and submission with the durable intent journal. Snapshot time must represent the earliest read in the collection, not merely the persistence time. A positive evaluation is not an execution authorization by itself. Scheduler and live writes remain disabled. Future work: guarded gateway, provenance, price-spread/liquidity controls, loss accounting, recovery, and deployment wiring.


## Trusted paper risk context (fourth slice of #2)

`alfred.risk_context.RiskContextBuilder` assembles the risk evaluator's context using matching paper brokerage and market credentials, never model-supplied account, clock, quote, or eligibility fields. It starts the freshness clock before the first read, validates and persists allowlisted portfolio data (including prior trading-day equity), checks the broker clock and unique active equity identity, and obtains a timestamped quote. The snapshot is bound to the existing paper account hash. An unresolved journal reconciliation or malformed/missing evidence raises a sanitized EvidenceError. Pending intents observed before or after collection are retained in the context: even if reconciliation establishes a terminal fill, the current collection is blocked and a new snapshot is required. The RiskPolicy remains responsible for timestamps, market status, portfolio and price limits, the kill switch and authorization. No credentials or raw account identifiers are included in the context.

This is a read-only prerequisite, not a submission or cancellation gateway. It does not yet serialize concurrent writers, certify atomic broker state, eliminate external/manual order races, enforce a consolidated quote feed or implement final pre-submit checks. The scheduler and agent do not invoke it yet; no order writes are enabled by this change. Tests use synthetic brokerage and market fixtures. The eventual gateway must fail closed on all evidence and storage exceptions, enforce a single writer and operator permissions, and reserve a durable intent before a single non-retried mutation.
