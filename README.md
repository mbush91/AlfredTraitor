# AlfredTraitor

Containerized trading research and simulation platform, developed through tests-first PRs.

## Current scope
The first foundation runs scheduled HOLD cycles and persists an audit trail in SQLite. The engine can record synthetic BUY/SELL intentions supplied by tests, but does not fill orders, access real market data, call AI models or connect to a broker. Optional read-only Alpaca paper monitoring captures account, positions and open orders in SQLite; the scheduler never submits orders. Live mode fails closed. See [architecture](docs/architecture.md), [first-release requirements](docs/requirements.md), and [brokerage](docs/brokerage.md).

## Run
```sh
cp .env.example .env
docker compose up -d --build
docker compose logs -f alfred
```

Settings: TRADING_MODE=test (live is rejected), CYCLE_INTERVAL_SECONDS=7200, AI_MODEL=disabled (metadata only for now), DATABASE_PATH=/data/alfred.db in the container. Keep the named volume for persistent history. Only one service replica is supported. Cycles align to UTC epoch interval boundaries; the first cycle runs immediately on startup if not previously recorded.

## Paper portfolio monitoring

Set `ALPACA_MONITOR_ENABLED=true` and supply paper credentials in the local .env file (never commit it). Recreate the container. The default remains offline for credential-free smoke tests. A failed or incomplete snapshot records HOLD; it does not create a partial snapshot. Each database is bound to one paper account, so use a new volume when changing accounts. See [brokerage](docs/brokerage.md) for limits.

## Tests
```sh
python -m unittest discover -s tests -v
python -m alfred --once
```

GitHub Actions runs tests and a container smoke test on PRs. Never expose brokerage credentials to CI.
