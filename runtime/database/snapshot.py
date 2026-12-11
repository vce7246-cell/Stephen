"""Create a standalone Stephen database snapshot without modifying the source."""

import os
import sqlite3
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory


def _require_unused(destination: Path) -> None:
    for suffix in ("", "-wal", "-shm", "-journal"):
        candidate = Path(str(destination) + suffix)
        if os.path.lexists(candidate):
            raise FileExistsError(f"snapshot destination already in use: {candidate}")


def snapshot_db(source: Path, destination: Path) -> None:
    uri = source.resolve(strict=True).as_uri() + "?mode=ro"
    _require_unused(destination)
    # Stage on the same volume. A failed or interrupted backup must never appear
    # under the name that the operator will use for rollback.
    with TemporaryDirectory(prefix=".stephen-snapshot-", dir=destination.parent) as staging:
        copy = Path(staging) / "snapshot.sqlite3"
        copy.touch(mode=0o600, exist_ok=False)
        with closing(sqlite3.connect(uri, uri=True)) as reader, closing(sqlite3.connect(copy)) as writer:
            reader.backup(writer)
            writer.execute("PRAGMA journal_mode=DELETE")
            if not writer.execute("SELECT 1 FROM schema_migrations LIMIT 1").fetchone():
                raise ValueError("snapshot source has no recorded Stephen migrations")
            if writer.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                raise ValueError("snapshot failed database integrity check")
            if writer.execute("PRAGMA foreign_key_check").fetchone():
                raise ValueError("snapshot failed foreign key check")
        _require_unused(destination)
        if os.name == "nt":
            copy.rename(destination)  # Windows rename rejects an existing destination.
        else:
            os.link(copy, destination)  # Atomic publication without replacing a file.
