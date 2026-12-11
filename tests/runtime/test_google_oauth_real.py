"""Offline protocol tests: no Google endpoints or real credentials."""

import json
import base64
from contextlib import contextmanager
import io
import os
import subprocess
import threading
import tempfile
import unittest
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

from runtime.credentials.contracts import CredentialRejected, CredentialUseV1
from runtime.credentials.google_oauth import (
    CALENDAR_SCOPE, CALENDAR_WRITE_BINDING, CALENDAR_WRITE_SCOPE, OIDC_SCOPE,
    GoogleCodeExchange, GoogleOAuthBroker,
    GoogleOAuthConfig, GoogleIdentityVerifier,
    GoogleOAuthFlow, TokenResponse,
)
from runtime.credentials.local_secret_store import WindowsDPAPISecretStore
from runtime.credentials.repository import CredentialMetadataRepository
from runtime.database.connection import connect, init_db


NOW = datetime(2026, 9, 23, tzinfo=timezone.utc)


class SecretStore:
    def __init__(self):
        self.records = {}
        self.fail = False
        self.on_put = None

    def put(self, ref, revision, access, refresh):
        if self.fail:
            raise OSError("store unavailable")
        self.records[(ref, revision)] = (access, refresh)
        if self.on_put:
            self.on_put(ref)

    def has(self, ref, revision):
        return (ref, revision) in self.records

    def refresh_token(self, ref, revision):
        refresh = self.records[(ref, revision)][1]
        if not refresh:
            raise ValueError("refresh_token_unavailable")
        return refresh

    @contextmanager
    def refresh_lock(self, ref):
        yield

    def remove(self, ref):
        self.records = {key: value for key, value in self.records.items() if key[0] != ref}

    def contains(self, ref):
        return self.has(ref, 2)


class Exchange:
    def __init__(self):
        self.calls = []
        self.scopes = (CALENDAR_SCOPE, OIDC_SCOPE)

    def exchange(self, code, verifier, redirect, client):
        self.calls.append((code, verifier, redirect, client))
        if code == "bad-pkce":
            raise CredentialRejected("invalid_pkce")
        return TokenResponse("fake-access", "fake-refresh", "fake-id", self.scopes, 3600)

    def refresh(self, token):
        self.calls.append(("refresh", token))
        if token == "invalid":
            raise CredentialRejected("oauth_rejected:invalid_grant")
        return "new-access", "rotated-refresh", 3600, self.scopes


class Identity:
    account = "google-sub-1"
    expected_nonce = None

    def verify(self, identity, client, nonce):
        if identity != "fake-id" or nonce != self.expected_nonce:
            raise CredentialRejected("invalid_identity")
        return self.account


class GoogleOAuthTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db = connect(Path(self.temp.name) / "state.db")
        init_db(self.db)
        self.repo = CredentialMetadataRepository(self.db)
        self.store, self.exchange, self.identity = SecretStore(), Exchange(), Identity()
        self.broker = GoogleOAuthBroker(
            self.repo, self.store, lambda *args: False, self.exchange,
            self.identity, "desktop-binding", clock=lambda: NOW)
        self.flow = GoogleOAuthFlow(self.broker, GoogleOAuthConfig("desktop-id", "desktop-binding"))

    def tearDown(self):
        self.flow.close()
        self.db.close()
        self.temp.cleanup()

    def begin(self, **kwargs):
        kwargs.setdefault("retain_refresh", True)
        ref, url = self.flow.start("user-1", **kwargs)
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
        self.identity.expected_nonce = self.flow._sessions[ref].nonce
        return ref, query, url

    def callback(self, query, code="good-code"):
        return self.flow.handle_callback({"state": query["state"][0], "code": code}, "user-1")

    def test_start_authorization_and_callback_success(self):
        ref, query, url = self.begin()
        self.assertTrue(url.startswith("https://accounts.google.com/o/oauth2/v2/auth?"))
        self.assertEqual("code", query["response_type"][0])
        self.assertEqual("S256", query["code_challenge_method"][0])
        self.assertEqual({CALENDAR_SCOPE, OIDC_SCOPE}, set(query["scope"][0].split()))
        self.assertEqual("offline", query["access_type"][0])
        self.assertEqual("127.0.0.1", urllib.parse.urlsplit(query["redirect_uri"][0]).hostname)
        self.assertEqual("pending", self.repo.read_attempt(ref).status)
        credential = self.callback(query)
        self.assertEqual(("active", 2, "google-sub-1"),
                         (credential.status, credential.binding_revision, credential.account_ref))
        self.assertEqual(ref, self.repo.read_attempt(ref).attempt_ref)
        self.assertEqual(credential.credential_ref, self.repo.read_attempt(ref).bound_credential_ref)
        self.assertEqual(("fake-access", "fake-refresh"),
                         self.store.records[(credential.credential_ref, 2)])
        self.assertNotIn("fake-access", json.dumps(dict(self.db.execute(
            "SELECT * FROM credential_metadata").fetchone())))
        self.assertNotIn(query["state"][0], json.dumps(dict(self.db.execute(
            "SELECT * FROM credential_authorization_attempts").fetchone())))

    def test_manual_consent_is_opt_in_for_read_only_connection(self):
        _, ordinary, _ = self.begin()
        self.assertNotIn("prompt", ordinary)
        self.flow.close()
        _, reconnect, _ = self.begin(force_consent=True)
        self.assertEqual(["offline"], reconnect["access_type"])
        self.assertEqual(["consent"], reconnect["prompt"])
        self.flow.close()
        with self.assertRaisesRegex(ValueError, "consent requires offline refresh"):
            self.begin(retain_refresh=False, force_consent=True)

    def test_google_issuer_parameter_is_verified_before_code_exchange(self):
        ref, query, _ = self.begin()
        callback = {"state": query["state"][0], "code": "good-code"}
        with self.assertRaisesRegex(CredentialRejected, "invalid_callback"):
            self.flow.handle_callback({**callback, "iss": "https://other.example"}, "user-1")
        self.assertEqual("pending", self.repo.read_attempt(ref).status)
        metadata = self.flow.handle_callback(
            {**callback, "iss": "https://accounts.google.com", "hd": "example.com"},
            "user-1")
        self.assertEqual("active", metadata.status)

    def test_loopback_reports_only_safe_callback_error_code(self):
        ref, query, _ = self.begin()
        uri = query["redirect_uri"][0] + "?" + urllib.parse.urlencode(
            {"state": query["state"][0], "code": "fake-code", "iss": "https://other.example"})
        with self.assertRaises(urllib.error.HTTPError):
            urllib.request.urlopen(uri, timeout=5)
        self.assertEqual("invalid_callback", self.flow.last_callback_error)
        self.assertEqual("pending", self.repo.read_attempt(ref).status)

    def test_retained_refresh_requires_explicit_choice(self):
        _, query, _ = self.begin(retain_refresh=True)
        self.assertEqual("offline", query["access_type"][0])
        credential = self.callback(query)
        self.assertEqual("fake-refresh", self.store.records[(credential.credential_ref, 2)][1])

    def _use(self, credential):
        return CredentialUseV1(
            credential.credential_ref, "user-1", "google-sub-1", "google",
            "desktop-binding", credential.provider_binding_ref, (CALENDAR_SCOPE,),
            "primary", "read-1", "grant-1", NOW + timedelta(hours=3))

    def test_refresh_rotation_survives_broker_restart(self):
        _, query, _ = self.begin(retain_refresh=True)
        credential = self.callback(query)
        restarted = GoogleOAuthBroker(self.repo, self.store, lambda *args: True,
                                      self.exchange, self.identity, "desktop-binding",
                                      clock=lambda: NOW + timedelta(minutes=56))
        lease = restarted.acquire(self._use(credential))
        self.assertEqual(3, lease.binding_revision)
        self.assertEqual(("new-access", "rotated-refresh"),
                         self.store.records[(credential.credential_ref, 3)])
        self.assertEqual("fake-refresh", self.store.records[(credential.credential_ref, 2)][1])
        self.assertTrue(restarted.validate(self._use(credential)).valid)

    def test_expired_access_refreshes_after_restart_without_replacing_refresh(self):
        _, query, _ = self.begin()
        credential = self.callback(query)
        self.exchange.refresh = lambda token: ("new-access", None, 3600, self.exchange.scopes)
        restarted = GoogleOAuthBroker(self.repo, self.store, lambda *args: True,
                                      self.exchange, self.identity, "desktop-binding",
                                      clock=lambda: NOW + timedelta(minutes=61))
        lease = restarted.acquire(self._use(credential))
        self.assertEqual(3, lease.binding_revision)
        self.assertEqual("fake-refresh", self.store.records[(credential.credential_ref, 3)][1])

    def test_expired_access_invalid_grant_requires_reauthorization_once(self):
        _, query, _ = self.begin()
        credential = self.callback(query)
        self.store.records[(credential.credential_ref, 2)] = ("fake-access", "invalid")
        restarted = GoogleOAuthBroker(self.repo, self.store, lambda *args: True,
                                      self.exchange, self.identity, "desktop-binding",
                                      clock=lambda: NOW + timedelta(minutes=61))
        with self.assertRaisesRegex(CredentialRejected, "reauth_required"):
            restarted.acquire(self._use(credential))
        self.assertEqual("reauth_required", self.repo.read(credential.credential_ref).status)
        calls = len(self.exchange.calls)
        with self.assertRaisesRegex(CredentialRejected, "credential_inactive"):
            restarted.acquire(self._use(credential))
        self.assertEqual(calls, len(self.exchange.calls))

    def test_expired_access_temporary_failure_preserves_credential(self):
        _, query, _ = self.begin()
        credential = self.callback(query)

        def unavailable(token):
            raise CredentialRejected('oauth_endpoint_unavailable')

        self.exchange.refresh = unavailable
        restarted = GoogleOAuthBroker(self.repo, self.store, lambda *args: True,
                                      self.exchange, self.identity, 'desktop-binding',
                                      clock=lambda: NOW + timedelta(minutes=61))
        with self.assertRaisesRegex(CredentialRejected, 'oauth_endpoint_unavailable'):
            restarted.acquire(self._use(credential))
        self.assertEqual('active', self.repo.read(credential.credential_ref).status)
        self.assertEqual(2, self.repo.read(credential.credential_ref).binding_revision)
        self.assertNotIn((credential.credential_ref, 3), self.store.records)

    def test_calendar_write_offline_consent_refreshes_after_restart(self):
        self.flow.close()
        self.exchange.scopes = (CALENDAR_WRITE_SCOPE, OIDC_SCOPE)
        self.flow = GoogleOAuthFlow(self.broker, GoogleOAuthConfig(
            "desktop-id", "desktop-binding",
            allowed_scopes=(CALENDAR_WRITE_SCOPE, OIDC_SCOPE),
            provider_binding_ref=CALENDAR_WRITE_BINDING))
        _, query, _ = self.begin(retain_refresh=True)
        self.assertEqual("offline", query["access_type"][0])
        self.assertEqual("consent", query["prompt"][0])
        credential = self.callback(query)
        use = CredentialUseV1(
            credential.credential_ref, "user-1", "google-sub-1", "google",
            "desktop-binding", CALENDAR_WRITE_BINDING, (CALENDAR_WRITE_SCOPE,),
            "primary", "write-1", "write-grant", NOW + timedelta(hours=3))
        restarted = GoogleOAuthBroker(self.repo, self.store, lambda *args: True,
                                      self.exchange, self.identity, "desktop-binding",
                                      clock=lambda: NOW + timedelta(minutes=56))
        lease = restarted.acquire(use)
        self.assertEqual(3, lease.binding_revision)
        self.assertEqual(("new-access", "rotated-refresh"),
                         self.store.records[(credential.credential_ref, 3)])

    def test_calendar_write_requires_refresh_token_to_activate(self):
        self.flow.close()
        self.exchange.scopes = (CALENDAR_WRITE_SCOPE, OIDC_SCOPE)
        self.flow = GoogleOAuthFlow(self.broker, GoogleOAuthConfig(
            "desktop-id", "desktop-binding",
            allowed_scopes=(CALENDAR_WRITE_SCOPE, OIDC_SCOPE),
            provider_binding_ref=CALENDAR_WRITE_BINDING))
        _, query, _ = self.begin(retain_refresh=False)
        with self.assertRaisesRegex(CredentialRejected, "refresh_token_unavailable"):
            self.callback(query)

    def test_stale_refresh_snapshot_reuses_rotated_revision(self):
        _, query, _ = self.begin(retain_refresh=True)
        credential = self.callback(query)
        self.broker._grant_is_active = lambda *args: True
        self.broker._clock = lambda: NOW + timedelta(minutes=56)
        self.broker.acquire(self._use(credential))
        self.broker._refresh(credential, self._use(credential))
        self.assertEqual(1, len([call for call in self.exchange.calls if call[0] == "refresh"]))
        self.assertEqual(3, self.repo.read(credential.credential_ref).binding_revision)

    def test_missing_refresh_is_never_available(self):
        _, query, _ = self.begin()
        credential = self.callback(query)
        self.store.records[(credential.credential_ref, 2)] = ("fake-access", None)
        self.broker._grant_is_active = lambda *args: True
        self.assertEqual("credential_unavailable",
                         self.broker.validate(self._use(credential)).reason_code)
        self.assertEqual(0, len([call for call in self.exchange.calls if call[0] == "refresh"]))

    def test_access_only_callback_never_activates_read_credential(self):
        _, query, _ = self.begin(retain_refresh=False)
        with self.assertRaisesRegex(CredentialRejected, "refresh_token_unavailable"):
            self.callback(query)
        self.assertFalse(self.store.records)
        self.assertEqual(0, self.db.execute(
            "SELECT count(*) FROM credential_metadata WHERE status='active'").fetchone()[0])

    def test_invalid_refresh_requires_reauthorization_without_deleting_secret(self):
        _, query, _ = self.begin(retain_refresh=True)
        credential = self.callback(query)
        self.store.records[(credential.credential_ref, 2)] = ("fake-access", "invalid")
        self.broker._grant_is_active = lambda *args: True
        self.broker._clock = lambda: NOW + timedelta(minutes=56)
        with self.assertRaisesRegex(CredentialRejected, "reauth_required"):
            self.broker.acquire(self._use(credential))
        self.assertEqual("reauth_required", self.repo.read(credential.credential_ref).status)
        self.assertIn((credential.credential_ref, 2), self.store.records)

    def test_denied_grant_does_not_refresh(self):
        _, query, _ = self.begin(retain_refresh=True)
        credential = self.callback(query)
        self.broker._clock = lambda: NOW + timedelta(minutes=56)
        with self.assertRaisesRegex(CredentialRejected, "grant_denied"):
            self.broker.acquire(self._use(credential))
        self.assertEqual(0, len([call for call in self.exchange.calls if call[0] == "refresh"]))

    def test_grant_revoked_while_waiting_for_lock_does_not_refresh(self):
        _, query, _ = self.begin(retain_refresh=True)
        credential = self.callback(query)
        self.broker._grant_is_active = lambda *args: False
        with self.assertRaisesRegex(CredentialRejected, "grant_denied"):
            self.broker._refresh(credential, self._use(credential))
        self.assertFalse(any(call[0] == "refresh" for call in self.exchange.calls))

    def test_refresh_failure_preserves_existing_ciphertext_and_reports_error(self):
        _, query, _ = self.begin(retain_refresh=True)
        credential = self.callback(query)
        self.broker._grant_is_active = lambda *args: True
        self.broker._clock = lambda: NOW + timedelta(minutes=56)
        self.store.fail = True
        with self.assertRaisesRegex(CredentialRejected, "refresh_failed"):
            self.broker.acquire(self._use(credential))
        self.assertEqual(2, self.repo.read(credential.credential_ref).binding_revision)
        self.assertEqual(("fake-access", "fake-refresh"),
                         self.store.records[(credential.credential_ref, 2)])

    def test_refresh_scope_change_is_rejected_before_storage(self):
        _, query, _ = self.begin(retain_refresh=True)
        credential = self.callback(query)
        self.broker._grant_is_active = lambda *args: True
        self.broker._clock = lambda: NOW + timedelta(minutes=56)
        self.exchange.scopes = (OIDC_SCOPE,)
        with self.assertRaisesRegex(CredentialRejected, "insufficient_scope"):
            self.broker.acquire(self._use(credential))
        self.assertNotIn((credential.credential_ref, 3), self.store.records)

    def test_refresh_request_never_expands_scope(self):
        from unittest.mock import patch
        requests = []

        def fake_request(request):
            requests.append(request)
            return {"access_token": "new-access", "refresh_token": "rotated",
                    "expires_in": 3600, "token_type": "Bearer"}

        with patch("runtime.credentials.google_oauth._json_request", fake_request):
            self.assertEqual("rotated", GoogleCodeExchange("local-secret", "desktop-id")
                             .refresh("fake-refresh")[1])
        fields = urllib.parse.parse_qs(requests[0].data.decode("ascii"))
        self.assertEqual(["refresh_token"], fields["grant_type"])
        self.assertNotIn("scope", fields)
        self.assertEqual("https://oauth2.googleapis.com/token", requests[0].full_url)

    def test_real_loopback_callback_and_replay(self):
        ref, query, _ = self.begin()
        uri = query["redirect_uri"][0] + "?" + urllib.parse.urlencode(
            {"state": query["state"][0], "code": "good-code"})
        with urllib.request.urlopen(uri, timeout=5) as response:
            self.assertIn(b"Connection complete", response.read())
        self.assertEqual("consumed", self.repo.read_attempt(ref).status)
        with self.assertRaises(CredentialRejected):
            self.callback(query)

    def test_wrong_state_http_does_not_close_valid_listener(self):
        ref, query, _ = self.begin()
        redirect = query["redirect_uri"][0]
        wrong = redirect + "?state=wrong&code=untrusted"
        with self.assertRaises(urllib.error.HTTPError):
            urllib.request.urlopen(wrong, timeout=5)
        self.assertEqual("pending", self.repo.read_attempt(ref).status)
        valid = redirect + "?" + urllib.parse.urlencode(
            {"state": query["state"][0], "code": "good-code"})
        with urllib.request.urlopen(valid, timeout=5) as response:
            self.assertEqual(200, response.status)

    def test_invalid_state_does_not_exchange(self):
        _, query, _ = self.begin()
        with self.assertRaises(CredentialRejected) as caught:
            self.flow.handle_callback({"state": "wrong", "code": "good-code"}, "user-1")
        self.assertEqual("state_mismatch", caught.exception.code)
        self.assertEqual([], self.exchange.calls)
        self.callback(query)

    def test_invalid_pkce(self):
        ref, query, _ = self.begin()
        self.flow._sessions[ref] = replace(self.flow._sessions[ref], verifier="tampered")
        with self.assertRaises(CredentialRejected) as caught:
            self.callback(query)
        self.assertEqual("invalid_pkce", caught.exception.code)
        self.assertEqual([], self.exchange.calls)

    def test_invalid_nonce(self):
        _, query, _ = self.begin()
        self.identity.expected_nonce = "wrong"
        with self.assertRaises(CredentialRejected) as caught:
            self.callback(query)
        self.assertEqual("invalid_identity", caught.exception.code)
        self.assertEqual({}, self.store.records)

    def test_wrong_account(self):
        _, query, _ = self.begin(expected_account_ref="different-sub")
        with self.assertRaises(CredentialRejected) as caught:
            self.callback(query)
        self.assertEqual("account_mismatch", caught.exception.code)

    def test_insufficient_scope(self):
        _, query, _ = self.begin()
        self.exchange.scopes = (OIDC_SCOPE,)
        with self.assertRaises(CredentialRejected) as caught:
            self.callback(query)
        self.assertEqual("insufficient_scope", caught.exception.code)

    def test_activation_failure_cleans_secret(self):
        _, query, _ = self.begin()
        self.store.on_put = lambda ref: self.repo.update_status(ref, 1, "revoking", NOW)
        with self.assertRaises(CredentialRejected) as caught:
            self.callback(query)
        self.assertEqual("binding_revision_mismatch", caught.exception.code)
        self.assertEqual({}, self.store.records)
        self.assertEqual("failed", self.db.execute(
            "SELECT status FROM credential_authorization_attempts").fetchone()[0])

    def test_secret_failure_cannot_activate(self):
        _, query, _ = self.begin()
        self.store.fail = True
        with self.assertRaises(OSError):
            self.callback(query)
        self.assertEqual(0, self.db.execute(
            "SELECT count(*) FROM credential_metadata WHERE status='active'").fetchone()[0])

    def test_mock_activation_is_denied(self):
        with self.assertRaises(CredentialRejected):
            self.broker.bind_mock(provider="google", local_user_ref="user-1")
        with self.assertRaises(CredentialRejected):
            self.broker._stage_verified("attempt", "credential")
        with self.assertRaises(CredentialRejected):
            self.broker.activate_verified("attempt", "credential")

    def test_id_token_signature_and_nonce_verification_offline(self):
        from unittest.mock import patch
        from cryptography.hazmat.primitives.asymmetric import padding, rsa
        from cryptography.hazmat.primitives import hashes
        import time

        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        numbers = key.public_key().public_numbers()
        encode = lambda raw: base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")
        integer = lambda value: encode(value.to_bytes((value.bit_length() + 7) // 8, "big"))
        jwks = {"keys": [{"kid": "test", "kty": "RSA", "n": integer(numbers.n),
                           "e": integer(numbers.e)}]}
        header = encode(json.dumps({"alg": "RS256", "kid": "test"}).encode())
        claims = {"iss": "https://accounts.google.com", "aud": "desktop-id",
                  "sub": "google-sub-1", "exp": int(time.time()) + 3600,
                  "iat": int(time.time()), "nonce": "expected"}
        body = encode(json.dumps(claims).encode())
        signed = (header + "." + body).encode("ascii")
        identity = header + "." + body + "." + encode(
            key.sign(signed, padding.PKCS1v15(), hashes.SHA256()))
        with patch("runtime.credentials.google_oauth._json_request", return_value=jwks):
            self.assertEqual("google-sub-1", GoogleIdentityVerifier().verify(
                identity, "desktop-id", "expected"))
            with self.assertRaises(CredentialRejected):
                GoogleIdentityVerifier().verify(identity, "desktop-id", "wrong")
            with self.assertRaises(CredentialRejected):
                GoogleIdentityVerifier().verify(identity[:-2] + "AA", "desktop-id", "expected")

    def test_code_exchange_uses_fixed_endpoint_and_pkce(self):
        from unittest.mock import patch

        class Response:
            def __enter__(self): return self
            def __exit__(self, *args): pass
            def read(self, limit):
                return json.dumps({"access_token": "fake-access", "id_token": "fake-id",
                                   "refresh_token": "fake-refresh", "scope":
                                   CALENDAR_SCOPE + " " + OIDC_SCOPE,
                                   "expires_in": 3600, "token_type": "Bearer"}).encode()

        requests = []
        def fake_open(request, timeout):
            requests.append(request)
            return Response()

        with patch("runtime.credentials.google_oauth.urllib.request.urlopen", fake_open):
            token = GoogleCodeExchange().exchange("fake-code", "verifier", 
                "http://127.0.0.1:12345/oauth/google/callback", "desktop-id")
        self.assertEqual("fake-access", token.access_token)
        self.assertEqual("https://oauth2.googleapis.com/token", requests[0].full_url)
        form = urllib.parse.parse_qs(requests[0].data.decode("ascii"))
        self.assertEqual(["verifier"], form["code_verifier"])
        self.assertNotIn("client_secret", form)

        with patch("runtime.credentials.google_oauth.urllib.request.urlopen", fake_open):
            GoogleCodeExchange("local-secret").exchange(
                "fake-code", "verifier",
                "http://127.0.0.1:12345/oauth/google/callback", "desktop-id")
        configured_form = urllib.parse.parse_qs(requests[-1].data.decode("ascii"))
        self.assertEqual(["local-secret"], configured_form["client_secret"])

    def test_code_exchange_reports_only_google_error_code(self):
        from unittest.mock import patch

        response = urllib.error.HTTPError(
            "https://oauth2.googleapis.com/token", 400, "Bad Request", {},
            io.BytesIO(b'{"error":"invalid_client","error_description":"sensitive detail"}'))
        with patch("runtime.credentials.google_oauth.urllib.request.urlopen",
                   side_effect=response):
            with self.assertRaisesRegex(CredentialRejected,
                                        "oauth_rejected:invalid_client"):
                GoogleCodeExchange().exchange(
                    "fake-code", "verifier",
                    "http://127.0.0.1:12345/oauth/google/callback", "desktop-id")

    @unittest.skipUnless(os.name == "nt", "Windows DPAPI only")
    def test_local_secret_store_roundtrip_is_encrypted(self):
        store = WindowsDPAPISecretStore(Path(self.temp.name) / "secrets")
        try:
            store.put("credential_ref", 2, "fake-access", "fake-refresh")
        except OSError as exc:
            # The Codex offline sandbox token has no usable user DPAPI master key.
            # Only this identified environment may exercise the fail-closed path.
            sandbox_user = subprocess.check_output(["whoami"], text=True).strip().lower()
            if (getattr(exc, "winerror", None) != 2
                    or not os.environ.get("CODEX_WINDOWS_SANDBOX_PACKAGE_FAMILY")
                    or not sandbox_user.endswith("\\codexsandboxoffline")):
                raise
            self.assertFalse((Path(self.temp.name) / "secrets" / "credential_ref.2.dpapi").exists())
            self.assertFalse(store.has("credential_ref", 2))
            return
        self.assertTrue(store.has("credential_ref", 2))
        ciphertext = (Path(self.temp.name) / "secrets" / "credential_ref.2.dpapi").read_bytes()
        self.assertNotIn(b"fake-access", ciphertext)
        self.assertNotIn(b"fake-refresh", ciphertext)
        with self.assertRaises(FileExistsError):
            store.put("credential_ref", 2, "new-access", None)
        self.assertTrue(store.has("credential_ref", 2))
        store.remove("credential_ref")
        self.assertFalse(store.has("credential_ref", 2))

    @unittest.skipUnless(os.name == "nt", "Windows file locking only")
    def test_refresh_lock_is_reusable_without_token_material(self):
        store = WindowsDPAPISecretStore(Path(self.temp.name) / "secrets")
        with store.refresh_lock("credential_ref"):
            self.assertTrue((Path(self.temp.name) / "secrets" /
                             "credential_ref.refresh.lock").exists())
        with store.refresh_lock("credential_ref"):
            pass

    @unittest.skipUnless(os.name == "nt", "Windows file locking only")
    def test_refresh_lock_serializes_independent_store_instances(self):
        directory = Path(self.temp.name) / "secrets"
        first = WindowsDPAPISecretStore(directory)
        second = WindowsDPAPISecretStore(directory)
        acquired = threading.Event()

        def contender():
            with second.refresh_lock("credential_ref"):
                acquired.set()

        with first.refresh_lock("credential_ref"):
            worker = threading.Thread(target=contender)
            worker.start()
            self.assertFalse(acquired.wait(0.2))
        worker.join(timeout=3)
        self.assertTrue(acquired.is_set())

    @unittest.skipUnless(os.name == "nt", "Windows DPAPI only")
    def test_existing_secret_dpapi_error_is_not_reported_as_missing(self):
        from unittest.mock import patch
        store = WindowsDPAPISecretStore(Path(self.temp.name) / "secrets")
        store._path("credential_ref", 2).write_bytes(b"opaque-ciphertext")
        with patch("runtime.credentials.local_secret_store._protect",
                   side_effect=FileNotFoundError(2, "DPAPI master key unavailable")):
            with self.assertRaises(FileNotFoundError):
                store.has("credential_ref", 2)


if __name__ == "__main__":
    unittest.main()
