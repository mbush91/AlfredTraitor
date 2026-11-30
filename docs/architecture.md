# Architecture and roadmap

## Goal
Measure net risk-adjusted returns after spreads, fees, slippage and model/data costs. Compare against passive and simple rule-based benchmarks. No guaranteed profit.

## Target design
A single containerized Python service initially, with separable interfaces for clock/scheduler, data sources, agent runtime, tool registry, portfolio state, deterministic risk checks, order gateway and knowledge storage. SQLite on a durable volume is sufficient for the first single-writer service; revisit PostgreSQL when concurrency requires it.

The model runs a bounded, multi-turn tool-calling loop. At each wake-up it chooses research goals and registered tools, observes results, revises plans, and decides when to finish. Tools ingest timestamped price/volume bars, SEC filings, earnings releases, macro data and news; preserve source, publication and availability timestamps, evidence hashes and model/prompt versions. Treat retrieved text as untrusted. A configurable model adapter emits typed tool calls, validated by the runtime before dispatch. Model credentials never reach prompts.

The same autonomous agent evaluates positions and candidate opportunities, choosing its own strategy, symbols, timing and order-management actions. A separate deterministic policy validates exposure, liquidity, capital, drawdown, quote freshness, market sessions, order types, and buying power. Default HOLD on bad data, model errors, stale prices or policy rejection. No broker secrets in research components.

Test mode will use Alpaca paper trading with separate credentials and endpoints; historical replay is a separate evaluation mode. Guarded live execution is a first-release requirement, disabled in this foundation; require explicit operator authorization, independently enforced risk limits, persistent order IDs, reconciliation, and emergency disablement before implementing real-money submission. The model can invoke the entire supported trading tool catalog, including broker mutations through the guarded gateway. No raw broker credentials or bypass of the gateway. Once the operator enables a mode, routine permitted decisions execute without per-order approval.

Learning: store evidence, decisions, rejected proposals, simulated/actual fill outcomes, subsequent returns, fees, slippage, risk and model costs. Evaluate using time-ordered walk-forward validation and out-of-sample tests; record hypotheses and promote only versioned strategies that pass defined criteria. Never allow an agent to silently rewrite risk policies or production code.

## First-release delivery slices
1. Configuration, durable decision journal, scheduling, Docker, CI and isolated Alpaca adapter (PR #1).
2. Brokerage reconciliation and risk-gated paper execution (#2).
3. Market data, research, model proposals and durable evidence (#3).
4. Learning, replay and performance evaluation (#4).
5. Deployment readiness and guarded live mode (#5).

The current scheduler only records HOLD decisions; no actual orders are submitted. Optional paper monitoring now captures read-only portfolio snapshots; live mutations are blocked. The paper intent journal now persists client IDs and reconciles outstanding orders by ID on new monitored cycles; ambiguous or inconsistent states fail closed. An independent paper-only risk evaluator now exists with explicit limits, kill switch, freshness and reconciliation prerequisites; it is not yet wired into a submission gateway. Trusted context construction, guarded submission and stronger startup/recovery guarantees remain outstanding. See [requirements](requirements.md) and [brokerage](brokerage.md).

## Autonomous tool runtime contract

The agent receives current mode and capabilities, portfolio context, prior relevant outcomes, and its remaining cycle budget. It can choose tool calls rather than follow a predetermined workflow. Proposed actions are structured arguments, not shell commands or generated production code. The registry maps each tool name to a schema, capability/permission requirements, handler, and output bounds; reject unknown names and malformed calls. Tools return structured observations, data freshness/provenance, and action outcomes, never credentials or raw internal error bodies.

Tool families:
- Discovery and market data: enumerate tradable stocks/crypto, quotes, bars, market calendars and asset eligibility.
- Research: source-backed news, filings, earnings, fundamental/macro data, technical indicators and comparisons.
- Portfolio and orders: inspect balances, holdings, pending orders, fills and exposure; check risk; submit, cancel, replace and close through a single guarded gateway as capabilities become available.
- Memory and evaluation: retrieve relevant prior evidence, outcomes and strategy hypotheses; run bounded replay/analysis and append new observations. The agent can select and adapt strategies without editing risk policy or production code.
- Cycle control: finish/HOLD, request a bounded earlier wake-up, or replan following a rejection.

The operator configures tool permissions, execution mode, risk policy and model/tool budgets. The model determines trading tactics within those boundaries. Risk decisions are enforced independently on every mutation and cannot be bypassed by selecting another tool. Require fresh trusted broker context, durable intent IDs, reconciliation and serialized mutation; return actionable rejection reasons without silently retrying uncertain writes. Budget exhaustion, malformed output and unavailable tools must end or safely degrade the cycle. Persist tool-call IDs, outcomes, evidence references and decision summaries for restart recovery, replay and evaluation. Never replay an acknowledged mutation after restart.

Implement the registry and mock-model loop incrementally under #3; wire executable tools only once the corresponding #2 gateway checks pass. Actual live capability remains disabled until #5 authorization and readiness criteria are met.

### Runtime implementation (first slice of #3)

`alfred.agent_runtime` provides a provider-neutral, one-tool-per-turn loop and typed registry with operator-selected read-only capabilities (research, portfolio_read, memory_read, analysis). Each model request contains the permitted catalog, bounded observations marked untrusted, and remaining turns/calls. The model chooses a tool or finishes; invalid calls, unknown tools and handler failures return sanitized status codes. The registry does not expose execution capabilities yet. Each accepted cycle ID and tool call ID is persisted in SQLite before dispatch; terminal results are recorded afterward. A restarted process refuses to resume an existing cycle, including an interrupted one, rather than replaying calls. All data and summaries are local sensitive journal data; handlers must never return credentials. Use a protected data volume.

This is a callable library, not yet wired into the application scheduler or an actual provider. Handler registration and capability configuration are trusted code; a read-only capability label is not a sandbox for arbitrary Python. The production adapter must enforce input/output token limits, timeouts and a cumulative cost budget; the runtime currently bounds turn counts, call counts and serialized result/context sizes, not wall-clock duration or API spend. Production tools, cross-cycle knowledge lookup, provider integration, guarded execution and crash recovery beyond abandoning interrupted cycles remain outstanding. No paid API or broker mutations are used by tests.

### OpenAI adapter (second slice of #3)

The optional `alfred.openai_agent.OpenAIAgent` callable translates the permitted tool catalog to native Responses API functions and adds a reserved finish_cycle tool. Each turn uses a fresh stateless request with bounded observations, no hosted tools, parallel calls disabled, strict schemas, and store=false. Local registry validation remains authoritative. Only completed responses containing exactly one known function call (plus optional reasoning items) are accepted. JSON arguments reject duplicate keys and nonfinite constants. The API key is sent only in the authorization header; failures are sanitized. No retry or model fallback.

Configuration requires AI_MODEL, OPENAI_API_KEY, AI_MAX_INPUT_TOKENS, AI_MAX_OUTPUT_TOKENS, AI_CYCLE_BUDGET_USD, AI_INPUT_USD_PER_MTOK, AI_OUTPUT_USD_PER_MTOK and AI_REASONING_EFFORT. Use a compatible Responses model; verify current uncached input/output rates and model support for the selected effort and strict function schemas before enabling. The adapter uses POST /v1/responses/input_tokens before each generation, rejects oversized inputs, and reserves the counted input plus maximum output cost using configured rates. It reconciles reported token usage at full uncached prices; missing or excessive usage or transport failure retains the reservation and blocks the instance. One instance per evaluation, single-threaded. This is an estimated per-cycle generation budget, not a provider billing guarantee; token-count endpoint fees if any, inaccurate pricing, provider-side differences, taxes and aggregate spend across cycles are not covered. Durable aggregate budget/usage accounting and restart enforcement are still needed. The existing integration smoke and ordinary CI are unchanged; the new adapter has only mocked coverage until an explicitly authorized credentialed integration check. The scheduler does not instantiate it yet. References: https://developers.openai.com/api/docs/guides/function-calling and https://developers.openai.com/api/docs/guides/token-counting.
