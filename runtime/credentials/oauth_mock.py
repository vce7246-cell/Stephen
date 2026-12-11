"""Fake OAuth callback and ephemeral security state; never calls Google."""

import base64
import hashlib
import hmac
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta
from threading import Lock

from runtime.credentials.contracts import (
    AuthorizationAttemptV1, CredentialMetadataV1, CredentialRejected,
)
from runtime.credentials.persistent import PersistentCredentialBroker
from runtime.credentials.repository import CredentialMetadataRepository
from runtime.credentials.secret_store import SecretPresenceStore


CALENDAR_READ_SCOPE = "https://www.googleapis.com/auth/calendar.events.owned.readonly"
ALLOWED_SCOPES = frozenset({CALENDAR_READ_SCOPE, "openid"})


def _challenge(verifier: str) -> str:
    return base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode("ascii")


@dataclass(frozen=True)
class MockAuthorizationRequest:
    attempt_ref: str
    state: str
    code_challenge: str
    nonce: str
    expires_at: datetime


@dataclass(frozen=True)
class FakeOAuthCallback:
    attempt_ref: str
    state: str
    fake_code: str
    nonce: str
    account_ref: str
    granted_scopes: tuple[str, ...]
    access_expires_at: datetime


@dataclass(frozen=True)
class _Session:
    state: str
    verifier: str
    nonce: str
    local_user_ref: str
    client_binding_ref: str
    expected_account_ref: str
    expires_at: datetime


class MockOAuthSessionStore:
    """Short-lived process memory only; lost sessions cannot be resumed."""

    def __init__(self) -> None:
        self.__sessions: dict[str, _Session] = {}
        self.__lock = Lock()

    def put(self, attempt_ref: str, session: _Session) -> None:
        with self.__lock:
            self.__sessions[attempt_ref] = session

    def get(self, attempt_ref: str) -> _Session | None:
        with self.__lock:
            return self.__sessions.get(attempt_ref)

    def remove(self, attempt_ref: str) -> None:
        with self.__lock:
            self.__sessions.pop(attempt_ref, None)


class MockOAuthFlow:
    def __init__(self, broker: PersistentCredentialBroker,
                 repository: CredentialMetadataRepository,
                 secret_store: SecretPresenceStore,
                 sessions: MockOAuthSessionStore) -> None:
        if repository is not broker.repository:
            raise ValueError("mock flow must use the broker's repository")
        self.broker, self.repository = broker, repository
        self.__secrets, self.__sessions = secret_store, sessions

    def create_attempt(self, *, local_user_ref: str, client_binding_ref: str,
                       expected_account_ref: str, requested_scopes: tuple[str, ...],
                       ttl: timedelta = timedelta(minutes=5)) -> MockAuthorizationRequest:
        if (not all(isinstance(value, str) and value.strip() for value in
                    (local_user_ref, client_binding_ref, expected_account_ref))
                or not requested_scopes or len(set(requested_scopes)) != len(requested_scopes)
                or any(not isinstance(scope, str) or not scope.strip() for scope in requested_scopes)
                or CALENDAR_READ_SCOPE not in requested_scopes
                or not set(requested_scopes) <= ALLOWED_SCOPES
                or not timedelta(0) < ttl <= timedelta(minutes=5)):
            raise ValueError("invalid mock authorization attempt")
        now = self.broker.now()
        ref = secrets.token_urlsafe(24)
        state, verifier, nonce = (secrets.token_urlsafe(32) for _ in range(3))
        expires = now + ttl
        self.repository.create_attempt(AuthorizationAttemptV1(
            ref, "google", local_user_ref, client_binding_ref, tuple(sorted(requested_scopes)),
            "pending", now, expires,
        ))
        self.__sessions.put(ref, _Session(state, verifier, nonce, local_user_ref,
                                          client_binding_ref, expected_account_ref, expires))
        return MockAuthorizationRequest(ref, state, _challenge(verifier), nonce, expires)

    def handle_callback(self, callback: FakeOAuthCallback,
                        *, local_user_ref: str) -> CredentialMetadataV1:
        if not isinstance(callback, FakeOAuthCallback):
            raise TypeError("FakeOAuthCallback required")
        attempt = self.repository.read_attempt(callback.attempt_ref)
        if attempt is None:
            raise CredentialRejected("unknown_attempt")
        if attempt.status != "pending":
            raise CredentialRejected("attempt_replayed")
        session = self.__sessions.get(callback.attempt_ref)
        if session is None:
            raise CredentialRejected("attempt_unavailable")
        if (session.local_user_ref != local_user_ref
                or session.local_user_ref != attempt.local_user_ref
                or attempt.provider != "google"
                or session.client_binding_ref != attempt.client_binding_ref):
            raise CredentialRejected("binding_mismatch")
        if (not isinstance(callback.state, str) or not callback.state.isascii()
                or not hmac.compare_digest(session.state, callback.state)):
            raise CredentialRejected("state_mismatch")
        if self.broker.now() >= session.expires_at:
            self.repository.claim_attempt(callback.attempt_ref, self.broker.now())
            self.__sessions.remove(callback.attempt_ref)
            raise CredentialRejected("attempt_expired")
        result = self.repository.claim_attempt(callback.attempt_ref, self.broker.now())
        if result != "claimed":
            if result == "attempt_expired":
                self.__sessions.remove(callback.attempt_ref)
            raise CredentialRejected(result)
        self.__sessions.remove(callback.attempt_ref)
        credential_ref = None
        try:
            if callback.fake_code != "mock-code":
                raise CredentialRejected("mock_code_invalid")
            if (not isinstance(callback.nonce, str) or not callback.nonce.isascii()
                    or not hmac.compare_digest(session.nonce, callback.nonce)):
                raise CredentialRejected("nonce_mismatch")
            if callback.account_ref != session.expected_account_ref:
                raise CredentialRejected("account_mismatch")
            if (not isinstance(callback.granted_scopes, tuple)
                    or any(not isinstance(scope, str) for scope in callback.granted_scopes)
                    or len(set(callback.granted_scopes)) != len(callback.granted_scopes)):
                raise CredentialRejected("scope_mismatch")
            if not set(attempt.requested_scopes) <= set(callback.granted_scopes):
                raise CredentialRejected("insufficient_scope")
            if set(callback.granted_scopes) != set(attempt.requested_scopes):
                raise CredentialRejected("scope_mismatch")
            if (not isinstance(callback.access_expires_at, datetime)
                    or callback.access_expires_at.tzinfo is None
                    or callback.access_expires_at.utcoffset() is None
                    or callback.access_expires_at <= self.broker.now()):
                raise CredentialRejected("credential_expired")
            now = self.broker.now()
            credential_ref = secrets.token_urlsafe(24)
            self.repository.create(CredentialMetadataV1(
                credential_ref=credential_ref, provider="google",
                local_user_ref=attempt.local_user_ref, account_ref=callback.account_ref,
                client_binding_ref=attempt.client_binding_ref,
                provider_binding_ref="google-calendar-events-list/v3",
                granted_scopes=tuple(sorted(callback.granted_scopes)), status="disabled",
                access_expires_at=callback.access_expires_at, refresh_expires_at=None,
                binding_revision=1, created_at=now, updated_at=now,
            ))
            self.__secrets.add(credential_ref)  # Valueless presence marker only.
            if not self.__secrets.contains(credential_ref):
                raise CredentialRejected("credential_unavailable")
            self.broker._stage_verified(callback.attempt_ref, credential_ref)
            return self.broker.activate_verified(callback.attempt_ref, credential_ref)
        except CredentialRejected:
            self.repository.fail_attempt(callback.attempt_ref, self.broker.now())
            if credential_ref is not None:
                self.__secrets.remove(credential_ref)
            raise
        except Exception as exc:
            self.repository.fail_attempt(callback.attempt_ref, self.broker.now())
            if credential_ref is not None:
                self.__secrets.remove(credential_ref)
            raise CredentialRejected("mock_oauth_unavailable") from exc
