"""SQLite metadata + valueless mock presence; not an OAuth credential broker."""

import secrets
from datetime import datetime, timezone
from typing import Callable

from runtime.credentials.broker import MockCredentialBroker
from runtime.credentials.contracts import (
    CredentialMetadataV1, CredentialRejected, RevocationReceiptV1,
)
from runtime.credentials.repository import CredentialMetadataRepository
from runtime.credentials.secret_store import SecretPresenceStore


class PersistentCredentialBroker(MockCredentialBroker):
    """Explicitly opt-in mock broker whose metadata survives a database restart."""

    def __init__(self, repository: CredentialMetadataRepository,
                 secret_store: SecretPresenceStore,
                 grant_is_active: Callable[[str, str, str, str], bool],
                 clock: Callable[[], datetime] | None = None) -> None:
        super().__init__(grant_is_active, clock, secret_store)
        self.repository = repository
        self.__store = secret_store
        self.__verified_attempts: dict[str, str] = {}

    def describe(self, credential_ref: str) -> CredentialMetadataV1 | None:
        return self.repository.read(credential_ref)

    def _stage_verified(self, attempt_ref: str, credential_ref: str) -> None:
        """Only the mock callback path supplies a checked attempt to this broker."""
        self.__verified_attempts[attempt_ref] = credential_ref

    def activate_verified(self, attempt_ref: str, credential_ref: str,
                          expected_revision: int = 1) -> CredentialMetadataV1:
        """One-use broker gate around the repository's disabled -> active CAS."""
        if self.__verified_attempts.pop(attempt_ref, None) != credential_ref:
            raise CredentialRejected("activation_denied")
        if not self._secret_present(credential_ref):
            raise CredentialRejected("credential_unavailable")
        if not self.repository._activate_verified(
                attempt_ref, credential_ref, expected_revision, self.now()):
            raise CredentialRejected("binding_revision_mismatch")
        return self.describe(credential_ref)

    def bind_mock(self, *, provider: str, local_user_ref: str, account_ref: str,
                  client_binding_ref: str, provider_binding_ref: str,
                  granted_scopes: tuple[str, ...], access_expires_at: datetime) -> CredentialMetadataV1:
        """Test-only fixture binding. Never imports token material or OAuth callbacks."""
        if (not all((provider, local_user_ref, account_ref, client_binding_ref,
                     provider_binding_ref)) or not granted_scopes
                or len(set(granted_scopes)) != len(granted_scopes)
                or access_expires_at.tzinfo is None or access_expires_at <= self.now()):
            raise ValueError("valid mock binding metadata and future expiry required")
        now = self.now()
        metadata = CredentialMetadataV1(
            credential_ref=secrets.token_urlsafe(24), provider=provider,
            local_user_ref=local_user_ref, account_ref=account_ref,
            client_binding_ref=client_binding_ref, provider_binding_ref=provider_binding_ref,
            granted_scopes=tuple(sorted(granted_scopes)), status="active",
            access_expires_at=access_expires_at, refresh_expires_at=None,
            binding_revision=1, created_at=now, updated_at=now,
        )
        self.repository.create(metadata)
        self.__store.add(metadata.credential_ref)
        return metadata

    def revoke(self, credential_ref: str, authenticated_user_ref: str,
               reason: str) -> RevocationReceiptV1:
        metadata = self.describe(credential_ref)
        if metadata is None or metadata.local_user_ref != authenticated_user_ref or not reason:
            raise CredentialRejected("revoke_denied")
        now = self.now()
        if metadata.status not in {"revocation_pending", "revoked"}:
            if metadata.status != "revoking":
                if not self.repository.update_status(credential_ref, metadata.binding_revision,
                                                     "revoking", now):
                    raise CredentialRejected("binding_revision_mismatch")
                metadata = self.describe(credential_ref)
            if not self.repository.update_status(credential_ref, metadata.binding_revision,
                                                 "revocation_pending", now):
                raise CredentialRejected("binding_revision_mismatch")
        self.__store.remove(credential_ref)
        self._leases = {ref: lease for ref, lease in self._leases.items()
                        if lease.credential_ref != credential_ref}
        return RevocationReceiptV1(True, "unknown", now)

    def rotate_mock_binding(self, credential_ref: str, authenticated_user_ref: str) -> None:
        metadata = self.describe(credential_ref)
        if (metadata is None or metadata.local_user_ref != authenticated_user_ref
                or metadata.status != "active" or metadata.access_expires_at is None
                or not self.repository.cas_revision_update(
                    credential_ref, metadata.binding_revision, metadata.access_expires_at, self.now())):
            raise CredentialRejected("binding_revision_mismatch")
