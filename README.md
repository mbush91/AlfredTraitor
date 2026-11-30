# AlfredTraitor

Containerized trading research and simulation platform, developed through tests-first PRs.

## Current scope
The first foundation runs scheduled HOLD cycles and persists an audit trail in SQLite. The engine can record synthetic BUY/SELL intentions supplied by tests, but does not fill orders, access real market data, call AI models or connect to a broker. A standalone Alpaca adapter supports paper order methods and account/portfolio reads but is not yet wired into the scheduler. Live mode fails closed. See [architecture](docs/architecture.md), [first-release requirements](docs/requirements.md), and [brokerage](docs/brokerage.md).

## Run
```sh
cp .env.example .env
docker compose up -d --build
docker compose logs -f alfred
```

Settings: TRADING_MODE=test (live is rejected), CYCLE_INTERVAL_SECONDS=7200, AI_MODEL=disabled (metadata only for now), DATABASE_PATH=/data/alfred.db in the container. Keep the named volume for persistent history. Only one service replica is supported. Cycles align to UTC epoch interval boundaries; the first cycle runs immediately on startup if not previously recorded.

## Tests
```sh
python -m unittest discover -s tests -v
python -m alfred --once
```

GitHub Actions runs tests and a container smoke test on PRs. Never expose brokerage credentials to CI.
