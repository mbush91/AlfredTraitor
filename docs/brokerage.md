# Alpaca brokerage

The initial adapter uses the official Trading API endpoints, with separate paper and live credentials. It implements account, positions, open orders (up to 500; reconciliation must detect incomplete results), market clock, active assets, order lookup by client ID, paper equity day-limit orders and paper cancellation. It has no automatic retries for ambiguous writes. The scheduler does not call this adapter yet.

Live mutations are unconditionally blocked even if a future authorization flag is set. The existing scheduler rejects live mode entirely. A configured maximum notional is a basic input bound, not a portfolio risk engine. Do not expose the adapter directly to agents or run its paper write methods as a trading strategy.

Credentials are supplied only through environment variables; test mode never selects live credentials. HTTP redirects are denied, request timeouts are bounded, and errors omit response bodies and credentials.

Next: #2 reconciliation, durable intent state, policy checks, paper integration and recovery. #3 data and AI proposals. #4 performance and learning. #5 live readiness. Crypto and additional order types remain first-release work.

API references:
- https://docs.alpaca.markets/us/docs/trading-api
- https://docs.alpaca.markets/us/reference/postorder
- https://docs.alpaca.markets/us/reference/getorderbyclientorderid
- https://docs.alpaca.markets/us/docs/getting-started-with-trading-api
