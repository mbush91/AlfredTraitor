"""Operator-only, offline database backup. Does not initialize the trading runtime."""
import argparse
import os
import sqlite3
import tempfile
import time
from contextlib import closing
from pathlib import Path


def backup_database(source: Path, destination: Path) -> None:
    source, destination = Path(source), Path(destination)
    if not source.is_file():
        raise FileNotFoundError(source)
    for path in (destination, Path(str(destination) + "-wal"),
                 Path(str(destination) + "-shm"), Path(str(destination) + "-journal")):
        if os.path.lexists(path):
            raise FileExistsError(path)

    # Same directory enables atomic, non-replacing publication with a hard link.
    fd, name = tempfile.mkstemp(prefix=".alfred-backup-", dir=destination.parent)
    os.close(fd)
    temporary = Path(name)
    try:
        deadline = time.monotonic() + 60

        def progress(status, remaining, total):
            if time.monotonic() > deadline:
                raise TimeoutError("SQLite backup exceeded 60 seconds")

        uri = source.resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=5)) as original:
            with closing(sqlite3.connect(temporary, timeout=5)) as copy:
                original.backup(copy, pages=128, progress=progress, sleep=0.1)
                # Produce a standalone database, never a WAL-dependent copy.
                if copy.execute("PRAGMA journal_mode=DELETE").fetchone()[0] != "delete":
                    raise sqlite3.DatabaseError("Could not finalize backup")
                if copy.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                    raise sqlite3.DatabaseError("Backup integrity check failed")
                if not copy.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='decisions'"
                ).fetchone():
                    raise ValueError("Not an AlfredTraitor database")
        with temporary.open("rb") as stream:
            os.fsync(stream.fileno())
        # Unlike replace/rename, link cannot clobber an existing destination.
        os.link(temporary, destination)
        directory = os.open(destination.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        temporary.unlink(missing_ok=True)
        for suffix in ("-wal", "-shm", "-journal"):
            Path(str(temporary) + suffix).unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description="Create a consistent SQLite backup")
    parser.add_argument("source", type=Path)
    parser.add_argument("destination", type=Path)
    args = parser.parse_args()
    backup_database(args.source, args.destination)
    print("Backup created and integrity checked.")


if __name__ == "__main__":
    main()
