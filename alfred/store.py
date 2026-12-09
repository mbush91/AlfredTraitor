import json
import sqlite3
from pathlib import Path
from datetime import datetime, timezone

MONITOR_OUTCOMES = frozenset({
    "disabled_at_last_cycle", "snapshot_failed", "reconciliation_unresolved",
    "reconciliation_reported_success",
})


class AccountMismatch(ValueError):
    pass

class Store:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.connection = sqlite3.connect(path, timeout=10)
        self.connection.row_factory = sqlite3.Row
        self.connection.execute("PRAGMA journal_mode=WAL")
        self.connection.execute("""CREATE TABLE IF NOT EXISTS decisions (
            cycle_id TEXT PRIMARY KEY, created_at TEXT NOT NULL, model TEXT NOT NULL,
            symbol TEXT NOT NULL, action TEXT NOT NULL, rationale TEXT NOT NULL,
            status TEXT NOT NULL)""")
        self.connection.execute("""CREATE TABLE IF NOT EXISTS portfolio_accounts (
            mode TEXT PRIMARY KEY, identity_hash TEXT NOT NULL)""")
        self.connection.execute("""CREATE TABLE IF NOT EXISTS portfolio_snapshots (
            mode TEXT NOT NULL, cycle_id TEXT NOT NULL, started_at TEXT NOT NULL,
            captured_at TEXT NOT NULL, account_json TEXT NOT NULL,
            positions_json TEXT NOT NULL, orders_json TEXT NOT NULL,
            PRIMARY KEY(mode, cycle_id))""")
        self.connection.execute("""CREATE TABLE IF NOT EXISTS monitor_outcomes (
            cycle_id TEXT PRIMARY KEY REFERENCES decisions(cycle_id),
            outcome TEXT NOT NULL, reconciled_intents INTEGER)""")
        self.connection.commit()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.connection.close()

    def has_cycle(self, cycle_id: str) -> bool:
        return self.connection.execute(
            "SELECT 1 FROM decisions WHERE cycle_id=?", (cycle_id,)
        ).fetchone() is not None

    def record(self, cycle_id, model, symbol, action, rationale, status, *,
               monitor_outcome=None, reconciled_intents=None) -> bool:
        if monitor_outcome is not None:
            if monitor_outcome not in MONITOR_OUTCOMES or action != "HOLD":
                raise ValueError("Invalid monitor outcome")
            if monitor_outcome == "reconciliation_reported_success":
                if type(reconciled_intents) is not int or reconciled_intents < 0:
                    raise ValueError("Invalid reconciliation count")
            elif reconciled_intents is not None:
                raise ValueError("Unexpected reconciliation count")
        elif reconciled_intents is not None:
            raise ValueError("Reconciliation count requires monitor outcome")
        with self.connection:
            cursor = self.connection.execute(
                """INSERT INTO decisions VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(cycle_id) DO NOTHING""",
                (cycle_id, datetime.now(timezone.utc).isoformat(), model,
                 symbol, action, rationale, status))
            if cursor.rowcount == 1 and monitor_outcome is not None:
                self.connection.execute("INSERT INTO monitor_outcomes VALUES (?,?,?)",
                                        (cycle_id, monitor_outcome, reconciled_intents))
            return cursor.rowcount == 1

    def history(self) -> list[dict]:
        return [dict(row) for row in self.connection.execute(
            "SELECT * FROM decisions ORDER BY created_at, cycle_id")]

    def has_portfolio_snapshot(self, mode, cycle_id):
        return self.connection.execute(
            "SELECT 1 FROM portfolio_snapshots WHERE mode=? AND cycle_id=?",
            (mode,cycle_id)).fetchone() is not None

    def record_portfolio_snapshot(self, mode, cycle_id, identity_hash, started_at,
                                  account, positions, orders):
        # Bind the database to a single brokerage identity per mode in the
        # same transaction as the snapshot; never mix different accounts.
        with self.connection:
            self.connection.execute("BEGIN IMMEDIATE")
            self.connection.execute(
                "INSERT INTO portfolio_accounts VALUES (?,?) ON CONFLICT(mode) DO NOTHING",
                (mode,identity_hash))
            existing = self.connection.execute(
                "SELECT identity_hash FROM portfolio_accounts WHERE mode=?",(mode,)).fetchone()
            if existing["identity_hash"] != identity_hash:
                raise AccountMismatch("Account identity changed")
            cursor = self.connection.execute(
                """INSERT INTO portfolio_snapshots VALUES (?,?,?,?,?,?,?)
                ON CONFLICT(mode,cycle_id) DO NOTHING""",
                (mode,cycle_id,started_at,datetime.now(timezone.utc).isoformat(),
                 json.dumps(account,allow_nan=False),json.dumps(positions,allow_nan=False),
                 json.dumps(orders,allow_nan=False)))
            return cursor.rowcount == 1

    def portfolio_history(self, mode="test"):
        rows = self.connection.execute(
            """SELECT * FROM portfolio_snapshots WHERE mode=?
            ORDER BY captured_at, cycle_id""",(mode,))
        result = []
        for row in rows:
            item = dict(row)
            for key in ("account","positions","orders"):
                item[key] = json.loads(item.pop(key+"_json"))
            result.append(item)
        return result
