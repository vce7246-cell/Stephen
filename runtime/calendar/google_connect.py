"""Opt-in desktop OAuth connection for the existing local Calendar capability."""

import argparse
import hashlib
import os
import time
import webbrowser
from contextlib import closing
from pathlib import Path

from runtime.credentials.google_oauth import (
    GoogleCodeExchange, GoogleIdentityVerifier, GoogleOAuthBroker,
    GoogleOAuthConfig, GoogleOAuthFlow, CALENDAR_WRITE_BINDING,
    CALENDAR_WRITE_SCOPE, OIDC_SCOPE,
)
from runtime.credentials.local_secret_store import WindowsDPAPISecretStore
from runtime.credentials.repository import CredentialMetadataRepository
from runtime.database.connection import connect, require_schema


def client_binding_ref(client_id: str) -> str:
    if not isinstance(client_id, str) or not client_id.strip():
        raise ValueError("Google Desktop OAuth client ID required")
    return "google-desktop:" + hashlib.sha256(client_id.encode("utf-8")).hexdigest()


def main() -> None:
    parser = argparse.ArgumentParser(description="Connect one Google Calendar account")
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--write", action="store_true",
                        help="request separate owned-calendar event write consent")
    parser.add_argument("--consent", action="store_true")
    args = parser.parse_args()
    client_id = os.environ.get("GOOGLE_OAUTH_CLIENT_ID", "").strip()
    if not client_id:
        parser.error("GOOGLE_OAUTH_CLIENT_ID is required in this process")
    with closing(connect(args.db)) as db:
        require_schema(db)
        repository = CredentialMetadataRepository(db)
        broker = GoogleOAuthBroker(
            repository, WindowsDPAPISecretStore(), lambda *args: False,
            GoogleCodeExchange(os.environ.get("GOOGLE_OAUTH_CLIENT_SECRET")),
            GoogleIdentityVerifier(), client_binding_ref(client_id))
        flow = GoogleOAuthFlow(
            broker, GoogleOAuthConfig(
                client_id, client_binding_ref(client_id),
                allowed_scopes=(CALENDAR_WRITE_SCOPE, OIDC_SCOPE),
                provider_binding_ref=CALENDAR_WRITE_BINDING)
            if args.write else GoogleOAuthConfig(client_id, client_binding_ref(client_id)))
        try:
            attempt_ref, url = flow.start("user", retain_refresh=True,
                                          force_consent=args.consent)
            print("Google Calendar authorization started; complete it in the system browser.")
            if not webbrowser.open(url):
                print("System browser could not be opened; no credential was activated.")
                return
            deadline = time.monotonic() + 305
            while time.monotonic() < deadline:
                attempt = repository.read_attempt(attempt_ref)
                if attempt and attempt.bound_credential_ref:
                    metadata = repository.read(attempt.bound_credential_ref)
                    if metadata and metadata.status == "active":
                        print("Google Calendar credential active: True")
                        return
                if flow.last_callback_error:
                    print("Google Calendar connection failed:", flow.last_callback_error)
                    return
                if attempt and attempt.status in {"failed", "expired"}:
                    print("Google Calendar credential active: False")
                    return
                time.sleep(1)
            print("Google Calendar authorization timed out; no credential was activated.")
        finally:
            flow.close()


if __name__ == "__main__":
    main()
