"""Opt-in desktop OAuth connection for the existing Gmail read capability."""

import argparse
import hashlib
import os
import time
import webbrowser
from contextlib import closing
from pathlib import Path

from runtime.credentials.google_oauth import (
    GMAIL_BINDING, GMAIL_SCOPE, OIDC_SCOPE, GoogleCodeExchange,
    GoogleIdentityVerifier, GoogleOAuthBroker, GoogleOAuthConfig, GoogleOAuthFlow,
)
from runtime.credentials.local_secret_store import WindowsDPAPISecretStore
from runtime.credentials.repository import CredentialMetadataRepository
from runtime.database.connection import connect, require_schema


def client_binding_ref(client_id: str) -> str:
    if not isinstance(client_id, str) or not client_id.strip():
        raise ValueError("Google Desktop OAuth client ID required")
    return "google-desktop-gmail:" + hashlib.sha256(client_id.encode("utf-8")).hexdigest()


def main() -> None:
    parser = argparse.ArgumentParser(description="Connect one Gmail read-only account")
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--consent", action="store_true")
    args = parser.parse_args()
    client_id = os.environ.get("GOOGLE_OAUTH_CLIENT_ID", "").strip()
    if not client_id:
        parser.error("GOOGLE_OAUTH_CLIENT_ID is required in this process")
    binding = client_binding_ref(client_id)
    with closing(connect(args.db)) as db:
        require_schema(db)
        repository = CredentialMetadataRepository(db)
        broker = GoogleOAuthBroker(
            repository, WindowsDPAPISecretStore(), lambda *args: False,
            GoogleCodeExchange(os.environ.get("GOOGLE_OAUTH_CLIENT_SECRET")),
            GoogleIdentityVerifier(), binding)
        flow = GoogleOAuthFlow(broker, GoogleOAuthConfig(
            client_id, binding, allowed_scopes=(GMAIL_SCOPE, OIDC_SCOPE),
            provider_binding_ref=GMAIL_BINDING))
        try:
            attempt_ref, url = flow.start("user", retain_refresh=True,
                                          force_consent=args.consent)
            print("Gmail read-only authorization started; complete it in the system browser.")
            if not webbrowser.open(url):
                print("System browser could not be opened; no credential was activated.")
                return
            deadline = time.monotonic() + 305
            while time.monotonic() < deadline:
                attempt = repository.read_attempt(attempt_ref)
                if attempt and attempt.bound_credential_ref:
                    metadata = repository.read(attempt.bound_credential_ref)
                    if metadata and metadata.status == "active":
                        print("Gmail credential active: True")
                        return
                if flow.last_callback_error:
                    print("Gmail connection failed:", flow.last_callback_error)
                    return
                if attempt and attempt.status in {"failed", "expired"}:
                    print("Gmail credential active: False")
                    return
                time.sleep(1)
            print("Gmail authorization timed out; no credential was activated.")
        finally:
            flow.close()


if __name__ == "__main__":
    main()
