import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from runtime.credentials import (
    CredentialMetadataRepository, CredentialRejected, CredentialUseV1,
    MockSecretStore, PersistentCredentialBroker,
)
from runtime.database import connection
from runtime.database.connection import connect, init_db, require_schema


NOW = datetime(2026, 9, 23, tzinfo=timezone.utc)
SCOPE = "https://www.googleapis.com/auth/calendar.events.owned.readonly"


class CredentialPersistenceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / "state.sqlite3"
        self.db = None
        self.active = True
        self.store = MockSecretStore()

    def tearDown(self):
        if self.db is not None:
            self.db.close()
        self.temp.cleanup()

    def open_db(self):
        self.db = connect(self.path)
        init_db(self.db)
        return self.db

    def broker(self, store=None):
        return PersistentCredentialBroker(
            CredentialMetadataRepository(self.db), self.store if store is None else store,
            lambda grant, user, account, resource: self.active and
            (grant, user, account, resource) == ("grant-1", "user-1", "account-1", "calendar-1"),
            clock=lambda: NOW,
        )

    def bind(self, broker):
        return broker.bind_mock(
            provider="google", local_user_ref="user-1", account_ref="account-1",
            client_binding_ref="mock-client", provider_binding_ref="calendar-read-mock-v1",
            granted_scopes=(SCOPE,), access_expires_at=NOW + timedelta(hours=1),
        )

    @staticmethod
    def use(ref):
        return CredentialUseV1(
            credential_ref=ref, local_user_ref="user-1", account_ref="account-1",
            provider="google", client_binding_ref="mock-client",
            provider_binding_ref="calendar-read-mock-v1", required_scopes=(SCOPE,),
            resource_ref="calendar-1", tool_call_id="call-1", grant_ref="grant-1",
            deadline_at=NOW + timedelta(minutes=10),
        )

    def test_fresh_migration_creates_empty_metadata_tables_without_backup(self):
        db = self.open_db()
        require_schema(db)
        self.assertEqual(len(connection._files()), db.execute("SELECT COUNT(*) FROM schema_migrations").fetchone()[0])
        for table in ("credential_metadata", "credential_authorization_attempts"):
            self.assertEqual(0, db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
        self.assertEqual([], list(self.path.parent.glob("*.bak")))
        init_db(db)
        self.assertEqual(len(connection._files()), db.execute("SELECT COUNT(*) FROM schema_migrations").fetchone()[0])

    def test_v3_upgrade_keeps_old_backup_and_preserves_existing_rows(self):
        db = connect(self.path)
        self.db = db
        with patch.object(connection, "_files", return_value=connection._files()[:3]):
            init_db(db)
        db.execute("""INSERT INTO automation_grants
            (grant_id,workflow_id,user_ref,scope_json,notification_scope_json,timezone,status,
             valid_from_at,expires_at,confirmed_at,created_at,updated_at)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""", (
            "old-grant", "old-workflow", "user-1", "{}", "{}", "UTC", "active",
            NOW.isoformat(), (NOW + timedelta(days=1)).isoformat(), NOW.isoformat(),
            NOW.isoformat(), NOW.isoformat()))
        old_backup = Path(str(self.path) + ".pre-migration.bak")
        old_backup.write_bytes(b"preserve-existing-backup")
        db.close()
        self.db = None
        self.open_db()
        self.assertEqual(b"preserve-existing-backup", old_backup.read_bytes())
        backup = Path(str(self.path) + ".pre-0004_credential_metadata.bak")
        self.assertTrue(backup.exists())
        with closing(sqlite3.connect(backup)) as snapshot:
            self.assertEqual(3, snapshot.execute(
                "SELECT COUNT(*) FROM schema_migrations").fetchone()[0])
            self.assertEqual(1, snapshot.execute(
                "SELECT COUNT(*) FROM automation_grants").fetchone()[0])
        self.assertEqual(1, self.db.execute(
            "SELECT COUNT(*) FROM automation_grants").fetchone()[0])
        self.assertEqual(0, self.db.execute(
            "SELECT COUNT(*) FROM credential_metadata").fetchone()[0])

    def test_v4_validation_failure_rolls_back_and_retains_backup(self):
        db = connect(self.path)
        self.db = db
        with patch.object(connection, "_files", return_value=connection._files()[:3]):
            init_db(db)
        original = connection._validate

        def fail_v4(database, before, version):
            if version == "0004_credential_metadata":
                raise RuntimeError("injected validation failure")
            return original(database, before, version)

        with patch.object(connection, "_validate", side_effect=fail_v4):
            with self.assertRaisesRegex(RuntimeError, "injected validation failure"):
                init_db(db)
        self.assertTrue(Path(str(self.path) + ".pre-0004_credential_metadata.bak").exists())
        self.assertEqual(3, db.execute("SELECT COUNT(*) FROM schema_migrations").fetchone()[0])
        self.assertIsNone(db.execute(
            "SELECT name FROM sqlite_master WHERE name='credential_metadata'").fetchone())
        db.close()
        self.db = None

    def test_existing_versioned_backup_prevents_overwrite(self):
        db = connect(self.path)
        self.db = db
        with patch.object(connection, "_files", return_value=connection._files()[:3]):
            init_db(db)
        backup = Path(str(self.path) + ".pre-0004_credential_metadata.bak")
        backup.write_bytes(b"do-not-overwrite")
        with self.assertRaisesRegex(RuntimeError, "backup already exists"):
            init_db(db)
        self.assertEqual(b"do-not-overwrite", backup.read_bytes())
        self.assertEqual(3, db.execute("SELECT COUNT(*) FROM schema_migrations").fetchone()[0])
        db.close()
        self.db = None

    def test_create_read_status_and_revision_cas(self):
        self.open_db()
        broker = self.broker()
        metadata = self.bind(broker)
        repo = CredentialMetadataRepository(self.db)
        self.assertEqual(metadata, repo.read(metadata.credential_ref))
        self.assertIsNone(repo.read("missing"))
        with self.assertRaises(sqlite3.IntegrityError):
            repo.create(metadata)
        row = self.db.execute("SELECT * FROM credential_metadata WHERE credential_ref=?",
                              (metadata.credential_ref,)).fetchone()
        self.assertEqual([SCOPE], json.loads(row["granted_scopes_json"]))
        self.assertFalse(set(row.keys()) & {"access_token", "refresh_token", "secret"})
        lease = broker.acquire(self.use(metadata.credential_ref))
        self.assertTrue(repo.cas_revision_update(metadata.credential_ref, 1,
                                                 NOW + timedelta(hours=2), NOW))
        self.assertFalse(repo.cas_revision_update(metadata.credential_ref, 1,
                                                  NOW + timedelta(hours=2), NOW))
        self.assertEqual("binding_revision_mismatch", broker.validate_lease(
            lease, self.use(metadata.credential_ref)).reason_code)
        self.assertFalse(repo.update_status(metadata.credential_ref, 1, "disabled", NOW))
        self.assertTrue(repo.update_status(metadata.credential_ref, 2, "disabled", NOW))
        self.assertEqual("disabled", repo.read(metadata.credential_ref).status)
        self.assertFalse(repo.update_status(metadata.credential_ref, 3, "active", NOW))

    def test_revoke_is_local_pending_and_survives_restart(self):
        self.open_db()
        broker = self.broker()
        metadata = self.bind(broker)
        lease = broker.acquire(self.use(metadata.credential_ref))
        with self.assertRaises(CredentialRejected):
            broker.revoke(metadata.credential_ref, "another-user", "disconnect")
        receipt = broker.revoke(metadata.credential_ref, "user-1", "disconnect")
        self.assertEqual("unknown", receipt.remote_status)
        self.assertEqual("revocation_pending", broker.describe(metadata.credential_ref).status)
        self.assertFalse(self.store.contains(metadata.credential_ref))
        self.assertFalse(broker.validate_lease(lease, self.use(metadata.credential_ref)).valid)
        self.assertTrue(broker.revoke(metadata.credential_ref, "user-1", "disconnect").local_disabled)
        self.db.close()
        self.db = connect(self.path)
        require_schema(self.db)
        restarted = self.broker()
        self.assertEqual("revocation_pending", restarted.describe(metadata.credential_ref).status)
        with self.assertRaises(CredentialRejected):
            restarted.acquire(self.use(metadata.credential_ref))

    def test_restart_metadata_recovers_but_missing_mock_secret_denies(self):
        self.open_db()
        broker = self.broker()
        metadata = self.bind(broker)
        self.db.close()
        self.db = connect(self.path)
        require_schema(self.db)
        restarted = self.broker(store=MockSecretStore())
        self.assertEqual(metadata, restarted.describe(metadata.credential_ref))
        self.assertEqual("credential_unavailable", restarted.validate(
            self.use(metadata.credential_ref)).reason_code)
        with self.assertRaises(CredentialRejected):
            restarted.acquire(self.use(metadata.credential_ref))
        self.assertTrue(self.broker().validate(self.use(metadata.credential_ref)).valid)


if __name__ == "__main__":
    unittest.main()


