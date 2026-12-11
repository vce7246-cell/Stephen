"""Isolated recovery tests: no production data, Google requests, or processes."""

import json
import sqlite3
import tempfile
import unittest
from contextlib import closing, nullcontext
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock, patch

from runtime.credentials.contracts import CredentialRejected
from runtime.release import recover_google_revision as recovery


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(dir=Path(__file__).parent)
        self.addCleanup(temporary.cleanup)
        self.database = Path(temporary.name) / "synthetic.sqlite3"
        self.schedule = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()
        self.target = recovery.RecoveryTarget(
            self.database.parent, 101, 12345, self.schedule, "test-calendar", "test-gmail",
        )
        (self.database.parent / ".release").mkdir()
        (self.database.parent / ".release" / "managed.json").write_text(json.dumps({
            "runner": {"Id": self.target.runner_pid,
                       "StartTicks": self.target.runner_start_ticks},
        }), encoding="utf-8")
        self.db = sqlite3.connect(self.database, isolation_level=None)
        self.addCleanup(self.db.close)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            CREATE TABLE schedules (next_run_at TEXT, enabled INTEGER);
            CREATE TABLE event_inbox (processing_status TEXT);
            CREATE TABLE workflow_runs (status TEXT);
            CREATE TABLE notification_deliveries (status TEXT);
            CREATE TABLE credential_metadata (
                credential_ref TEXT PRIMARY KEY, binding_revision INTEGER,
                updated_at TEXT, created_at TEXT, provider TEXT, status TEXT,
                local_user_ref TEXT, client_binding_ref TEXT,
                provider_binding_ref TEXT, access_expires_at TEXT);
        """)
        self.db.execute("INSERT INTO schedules VALUES (?,1)", (self.schedule,))
        for name, binding, client_ref in (
            ("calendar", recovery.CALENDAR_BINDING, recovery.client_binding_ref("fake-client")),
            ("gmail", recovery.GMAIL_BINDING, recovery.gmail_client_binding_ref("fake-client")),
        ):
            self.db.execute("INSERT INTO credential_metadata VALUES (?,?,?,?,?,?,?,?,?,?)", (
                name, 4, "prior", "first", "google", "active", "fake-user",
                client_ref, binding, self.schedule,
            ))
        self.store = Mock()
        self.store.has.side_effect = lambda ref, revision: revision == 3
        self.store.refresh_token.return_value = "synthetic-only"
        self.store.refresh_lock.side_effect = lambda ref: nullcontext()

    def targets(self):
        return [("calendar", "calendar", "prior"), ("gmail", "gmail", "prior")]

    def test_preconditions_select_exact_pair_without_writes(self):
        with patch.object(recovery.WeComConfig, "from_environment", return_value=Mock(
                sender_users={"fake-sender": "fake-user"})), patch.dict(
                recovery.os.environ, {"GOOGLE_OAUTH_CLIENT_ID": "fake-client"}):
            user, client, targets = recovery._conditions(self.db, self.database, self.store, self.target)
        self.assertEqual(("fake-user", "fake-client", self.targets()), (user, client, targets))
        self.assertEqual(4, self.db.execute(
            "SELECT binding_revision FROM credential_metadata WHERE credential_ref='calendar'").fetchone()[0])

    def test_missing_current_file_is_required(self):
        self.store.has.side_effect = lambda ref, revision: True
        with patch.object(recovery.WeComConfig, "from_environment", return_value=Mock(
                sender_users={"fake-sender": "fake-user"})), patch.dict(
                recovery.os.environ, {"GOOGLE_OAUTH_CLIENT_ID": "fake-client"}):
            with self.assertRaisesRegex(recovery.RecoveryStopped, "revision_or_file_changed"):
                recovery._conditions(self.db, self.database, self.store, self.target)

    def test_queue_or_schedule_change_blocks(self):
        self.db.execute("INSERT INTO event_inbox VALUES ('pending')")
        with self.assertRaisesRegex(recovery.RecoveryStopped, "queue_not_empty"):
            recovery._conditions(self.db, self.database, self.store, self.target)
        self.db.execute("DELETE FROM event_inbox")
        self.db.execute("UPDATE schedules SET next_run_at='2000-01-01T00:00:00+00:00'")
        with self.assertRaisesRegex(recovery.RecoveryStopped, "schedule_changed_or_due"):
            recovery._conditions(self.db, self.database, self.store, self.target)

    def test_pair_rolls_back_atomically_on_concurrent_revision(self):
        self.db.execute("UPDATE credential_metadata SET updated_at='changed' WHERE credential_ref='gmail'")
        with self.assertRaisesRegex(recovery.RecoveryStopped, "concurrent_metadata_change"):
            recovery._restore_metadata(self.db, self.targets(), datetime.now(timezone.utc))
        self.assertEqual([(4,), (4,)], [tuple(row) for row in self.db.execute(
            "SELECT binding_revision FROM credential_metadata ORDER BY credential_ref")])

    def test_restore_forces_refresh_and_backup_is_consistent(self):
        backup = recovery._backup(self.db, self.database)
        recovery._restore_metadata(self.db, self.targets(), datetime.now(timezone.utc))
        with closing(sqlite3.connect(backup)) as snapshot:
            self.assertEqual(2, snapshot.execute(
                "SELECT count(*) FROM credential_metadata WHERE binding_revision=4").fetchone()[0])
        for row in self.db.execute("SELECT binding_revision,access_expires_at FROM credential_metadata"):
            self.assertEqual(3, row[0])
            self.assertLess(datetime.fromisoformat(row[1]), datetime.now(timezone.utc))

    def test_full_recovery_uses_only_injected_fake_refresh(self):
        created = set()
        self.store.has.side_effect = lambda ref, revision: revision == 3 or ref in created

        def fake_refresh(db, user, grant, client, refresh):
            self.assertTrue(refresh)
            ref = "calendar" if "calendar" in grant else "gmail"
            self.assertEqual(3, db.execute(
                "SELECT binding_revision FROM credential_metadata WHERE credential_ref=?",
                (ref,)).fetchone()[0])
            db.execute("UPDATE credential_metadata SET binding_revision=4 WHERE credential_ref=?", (ref,))
            created.add(ref)

        with patch.object(recovery, "load_environment"), patch.object(
                recovery, "WindowsDPAPISecretStore", return_value=self.store), patch.object(
                recovery.WeComConfig, "from_environment", return_value=Mock(
                    sender_users={"fake-sender": "fake-user"})), patch.object(
                recovery, "_calendar_capability", side_effect=fake_refresh), patch.object(
                recovery, "_gmail_capability", side_effect=fake_refresh), patch.dict(
                recovery.os.environ, {"LOCALAPPDATA": str(self.database.parent),
                                      "GOOGLE_OAUTH_CLIENT_ID": "fake-client"}):
            self.assertEqual({"stage": "recovered", "ready": True},
                             recovery.run(self.database, self.target, recover=True))
        self.assertEqual({"calendar", "gmail"}, created)

    def test_refresh_failure_does_not_retry_or_start_runner(self):
        calls = []

        def fail_refresh(db, user, grant, client, refresh):
            calls.append(grant)
            raise CredentialRejected("oauth_rejected:invalid_grant")

        with patch.object(recovery, "load_environment"), patch.object(
                recovery, "WindowsDPAPISecretStore", return_value=self.store), patch.object(
                recovery.WeComConfig, "from_environment", return_value=Mock(
                    sender_users={"fake-sender": "fake-user"})), patch.object(
                recovery, "_calendar_capability", side_effect=fail_refresh), patch.object(
                recovery, "_gmail_capability", side_effect=fail_refresh), patch.dict(
                recovery.os.environ, {"LOCALAPPDATA": str(self.database.parent),
                                      "GOOGLE_OAUTH_CLIENT_ID": "fake-client"}):
            with self.assertRaises(CredentialRejected):
                recovery.run(self.database, self.target, recover=True)
        self.assertEqual([self.target.calendar_grant], calls)
        self.assertEqual(3, self.db.execute(
            "SELECT binding_revision FROM credential_metadata WHERE credential_ref='gmail'").fetchone()[0])

    def test_refresh_lock_failure_leaves_metadata_unchanged_without_backup(self):
        self.store.refresh_lock.side_effect = TimeoutError("synthetic contention")
        with patch.object(recovery, "load_environment"), patch.object(
                recovery, "WindowsDPAPISecretStore", return_value=self.store), patch.object(
                recovery.WeComConfig, "from_environment", return_value=Mock(
                    sender_users={"fake-sender": "fake-user"})), patch.dict(
                recovery.os.environ, {"LOCALAPPDATA": str(self.database.parent),
                                      "GOOGLE_OAUTH_CLIENT_ID": "fake-client"}):
            with self.assertRaises(TimeoutError):
                recovery.run(self.database, self.target, recover=True)
        self.assertEqual(2, self.db.execute(
            "SELECT count(*) FROM credential_metadata WHERE binding_revision=4").fetchone()[0])
        self.assertEqual([], list((self.database.parent / ".release").glob("oauth-recovery-*.sqlite3")))


if __name__ == "__main__":
    unittest.main()
