import hashlib
import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from threading import Barrier
from unittest.mock import patch

from runtime.database import connection


class ReleaseMigrationTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.path = self.root / "stephen.sqlite3"
        self.db = connection.connect(self.path)
        self.addCleanup(self.db.close)
        self.files = connection._files()

    def initialize(self, files):
        with patch.object(connection, "_files", return_value=files):
            connection.init_db(self.db)
        self.db.execute("INSERT INTO harness_sessions VALUES ('s','owner','before upgrade')")
        self.db.execute("INSERT INTO harness_tasks VALUES ('t','s',NULL,'waiting_input','{}','now')")
        self.db.execute("""INSERT INTO approval_requests VALUES
            ('a','owner','s','t','fixture','{}','hash','review','pending','not_started','now','later',NULL,NULL,NULL)""")

    def tui_source(self):
        self.initialize([p for p in self.files if p.name[:4] <= "0047" or p.name[:4] in {"0063", "0064"}])
        self.db.execute("INSERT INTO tui_sessions VALUES ('s')")

    def assert_upgrade(self, count, first_missing):
        ledger = dict(self.db.execute("SELECT version,checksum FROM schema_migrations"))
        self.assertEqual(count, len(ledger))
        connection.init_db(self.db)
        connection.require_schema(self.db)
        connection.init_db(self.db)
        applied = dict(self.db.execute("SELECT version,checksum FROM schema_migrations"))
        self.assertEqual(ledger, {k: applied[k] for k in ledger})
        backup_path = self.root / f"stephen.sqlite3.pre-{first_missing}.bak"
        with closing(sqlite3.connect(backup_path)) as before:
            self.assertEqual(ledger, dict(before.execute("SELECT version,checksum FROM schema_migrations")))
            for table in ("harness_sessions", "harness_tasks", "approval_requests"):
                self.assertEqual(before.execute(f"SELECT * FROM {table}").fetchall(),
                                 [tuple(row) for row in self.db.execute(f"SELECT * FROM {table}")])
        self.assertEqual("ok", self.db.execute("PRAGMA integrity_check").fetchone()[0])
        self.assertIsNone(self.db.execute("PRAGMA foreign_key_check").fetchone())

    def test_tui_50_preserves_signed_checksums_and_history(self):
        self.tui_source()
        first = self.files[0]
        crlf = first.read_bytes().replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")
        self.db.execute("UPDATE schema_migrations SET checksum=? WHERE version=?",
                        (hashlib.sha256(crlf).hexdigest(), first.stem))
        self.assert_upgrade(50, "0048_goal_completion_gate")
        self.assertEqual("s", self.db.execute("SELECT session_id FROM tui_sessions").fetchone()[0])

    def test_task_61_preserves_deployed_mixed_checksum(self):
        self.initialize([p for p in self.files if p.name[:4] <= "0061"])
        # Exact hash in the single-Task acceptance database, with mixed endings.
        self.db.execute("UPDATE schema_migrations SET checksum=? WHERE version='0012_personal_goals'",
                        ("51d62681bab9da4ef85ae29a9a00c99b26b8869832327f3ee26d48e336831270",))
        self.assert_upgrade(61, "0062_personal_gmail_subscription_metering")

    def test_briefing_64_keeps_later_research_migration(self):
        self.initialize([p for p in self.files if p.name[:4] <= "0064" and p.stem != "0063_tui_sessions"])
        self.assert_upgrade(64, "0063_tui_sessions")

    def test_mid_bridge_failure_rolls_back_and_retries_using_unchanged_backup(self):
        self.tui_source()
        ledger = dict(self.db.execute("SELECT version,checksum FROM schema_migrations"))
        validate = connection._validate

        def fail_on_third(db, before, version):
            if version == "0050_goal_followup_feedback":
                raise RuntimeError("injected error")
            validate(db, before, version)

        with patch.object(connection, "_validate", side_effect=fail_on_third):
            with self.assertRaisesRegex(RuntimeError, "injected error"):
                connection.init_db(self.db)
        self.assertEqual(ledger, dict(self.db.execute("SELECT version,checksum FROM schema_migrations")))
        self.assertIsNone(self.db.execute("SELECT 1 FROM sqlite_master WHERE name='goal_task_milestones'").fetchone())
        backup = self.root / "stephen.sqlite3.pre-0048_goal_completion_gate.bak"
        original = backup.read_bytes()
        connection.init_db(self.db)
        connection.require_schema(self.db)
        self.assertEqual(original, backup.read_bytes())

    def test_reject_unpublished_gap_unknown_version_and_tampered_checksum(self):
        connection.init_db(self.db)
        for statement, message in (
            ("DELETE FROM schema_migrations WHERE version='0058_project_task_model_budgets'", "gap"),
            ("INSERT INTO schema_migrations VALUES ('0099_unknown','hash','now')", "unknown migration"),
            ("UPDATE schema_migrations SET checksum='incorrect' WHERE version='0001_runtime_core'", "checksum mismatch"),
        ):
            with self.subTest(message=message):
                with closing(connection.connect(":memory:")) as trial:
                    self.db.backup(trial)
                    trial.execute(statement)
                    with self.assertRaisesRegex(RuntimeError, message):
                        connection.init_db(trial)

    def test_overlapping_upgrades_leave_one_complete_ledger_and_backup(self):
        self.tui_source()
        gate = Barrier(2)

        def upgrade():
            with closing(connection.connect(self.path)) as db:
                gate.wait(timeout=5)
                try:
                    connection.init_db(db)
                except RuntimeError as exc:
                    if "changed concurrently" not in str(exc):
                        raise
                    connection.init_db(db)
                connection.require_schema(db)

        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(upgrade) for _ in range(2)]
            for future in futures:
                future.result(timeout=15)
        for version, count in (("0048_goal_completion_gate", 50), ("0065_daily_task_context", 65)):
            with closing(sqlite3.connect(self.root / f"stephen.sqlite3.pre-{version}.bak")) as backup:
                self.assertEqual(count, backup.execute("SELECT count(*) FROM schema_migrations").fetchone()[0])
        self.assertEqual(2, len(list(self.root.glob("*.bak"))))
