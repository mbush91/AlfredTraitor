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
