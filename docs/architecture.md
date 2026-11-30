# Architecture and roadmap

## Goal
Measure net risk-adjusted returns after spreads, fees, slippage and model/data costs. Compare against passive and simple rule-based benchmarks. No guaranteed profit.

## Target design
A single containerized Python service initially, with separable interfaces for clock/scheduler, data sources, research agents, portfolio state, strategy, deterministic risk checks, order gateway and knowledge storage. SQLite on a durable volume is sufficient for the first single-writer service; revisit PostgreSQL when concurrency requires it.

Research agents ingest timestamped price/volume bars, SEC filings, earnings releases, macro data and news. Preserve sources, publication and availability timestamps, raw evidence hashes, and model/prompt versions. Treat all retrieved text as untrusted. A configurable model adapter returns strict typed proposals, not executable instructions. Model credentials never reach prompts.

A portfolio agent evaluates positions and candidate opportunities. A separate deterministic policy validates exposure, liquidity, capital, drawdown, quote freshness, market sessions, order types, and buying power. Default HOLD on bad data, model errors, stale prices or policy rejection. No broker secrets in research components.

Test mode should support historical replay, simulated fills and broker sandbox with separate credentials and endpoints. Live mode is a future capability, disabled in this release; require explicit operator authorization, independently enforced risk limits, persistent order IDs, reconciliation, and emergency disablement before implementing real-money submission. No unrestricted agent access to brokerage tools.

Learning: store evidence, decisions, rejected proposals, simulated/actual fill outcomes, subsequent returns, fees, slippage, risk and model costs. Evaluate using time-ordered walk-forward validation and out-of-sample tests; record hypotheses and promote only versioned strategies that pass defined criteria. Never allow an agent to silently rewrite risk policies or production code.

## Delivery slices
1. Configuration, durable decision journal, cycle scheduling, Docker, CI (current). No model calls, real market data or fills.
2. Market data adapters with source timestamps, SEC reports/news ingestion, replay fixtures and schema migrations.
3. Model provider abstraction and validated research proposals, evidence retrieval and cost controls.
4. Paper portfolio, realistic fills, positions, P&L, transaction costs, risk controls and restart reconciliation.
5. Backtest/walk-forward evaluation, knowledge retrieval, post-trade learning and operational dashboards/alerts.
6. Broker adapter evaluation and separate guarded live-execution readiness review.

No actual trading is performed by the current release. The model setting is currently recorded for future integration; it does not invoke an AI.
