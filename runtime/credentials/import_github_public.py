"""Interactive, one-time import of a public-read GitHub token for WeCom research."""

import argparse
import getpass
import json
import re
import urllib.error
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

from runtime.ai_research.integration import ResearchConnection, ResearchGrantChecker
from runtime.ai_research.sources import SourceCatalog
from runtime.ai_research.sources import GitHubRateLimited
from runtime.conversation.wecom import WeComConfig
from runtime.credentials.contracts import CredentialMetadataV1, CredentialRejected
from runtime.credentials.github_public import (
    GITHUB_ACCOUNT, GITHUB_BINDING, GITHUB_CLIENT_BINDING, GITHUB_SCOPE,
)
from runtime.credentials.local_secret_store import WindowsDPAPISecretStore
from runtime.credentials.repository import CredentialMetadataRepository
from runtime.database.connection import connect, require_schema
from runtime.database.repositories import Repository


def _validation_diagnostic(stage: str, transport, exc: Exception) -> dict:
    rate = transport.github_rate_limit() if transport is not None else {}
    content_type = getattr(transport, "last_content_type", None)
    if (not isinstance(content_type, str) or len(content_type) > 100
            or not re.fullmatch(r"[a-z0-9!#$&^_.+-]+/[a-z0-9!#$&^_.+-]+",
                                content_type)):
        content_type = None
    status = (exc.code if isinstance(exc, urllib.error.HTTPError)
              else getattr(transport, "last_http_status", None))
    if isinstance(exc, GitHubRateLimited):
        category = "github_rate_limit"
    elif isinstance(exc, urllib.error.HTTPError):
        category = "http_error"
    elif isinstance(exc, CredentialRejected):
        category = "broker_rejected"
    elif isinstance(exc, json.JSONDecodeError):
        category = "invalid_json"
    elif isinstance(exc, ValueError):
        category = {
            "wecom_configuration": "wecom_configuration_invalid",
            "wecom_binding": "wecom_binding_invalid",
            "grant_validation": "grant_invalid",
            "existing_credential": "credential_already_active",
            "token_format": "token_format_invalid",
            "secret_store": "secret_store_invalid",
            "secret_write": "secret_write_invalid",
            "metadata_create": "credential_metadata_invalid",
            "broker_transport": "broker_transport_unavailable",
            "response_shape": "invalid_release_response",
            "rate_limit_check": "authenticated_rate_bucket_unavailable",
        }.get(stage, "response_too_large" if str(exc) == "source response too large"
              else "validation_value_error")
    elif isinstance(exc, OSError):
        category = "transport_or_store_error"
    else:
        category = "validation_error"
    return {"validation_stage": stage, "http_status": status,
            "rate_limit_remaining": rate.get("remaining"),
            "rate_limit_limit": rate.get("limit"),
            "response_content_type": content_type, "error_category": category}


def _import_token(database_path: Path, grant_id: str, read_token, store_factory,
                  state: dict) -> dict:
    state["stage"] = "wecom_configuration"
    users = set(WeComConfig.from_environment().sender_users.values())
    state["stage"] = "wecom_binding"
    if len(users) != 1:
        raise ValueError("one mapped WeCom user required")
    user_ref = users.pop()
    catalog = SourceCatalog()
    with closing(connect(database_path)) as db:
        require_schema(db)
        checker = ResearchGrantChecker(
            Repository(db), ResearchConnection(user_ref, grant_id, "Asia/Shanghai"), catalog)
        state["stage"] = "grant_validation"
        if not checker.active():
            raise ValueError("active, matching AI Research Grant required")
        existing = db.execute(
            """SELECT 1 FROM credential_metadata WHERE provider='github' AND status='active'
               AND local_user_ref=? AND account_ref=? AND client_binding_ref=?
               AND provider_binding_ref=?""",
            (user_ref, GITHUB_ACCOUNT, GITHUB_CLIENT_BINDING, GITHUB_BINDING)).fetchone()
        state["stage"] = "existing_credential"
        if existing:
            raise ValueError("an active GitHub public-read credential already exists")
        state["stage"] = "hidden_input"
        token = read_token("GitHub fine-grained token (hidden input): ").strip()
        state["stage"] = "token_format"
        if not token.startswith("github_pat_") or any(char.isspace() for char in token):
            raise ValueError("a fine-grained GitHub token is required")
        now = datetime.now(timezone.utc)
        ref = "github-" + uuid4().hex
        metadata = CredentialMetadataV1(
            ref, "github", user_ref, GITHUB_ACCOUNT, GITHUB_CLIENT_BINDING,
            GITHUB_BINDING, (GITHUB_SCOPE,), "active", now + timedelta(days=29),
            None, 1, now, now)
        state["stage"] = "secret_store"
        store = store_factory()
        repository = CredentialMetadataRepository(db)
        state["stage"] = "secret_write"
        store.put(ref, 1, token, None)
        token = None
        state["stage"] = "metadata_create"
        try:
            repository.create(metadata)
            # Use the production broker wiring for the validation request.
            from runtime.conversation.wecom_dev import _research_transport
            state["stage"] = "broker_transport"
            transport = _research_transport(db, user_ref, grant_id)
            state["transport"] = transport
            if transport._github_auth is None:
                raise ValueError("brokered GitHub transport unavailable")
            source = catalog.sources[0]
            state["stage"] = "release_fetch"
            raw = transport.get(f"{source.endpoint}?per_page=50&page=1")
            state["stage"] = "response_shape"
            releases = json.loads(raw)
            if not isinstance(releases, list):
                raise ValueError("invalid GitHub Releases response")
            state["stage"] = "rate_limit_check"
            rate = transport.github_rate_limit()
            if rate["limit"] is None or rate["limit"] < 5000:
                raise ValueError("authenticated GitHub rate-limit bucket unavailable")
            return rate
        except Exception:
            repository.update_status(ref, 1, "disabled", datetime.now(timezone.utc))
            store.remove(ref)
            raise


def import_token(database_path: Path, grant_id: str, *, read_token=getpass.getpass,
                 store_factory=WindowsDPAPISecretStore, diagnostic_sink=None) -> dict:
    state = {"stage": "wecom_configuration", "transport": None}
    try:
        return _import_token(database_path, grant_id, read_token, store_factory, state)
    except Exception as exc:
        if diagnostic_sink is not None:
            diagnostic_sink(_validation_diagnostic(state["stage"], state["transport"], exc))
        raise


def main():
    parser = argparse.ArgumentParser(description="Import a public-read GitHub token into DPAPI")
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--grant-id", required=True)
    args = parser.parse_args()
    try:
        rate = import_token(args.db, args.grant_id, diagnostic_sink=lambda record: print(
            json.dumps(record, separators=(",", ":"))))
    except Exception as exc:
        # Only a category is printed; exceptions may contain remote or secret details.
        print("GitHub token import failed: " + type(exc).__name__)
        raise SystemExit(1) from None
    print("GitHub public-read credential imported and authenticated Releases request succeeded.")
    print("Rate limit: " + str(rate["limit"]))
    print("Rate limit remaining: " + str(rate["remaining"]))
    print("Rate limit reset (Unix UTC): " + str(rate["reset_at"]))


if __name__ == "__main__":
    main()
