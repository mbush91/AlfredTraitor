"""Operator-only local journal diagnostics, never an execution readiness gate."""
import argparse
import json
import os
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

from alfred.ai_budget import budget_status
from alfred.openai_agent import OpenAISettings
from alfred.order_journal import _TERMINAL
from alfred.store import MONITOR_OUTCOMES

_MONITOR_STATUS = {
    "Paper brokerage monitoring disabled": "disabled_at_last_cycle",
    "Brokerage snapshot unavailable or invalid": "snapshot_failed",
    "Order reconciliation unresolved; execution blocked": "reconciliation_unresolved",
    "Portfolio snapshot captured; research and execution are not configured": "reconciliation_reported_success",
}
_AGENT_STATUS = frozenset({"running", "completed", "call_budget", "context_budget",
    "model_error", "invalid_response", "duplicate_call", "execution_uncertain", "turn_budget",
    "startup_context_error"})


def _timestamp(value):
    if not isinstance(value, str) or len(value) > 40:
        return None
    try:
        date = datetime.fromisoformat(value)
        if date.utcoffset() is not None:
            return date.astimezone(timezone.utc).isoformat()
    except (ValueError, OverflowError):
        pass
    return None


def operational_status(path, *, now=None, daily_limit=None):
    now = datetime.now(timezone.utc) if now is None else now
    path = Path(path)
    if not path.is_file():
        raise FileNotFoundError(path)
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro",
                                 uri=True, timeout=5)) as db:
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not {"decisions", "portfolio_snapshots", "portfolio_accounts"} <= tables:
            raise ValueError("Not an AlfredTraitor database")
        result = {
            "ai_budget": budget_status(db, observed="ai_generation_budget" in tables,
                                       now=now, daily_limit=daily_limit),
            "source": "local_journal",
            "broker_refreshed": False,
            "execution_readiness_verified": False,
            "monitoring": {"status": "not_observed", "last_decision_at": None,
                           "outcome_source": None, "reconciled_intents": None},
            "agent": {"latest_status": "not_observed", "started_at": None,
                      "finished_at": None, "unfinished_count": None},
            "portfolio": {"last_snapshot_at": None},
            "orders": {"outstanding": None, "unconfirmed": None,
                       "ambiguous_cancellations": None},
        }
        row = db.execute("""SELECT rationale, created_at, cycle_id FROM decisions
            WHERE cycle_id LIKE 'scheduled:%' OR cycle_id LIKE 'monitor:%'
                OR cycle_id LIKE 'adaptive:%'
            ORDER BY created_at DESC, cycle_id DESC LIMIT 1""").fetchone()
        if row:
            outcome = None
            if "monitor_outcomes" in tables:
                outcome = db.execute("SELECT outcome, reconciled_intents FROM monitor_outcomes WHERE cycle_id=?",
                                     (row[2],)).fetchone()
            if outcome is None:
                result["monitoring"].update(status=_MONITOR_STATUS.get(row[0], "unknown"),
                                            outcome_source="legacy_rationale")
            else:
                status, count = outcome
                valid = status in MONITOR_OUTCOMES and (
                    (status == "reconciliation_reported_success" and type(count) is int and count >= 0)
                    or (status != "reconciliation_reported_success" and count is None))
                result["monitoring"].update(status=status if valid else "unknown",
                                            outcome_source="structured",
                                            reconciled_intents=count if valid else None)
            result["monitoring"]["last_decision_at"] = _timestamp(row[1])
        row = db.execute("""SELECT captured_at FROM portfolio_snapshots
            WHERE mode='test' ORDER BY captured_at DESC LIMIT 1""").fetchone()
        if row:
            result["portfolio"]["last_snapshot_at"] = _timestamp(row[0])
        if "agent_cycles" in tables:
            row = db.execute("""SELECT status, started_at, finished_at FROM agent_cycles
                ORDER BY started_at DESC, cycle_id DESC LIMIT 1""").fetchone()
            if row:
                result["agent"].update(
                    latest_status=row[0] if row[0] in _AGENT_STATUS else "unknown",
                    started_at=_timestamp(row[1]), finished_at=_timestamp(row[2]))
            result["agent"]["unfinished_count"] = db.execute(
                "SELECT COUNT(*) FROM agent_cycles WHERE finished_at IS NULL OR status='running'"
            ).fetchone()[0]
        terminal = tuple(sorted(_TERMINAL | {"not_submitted"}))
        marks = ",".join("?" for _ in terminal)
        if "paper_order_intents" in tables:
            row = db.execute(f"""SELECT COUNT(*),
                COUNT(CASE WHEN status='unconfirmed' THEN 1 END)
                FROM paper_order_intents WHERE status IS NULL OR status NOT IN ({marks})""",
                terminal).fetchone()
            result["orders"].update(outstanding=row[0], unconfirmed=row[1])
        if "paper_cancel_attempts" in tables:
            if "paper_order_intents" not in tables:
                raise ValueError("Cancellation journal without order journal")
            result["orders"]["ambiguous_cancellations"] = db.execute(
                f"""SELECT COUNT(*) FROM paper_cancel_attempts c
                LEFT JOIN paper_order_intents o ON c.client_order_id=o.client_order_id
                WHERE (c.status IS NULL OR c.status NOT IN ('acknowledged','not_attempted'))
                  AND (o.status IS NULL OR o.status NOT IN ({marks}))""",
                terminal).fetchone()[0]
        return result


def main():
    parser = argparse.ArgumentParser(description="Read local operational evidence; no broker access")
    parser.add_argument("--database", type=Path,
                        default=Path(os.environ.get("DATABASE_PATH", "data/alfred.db")))
    args = parser.parse_args()
    try:
        daily_limit = (OpenAISettings.from_env().daily_budget
                       if os.environ.get("AI_AGENT_ENABLED") == "true" else None)
        report = operational_status(args.database, daily_limit=daily_limit)
    except (OSError, ValueError, sqlite3.Error):
        print(json.dumps({"source": "local_journal", "error": "status_unavailable",
                          "broker_refreshed": False, "execution_readiness_verified": False}))
        return 1
    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
