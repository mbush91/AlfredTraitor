"""Opt-in local storage capability check, never opening the production journal."""
import json
import os
import sqlite3
import stat
import tempfile
from contextlib import closing
from pathlib import Path

from alfred.preflight import DeploymentConfig
from alfred.scheduler_lock import SchedulerBusy, SchedulerLock


def probe_storage(database):
    database = Path(database)
    # Inspect the actual target without following a final-component symlink.
    try:
        metadata = database.lstat()
    except FileNotFoundError:
        exists = False
    else:
        exists = True
        if (not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1
                or not os.access(database, os.R_OK | os.W_OK, effective_ids=True)):
            raise OSError("Unsafe or inaccessible journal target")

    # Deliberately require the volume directory to exist; do not provision it.
    parent = database.parent.resolve(strict=True)
    if not parent.is_dir():
        raise OSError("Journal parent is not a directory")
    with tempfile.TemporaryDirectory(prefix=".alfred-storage-check-", dir=parent) as directory:
        scratch = Path(directory) / "scratch.db"
        with SchedulerLock(scratch):
            try:
                with SchedulerLock(scratch):
                    raise OSError("Exclusive scheduler lock not enforced")
            except SchedulerBusy:
                pass
            with closing(sqlite3.connect(scratch, timeout=5)) as writer:
                if writer.execute("PRAGMA journal_mode=WAL").fetchone() != ("wal",):
                    raise sqlite3.DatabaseError("WAL unavailable")
                writer.execute("PRAGMA synchronous=FULL")
                with writer:
                    writer.execute("CREATE TABLE probe (value INTEGER NOT NULL)")
                    writer.execute("INSERT INTO probe VALUES (1)")
                with closing(sqlite3.connect(scratch.as_uri() + "?mode=ro",
                                             uri=True, timeout=5)) as reader:
                    if reader.execute("SELECT value FROM probe").fetchall() != [(1,)]:
                        raise sqlite3.DatabaseError("Committed read failed")
                    if reader.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
                        raise sqlite3.DatabaseError("Scratch integrity check failed")
        # Confirm release without replacing the lock file.
        with SchedulerLock(scratch):
            pass
    return {
        "scratch_storage_verified": True,
        "target_database_exists": exists,
        "target_database_integrity_verified": False,
        "provider_connectivity_verified": False,
        "execution_readiness_verified": False,
    }


def main():
    try:
        config = DeploymentConfig.from_env()
        report = probe_storage(config.settings.database_path)
    except (OSError, ValueError, TypeError, OverflowError, sqlite3.Error, SchedulerBusy):
        print(json.dumps({"scratch_storage_verified": False,
                          "error": "storage_probe_failed",
                          "target_database_integrity_verified": False,
                          "provider_connectivity_verified": False,
                          "execution_readiness_verified": False}))
        return 1
    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
