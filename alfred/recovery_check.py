"""Operator-only verification of a quiescent, trusted SQLite recovery export."""
import argparse
import json
import os
import sqlite3
import stat
from contextlib import closing
from pathlib import Path

_CORE_COLUMNS = {
    "decisions": {"cycle_id", "created_at", "model", "symbol", "action",
                  "rationale", "status"},
    "portfolio_accounts": {"mode", "identity_hash"},
    "portfolio_snapshots": {"mode", "cycle_id", "started_at", "captured_at",
                            "account_json", "positions_json", "orders_json"},
}


def verify_export(path):
    """Inspect a private standalone backup, never a live database.

    The operator must ensure no process can modify the export during this
    check. Immutable SQLite mode deliberately ignores recovery sidecars.
    Reject both sidecars and WAL-format headers before using that mode.
    """
    path = Path(path)
    if not stat.S_ISREG(path.lstat().st_mode):
        raise ValueError("Export must be a regular file")
    for suffix in ("-wal", "-shm", "-journal"):
        if os.path.lexists(str(path) + suffix):
            raise ValueError("Export must not have SQLite sidecars")
    with path.open("rb") as stream:
        header = stream.read(20)
    if header.startswith(b"SQLite format 3\x00") and header[18:20] != b"\x01\x01":
        raise ValueError("Export is not in rollback journal format")

    uri = path.resolve(strict=True).as_uri() + "?mode=ro&immutable=1"
    with closing(sqlite3.connect(uri, uri=True, timeout=5)) as db:
        db.execute("PRAGMA query_only=ON")
        db.execute("PRAGMA trusted_schema=OFF")
        if db.execute("PRAGMA integrity_check(1)").fetchall() != [("ok",)]:
            raise ValueError("SQLite integrity check failed")
        tables = {row[0] for row in db.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        for table, required in _CORE_COLUMNS.items():
            if table not in tables:
                raise ValueError("Missing core journal table")
            columns = {row[1] for row in db.execute(f"PRAGMA table_info({table})")}
            if not required <= columns:
                raise ValueError("Missing core journal columns")
        if db.execute("PRAGMA foreign_key_check").fetchone() is not None:
            raise ValueError("Declared foreign key violation")

    return {
        "export_integrity_verified": True,
        "core_schema_verified": True,
        "declared_foreign_keys_verified": True,
        "broker_reconciliation_verified": False,
        "execution_readiness_verified": False,
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description="Verify a private, offline SQLite export")
    parser.add_argument("export", type=Path)
    args = parser.parse_args(argv)
    try:
        report = verify_export(args.export)
    except (OSError, ValueError, sqlite3.Error):
        print(json.dumps({
            "error": "recovery_export_invalid",
            "export_integrity_verified": False,
            "core_schema_verified": False,
            "declared_foreign_keys_verified": False,
            "broker_reconciliation_verified": False,
            "execution_readiness_verified": False,
        }))
        return 1
    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
