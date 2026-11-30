# Architecture and roadmap

## Goal
Measure net risk-adjusted returns after spreads, fees, slippage and model/data costs. Compare against passive and simple rule-based benchmarks. No guaranteed profit.

## Target design
A single containerized Python service initially, with separable interfaces for clock/scheduler, data sources, research agents, portfolio state, strategy, deterministic risk checks, order gateway and knowledge storage. SQLite on a durable volume is sufficient for the first single-writer service; revisit PostgreSQL when concurrency requires it.

Research agents ingest timestamped price/volume bars, SEC filings, earnings releases, macro data and news. Preserve sources, publication and availability timestamps, raw evidence hashes, and model/prompt versions. Treat all retrieved text as untrusted. A configurable model adapter returns strict typed proposals, not executable instructions. Model credentials never reach prompts.

A portfolio agent evaluates positions and candidate opportunities. A separate deterministic policy validates exposure, liquidity, capital, drawdown, quote freshness, market sessions, order types, and buying power. Default HOLD on bad data, model errors, stale prices or policy rejection. No broker secrets in research components.

Test mode will use Alpaca paper trading with separate credentials and endpoints; historical replay is a separate evaluation mode. Guarded live execution is a first-release requirement, disabled in this foundation; require explicit operator authorization, independently enforced risk limits, persistent order IDs, reconciliation, and emergency disablement before implementing real-money submission. No unrestricted agent access to brokerage tools.

Learning: store evidence, decisions, rejected proposals, simulated/actual fill outcomes, subsequent returns, fees, slippage, risk and model costs. Evaluate using time-ordered walk-forward validation and out-of-sample tests; record hypotheses and promote only versioned strategies that pass defined criteria. Never allow an agent to silently rewrite risk policies or production code.

## First-release delivery slices
1. Configuration, durable decision journal, scheduling, Docker, CI and isolated Alpaca adapter (PR #1).
2. Brokerage reconciliation and risk-gated paper execution (#2).
3. Market data, research, model proposals and durable evidence (#3).
4. Learning, replay and performance evaluation (#4).
5. Deployment readiness and guarded live mode (#5).

The current scheduler only records HOLD decisions; no actual orders are submitted. Optional paper monitoring now captures read-only portfolio snapshots; live mutations are blocked. The paper intent journal now persists client IDs and reconciles outstanding orders by ID on new monitored cycles; ambiguous or inconsistent states fail closed. An independent paper-only risk evaluator now exists with explicit limits, kill switch, freshness and reconciliation prerequisites; it is not yet wired into a submission gateway. Trusted context construction, guarded submission and stronger startup/recovery guarantees remain outstanding. See [requirements](requirements.md) and [brokerage](brokerage.md).
