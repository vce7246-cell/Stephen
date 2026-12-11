"""Desktop Google OAuth connection only; no Google API calls."""

import base64
import binascii
import hashlib
import hmac
import json
import secrets
import threading
import traceback
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Protocol

from runtime.credentials.contracts import AuthorizationAttemptV1, CredentialMetadataV1, CredentialRejected
from runtime.credentials.persistent import PersistentCredentialBroker
from runtime.credentials.repository import CredentialMetadataRepository
from runtime.database.connection import connect


CALENDAR_SCOPE = "https://www.googleapis.com/auth/calendar.events.owned.readonly"
CALENDAR_WRITE_SCOPE = "https://www.googleapis.com/auth/calendar.events.owned"
GMAIL_SCOPE = "https://www.googleapis.com/auth/gmail.readonly"
OIDC_SCOPE = "openid"
CALENDAR_BINDING = "google-calendar-events-list/v3"
CALENDAR_WRITE_BINDING = "google-calendar-events-write/v3"
GMAIL_BINDING = "google-gmail-messages-read/v1"
AUTH_ENDPOINT = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_ENDPOINT = "https://oauth2.googleapis.com/token"
JWKS_ENDPOINT = "https://www.googleapis.com/oauth2/v3/certs"


@dataclass(frozen=True)
class GoogleOAuthConfig:
    client_id: str
    client_binding_ref: str
    redirect_host: str = "127.0.0.1"
    redirect_path: str = "/oauth/google/callback"
    allowed_scopes: tuple[str, ...] = (CALENDAR_SCOPE, OIDC_SCOPE)
    provider_binding_ref: str = CALENDAR_BINDING

    def __post_init__(self):
        if (not self.client_id or not self.client_binding_ref
                or self.redirect_host != "127.0.0.1"
                or self.redirect_path != "/oauth/google/callback"
                or len(self.allowed_scopes) != 2
                or (frozenset(self.allowed_scopes), self.provider_binding_ref) not in {
                    (frozenset((CALENDAR_SCOPE, OIDC_SCOPE)), CALENDAR_BINDING),
                    (frozenset((CALENDAR_WRITE_SCOPE, OIDC_SCOPE)), CALENDAR_WRITE_BINDING),
                    (frozenset((GMAIL_SCOPE, OIDC_SCOPE)), GMAIL_BINDING),
                }):
            raise ValueError("invalid desktop OAuth configuration")


@dataclass(frozen=True)
class TokenResponse:
    access_token: str
    refresh_token: str | None
    id_token: str
    granted_scopes: tuple[str, ...]
    expires_in: int


class CodeExchange(Protocol):
    def exchange(self, code: str, verifier: str, redirect_uri: str,
                 client_id: str) -> TokenResponse: ...


class IdentityVerifier(Protocol):
    def verify(self, id_token: str, client_id: str, nonce: str) -> str: ...


def _json_request(request: urllib.request.Request) -> dict:
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            raw = response.read(65537)
        if len(raw) > 65536:
            raise ValueError("oversized response")
        result = json.loads(raw)
        if not isinstance(result, dict):
            raise ValueError("invalid response")
        return result
    except urllib.error.HTTPError as exc:
        try:
            error = json.loads(exc.read(4096)).get("error")
        except (ValueError, TypeError, AttributeError):
            error = None
        if error in {"invalid_request", "invalid_client", "invalid_grant",
                     "unauthorized_client", "unsupported_grant_type"}:
            raise CredentialRejected("oauth_rejected:" + error) from None
        raise CredentialRejected("oauth_endpoint_unavailable") from None
    except Exception:
        raise CredentialRejected("oauth_endpoint_unavailable") from None


class GoogleCodeExchange:
    def __init__(self, client_secret: str | None = None, client_id: str | None = None):
        self._client_secret = client_secret
        self._client_id = client_id

    def exchange(self, code: str, verifier: str, redirect_uri: str,
                 client_id: str) -> TokenResponse:
        fields = {
            "code": code, "client_id": client_id, "redirect_uri": redirect_uri,
            "grant_type": "authorization_code", "code_verifier": verifier,
        }
        if self._client_secret:
            fields["client_secret"] = self._client_secret
        payload = urllib.parse.urlencode(fields).encode("ascii")
        response = _json_request(urllib.request.Request(
            TOKEN_ENDPOINT, data=payload, headers={"Content-Type": "application/x-www-form-urlencoded"},
            method="POST"))
        try:
            scopes = tuple(response["scope"].split())
            access, identity = response["access_token"], response["id_token"]
            expiry = response["expires_in"]
            refresh = response.get("refresh_token")
            if (response.get("token_type", "Bearer").lower() != "bearer"
                    or not isinstance(access, str) or not access
                    or not isinstance(identity, str) or not identity
                    or refresh is not None and (not isinstance(refresh, str) or not refresh)
                    or type(expiry) is not int or not 0 < expiry <= 86400
                    or len(set(scopes)) != len(scopes)):
                raise ValueError()
            return TokenResponse(access, refresh, identity, scopes, expiry)
        except (KeyError, ValueError, AttributeError, TypeError):
            raise CredentialRejected("invalid_token_response") from None

    def refresh(self, refresh_token: str) -> tuple[str, str | None, int, tuple[str, ...] | None]:
        if not self._client_id:
            raise CredentialRejected("refresh_unconfigured")
        fields = {"refresh_token": refresh_token, "client_id": self._client_id,
                  "grant_type": "refresh_token"}
        if self._client_secret:
            fields["client_secret"] = self._client_secret
        response = _json_request(urllib.request.Request(
            TOKEN_ENDPOINT, data=urllib.parse.urlencode(fields).encode("ascii"),
            headers={"Content-Type": "application/x-www-form-urlencoded"}, method="POST"))
        try:
            access, rotated, expiry = (response["access_token"],
                                       response.get("refresh_token"), response["expires_in"])
            scopes = response.get("scope")
            if (response.get("token_type", "Bearer").lower() != "bearer"
                    or not isinstance(access, str) or not access
                    or rotated is not None and (not isinstance(rotated, str) or not rotated)
                    or type(expiry) is not int or not 0 < expiry <= 86400
                    or scopes is not None and (not isinstance(scopes, str)
                                               or not scopes.split()
                                               or len(set(scopes.split())) != len(scopes.split()))):
                raise ValueError()
            return access, rotated, expiry, tuple(scopes.split()) if scopes is not None else None
        except (KeyError, ValueError, AttributeError, TypeError):
            raise CredentialRejected("invalid_token_response") from None


class GoogleIdentityVerifier:
    """Locally verifies Google's RS256 ID token using Google's HTTPS JWKS."""

    def verify(self, id_token: str, client_id: str, nonce: str) -> str:
        from cryptography.hazmat.primitives.asymmetric import padding, rsa
        from cryptography.hazmat.primitives import hashes
        from cryptography.exceptions import InvalidSignature
        import time

        try:
            head, body, sig = id_token.split(".")
            decode = lambda x: base64.urlsafe_b64decode(x + "=" * (-len(x) % 4))
            header, claims = json.loads(decode(head)), json.loads(decode(body))
            if (header.get("alg") != "RS256" or not isinstance(header.get("kid"), str)
                    or claims.get("iss") not in ("accounts.google.com", "https://accounts.google.com")
                    or claims.get("aud") != client_id
                    or not isinstance(claims.get("exp"), int) or claims["exp"] <= time.time()
                    or not isinstance(claims.get("iat"), int) or claims["iat"] > time.time() + 60
                    or not isinstance(claims.get("sub"), str) or not claims["sub"]
                    or not isinstance(claims.get("nonce"), str)
                    or not hmac.compare_digest(claims["nonce"], nonce)
                    or "azp" in claims and claims["azp"] != client_id):
                raise ValueError()
            keys = _json_request(urllib.request.Request(JWKS_ENDPOINT)) ["keys"]
            key = next(k for k in keys if k.get("kid") == header["kid"] and
                       k.get("kty") == "RSA" and k.get("use", "sig") == "sig")
            number = lambda x: int.from_bytes(decode(x), "big")
            public = rsa.RSAPublicNumbers(number(key["e"]), number(key["n"])).public_key()
            public.verify(decode(sig), (head + "." + body).encode("ascii"),
                          padding.PKCS1v15(), hashes.SHA256())
            return claims["sub"]
        except CredentialRejected:
            raise
        except (ValueError, KeyError, TypeError, StopIteration, InvalidSignature,
                binascii.Error, UnicodeError, OverflowError, AttributeError):
            raise CredentialRejected("invalid_identity") from None


@dataclass(frozen=True)
class _Session:
    state: str
    verifier: str
    nonce: str
    redirect_uri: str
    local_user_ref: str
    expected_account_ref: str | None
    expires_at: object
    challenge: str
    retain_refresh: bool


class GoogleOAuthBroker(PersistentCredentialBroker):
    """Broker owns token exchange and storage; public outputs are metadata only."""

    def __init__(self, repository, store, grant_is_active, exchange: CodeExchange,
                 identity: IdentityVerifier, client_binding_ref: str, clock=None):
        if not client_binding_ref:
            raise ValueError("client binding required")
        super().__init__(repository, store, grant_is_active, clock)
        self.__store, self.__exchange, self.__identity = store, exchange, identity
        self.client_binding_ref = client_binding_ref
        self.__activating: tuple[str, str] | None = None

    def bind_mock(self, **kwargs):
        raise CredentialRejected("mock_binding_denied")

    def rotate_mock_binding(self, *args, **kwargs):
        raise CredentialRejected("mock_binding_denied")

    def for_repository(self, repository):
        return GoogleOAuthBroker(repository, self.__store, self._grant_is_active,
                                 self.__exchange, self.__identity,
                                 self.client_binding_ref, self._clock)

    def _stage_verified(self, attempt_ref, credential_ref):
        raise CredentialRejected("activation_denied")

    def _secret_present(self, credential_ref):
        metadata = self.describe(credential_ref)
        if metadata is None or metadata.provider != "google" or metadata.client_binding_ref != self.client_binding_ref:
            return False
        revision = metadata.binding_revision + (1 if metadata.status == "disabled" else 0)
        try:
            if not self.__store.has(credential_ref, revision):
                return False
            if metadata.status == "active" and metadata.provider_binding_ref in {CALENDAR_BINDING, CALENDAR_WRITE_BINDING, GMAIL_BINDING}:
                self.__store.refresh_token(credential_ref, revision)
            return True
        except (OSError, ValueError, KeyError, AttributeError):
            return False

    def acquire(self, use):
        metadata = self.describe(use.credential_ref)
        if (metadata is not None and metadata.status == "active"
                and metadata.provider_binding_ref in {CALENDAR_BINDING, CALENDAR_WRITE_BINDING, GMAIL_BINDING}
                and metadata.provider == use.provider == "google"
                and metadata.local_user_ref == use.local_user_ref
                and metadata.account_ref == use.account_ref
                and metadata.client_binding_ref == use.client_binding_ref == self.client_binding_ref
                and metadata.provider_binding_ref == use.provider_binding_ref
                and set(use.required_scopes) <= set(metadata.granted_scopes)
                and metadata.access_expires_at is not None
                and self.now() < use.deadline_at
                and self.now() + timedelta(minutes=5) >= metadata.access_expires_at):
            try:
                active = self._grant_is_active(use.grant_ref, use.local_user_ref,
                                               use.account_ref, use.resource_ref)
            except Exception:
                active = False
            if not active:
                raise CredentialRejected("grant_denied")
            self._refresh(metadata, use)
        return super().acquire(use)

    def _refresh(self, metadata, use):
        try:
            with self.__store.refresh_lock(metadata.credential_ref):
                try:
                    active = self._grant_is_active(use.grant_ref, use.local_user_ref,
                                                   use.account_ref, use.resource_ref)
                except Exception:
                    active = False
                if not active:
                    raise CredentialRejected("grant_denied")
                current = self.describe(metadata.credential_ref)
                if current is None or current.status != "active":
                    raise CredentialRejected("reauth_required")
                if (current.binding_revision != metadata.binding_revision
                        and current.access_expires_at is not None
                        and self.now() + timedelta(minutes=5) < current.access_expires_at):
                    return
                self._refresh_locked(current)
        except (OSError, TimeoutError, AttributeError):
            raise CredentialRejected("refresh_failed") from None

    def _refresh_locked(self, metadata):
        if not self._secret_present(metadata.credential_ref):
            raise CredentialRejected("credential_unavailable")
        try:
            old_refresh = self.__store.refresh_token(metadata.credential_ref,
                                                     metadata.binding_revision)
            access, rotated, expires_in, scopes = self.__exchange.refresh(old_refresh)
            if scopes is not None and set(scopes) != set(metadata.granted_scopes):
                raise CredentialRejected("insufficient_scope")
            next_revision = metadata.binding_revision + 1
            self.__store.put(metadata.credential_ref, next_revision, access,
                             rotated or old_refresh)
            if not self.__store.has(metadata.credential_ref, next_revision):
                raise CredentialRejected("credential_unavailable")
            if not self.repository.cas_revision_update(
                    metadata.credential_ref, metadata.binding_revision,
                    self.now() + timedelta(seconds=expires_in), self.now()):
                raise CredentialRejected("binding_revision_mismatch")
        except CredentialRejected as exc:
            if exc.code == "oauth_rejected:invalid_grant":
                self.repository.update_status(metadata.credential_ref,
                                              metadata.binding_revision,
                                              "reauth_required", self.now())
                raise CredentialRejected("reauth_required") from None
            raise
        except (OSError, ValueError, KeyError, AttributeError):
            raise CredentialRejected("refresh_failed") from None

    def activate_verified(self, attempt_ref, credential_ref, expected_revision=1):
        if self.__activating != (attempt_ref, credential_ref):
            raise CredentialRejected("activation_denied")
        return super().activate_verified(attempt_ref, credential_ref, expected_revision)

    def complete(self, attempt_ref: str, session: _Session, code: str,
                 config: GoogleOAuthConfig) -> CredentialMetadataV1:
        credential_ref = None
        try:
            token = self.__exchange.exchange(code, session.verifier,
                                             session.redirect_uri, config.client_id)
            if (not isinstance(token, TokenResponse) or not token.access_token
                    or type(token.expires_in) is not int or not 0 < token.expires_in <= 86400):
                raise CredentialRejected("invalid_token_response")
            account = self.__identity.verify(token.id_token, config.client_id, session.nonce)
            if session.expected_account_ref and account != session.expected_account_ref:
                raise CredentialRejected("account_mismatch")
            if set(token.granted_scopes) != set(config.allowed_scopes) or len(token.granted_scopes) != 2:
                raise CredentialRejected("insufficient_scope")
            attempt = self.repository.read_attempt(attempt_ref)
            if (attempt is None or attempt.status != "consumed"
                    or attempt.local_user_ref != session.local_user_ref
                    or attempt.client_binding_ref != config.client_binding_ref
                    or set(attempt.requested_scopes) != set(token.granted_scopes)):
                raise CredentialRejected("binding_mismatch")
            now = self.now()
            credential_ref = secrets.token_urlsafe(24)
            self.repository.create(CredentialMetadataV1(
                credential_ref, "google", session.local_user_ref, account,
                config.client_binding_ref, config.provider_binding_ref,
                tuple(sorted(token.granted_scopes)), "disabled",
                now + timedelta(seconds=token.expires_in), None, 1, now, now))
            if (config.provider_binding_ref in {CALENDAR_BINDING, CALENDAR_WRITE_BINDING, GMAIL_BINDING}
                    and (not session.retain_refresh or not token.refresh_token)):
                raise CredentialRejected("refresh_token_unavailable")
            self.__store.put(credential_ref, 2, token.access_token,
                             token.refresh_token if session.retain_refresh else None)
            if not self.__store.has(credential_ref, 2):
                raise CredentialRejected("credential_unavailable")
            # The inherited gate remains one-use, but only this Broker can stage it.
            super()._stage_verified(attempt_ref, credential_ref)
            self.__activating = (attempt_ref, credential_ref)
            try:
                return self.activate_verified(attempt_ref, credential_ref)
            finally:
                self.__activating = None
        except Exception:
            self.repository.fail_attempt(attempt_ref, self.now())
            if credential_ref is not None:
                self.__store.remove(credential_ref)
            raise


class GoogleOAuthFlow:
    """One local authorization at a time; caller opens the returned URL in a browser."""

    def __init__(self, broker: GoogleOAuthBroker, config: GoogleOAuthConfig):
        if broker.client_binding_ref != config.client_binding_ref:
            raise ValueError("OAuth client binding mismatch")
        self.broker, self.config = broker, config
        self._database_path = broker.repository.db.execute(
            "PRAGMA database_list").fetchone()["file"]
        self._sessions: dict[str, _Session] = {}
        self._lock = threading.Lock()
        self._server: ThreadingHTTPServer | None = None
        self._timer: threading.Timer | None = None
        self.last_callback_error: str | None = None

    def start(self, local_user_ref: str, expected_account_ref: str | None = None,
              retain_refresh: bool = False, force_consent: bool = False):
        if not local_user_ref:
            raise ValueError("local user required")
        if type(retain_refresh) is not bool or type(force_consent) is not bool:
            raise ValueError("explicit refresh retention choice required")
        if force_consent and not retain_refresh:
            raise ValueError("consent requires offline refresh")
        with self._lock:
            if self._server is not None:
                raise CredentialRejected("authorization_in_progress")
            self.last_callback_error = None
            flow = self
            class Callback(BaseHTTPRequestHandler):
                def do_GET(self):
                    db = None
                    try:
                        parsed = urllib.parse.urlsplit(self.path)
                        expected_host = f"{flow.config.redirect_host}:{self.server.server_port}"
                        if (self.headers.get("Host") != expected_host
                                or parsed.path != flow.config.redirect_path
                                or len(self.path) > 4096):
                            raise CredentialRejected("invalid_callback")
                        values = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
                        if any(len(v) != 1 for v in values.values()):
                            raise CredentialRejected("invalid_callback")
                        if not flow._database_path:
                            raise CredentialRejected("persistent_database_required")
                        db = connect(flow._database_path)
                        worker = flow.broker.for_repository(CredentialMetadataRepository(db))
                        flow.handle_callback({k: v[0] for k, v in values.items()},
                                             local_user_ref, broker=worker)
                        success = True
                    except CredentialRejected as exc:
                        if flow.last_callback_error is None:
                            flow.last_callback_error = exc.code
                        success = False
                    except Exception as exc:
                        frame = traceback.extract_tb(exc.__traceback__)[-1]
                        if flow.last_callback_error is None:
                            flow.last_callback_error = (
                                "connection_failed:" + type(exc).__name__ +
                                ":" + frame.name + ":" + str(frame.lineno))
                        success = False
                    finally:
                        if db is not None:
                            db.close()
                        with flow._lock:
                            finished = not flow._sessions
                        if finished:
                            flow.close()
                    body = b"Connection complete. Return to the application." if success else b"Connection failed. Return to the application."
                    self.send_response(200 if success else 400)
                    self.send_header("Content-Type", "text/plain; charset=utf-8")
                    self.send_header("Cache-Control", "no-store")
                    self.send_header("Referrer-Policy", "no-referrer")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)

                def log_message(self, format, *args):
                    pass  # Never log callback query (code/state).

            self._server = ThreadingHTTPServer((self.config.redirect_host, 0), Callback)
            port = self._server.server_port
            redirect = f"http://{self.config.redirect_host}:{port}{self.config.redirect_path}"
            now = self.broker.now()
            ref, state, verifier, nonce = (secrets.token_urlsafe(32) for _ in range(4))
            challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode("ascii")
            session = _Session(state, verifier, nonce, redirect, local_user_ref,
                               expected_account_ref, now + timedelta(minutes=5),
                               challenge, retain_refresh)
            try:
                self.broker.repository.create_attempt(AuthorizationAttemptV1(
                    ref, "google", local_user_ref, self.config.client_binding_ref,
                    self.config.allowed_scopes, "pending", now, session.expires_at))
            except Exception:
                self._server.server_close()
                self._server = None
                raise
            self._sessions[ref] = session
            threading.Thread(target=self._server.serve_forever, daemon=True).start()
            self._timer = threading.Timer(300, self.close)
            self._timer.daemon = True
            self._timer.start()
        parameters = {
            "client_id": self.config.client_id, "redirect_uri": redirect,
            "response_type": "code", "scope": " ".join(self.config.allowed_scopes),
            "state": state, "nonce": nonce, "code_challenge": challenge,
            "code_challenge_method": "S256",
        }
        if retain_refresh:
            parameters["access_type"] = "offline"
            if force_consent or self.config.provider_binding_ref == CALENDAR_WRITE_BINDING:
                parameters["prompt"] = "consent"
        query = urllib.parse.urlencode(parameters)
        return ref, AUTH_ENDPOINT + "?" + query

    def handle_callback(self, values: dict[str, str], local_user_ref: str,
                        broker: GoogleOAuthBroker | None = None):
        broker = broker or self.broker
        if (set(values) - {"state", "code", "error", "error_description", "error_uri",
                           "scope", "authuser", "prompt", "iss", "hd"}
                or "iss" in values and values["iss"] != "https://accounts.google.com"
                or "state" not in values or bool(values.get("code")) == bool(values.get("error"))):
            raise CredentialRejected("invalid_callback")
        with self._lock:
            match = next(((ref, session) for ref, session in self._sessions.items()
                          if isinstance(values["state"], str) and
                          hmac.compare_digest(session.state, values["state"])), None)
            if match is None:
                raise CredentialRejected("state_mismatch")
            ref, session = match
            attempt = broker.repository.read_attempt(ref)
            if (session.local_user_ref != local_user_ref or attempt is None
                    or attempt.client_binding_ref != self.config.client_binding_ref):
                raise CredentialRejected("binding_mismatch")
            if broker.now() >= session.expires_at:
                broker.repository.claim_attempt(ref, broker.now())
                del self._sessions[ref]
                raise CredentialRejected("attempt_expired")
            result = broker.repository.claim_attempt(ref, broker.now())
            if result != "claimed":
                raise CredentialRejected(result)
            del self._sessions[ref]
        if values.get("error"):
            broker.repository.fail_attempt(ref, broker.now())
            raise CredentialRejected("authorization_denied")
        if (not values["code"] or len(values["code"]) > 2048
                or not hmac.compare_digest(
                    session.challenge,
                    base64.urlsafe_b64encode(hashlib.sha256(session.verifier.encode("ascii")).digest()).rstrip(b"=").decode("ascii"))):
            broker.repository.fail_attempt(ref, broker.now())
            raise CredentialRejected("invalid_pkce")
        return broker.complete(ref, session, values["code"], self.config)

    def close(self):
        with self._lock:
            server, self._server = self._server, None
            timer, self._timer = self._timer, None
            self._sessions.clear()
        if timer:
            timer.cancel()
        if server:
            server.shutdown()
            server.server_close()
