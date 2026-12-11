"""Local wiring for the existing desktop OAuth and Calendar capability."""

import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from runtime.calendar.google_connect import client_binding_ref
from runtime.conversation.wecom import WeComConfig
from runtime.conversation.wecom_dev import _calendar_capability, create_app
from runtime.credentials.contracts import CredentialMetadataV1
from runtime.credentials.google_oauth import CALENDAR_SCOPE, OIDC_SCOPE
from runtime.credentials.repository import CredentialMetadataRepository
from runtime.database.connection import connect, init_db
from runtime.tool_adapters.google_calendar import GOOGLE_BINDING


class Store:
    def has(self, ref, revision):
        return ref in {"credential", "credential-new"} and revision == 2

    def refresh_token(self, ref, revision):
        if not self.has(ref, revision):
            raise ValueError("unknown credential")
        return "fake-refresh"


class LocalCalendarTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db = connect(Path(self.temp.name) / "state.db")
        init_db(self.db)
        self.now = datetime.now(timezone.utc)
        CredentialMetadataRepository(self.db).create(CredentialMetadataV1(
            "credential", "google", "user", "google-sub", client_binding_ref("client-id"),
            GOOGLE_BINDING, (CALENDAR_SCOPE, OIDC_SCOPE), "active",
            self.now + timedelta(hours=1), None, 2, self.now, self.now))
        stamp = self.now.isoformat(timespec="seconds")
        self.db.execute(
            """INSERT INTO automation_grants
               (grant_id,workflow_id,user_ref,scope_json,notification_scope_json,timezone,
                status,valid_from_at,expires_at,confirmed_at,created_at,updated_at)
               VALUES (?,?,?,?,?,?,'active',?,?,?,?,?)""",
            ("calendar-grant", "daily-calendar-briefing", "user",
             json.dumps({"version": 1, "capabilities": ["calendar-read"],
                         "accounts": ["google-sub"], "calendars": ["primary"]}),
             json.dumps({"version": 1, "channels": []}), "Asia/Shanghai",
             (self.now - timedelta(minutes=1)).isoformat(timespec="seconds"),
             (self.now + timedelta(hours=1)).isoformat(timespec="seconds"),
             stamp, stamp, stamp))

    def tearDown(self):
        self.db.close()
        self.temp.cleanup()

    def test_binds_one_active_credential_to_primary_calendar_and_grant(self):
        with patch("runtime.conversation.wecom_dev.WindowsDPAPISecretStore", return_value=Store()):
            capability = _calendar_capability(self.db, "user", "calendar-grant", "client-id")
        self.assertEqual("google-sub", capability.connection.account_ref)
        self.assertEqual("primary", capability.connection.google_calendar_id)
        self.assertTrue(capability.grant_checker.active_for(
            "calendar-grant", "user", "google-sub", "primary"))

    def test_rejects_wrong_client_or_unapproved_calendar(self):
        with patch("runtime.conversation.wecom_dev.WindowsDPAPISecretStore", return_value=Store()):
            with self.assertRaisesRegex(ValueError, "one active Google Calendar credential"):
                _calendar_capability(self.db, "user", "calendar-grant", "other-client")
            self.db.execute(
                "UPDATE automation_grants SET scope_json=? WHERE grant_id='calendar-grant'",
                (json.dumps({"version": 1, "capabilities": ["calendar-read"],
                             "accounts": ["google-sub"], "calendars": ["other"]}),))
            with self.assertRaisesRegex(ValueError, "active Calendar Grant"):
                _calendar_capability(self.db, "user", "calendar-grant", "client-id")

    def test_reauthorization_selects_latest_same_account_but_rejects_other_account(self):
        CredentialMetadataRepository(self.db).create(CredentialMetadataV1(
            "credential-new", "google", "user", "google-sub", client_binding_ref("client-id"),
            GOOGLE_BINDING, (CALENDAR_SCOPE, OIDC_SCOPE), "active",
            self.now + timedelta(hours=1), None, 2,
            self.now + timedelta(seconds=1), self.now + timedelta(seconds=1)))
        with patch("runtime.conversation.wecom_dev.WindowsDPAPISecretStore", return_value=Store()):
            capability = _calendar_capability(self.db, "user", "calendar-grant", "client-id")
        self.assertEqual("credential-new", capability.connection.credential_ref)
        self.db.execute("UPDATE credential_metadata SET account_ref='other-account' WHERE credential_ref='credential-new'")
        with patch("runtime.conversation.wecom_dev.WindowsDPAPISecretStore", return_value=Store()):
            with self.assertRaisesRegex(ValueError, "one active Google Calendar credential"):
                _calendar_capability(self.db, "user", "calendar-grant", "client-id")

    def test_wecom_gateway_registers_only_approved_calendar(self):
        class Model:
            def complete_plan(self, context):
                raise AssertionError("planning not expected during wiring test")

        config = WeComConfig("corp", 42, os.urandom(16).hex(),
                             "a" * 43, "secret", {"member": "user"})
        path = self.db.execute("PRAGMA database_list").fetchone()["file"]
        with patch("runtime.conversation.wecom_dev.WindowsDPAPISecretStore", return_value=Store()), \
             patch("runtime.conversation.wecom_dev.WeComConfig.from_environment",
                   return_value=config), \
             patch("runtime.conversation.wecom_dev.model_client", return_value=Model()), \
             patch.dict(os.environ, {"GOOGLE_OAUTH_CLIENT_ID": "client-id"}):
            _, service = create_app(Path(path), None, "calendar-grant")
            gateway = service.gateway_factory()
        try:
            self.assertEqual(["calendar.read"], list(gateway.agent.harness._bindings))
        finally:
            gateway.agent.harness.store.db.close()


if __name__ == "__main__":
    unittest.main()
