import json
import tempfile
import threading
import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

from runtime.credentials import (
    CredentialMetadataRepository, CredentialRejected, CredentialUseV1,
    FakeOAuthCallback, MockOAuthFlow, MockOAuthSessionStore, MockSecretStore,
    PersistentCredentialBroker,
)
from runtime.credentials.oauth_mock import _challenge
from runtime.database.connection import connect, init_db, require_schema
from runtime.tool_adapters.calendar_brokered import CALENDAR_READ_SCOPE


NOW = datetime(2026, 9, 23, tzinfo=timezone.utc)


class OAuthMockFlowTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / "state.sqlite3"
        self.db = connect(self.path)
        init_db(self.db)
        self.now = NOW
        self.store = MockSecretStore()
        self.sessions = MockOAuthSessionStore()
        self.repo = CredentialMetadataRepository(self.db)
        self.broker, self.flow = self.make_flow(self.repo, self.store, self.sessions)

    def tearDown(self):
        self.db.close()
        self.temp.cleanup()

    def make_flow(self, repo, store, sessions):
        broker = PersistentCredentialBroker(
            repo, store,
            lambda grant, user, account, resource: (grant, user, account, resource) ==
            ("grant-1", "user-1", "account-1", "calendar-1"),
            clock=lambda: self.now,
        )
        return broker, MockOAuthFlow(broker, repo, store, sessions)

    def begin(self):
        return self.flow.create_attempt(
            local_user_ref="user-1", client_binding_ref="mock-client",
            expected_account_ref="account-1", requested_scopes=(CALENDAR_READ_SCOPE,),
        )

    def callback(self, request):
        return FakeOAuthCallback(
            request.attempt_ref, request.state, "mock-code", request.nonce,
            "account-1", (CALENDAR_READ_SCOPE,), self.now + timedelta(hours=1),
        )

    @staticmethod
    def use(ref):
        return CredentialUseV1(
            credential_ref=ref, local_user_ref="user-1", account_ref="account-1",
            provider="google", client_binding_ref="mock-client",
            provider_binding_ref="google-calendar-events-list/v3",
            required_scopes=(CALENDAR_READ_SCOPE,), resource_ref="calendar-1",
            tool_call_id="call-1", grant_ref="grant-1",
            deadline_at=NOW + timedelta(minutes=10),
        )

    def test_normal_flow_one_time_claim_and_activation(self):
        request = self.begin()
        pending = self.repo.read_attempt(request.attempt_ref)
        self.assertEqual("pending", pending.status)
        self.assertEqual((CALENDAR_READ_SCOPE,), pending.requested_scopes)
        self.assertEqual(request.code_challenge,
                         _challenge(self.sessions.get(request.attempt_ref).verifier))
        self.assertNotEqual(request.state, request.nonce)
        with self.assertRaises(CredentialRejected) as denied:
            self.broker.activate_verified(request.attempt_ref, "unverified-ref")
        self.assertEqual("activation_denied", denied.exception.code)

        credential = self.flow.handle_callback(self.callback(request), local_user_ref="user-1")
        self.assertEqual("active", credential.status)
        self.assertEqual(2, credential.binding_revision)
        self.assertEqual("consumed", self.repo.read_attempt(request.attempt_ref).status)
        self.assertEqual(credential.credential_ref,
                         self.repo.read_attempt(request.attempt_ref).bound_credential_ref)
        self.assertIsNone(self.sessions.get(request.attempt_ref))
        self.assertTrue(self.store.contains(credential.credential_ref))
        self.assertTrue(self.broker.validate(self.use(credential.credential_ref)).valid)
        self.assertEqual(2, self.broker.acquire(self.use(credential.credential_ref)).binding_revision)
        columns = {row[1] for row in self.db.execute("PRAGMA table_info(credential_metadata)")}
        self.assertFalse(columns & {"token", "access_token", "refresh_token", "code", "state"})
        row = self.db.execute("SELECT * FROM credential_authorization_attempts").fetchone()
        self.assertNotIn(request.state, json.dumps(dict(row)))
        self.assertNotIn(request.nonce, json.dumps(dict(row)))

    def test_state_mismatch_leaves_attempt_pending_for_valid_callback(self):
        request = self.begin()
        with self.assertRaises(CredentialRejected) as caught:
            self.flow.handle_callback(replace(self.callback(request), state="wrong"),
                                      local_user_ref="user-1")
        self.assertEqual("state_mismatch", caught.exception.code)
        self.assertEqual("pending", self.repo.read_attempt(request.attempt_ref).status)
        self.assertEqual("active", self.flow.handle_callback(
            self.callback(request), local_user_ref="user-1").status)

    def test_wrong_local_user_cannot_claim_attempt(self):
        request = self.begin()
        with self.assertRaises(CredentialRejected) as caught:
            self.flow.handle_callback(self.callback(request), local_user_ref="user-2")
        self.assertEqual("binding_mismatch", caught.exception.code)
        self.assertEqual("pending", self.repo.read_attempt(request.attempt_ref).status)

    def test_replayed_callback_does_not_create_second_credential(self):
        request = self.begin()
        self.flow.handle_callback(self.callback(request), local_user_ref="user-1")
        with self.assertRaises(CredentialRejected) as caught:
            self.flow.handle_callback(self.callback(request), local_user_ref="user-1")
        self.assertEqual("attempt_replayed", caught.exception.code)
        self.assertEqual(1, self.db.execute(
            "SELECT COUNT(*) FROM credential_metadata").fetchone()[0])

    def test_expired_attempt_is_persisted_and_cannot_activate(self):
        request = self.begin()
        self.now += timedelta(minutes=5)
        with self.assertRaises(CredentialRejected) as caught:
            self.flow.handle_callback(self.callback(request), local_user_ref="user-1")
        self.assertEqual("attempt_expired", caught.exception.code)
        self.assertEqual("expired", self.repo.read_attempt(request.attempt_ref).status)
        self.assertEqual(0, self.db.execute("SELECT COUNT(*) FROM credential_metadata").fetchone()[0])

    def test_wrong_account_and_insufficient_scope_are_terminal(self):
        for change, code in (
            ({"account_ref": "account-2"}, "account_mismatch"),
            ({"granted_scopes": ("openid",)}, "insufficient_scope"),
        ):
            with self.subTest(code=code):
                request = self.begin()
                with self.assertRaises(CredentialRejected) as caught:
                    self.flow.handle_callback(replace(self.callback(request), **change),
                                              local_user_ref="user-1")
                self.assertEqual(code, caught.exception.code)
                self.assertEqual("failed", self.repo.read_attempt(request.attempt_ref).status)
                self.assertEqual(0, self.db.execute(
                    "SELECT COUNT(*) FROM credential_metadata").fetchone()[0])

    def test_nonce_mismatch_and_extra_scope_fail_closed(self):
        for change, code in (
            ({"nonce": "wrong"}, "nonce_mismatch"),
            ({"granted_scopes": (CALENDAR_READ_SCOPE, "gmail.readonly")}, "scope_mismatch"),
        ):
            request = self.begin()
            with self.assertRaises(CredentialRejected) as caught:
                self.flow.handle_callback(replace(self.callback(request), **change),
                                          local_user_ref="user-1")
            self.assertEqual(code, caught.exception.code)
            self.assertEqual("failed", self.repo.read_attempt(request.attempt_ref).status)

    def test_secret_failure_leaves_disabled_metadata_and_failed_attempt(self):
        class FailingStore(MockSecretStore):
            def add(self, credential_ref):
                raise RuntimeError("mock store unavailable")

        store = FailingStore()
        _, flow = self.make_flow(self.repo, store, self.sessions)
        request = flow.create_attempt(
            local_user_ref="user-1", client_binding_ref="mock-client",
            expected_account_ref="account-1", requested_scopes=(CALENDAR_READ_SCOPE,),
        )
        with self.assertRaises(CredentialRejected) as caught:
            flow.handle_callback(self.callback(request), local_user_ref="user-1")
        self.assertEqual("mock_oauth_unavailable", caught.exception.code)
        self.assertEqual("failed", self.repo.read_attempt(request.attempt_ref).status)
        self.assertEqual("disabled", self.db.execute(
            "SELECT status FROM credential_metadata").fetchone()[0])

    def test_revision_cas_prevents_activation_after_concurrent_transition(self):
        class RacingStore(MockSecretStore):
            def add(inner, credential_ref):
                super().add(credential_ref)
                self.repo.update_status(credential_ref, 1, "revoking", self.now)

        store = RacingStore()
        _, flow = self.make_flow(self.repo, store, self.sessions)
        request = flow.create_attempt(
            local_user_ref="user-1", client_binding_ref="mock-client",
            expected_account_ref="account-1", requested_scopes=(CALENDAR_READ_SCOPE,),
        )
        with self.assertRaises(CredentialRejected) as caught:
            flow.handle_callback(self.callback(request), local_user_ref="user-1")
        self.assertEqual("binding_revision_mismatch", caught.exception.code)
        self.assertEqual("failed", self.repo.read_attempt(request.attempt_ref).status)
        self.assertEqual("revoking", self.db.execute(
            "SELECT status FROM credential_metadata").fetchone()[0])
        self.assertFalse(store.contains(self.db.execute(
            "SELECT credential_ref FROM credential_metadata").fetchone()[0]))

    def test_concurrent_callbacks_only_one_can_claim(self):
        request = self.begin()
        callback = self.callback(request)
        barrier = threading.Barrier(2)
        results = []
        lock = threading.Lock()

        def worker():
            db = connect(self.path)
            try:
                repo = CredentialMetadataRepository(db)
                _, flow = self.make_flow(repo, self.store, self.sessions)
                barrier.wait()
                try:
                    result = flow.handle_callback(callback, local_user_ref="user-1").status
                except CredentialRejected as exc:
                    result = exc.code
                with lock:
                    results.append(result)
            finally:
                db.close()

        threads = [threading.Thread(target=worker) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)
        self.assertTrue(all(not thread.is_alive() for thread in threads))
        self.assertEqual(1, results.count("active"))
        self.assertEqual(2, len(results))
        self.assertEqual(1, self.db.execute(
            "SELECT COUNT(*) FROM credential_metadata WHERE status='active'").fetchone()[0])

    def test_restart_drops_pending_session_and_fails_closed(self):
        request = self.begin()
        self.db.close()
        self.db = connect(self.path)
        require_schema(self.db)
        repo = CredentialMetadataRepository(self.db)
        _, restarted = self.make_flow(repo, MockSecretStore(), MockOAuthSessionStore())
        with self.assertRaises(CredentialRejected) as caught:
            restarted.handle_callback(self.callback(request), local_user_ref="user-1")
        self.assertEqual("attempt_unavailable", caught.exception.code)
        self.assertEqual("pending", repo.read_attempt(request.attempt_ref).status)
        self.now += timedelta(minutes=5)
        self.assertEqual("attempt_expired", repo.claim_attempt(request.attempt_ref, self.now))
        self.assertEqual("expired", repo.read_attempt(request.attempt_ref).status)

    def test_restart_after_claim_cannot_redeem_consumed_attempt(self):
        request = self.begin()
        self.assertEqual("claimed", self.repo.claim_attempt(request.attempt_ref, self.now))
        self.db.close()
        self.db = connect(self.path)
        repo = CredentialMetadataRepository(self.db)
        _, restarted = self.make_flow(repo, MockSecretStore(), MockOAuthSessionStore())
        with self.assertRaises(CredentialRejected) as caught:
            restarted.handle_callback(self.callback(request), local_user_ref="user-1")
        self.assertEqual("attempt_replayed", caught.exception.code)
        self.assertIsNone(repo.read_attempt(request.attempt_ref).bound_credential_ref)
        self.assertEqual(0, self.db.execute("SELECT COUNT(*) FROM credential_metadata").fetchone()[0])

    def test_scope_request_is_calendar_read_only(self):
        with self.assertRaises(ValueError):
            self.flow.create_attempt(
                local_user_ref="user-1", client_binding_ref="mock-client",
                expected_account_ref="account-1",
                requested_scopes=(CALENDAR_READ_SCOPE, "gmail.readonly"),
            )
        request = self.flow.create_attempt(
            local_user_ref="user-1", client_binding_ref="mock-client",
            expected_account_ref="account-1",
            requested_scopes=(CALENDAR_READ_SCOPE, "openid"),
        )
        callback = replace(self.callback(request), granted_scopes=(CALENDAR_READ_SCOPE, "openid"))
        self.assertEqual("active", self.flow.handle_callback(
            callback, local_user_ref="user-1").status)


if __name__ == "__main__":
    unittest.main()
