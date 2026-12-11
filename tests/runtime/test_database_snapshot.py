import sqlite3
import subprocess
import sys
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

from runtime.database.snapshot import snapshot_db


class DatabaseSnapshotTests(unittest.TestCase):
    def test_cli_copies_committed_wal_and_restores_to_a_new_path(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            source, backup, restored = (root / name for name in ("live.sqlite3", "before.bak", "restored.sqlite3"))
            with closing(sqlite3.connect(source)) as writer:
                writer.execute("PRAGMA journal_mode=WAL")
                writer.execute("PRAGMA wal_autocheckpoint=0")
                writer.execute("CREATE TABLE schema_migrations(version TEXT PRIMARY KEY)")
                writer.execute("INSERT INTO schema_migrations VALUES ('historical')")
                writer.execute("CREATE TABLE notes(body TEXT)")
                writer.commit()
                writer.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                writer.execute("INSERT INTO notes VALUES ('committed')")
                writer.commit()
                writer.execute("INSERT INTO notes VALUES ('in progress')")
                self.assertGreater(Path(str(source) + "-wal").stat().st_size, 0)
                for original, target in ((source, backup), (backup, restored)):
                    subprocess.run([sys.executable, "-m", "runtime", "--db", str(original),
                                    "snapshot-db", "--to", str(target)], check=True, capture_output=True)
                with closing(sqlite3.connect(restored.as_uri() + "?mode=ro", uri=True)) as db:
                    self.assertEqual([("committed",)], db.execute("SELECT body FROM notes").fetchall())
                    self.assertEqual("historical", db.execute("SELECT version FROM schema_migrations").fetchone()[0])
                    self.assertEqual("delete", db.execute("PRAGMA journal_mode").fetchone()[0])

    def test_refuses_existing_destinations_and_sqlite_sidecars(self):
        with TemporaryDirectory() as temp:
            source, destination = Path(temp) / "source", Path(temp) / "target"
            source.touch()
            for suffix in ("", "-wal", "-shm", "-journal"):
                with self.subTest(suffix=suffix):
                    existing = Path(str(destination) + suffix)
                    existing.write_bytes(b"keep")
                    with self.assertRaises(FileExistsError):
                        snapshot_db(source, destination)
                    self.assertEqual(b"keep", existing.read_bytes())
                    existing.unlink()

    def test_invalid_database_leaves_no_snapshot(self):
        with TemporaryDirectory() as temp:
            source, destination = Path(temp) / "source", Path(temp) / "target"
            source.write_bytes(b"not a database")
            with self.assertRaises(sqlite3.DatabaseError):
                snapshot_db(source, destination)
            self.assertEqual([source], list(Path(temp).iterdir()))
