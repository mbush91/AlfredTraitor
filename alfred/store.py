import sqlite3
from pathlib import Path
from datetime import datetime, timezone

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
        self.connection.commit()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.connection.close()

    def has_cycle(self, cycle_id: str) -> bool:
        return self.connection.execute(
            "SELECT 1 FROM decisions WHERE cycle_id=?", (cycle_id,)
        ).fetchone() is not None

    def record(self, cycle_id, model, symbol, action, rationale, status) -> bool:
        with self.connection:
            cursor = self.connection.execute(
                """INSERT INTO decisions VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(cycle_id) DO NOTHING""",
                (cycle_id, datetime.now(timezone.utc).isoformat(), model,
                 symbol, action, rationale, status))
            return cursor.rowcount == 1

    def history(self) -> list[dict]:
        return [dict(row) for row in self.connection.execute(
            "SELECT * FROM decisions ORDER BY created_at, cycle_id")]
